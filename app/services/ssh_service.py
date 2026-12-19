import json
import logging
import re
import shlex
import threading
import hmac
import secrets
import weakref
from typing import Dict, List, Optional

import paramiko
from paramiko.ssh_exception import AuthenticationException, SSHException

from ..exceptions import AuthenticationError, SSHConnectionError
from .service_catalog import SERVICE_CATALOG
from .load_snapshot import SNAPSHOT_COMMAND, parse_snapshot
from .ssh_auth import connect_kwargs, _read_key_text
from .ssh_trust import trust_revision
from .ssh_connection import prepare_trusted_client
from .ssh_remote_job import RemoteJobError, run_remote_job

from .project_stats import build_command, load_projects, parse_sample as parse_projects, summarize as summarize_projects

logger = logging.getLogger(__name__)


def _key_kwargs(key: Optional[str], key_passphrase: Optional[str]) -> Dict:
    """Поля ключа для вызова get_connection_pooled — только если ключ задан:
    без ключа вызов остаётся прежним (ip, port, user, password)."""
    return {"key": key, "key_passphrase": key_passphrase} if key else {}


class SSHSessionInvalidated(paramiko.SSHException):
    def __init__(self):
        super().__init__('SSH connection settings changed; retry with current credentials')
        self.reason = 'connection_changed'


class SSHService:
    """Сервис для работы с SSH/SFTP с connection pooling"""

    # Кэш подключений
    _connection_pool = {}
    _pool_lock = threading.RLock()
    _connection_locks = {}
    _connection_signatures = {}
    _pool_epoch = 0
    _last_trust_revision = None
    _live_clients = weakref.WeakKeyDictionary()
    _host_epochs = {}
    _signature_secret = secrets.token_bytes(32)
    _process_exclusions = {"ps", "head", "bash", "sh", "sudo", "timeout"}
    _known_port_labels = {
        "22": "SSH",
        "80": "HTTP",
        "443": "HTTPS / Xray / Hysteria2",
        "465": "MTProto / SMTPS",
        "993": "MTProto / IMAPS",
        "3000": "Headplane (Web UI)",
        "8000": "TelegramOnly API",
        "8080": "Headscale",
        "8443": "Nginx SNI / Headscale",
        "8501": "Dockhand",
        "50055": "HA stub gRPC",
        "50056": "HA stub UDP",
        "50061": "HA Reticulum bridge",
        "18090": "SHSK-M Remote CLI gRPC",
        "7070": "i2pd web console",
        "7656": "i2pd SAM (I2P)",
    }
    _service_catalog = SERVICE_CATALOG
    # Известные контейнеры стека TelegramOnly — для подсветки в списке Docker.
    _known_containers = {
        "headscale": "Headscale (координатор)",
        "headplane": "Headplane (Web UI)",
        "telegram-helper-lite": "TelegramOnly бот",
        "telegram-helper": "TelegramOnly бот",
        "dockhand": "Dockhand",
        "docker-socket-proxy": "Docker socket proxy",
    }
    # Контейнеры, которые автоустановка TelegramOnly может поднять отдельно.
    # Если контейнера нет — в статусе это подсказка, а не пустая строка.
    _expected_containers = [
        {
            "name": "headscale",
            "display_name": "Headscale (координатор)",
            "hint": "docker compose, Web UI — scripts/install_headplane.sh",
        },
        {
            "name": "headplane",
            "display_name": "Headplane (Web UI)",
            "hint": "scripts/install_headplane.sh",
        },
        {
            "name": "dockhand",
            "display_name": "Dockhand",
            "hint": "опционально, контейнер dockhand",
        },
    ]

    def __init__(self):
        self.client: Optional[paramiko.SSHClient] = None
        self.sftp_client: Optional[paramiko.SFTPClient] = None

    @staticmethod
    def _translate(text: str) -> str:
        """Перевести строку каталога под текущую локаль UI."""
        if not text:
            return text
        try:
            from flask_babel import gettext as _

            return _(text)
        except Exception:
            return text

    @staticmethod
    def _sort_ports(ports: List[str]) -> List[str]:
        return sorted(
            ports, key=lambda p: (not p.isdigit(), int(p) if p.isdigit() else p)
        )

    @classmethod
    def _parse_listener_ports(cls, output: str) -> List[str]:
        ports = set()
        for raw_line in output.splitlines():
            line = raw_line.strip()
            if not line:
                continue

            endpoint = line.split("|", 1)[-1].strip()
            match = re.search(r":(\d+)$", endpoint)
            if match:
                ports.add(match.group(1))

        return cls._sort_ports(list(ports))

    @classmethod
    def _parse_top_processes(cls, output: str, limit: int = 5) -> List[Dict[str, str]]:
        processes: List[Dict[str, str]] = []

        for idx, raw_line in enumerate(output.splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            if idx == 0 and "PID" in line and "%CPU" in line:
                continue

            parts = line.split()
            if len(parts) < 4:
                continue

            cmd = parts[1].strip()
            if cmd in cls._process_exclusions:
                continue

            processes.append(
                {
                    "pid": parts[0],
                    "cmd": cmd,
                    "cpu": parts[2],
                    "mem": parts[3],
                }
            )

            if len(processes) >= limit:
                break

        return processes

    _SUDO = re.compile(r"(?<![\w-])sudo (?!-)")

    @staticmethod
    def ufw_allows_port(status: str, port) -> bool:
        """Есть ли в выводе `ufw status` правило ALLOW для порта (или для всего трафика)."""
        port = str(port)
        for line in (status or "").splitlines():
            match = re.match(r"^(\S+(?: \(v6\))?)\s+ALLOW(?: IN)?\s+(\S+)", line.strip())
            if not match:
                continue
            target = match.group(1).replace(" (v6)", "")
            if target in (port, f"{port}/tcp", "Anywhere", "OpenSSH"):
                return True
            if re.fullmatch(r"(\d+):(\d+)/tcp", target):
                low, high = map(int, target[:-4].split(":"))
                if port.isdigit() and low <= int(port) <= high:
                    return True
        return False

    def _sudo_prefix(self, client) -> str:
        """'' для root (на многих VPS sudo нет вовсе), иначе 'sudo -n ': без ожидания пароля."""
        cached = getattr(client, "_vsm_sudo", None)
        if not isinstance(cached, str):
            try:
                _, stdout, _ = client.exec_command("id -u", timeout=10)
                cached = "" if stdout.read().decode("utf-8").strip() == "0" else "sudo -n "
            except Exception:
                cached = "sudo -n "
            try:
                client._vsm_sudo = cached
            except AttributeError:
                pass
        return cached

    def _as_root(self, client, command: str) -> str:
        return self._SUDO.sub(self._sudo_prefix(client), command) if "sudo " in command else command

    def _read_command_output(self, client, command: str, timeout: int = 30) -> str:
        _, stdout, _ = client.exec_command(self._as_root(client, command), timeout=timeout)
        return stdout.read().decode("utf-8").strip()

    @classmethod
    def _label_port(cls, port: str) -> str:
        label = cls._known_port_labels.get(str(port), "")
        return f"{port} ({label})" if label else str(port)

    @classmethod
    def _label_ports(cls, ports: List[str]) -> List[str]:
        return [cls._label_port(port) for port in ports]

    @staticmethod
    def _format_uptime(seconds: int) -> str:
        days, hours, mins = seconds // 86400, (seconds % 86400) // 3600, (seconds % 3600) // 60
        if days > 0:
            return f"{days}d {hours}h"
        return f"{hours}h {mins}m" if hours > 0 else f"{mins}m"

    def _probe_services(self, client, descriptors: List[Dict]) -> List[Dict]:
        """Статус systemd unit'ов каталога одной командой.

        Раньше на каждый unit уходило 2–5 SSH-команд (около 60 на сервер): на медленном VPS
        это почти две минуты, опрос раз в 30 с накладывался и каналы SSH не открывались.
        """
        units = []
        for descriptor in descriptors:
            for candidate in descriptor.get("unit_candidates", []):
                if candidate not in units:
                    units.append(candidate)
        states, uptime = {}, None
        if units:
            output = self._read_command_output(
                client,
                "cut -d' ' -f1 /proc/uptime | sed 's/^/UPTIME=/'; echo; "
                "systemctl show -p Id -p LoadState -p ActiveState -p UnitFileState "
                "-p ActiveEnterTimestampMonotonic -- " + " ".join(unit + ".service" for unit in units),
                timeout=20,
            )
            block = {}
            for line in (output or "").splitlines() + [""]:
                if not line.strip():
                    if block.get("UPTIME"):
                        try:
                            uptime = float(block["UPTIME"])
                        except ValueError:
                            pass
                    if block.get("Id"):
                        states[block["Id"].replace(".service", "")] = block
                    block = {}
                elif "=" in line:
                    key, value = line.split("=", 1)
                    block[key] = value.strip()

        results = []
        for descriptor in descriptors:
            matched = next(
                (c for c in descriptor.get("unit_candidates", [])
                 if states.get(c, {}).get("LoadState") not in (None, "", "not-found")),
                None,
            )
            base = {
                "name": descriptor["name"],
                "display_name": self._translate(descriptor["display_name"]),
                "group": descriptor["group"],
                "hint": self._translate(descriptor.get("hint", "")),
            }
            if not matched:
                results.append(dict(base, status="not_installed", enabled="not-found", uptime="-", unit_name=None))
                continue
            state = states[matched]
            status = state.get("ActiveState") or "unknown"
            uptime_str = "stopped"
            if status == "active":
                uptime_str = "active"
                entered = state.get("ActiveEnterTimestampMonotonic", "")
                if uptime is not None and entered.isdigit() and int(entered) > 0:
                    uptime_str = self._format_uptime(max(0, int(uptime - int(entered) / 1_000_000)))
            results.append(dict(base, status=status, enabled=state.get("UnitFileState") or "unknown",
                                uptime=uptime_str, unit_name=matched))
        return results

    def _probe_service(self, client, descriptor: Dict) -> Dict:
        """Проверить наличие и статус одного systemd unit по набору candidate names."""
        return self._probe_services(client, [descriptor])[0]

    def _collect_stack_status(self, client, docker_names: List[str]) -> List[Dict]:
        """Весь стек TelegramOnly: транспорты, бот, HA и ожидаемые контейнеры.

        Неустановленные unit'ы тоже возвращаются — статус их не прячет.
        """
        descriptors = [
            d
            for d in self._service_catalog
            if d.get("group") in ("proxy", "telegramonly")
        ]
        candidate_owner = {}
        units = []
        for descriptor in descriptors:
            for candidate in descriptor.get("unit_candidates", []):
                if candidate not in candidate_owner:
                    candidate_owner[candidate] = descriptor["name"]
                    units.append(candidate)

        states = {}
        if units:
            unit_args = " ".join(unit + ".service" for unit in units)
            probe_out = self._read_command_output(
                client,
                "systemctl show -p Id -p LoadState -p ActiveState -- " + unit_args,
                timeout=20,
            )
            block = {}
            for line in (probe_out or "").splitlines():
                if not line.strip():
                    if block.get("Id"):
                        states[block["Id"].replace(".service", "")] = block
                    block = {}
                    continue
                if "=" in line:
                    key, value = line.split("=", 1)
                    block[key] = value.strip()
            if block.get("Id"):
                states[block["Id"].replace(".service", "")] = block

        app_services = []
        for descriptor in descriptors:
            matched = None
            for candidate in descriptor.get("unit_candidates", []):
                state = states.get(candidate, {})
                if state.get("LoadState") and state.get("LoadState") != "not-found":
                    matched = (candidate, state)
                    break
            if matched:
                unit, state = matched
                status = state.get("ActiveState") or "unknown"
            else:
                unit = descriptor["unit_candidates"][0]
                status = "not_installed"
            app_services.append(
                {
                    "name": descriptor["name"],
                    "display_name": self._translate(descriptor["display_name"]),
                    "group": descriptor["group"],
                    "unit_name": unit,
                    "control_component": descriptor.get("control_component"),
                    "status": status,
                    "hint": (
                        ""
                        if status == "active"
                        else self._translate(descriptor.get("hint", ""))
                    ),
                }
            )

        running = set(docker_names or [])
        for expected in self._expected_containers:
            if expected["name"] in running:
                continue
            app_services.append(
                {
                    "name": expected["name"],
                    "display_name": self._translate(expected["display_name"]),
                    "group": "docker",
                    "unit_name": expected["name"],
                    "status": "not_installed",
                    "hint": self._translate(expected.get("hint", "")),
                }
            )
        return app_services

    @staticmethod
    def _parse_cpu_used_pct(cpu_line: str) -> float:
        normalized = (cpu_line or "").replace(",", ".")
        match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%?\s*id\b", normalized)
        if not match:
            return 0.0

        idle_pct = float(match.group(1))
        return round(max(0.0, min(100.0, 100.0 - idle_pct)), 1)

    # Загрузка за 1 с и процессы «сейчас»: /proc/stat и /proc/<pid>/stat читаются дважды.
    # steal (время, отнятое гипервизором) — не нагрузка сервера, он показывается отдельно.
    # Свой shell, его дети и sshd-сессия проверки в топ не попадают.
    _CPU_SAMPLE = r"""
snap() { for f in /proc/[0-9]*/stat; do read -r l < "$f" 2>/dev/null && printf '%s\n' "$l"; done \
  | sed -E 's/^([0-9]+) \((.*)\) [A-Za-z] ([0-9-]+) (([^ ]+ ){9})([0-9]+) ([0-9]+) .*/\1 \3 \6 \7 \2/'; }
read c u n s i io irq sirq st rest < /proc/stat
A=$(snap)
sleep 1
read c u2 n2 s2 i2 io2 irq2 sirq2 st2 rest < /proc/stat
B=$(snap)
T=$(( (u2+n2+s2+i2+io2+irq2+sirq2+st2) - (u+n+s+i+io+irq+sirq+st) ))
echo "CPU $T $((u2+n2-u-n)) $((s2+irq2+sirq2-s-irq-sirq)) $((io2-io)) $((st2-st))"
{ printf '%s\n' "$A" | sed 's/^/A /'; printf '%s\n' "$B" | sed 's/^/B /'; } | awk -v self=$$ -v parent=$PPID -v total=$T '
  $2 == self || $3 == self || $2 == parent { next }
  $1 == "A" { was[$2] = $4 + $5; next }
  ($2 in was) { d = $4 + $5 - was[$2]; if (d > 0) { name = $6; for (k = 7; k <= NF; k++) name = name " " $k; busy[name] += d } }
  END { if (total > 0) for (name in busy) printf "PROC %.1f %s\n", 100 * busy[name] / total, name }' | sort -k2 -rn | head -n 3
"""

    def _sample_cpu(self, client, timeout: int = 15) -> Optional[Dict]:
        """{'used', 'steal', 'top': [{'cmd', 'cpu'}]} или None, если /proc недоступен."""
        raw = self._read_command_output(client, "/bin/sh -c " + shlex.quote(self._CPU_SAMPLE), timeout=timeout)
        used = steal = None
        top = []
        for line in (raw or "").splitlines():
            parts = line.split()
            if parts[:1] == ["CPU"] and len(parts) == 6 and all(p.lstrip("-").isdigit() for p in parts[1:]):
                total, user, system, _iowait, stolen = (int(p) for p in parts[1:])
                if total > 0:
                    used = round(max(0.0, min(100.0, 100.0 * (user + system) / total)), 1)
                    steal = round(max(0.0, min(100.0, 100.0 * stolen / total)), 1)
            elif parts[:1] == ["PROC"] and len(parts) >= 3:
                top.append({"cmd": " ".join(parts[2:])[:40], "cpu": parts[1]})
        if used is None:
            return None
        return {"used": used, "steal": steal, "top": top}

    def _get_cpu_used_pct(self, client, timeout: int = 30) -> float:
        proc_stat_used = self._read_command_output(
            client,
            'sh -c \'read cpu u n s i io irq sirq st rest < /proc/stat; total1=$((u+n+s+i+io+irq+sirq+st)); idle1=$((i+io)); sleep 1; read cpu u n s i io irq sirq st rest < /proc/stat; total2=$((u+n+s+i+io+irq+sirq+st)); idle2=$((i+io)); dt=$((total2-total1)); di=$((idle2-idle1)); awk "BEGIN { if ($dt > 0) printf \\"%.1f\\", (100*($dt-$di)/$dt); else print 0 }"\'',
            timeout=max(timeout, 5),
        )
        try:
            cpu_used = float((proc_stat_used or "0").replace(",", "."))
            if 0.0 <= cpu_used <= 100.0:
                return round(cpu_used, 1)
        except ValueError:
            pass

        cpu_line = self._read_command_output(
            client,
            "LANG=C LC_ALL=C top -bn1 | sed -n 's/^%\\?Cpu(s)\\?:\\s*//p' | head -n1",
            timeout=timeout,
        )
        cpu_used = self._parse_cpu_used_pct(cpu_line)
        if cpu_used > 0:
            return cpu_used

        cpu_line = self._read_command_output(
            client,
            "top -bn1 | sed -n 's/^%\\?Cpu(s)\\?:\\s*//p' | head -n1",
            timeout=timeout,
        )
        cpu_used = self._parse_cpu_used_pct(cpu_line)
        if cpu_used > 0:
            return cpu_used

        idle_raw = self._read_command_output(
            client,
            "LANG=C LC_ALL=C vmstat 1 2 | tail -1 | awk '{print $15}'",
            timeout=timeout,
        )
        try:
            idle_pct = float((idle_raw or "0").replace(",", "."))
        except ValueError:
            return 0.0

        return round(max(0.0, min(100.0, 100.0 - idle_pct)), 1)

    def _get_listening_ports(self, client) -> List[str]:
        output = self._read_command_output(
            client, "ss -tulnH 2>/dev/null | awk '{print $1 \"|\" $5}'", timeout=15
        )

        ports = self._parse_listener_ports(output)
        if ports:
            return ports

        output = self._read_command_output(
            client,
            "netstat -tuln 2>/dev/null | awk 'NR>2 {print $1 \"|\" $4}'",
            timeout=15,
        )
        return self._parse_listener_ports(output)

    @classmethod
    def connect_managed(cls, client, *args, **kwargs):
        """Dedicated operations also participate in credential revocation."""
        cls.assert_trust_current(client)
        hostname = kwargs.get('hostname') or args[0]
        with cls._pool_lock:
            epoch = (cls._pool_epoch, cls._host_epochs.get(hostname, 0))
            cls._live_clients[client] = hostname
        try:
            client.connect(*args, **kwargs)
            with cls._pool_lock:
                if epoch != (cls._pool_epoch, cls._host_epochs.get(hostname, 0)):
                    raise SSHSessionInvalidated()
        except Exception as error:
            if isinstance(error, paramiko.BadHostKeyException):
                port = kwargs.get('port', 22)
                error.hostname = hostname if int(port) == 22 else f'[{hostname}]:{port}'
            with cls._pool_lock:
                cls._live_clients.pop(client, None)
            raise

    @classmethod
    def assert_trust_current(cls, client):
        current = cls.refresh_trust()
        loaded = getattr(client, '_vpn_trust_revision', None)
        if isinstance(loaded, bytes) and current != loaded:
            raise SSHSessionInvalidated()

    @classmethod
    def _auth_signature(cls, password, key, passphrase):
        material = [password or '', key or '', passphrase or '']
        if key:
            material.append(_read_key_text(key))
        trust = cls.refresh_trust()
        payload = repr(material).encode() + trust
        return hmac.digest(cls._signature_secret, payload, 'sha256')

    @classmethod
    def refresh_trust(cls):
        try:
            trust = trust_revision()
        except Exception:
            cls.close_all()
            raise
        with cls._pool_lock:
            if cls._last_trust_revision is not None and cls._last_trust_revision != trust:
                cls.close_all()
            cls._last_trust_revision = trust
        return trust

    @classmethod
    def invalidate_hosts(cls, hosts):
        """Close borrowed sessions too, and fence handshakes currently in flight."""
        with cls._pool_lock:
            for host in set(hosts):
                cls._host_epochs[host] = cls._host_epochs.get(host, 0) + 1
            for client, host in list(cls._live_clients.items()):
                if host in hosts:
                    cls._live_clients.pop(client, None)
                    try:
                        client.close()
                    except Exception as error:
                        logger.warning('SSH close failed (%s)', type(error).__name__)
            for pool_key in list(cls._connection_pool):
                if pool_key[0] in hosts:
                    connection = cls._connection_pool.pop(pool_key)
                    cls._connection_signatures.pop(pool_key, None)
                    try:
                        connection.close()
                    except Exception as error:
                        logger.warning('SSH close failed (%s)', type(error).__name__)

    @classmethod
    def get_connection_pooled(
        cls,
        hostname: str,
        port: int,
        username: str,
        password: Optional[str] = None,
        connection_timeout: int = 30,
        key: Optional[str] = None,
        key_passphrase: Optional[str] = None,
    ):
        """Получить или создать SSH подключение (с переиспользованием).

        Вход — паролем и/или ключом из карточки (ssh_auth.connect_kwargs).
        """
        # pool_key, а не key: key — это SSH-ключ из карточки
        pool_key = (hostname, int(port), username)

        with cls._pool_lock:
            connection_lock = cls._connection_locks.setdefault(pool_key, threading.Lock())

        # A slow host must not block connections to every other server.
        if not connection_lock.acquire(timeout=connection_timeout):
            raise TimeoutError("SSH connection is busy")
        try:
            with cls._pool_lock:
                initial_host_epoch = cls._host_epochs.get(hostname, 0)
            try:
                signature = cls._auth_signature(password, key, key_passphrase)
            except Exception:
                cls.invalidate_hosts([hostname])
                raise
            with cls._pool_lock:
                if initial_host_epoch != cls._host_epochs.get(hostname, 0):
                    raise SSHSessionInvalidated()
                epoch = (cls._pool_epoch, cls._host_epochs.get(hostname, 0))
                if cls._connection_signatures.get(pool_key) != signature:
                    stale = cls._connection_pool.pop(pool_key, None)
                    cls._connection_signatures.pop(pool_key, None)
                    if stale is not None:
                        stale.close()
            # Проверяем есть ли живое подключение
            with cls._pool_lock:
                conn = cls._connection_pool.get(pool_key)
            if conn is not None:
                try:
                    if conn.get_transport() and conn.get_transport().is_active():
                        # Проверяем что подключение работает
                        _, stdout, _ = conn.exec_command("echo test", timeout=5)
                        stdout.channel.close()
                        logger.info(f"♻️ Reusing existing connection to {hostname}")
                        with cls._pool_lock:
                            if (epoch != (cls._pool_epoch, cls._host_epochs.get(hostname, 0)) or
                                    cls._connection_pool.get(pool_key) is not conn):
                                raise SSHSessionInvalidated()
                        return conn
                except SSHSessionInvalidated:
                    raise
                except Exception as e:
                    logger.warning("Connection check failed (%s)", type(e).__name__)
                with cls._pool_lock:
                    cls._connection_pool.pop(pool_key, None)
                conn.close()

            # Создаем новое подключение
            logger.info(
                f"🔌 Creating new SSH connection to {hostname} (timeout: {connection_timeout}s)"
            )
            ssh = paramiko.SSHClient()
            try:
                prepare_trusted_client(ssh)
                # Для быстрых проверок используем короткие таймауты
                banner_timeout = min(connection_timeout * 2, 60)
                auth_timeout = min(connection_timeout, 30)

                cls.assert_trust_current(ssh)
                ssh.connect(
                    hostname,
                    port=port,
                    username=username,
                    timeout=connection_timeout,  # Настраиваемый таймаут
                    banner_timeout=banner_timeout,  # Динамический на основе connection_timeout
                    auth_timeout=auth_timeout,  # Динамический на основе connection_timeout
                    # Пароль и/или ключ из карточки; без ~/.ssh и ssh-agent (быстрее)
                    **connect_kwargs(password, key, key_passphrase),
                )

                latest_signature = cls._auth_signature(password, key, key_passphrase)
                with cls._pool_lock:
                    if epoch != (cls._pool_epoch, cls._host_epochs.get(hostname, 0)) or signature != latest_signature:
                        raise SSHSessionInvalidated()
                    cls._connection_pool[pool_key] = ssh
                    cls._connection_signatures[pool_key] = signature
                logger.info(f"✅ New connection created and pooled: {hostname}")
                return ssh

            except Exception as e:
                if isinstance(e, paramiko.BadHostKeyException):
                    e.hostname = hostname if int(port) == 22 else f'[{hostname}]:{port}'
                ssh.close()
                logger.warning("SSH connection failed (%s)", type(e).__name__)
                raise
        finally:
            connection_lock.release()

    def get_load_snapshot(
        self, ip: str, user: str, password: Optional[str], port: int = 22,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Collect only the overview metrics, with bounded SSH/command timeouts."""
        client = self.get_connection_pooled(
            ip, port, user, password, connection_timeout=5, **_key_kwargs(key, key_passphrase)
        )
        _, stdout, _ = client.exec_command(SNAPSHOT_COMMAND, timeout=8)
        try:
            return parse_snapshot(stdout.read().decode("utf-8", errors="replace"))
        finally:
            stdout.channel.close()

    def get_derp_snapshot(
        self, ip: str, user: str, password: Optional[str], port: int = 22,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        from .remote_derp import probe_command, parse_remote_derp
        client = self.get_connection_pooled(
            ip, port, user, password, connection_timeout=5, **_key_kwargs(key, key_passphrase)
        )
        _, stdout, _ = client.exec_command(probe_command(), timeout=14)
        try:
            return parse_remote_derp(stdout.read(65537).decode('utf-8', errors='replace'))
        finally:
            stdout.channel.close()

    @classmethod
    def close_all(cls):
        """Закрыть все подключения (вызывать при остановке приложения)"""
        logger.info("Closing all SSH connections...")
        with cls._pool_lock:
            cls._pool_epoch += 1
            for client in list(cls._live_clients):
                try:
                    client.close()
                except Exception:
                    pass
            cls._live_clients.clear()
            cls._connection_signatures.clear()
            for key, conn in list(cls._connection_pool.items()):
                try:
                    logger.info(f"Closing connection: {key}")
                    conn.close()
                except Exception as e:
                    logger.warning(f"Error closing connection {key}: {e}")
            cls._connection_pool.clear()
        logger.info("All SSH connections closed")

    def connect(
        self,
        hostname: str,
        username: str,
        password: Optional[str] = None,
        key_filename: Optional[str] = None,
        port: int = 22,
        timeout: int = 30,
        key: Optional[str] = None,
        key_passphrase: Optional[str] = None,
    ) -> None:  # Увеличен с 10 до 30
        """Установка SSH соединения"""
        try:
            self.disconnect()
            self.client = paramiko.SSHClient()
            logger.info(f"Connecting to {hostname}:{port} as {username}")
            from .ssh_connection import connect_card_client
            connect_card_client(
                self.client,
                {'ip': hostname, 'user': username, 'password': password, 'port': port, 'key': key,
                 'key_passphrase': key_passphrase},
                timeout=timeout,
                banner_timeout=60,
                auth_timeout=30,
                key_filename=key_filename,
                key_passphrase=key_passphrase,
            )

            logger.info(f"Successfully connected to {hostname}")

        except AuthenticationException as e:
            self.disconnect()
            raise AuthenticationError('SSH authentication failed') from e
        except Exception as e:
            self.disconnect()
            raise SSHConnectionError('SSH connection failed') from e

    def disconnect(self) -> None:
        """Закрытие соединения"""
        try:
            if self.sftp_client:
                self.sftp_client.close()
                self.sftp_client = None

            if self.client:
                self.client.close()
                self.client = None

            logger.info("SSH connection closed")
        except Exception as e:
            logger.error(f"Error closing SSH connection: {str(e)}")

    def execute_command(self, command: str) -> Dict[str, str]:
        """Выполнение команды на удаленном сервере"""
        if not self.client:
            raise SSHConnectionError("Not connected to SSH server")

        try:
            logger.debug('Executing remote command')
            result = run_remote_job(self.client, command, timeout=30)
            return {
                "exit_status": result.exit_status,
                "stdout": result.stdout.decode("utf-8", errors="replace"),
                "stderr": result.stderr.decode("utf-8", errors="replace"),
            }
        except RemoteJobError as exc:
            logger.warning('Remote command failed (%s)', exc.reason)
            raise SSHConnectionError(f"Command execution failed: {exc.reason}") from exc
        except Exception as exc:
            logger.warning('Remote command failed (%s)', type(exc).__name__)
            raise SSHConnectionError("Command execution failed") from exc

    def execute_remote_command(
        self,
        ip: str,
        user: str,
        password: Optional[str],
        command: str,
        port: int = 22,
        timeout: int = 30,
        connection_timeout: int = None,
        key: Optional[str] = None,
        key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Выполнение команды на удаленном сервере (без предварительного подключения)"""
        try:
            # Если connection_timeout не указан, используем timeout для подключения
            if connection_timeout is None:
                connection_timeout = timeout

            # Используем connection pooling с настраиваемым таймаутом
            client = self.get_connection_pooled(
                ip, port, user, password, connection_timeout=connection_timeout, **_key_kwargs(key, key_passphrase)
            )

            logger.debug('Executing remote command')
            result = run_remote_job(client, command, timeout=timeout)

            return {
                "success": result.exit_status == 0,
                "output": result.stdout.decode("utf-8", errors="replace"),
                "error": result.stderr.decode("utf-8", errors="replace"),
                "exit_status": result.exit_status,
            }
        except Exception as exc:
            reason = getattr(exc, 'reason', type(exc).__name__)
            logger.warning('Remote command failed (%s)', reason)
            return {"success": False, "output": "", "error": str(reason), "exit_status": -1}

    def get_sftp_client(self) -> paramiko.SFTPClient:
        """Получение SFTP клиента"""
        if not self.client:
            raise SSHConnectionError("Not connected to SSH server")

        if not self.sftp_client:
            try:
                self.sftp_client = self.client.open_sftp()
                logger.info("SFTP client created")
            except Exception as e:
                logger.error(f"Error creating SFTP client: {str(e)}")
                raise SSHConnectionError(f"SFTP client creation failed: {str(e)}")

        return self.sftp_client

    def upload_file(self, local_path: str, remote_path: str) -> None:
        """Загрузка файла на сервер"""
        sftp = self.get_sftp_client()
        try:
            logger.info(f"Uploading {local_path} to {remote_path}")
            sftp.put(local_path, remote_path)
            logger.info("File uploaded successfully")
        except Exception as e:
            logger.error(f"Error uploading file: {str(e)}")
            raise SSHConnectionError(f"File upload failed: {str(e)}")

    def download_file(self, remote_path: str, local_path: str) -> None:
        """Скачивание файла с сервера"""
        sftp = self.get_sftp_client()
        try:
            logger.info(f"Downloading {remote_path} to {local_path}")
            sftp.get(remote_path, local_path)
            logger.info("File downloaded successfully")
        except Exception as e:
            logger.error(f"Error downloading file: {str(e)}")
            raise SSHConnectionError(f"File download failed: {str(e)}")

    def list_directory(self, remote_path: str = ".") -> List[Dict]:
        """Получение списка файлов в директории"""
        sftp = self.get_sftp_client()
        try:
            logger.info(f"Listing directory: {remote_path}")
            files = sftp.listdir_attr(remote_path)

            result = []
            for file_attr in files:
                result.append(
                    {
                        "filename": file_attr.filename,
                        "size": file_attr.st_size,
                        "permissions": oct(file_attr.st_mode)[-3:],
                        "modified": file_attr.st_mtime,
                    }
                )

            return result
        except Exception as e:
            logger.error(f"Error listing directory: {str(e)}")
            raise SSHConnectionError(f"Directory listing failed: {str(e)}")

    def get_server_stats(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Получение статистики сервера через SSH"""
        stats = {}

        try:
            # Используем connection pooling
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))

            # Uptime
            try:
                _, stdout, _ = client.exec_command("uptime -p 2>/dev/null || uptime")
                uptime_output = stdout.read().decode("utf-8").strip()
                stats["uptime"] = uptime_output
            except:
                stats["uptime"] = "N/A"

            # OS Info
            try:
                _, stdout, _ = client.exec_command(
                    "cat /etc/os-release 2>/dev/null | grep PRETTY_NAME | cut -d= -f2 | tr -d '\"'"
                )
                os_name = stdout.read().decode("utf-8").strip()
                stats["os"] = os_name if os_name else "Linux"
            except:
                stats["os"] = "Linux"

            # CPU Info
            try:
                _, stdout, _ = client.exec_command("nproc")
                cores = stdout.read().decode("utf-8").strip()

                _, stdout, _ = client.exec_command("uname -r")
                kernel = stdout.read().decode("utf-8").strip()

                stats["cpu"] = {
                    "cores": int(cores) if cores else 0,
                    "used_pct": self._get_cpu_used_pct(client, timeout=timeout),
                    "kernel": kernel,
                }
            except:
                stats["cpu"] = {"cores": 0, "used_pct": 0.0, "kernel": "N/A"}

            # Memory Info
            try:
                _, stdout, _ = client.exec_command("free -m | grep Mem")
                mem_line = stdout.read().decode("utf-8").strip().split()
                total_mem = int(mem_line[1])
                used_mem = int(mem_line[2])

                stats["mem"] = {
                    "total_mb": total_mem,
                    "used_mb": used_mem,
                    "used_pct": round((used_mem / total_mem * 100), 1)
                    if total_mem > 0
                    else 0,
                }
            except:
                stats["mem"] = {"total_mb": 0, "used_mb": 0, "used_pct": 0}

            # Swap Info
            try:
                _, stdout, _ = client.exec_command("free -m | grep Swap")
                swap_line = stdout.read().decode("utf-8").strip().split()
                total_swap = int(swap_line[1])
                used_swap = int(swap_line[2])

                stats["swap"] = {
                    "total_mb": total_swap,
                    "used_mb": used_swap,
                    "used_pct": round((used_swap / total_swap * 100), 1)
                    if total_swap > 0
                    else 0,
                }
            except:
                stats["swap"] = {"total_mb": 0, "used_mb": 0, "used_pct": 0}

            # Load Average
            try:
                _, stdout, _ = client.exec_command("cat /proc/loadavg")
                load_line = stdout.read().decode("utf-8").strip().split()
                stats["load"] = {
                    "1m": load_line[0] if len(load_line) > 0 else "0",
                    "5m": load_line[1] if len(load_line) > 1 else "0",
                    "15m": load_line[2] if len(load_line) > 2 else "0",
                }
            except:
                stats["load"] = {"1m": "0", "5m": "0", "15m": "0"}

            # Disk Info
            try:
                # -P (POSIX) держит каждую запись на одной строке (без переноса длинных имён),
                # -x исключает псевдо-ФС. Не требуем префикс /dev/ — на части VPS реальные
                # ФС не начинаются с /dev/, из-за чего таблица Mount получалась пустой.
                _, stdout, _ = client.exec_command(
                    "df -hP -x tmpfs -x devtmpfs -x squashfs -x overlay 2>/dev/null | tail -n +2 | head -10"
                )
                disk_lines = stdout.read().decode("utf-8").strip().split("\n")
                disks = []
                for line in disk_lines:
                    if line:
                        parts = line.split()
                        if len(parts) >= 6:
                            disks.append(
                                {
                                    "device": parts[0],
                                    "size": parts[1],
                                    "used": parts[2],
                                    "avail": parts[3],
                                    "used_pct": parts[4].replace("%", ""),
                                    "mount": parts[5],
                                }
                            )
                stats["disks"] = disks
            except:
                stats["disks"] = []

            # Processes (Top 5 by CPU)
            try:
                _, stdout, _ = client.exec_command(
                    "ps -eo pid,comm,%cpu,%mem --sort=-%cpu | head -n 15"
                )
                ps_output = stdout.read().decode("utf-8").strip()
                stats["processes"] = self._parse_top_processes(ps_output)
            except:
                stats["processes"] = []

            # Network interfaces
            try:
                _, stdout, _ = client.exec_command("ip -o addr show")
                ip_lines = stdout.read().decode("utf-8").strip().split("\n")
                networks = []
                for line in ip_lines:
                    if line.strip():
                        parts = line.split()
                        if len(parts) >= 4:
                            networks.append(
                                {
                                    "interface": parts[1],
                                    "family": parts[2],
                                    "address": parts[3],
                                }
                            )
                stats["net"] = networks
            except:
                stats["net"] = []

            # Docker Info
            try:
                _, stdout, _ = client.exec_command("docker --version 2>/dev/null")
                docker_version = stdout.read().decode("utf-8").strip()

                _, stdout, _ = client.exec_command(
                    'docker ps --format "{{.ID}}|{{.Names}}|{{.Status}}|{{.Image}}" 2>/dev/null'
                )
                containers_output = stdout.read().decode("utf-8").strip().split("\n")
                containers = []
                for line in containers_output:
                    if line:
                        parts = line.split("|")
                        if len(parts) >= 4:
                            containers.append(
                                {
                                    "id": parts[0],
                                    "name": parts[1],
                                    "status": parts[2],
                                    "image": parts[3],
                                    "role": self._translate(
                                        self._known_containers.get(parts[1], "")
                                    ),
                                }
                            )

                stats["docker"] = {
                    "present": bool(docker_version),
                    "version": docker_version.replace("Docker version ", "")
                    if docker_version
                    else "",
                    "running": len(containers),
                    "names": [c["name"] for c in containers],
                    "containers": containers,
                }
            except:
                stats["docker"] = {
                    "present": False,
                    "version": "",
                    "running": 0,
                    "names": [],
                    "containers": [],
                }

            # Полный стек TelegramOnly: транспорты, бот, HA и ожидаемые
            # контейнеры. Неустановленное тоже попадает в список — с подсказкой.
            try:
                stats["app_services"] = self._collect_stack_status(
                    client, stats.get("docker", {}).get("names", [])
                )
            except Exception:
                logger.exception("Failed to collect TelegramOnly stack status")
                stats["app_services"] = []

            projects = load_projects()
            stats["projects"] = summarize_projects(self._collect_projects(client, projects), projects)
            logger.info(f"Successfully collected stats from {ip}")
            return stats

        except paramiko.AuthenticationException as e:
            logger.error(f"SSH authentication failed for {user}@{ip}: {str(e)}")
            raise SSHConnectionError(
                f"SSH authentication failed for {user}@{ip}. Please check username and password."
            )
        except paramiko.SSHException as e:
            logger.error(f"SSH connection error to {ip}: {str(e)}")
            if "Error reading SSH protocol banner" in str(e):
                raise SSHConnectionError(
                    f"Server {ip} is not responding or SSH service is not running. "
                    f"Please check if the server is online and SSH port ({port}) is accessible."
                )
            else:
                raise SSHConnectionError(f"SSH connection failed to {ip}: {str(e)}")
        except paramiko.socket.timeout as e:
            logger.error(f"SSH connection timeout to {ip}: {str(e)}")
            raise SSHConnectionError(
                f"Connection timeout to {ip}. Server may be slow or unreachable."
            )
        except Exception as e:
            logger.error(f"Error collecting stats from {ip}: {str(e)}")
            raise SSHConnectionError(f"Failed to collect stats from {ip}: {str(e)}")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disconnect()

    @property
    def is_connected(self) -> bool:
        """Проверка состояния соединения"""
        return self.client is not None and self.client.get_transport() is not None

    def get_network_stats(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Получение статистики сетевого трафика (суммарно со всех интерфейсов)"""
        import time

        try:
            # Используем connection pooling
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))

            # Получаем список всех активных сетевых интерфейсов (кроме lo - loopback)
            # Включаем физические (eth0, ens3) и виртуальные VPN-интерфейсы (tun0, wg0, tap0)
            _, stdout, _ = client.exec_command(
                "ls /sys/class/net/ | grep -v '^lo$' | grep -E '^(eth|ens|eno|enp|wlan|wlp|tun|tap|wg|ppp|ipsec)'"
            )
            interfaces = stdout.read().decode("utf-8").strip().split("\n")
            interfaces = [i.strip() for i in interfaces if i.strip()]

            if not interfaces:
                # Fallback на eth0, если ничего не найдено
                interfaces = ["eth0"]

            logger.info(
                f"Monitoring network traffic on interfaces: {', '.join(interfaces)}"
            )

            # Получаем начальные значения для всех интерфейсов
            total_rx1 = 0
            total_tx1 = 0

            for iface in interfaces:
                try:
                    _, stdout, _ = client.exec_command(
                        f"cat /sys/class/net/{iface}/statistics/rx_bytes /sys/class/net/{iface}/statistics/tx_bytes 2>/dev/null"
                    )
                    data = stdout.read().decode("utf-8").strip().split("\n")
                    if len(data) >= 2:
                        total_rx1 += int(data[0])
                        total_tx1 += int(data[1])
                except:
                    # Пропускаем интерфейсы, которые не удалось прочитать
                    continue

            time1 = time.time()

            # Ждем 1 секунду
            time.sleep(1)

            # Получаем конечные значения для всех интерфейсов
            total_rx2 = 0
            total_tx2 = 0

            for iface in interfaces:
                try:
                    _, stdout, _ = client.exec_command(
                        f"cat /sys/class/net/{iface}/statistics/rx_bytes /sys/class/net/{iface}/statistics/tx_bytes 2>/dev/null"
                    )
                    data = stdout.read().decode("utf-8").strip().split("\n")
                    if len(data) >= 2:
                        total_rx2 += int(data[0])
                        total_tx2 += int(data[1])
                except:
                    continue

            time2 = time.time()

            # Вычисляем скорость
            time_diff = time2 - time1
            rx_speed = (total_rx2 - total_rx1) / time_diff / 1048576  # MB/s
            tx_speed = (total_tx2 - total_tx1) / time_diff / 1048576  # MB/s

            # Получаем суточную статистику (если vnstat установлен)
            # Для vnstat используем основной интерфейс или сумму всех
            _, stdout, _ = client.exec_command(
                'export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"; command -v vnstat 2>/dev/null'
            )
            has_vnstat = bool(stdout.read().decode("utf-8").strip())

            daily_rx = "N/A"
            daily_tx = "N/A"
            if has_vnstat:
                try:
                    # Пытаемся получить суммарную статистику за 24 часа
                    # vnstat может показывать общую статистику через --json (если поддерживается)
                    _, stdout, _ = client.exec_command("vnstat --json 2>/dev/null")
                    vnstat_json = stdout.read().decode("utf-8").strip()

                    if vnstat_json:
                        # Если есть JSON поддержка - парсим её
                        import json

                        try:
                            vnstat_data = json.loads(vnstat_json)
                            # Суммируем трафик за сегодня по всем интерфейсам
                            total_rx_bytes = 0
                            total_tx_bytes = 0

                            for iface_data in vnstat_data.get("interfaces", []):
                                traffic = iface_data.get("traffic", {})
                                days = traffic.get("day", [])
                                if days:
                                    # Берем последний день (сегодня)
                                    today = days[-1]
                                    total_rx_bytes += today.get("rx", 0)
                                    total_tx_bytes += today.get("tx", 0)

                            # Конвертируем в удобные единицы
                            if total_rx_bytes >= 1073741824:  # >= 1 GiB
                                daily_rx = f"{total_rx_bytes / 1073741824:.2f} GiB"
                            else:
                                daily_rx = f"{total_rx_bytes / 1048576:.2f} MiB"

                            if total_tx_bytes >= 1073741824:  # >= 1 GiB
                                daily_tx = f"{total_tx_bytes / 1073741824:.2f} GiB"
                            else:
                                daily_tx = f"{total_tx_bytes / 1048576:.2f} MiB"

                        except (json.JSONDecodeError, KeyError):
                            pass

                    # Если JSON не сработал, пробуем старый формат для основного интерфейса
                    if daily_rx == "N/A":
                        main_interface = interfaces[0] if interfaces else "eth0"
                        _, stdout, _ = client.exec_command(
                            f"vnstat -i {main_interface} --oneline 2>/dev/null"
                        )
                        vnstat_output = stdout.read().decode("utf-8").strip()
                        if vnstat_output:
                            parts = vnstat_output.split(";")
                            if len(parts) > 5:
                                daily_rx = parts[3].strip()
                                daily_tx = parts[4].strip()
                except Exception as e:
                    logger.debug(f"Could not get vnstat data: {e}")
                    pass

            return {
                "interface": f"all ({len(interfaces)} interfaces)",
                "interfaces": interfaces,
                "current": {
                    "download": f"{rx_speed:.2f}",
                    "upload": f"{tx_speed:.2f}",
                    # KB/s для малых скоростей: в MB/s с двумя знаками 5 KB/s выглядят как 0.00
                    "download_kbs": round(rx_speed * 1024, 1),
                    "upload_kbs": round(tx_speed * 1024, 1),
                    "unit": "MB/s",
                },
                "daily": {"download": daily_rx, "upload": daily_tx},
                "timestamp": int(time.time()),
            }

        except Exception as e:
            logger.error(f"Error getting network stats from {ip}: {str(e)}")
            return {
                "interface": "N/A",
                "current": {"download": "0.00", "upload": "0.00", "unit": "MB/s"},
                "daily": {"download": "N/A", "upload": "N/A"},
                "timestamp": int(time.time()),
                "error": str(e),
            }

    def get_firewall_stats(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Получение статистики брандмауэра и listening ports"""
        import datetime

        try:
            # Используем connection pooling
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))

            listening_ports = self._get_listening_ports(client)
            open_ports = ", ".join(listening_ports) if listening_ports else "none"
            labeled_open_ports = (
                ", ".join(self._label_ports(listening_ports))
                if listening_ports
                else "none"
            )

            backend = "none"
            status = "inactive"
            firewall_ports = "none"
            blocked_24h = 0
            last_block_line = ""

            ufw_installed = bool(
                self._read_command_output(client, "command -v ufw", timeout=10)
            )
            if ufw_installed:
                backend = "ufw"
                status = (
                    self._read_command_output(
                        client,
                        "sudo ufw status 2>/dev/null | grep \"Status:\" | awk '{print $2}'",
                        timeout=10,
                    )
                    or "inactive"
                )
                firewall_ports_output = self._read_command_output(
                    client,
                    "sudo ufw status numbered 2>/dev/null | grep -E \"^\\[\" | awk '{print $3}' | cut -d'/' -f1 | sort -u",
                    timeout=10,
                )
                firewall_ports_list = [
                    p for p in firewall_ports_output.split("\n") if p
                ]
                firewall_ports = (
                    ", ".join(firewall_ports_list) if firewall_ports_list else "none"
                )

                today = datetime.datetime.now().strftime("%b %e")
                blocked_output = self._read_command_output(
                    client,
                    f'sudo grep "UFW BLOCK" /var/log/ufw.log 2>/dev/null | grep "{today}" | wc -l',
                    timeout=10,
                )
                blocked_24h = int(blocked_output) if blocked_output.isdigit() else 0
                last_block_line = self._read_command_output(
                    client,
                    'sudo grep "UFW BLOCK" /var/log/ufw.log 2>/dev/null | tail -1',
                    timeout=10,
                )
            else:
                firewalld_state = self._read_command_output(
                    client, "systemctl is-active firewalld 2>/dev/null", timeout=10
                )
                if firewalld_state in {"active", "inactive", "failed"}:
                    backend = "firewalld"
                    status = "active" if firewalld_state == "active" else "inactive"
                else:
                    nft_rules = self._read_command_output(
                        client,
                        "sudo nft list ruleset 2>/dev/null | head -20",
                        timeout=10,
                    )
                    if nft_rules:
                        backend = "nftables"
                        status = "active"
                    else:
                        iptables_rules = self._read_command_output(
                            client,
                            "sudo iptables -S 2>/dev/null | head -20",
                            timeout=10,
                        )
                        if iptables_rules:
                            backend = "iptables"
                            status = "active"

            last_blocked_ip = "none"
            last_blocked_port = "0"
            if last_block_line:
                ip_match = re.search(r"SRC=([0-9.]+)", last_block_line)
                port_match = re.search(r"DPT=([0-9]+)", last_block_line)
                if ip_match:
                    last_blocked_ip = ip_match.group(1)
                if port_match:
                    last_blocked_port = port_match.group(1)

            return {
                "status": status,
                "backend": backend,
                "open_ports": open_ports,
                "open_ports_labeled": labeled_open_ports,
                "open_ports_details": [
                    {"port": p, "label": self._known_port_labels.get(str(p), "")}
                    for p in listening_ports
                ],
                "firewall_ports": firewall_ports,
                "listening_ports_count": len(listening_ports),
                "blocked_24h": blocked_24h,
                "last_blocked": {
                    "ip": last_blocked_ip,
                    "port": last_blocked_port,
                    "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
            }

        except Exception as e:
            logger.error(f"Error getting firewall stats from {ip}: {str(e)}")
            return {
                "status": "unknown",
                "backend": "none",
                "open_ports": "N/A",
                "open_ports_labeled": "N/A",
                "open_ports_details": [],
                "firewall_ports": "N/A",
                "listening_ports_count": 0,
                "blocked_24h": 0,
                "last_blocked": {"ip": "none", "port": "0", "time": "N/A"},
                "error": str(e),
            }

    def _collect_projects(self, client, projects):
        from .dns_mail import discovery_rows
        from .remote_derp import discovery_rows as derp_discovery_rows
        try:
            output = self._read_command_output(client, build_command(projects), timeout=8)
            rows = parse_projects(output, projects)
        except Exception:
            # Failure here must not discard the rest of the server snapshot.
            rows = parse_projects('', projects)
        extra = discovery_rows(client)
        names = {str(row.get('name') or '').split('.')[0] for row in rows}
        if names & {'headscale', 'headplane'} and any(
                row.get('status') not in ('not_installed', 'unknown') for row in rows
                if str(row.get('name') or '').split('.')[0] in ('headscale', 'headplane')):
            extra = extra + derp_discovery_rows(client)
        return rows + extra

    def get_projects_snapshot(
        self, ip: str, user: str, password: Optional[str], port: int = 22,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> List[Dict]:
        client = self.get_connection_pooled(
            ip, port, user, password, connection_timeout=5, **_key_kwargs(key, key_passphrase)
        )
        projects = load_projects()
        return summarize_projects(self._collect_projects(client, projects), projects)

    def get_bots_snapshot(
        self, ip: str, user: str, password: Optional[str], port: int = 22,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Telegram bots from the catalog plus sending-only bots; read-only, tokens stay on the node."""
        from flask import current_app, has_app_context
        from .bot_stats import build_command as build_bots_command, load_bots, load_getme, parse as parse_bots
        client = self.get_connection_pooled(
            ip, port, user, password, connection_timeout=5, **_key_kwargs(key, key_passphrase)
        )
        bots = load_bots()
        getme = load_getme(current_app) if has_app_context() else False
        # /bin/sh, not the login shell: zsh on macOS splits words differently.
        _, stdout, _ = client.exec_command('/bin/sh -c ' + shlex.quote(build_bots_command(bots, getme)), timeout=40)
        try:
            output = stdout.read(262145).decode("utf-8", errors="replace")
        finally:
            stdout.channel.close()
        if 'END' not in output.splitlines():
            raise ValueError('incomplete bots snapshot')
        return parse_bots(output, bots)

    def get_roles_snapshot(
        self, ip: str, user: str, password: Optional[str], port: int = 22,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> List[Dict]:
        """Own DNS / Chatmail roles only (same discovery as the Status button)."""
        from .dns_mail import discovery_rows
        client = self.get_connection_pooled(
            ip, port, user, password, connection_timeout=5, **_key_kwargs(key, key_passphrase)
        )
        return summarize_projects(discovery_rows(client), [])

    def get_services_stats(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> List[Dict]:
        """Получение статистики системных сервисов"""
        try:
            # Используем connection pooling
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))
            services = self._probe_services(client, list(self._service_catalog))
            for service, descriptor in zip(services, self._service_catalog):
                service["control_component"] = descriptor.get("control_component")

            services.extend(self._collect_projects(client, load_projects()))
            return services

        except Exception as e:
            logger.error(f"Error getting services stats from {ip}: {str(e)}")
            return [
                {
                    "name": "error",
                    "status": "unknown",
                    "enabled": "unknown",
                    "uptime": str(e),
                }
            ]

    def get_reticulum_status(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Статус HA-стека TelegramOnly и Reticulum-моста.

        Возвращает активность сервисов (ha-reticulum-bridge / ha-stub-grpc /
        ha-stub-udp), слушает ли мост 50061, и bridge destination hash — он
        печатается в лог при старте моста (последняя строка с 'destination').
        """
        try:
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))

            def _active(unit: str) -> bool:
                return (
                    self._read_command_output(
                        client, f"systemctl is-active {unit} 2>/dev/null", timeout=10
                    )
                    == "active"
                )

            installed = bool(
                self._read_command_output(
                    client,
                    "systemctl list-unit-files --type=service 2>/dev/null "
                    '| grep -E "^ha-reticulum-bridge\\.service\\s"',
                    timeout=10,
                )
            )

            bridge_hash = ""
            if installed:
                line = self._read_command_output(
                    client,
                    "journalctl -u ha-reticulum-bridge --no-pager 2>/dev/null "
                    '| grep -iE "destination|bridge hash" | tail -1',
                    timeout=15,
                )
                match = re.search(r"([0-9a-f]{32})", line or "")
                if match:
                    bridge_hash = match.group(1)

            listening = bool(
                self._read_command_output(
                    client,
                    "ss -tlnH 'sport = :50061' 2>/dev/null | head -1",
                    timeout=10,
                )
            )

            return {
                "installed": installed,
                "bridge_active": _active("ha-reticulum-bridge"),
                "stub_grpc_active": _active("ha-stub-grpc"),
                "stub_udp_active": _active("ha-stub-udp"),
                "listening_50061": listening,
                "bridge_hash": bridge_hash,
            }
        except Exception as e:
            logger.error(f"Error getting reticulum status from {ip}: {str(e)}")
            return {"installed": False, "error": str(e)}

    def get_webpanels_status(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Веб-панели стека (Dockhand, Headplane) — слушают localhost на VPS.

        Для каждой: запущена ли (порт слушается), готовая команда SSH-туннеля и
        локальный URL (открывается после поднятия туннеля).
        """
        specs = [
            {"name": "dockhand", "label": "Dockhand", "local_port": 8501},
            {"name": "headplane", "label": "Headplane", "local_port": 3000},
        ]
        try:
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))

            def _listening(p: int) -> bool:
                return bool(
                    self._read_command_output(
                        client,
                        f"ss -tlnH 'sport = :{p}' 2>/dev/null | head -1",
                        timeout=10,
                    )
                )

            panels = []
            for spec in specs:
                lp = spec["local_port"]
                panels.append(
                    {
                        "name": spec["name"],
                        "label": spec["label"],
                        "local_port": lp,
                        "running": _listening(lp),
                        "tunnel_cmd": f"ssh -L {lp}:127.0.0.1:{lp} -p {port} {user}@{ip}",
                        "url": f"http://127.0.0.1:{lp}",
                    }
                )
            return {"panels": panels}
        except Exception as e:
            logger.error(f"Error getting webpanels status from {ip}: {str(e)}")
            return {"panels": [], "error": str(e)}

    def get_security_events(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Получение событий безопасности"""
        import time

        try:
            # Используем connection pooling
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))

            # Одна попытка — одна строка «Failed password/publickey/…» от sshd. PAM пишет ту же попытку
            # ещё раз, а в журнале sudo видна и сама команда проверки, поэтому берём только _COMM=sshd.
            ssh_lines_cmd = (
                '{ sudo journalctl _COMM=sshd --since "24 hours ago" --no-pager -o cat 2>/dev/null'
                ' || sudo grep -h "sshd\\[" /var/log/auth.log /var/log/secure 2>/dev/null | tail -20000; }'
                ' | grep -E "Failed (password|publickey|none|keyboard-interactive)"'
            )
            ssh_failures_output = self._read_command_output(client, ssh_lines_cmd + " | wc -l", timeout=20)
            ssh_failures = (
                int(ssh_failures_output) if ssh_failures_output.isdigit() else 0
            )

            top_failed_output = self._read_command_output(
                client,
                ssh_lines_cmd + ' | grep -oE "from [0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+" | awk \'{print $2}\' | sort | uniq -c | sort -rn | head -3',
                timeout=20,
            )

            top_ips_output = top_failed_output.split("\n")
            top_failed_ips = []
            for line in top_ips_output:
                if line.strip():
                    parts = line.strip().split()
                    if len(parts) >= 2:
                        top_failed_ips.append({"ip": parts[1], "count": int(parts[0])})

            # Проверяем обновления безопасности
            _, stdout, _ = client.exec_command(
                "apt list --upgradable 2>/dev/null | grep -i security | wc -l"
            )
            security_updates = stdout.read().decode("utf-8").strip()
            security_updates = (
                int(security_updates) if security_updates.isdigit() else 0
            )

            # Последнее обновление системы
            last_update_timestamp = self._read_command_output(
                client,
                "t=$(stat -c %Y /var/lib/apt/periodic/update-success-stamp 2>/dev/null); "
                "[ -n \"$t\" ] || t=$(ls -t /var/lib/apt/lists/*Release 2>/dev/null | head -n 1 | xargs -r stat -c %Y 2>/dev/null); "
                "echo \"$t\"",
                timeout=10,
            )
            last_upgrade = self._read_command_output(
                client,
                "grep '^Start-Date:' /var/log/apt/history.log 2>/dev/null | tail -n 1 | cut -d' ' -f2-",
                timeout=10,
            )
            apt_update_known = False
            days_since_update = None
            if last_update_timestamp.isdigit():
                apt_update_known = True
                days_since_update = (
                    int(time.time()) - int(last_update_timestamp)
                ) // 86400

            fail2ban_output = self._read_command_output(
                client,
                "sudo fail2ban-client status sshd 2>/dev/null | grep \"Currently banned:\" | awk '{print $4}'",
                timeout=10,
            )
            fail2ban_banned = int(fail2ban_output) if fail2ban_output.isdigit() else 0

            failed_raw = self._read_command_output(
                client,
                "systemctl --failed --no-legend --plain --no-pager 2>/dev/null | awk '{print $1}' | head -15",
                timeout=10,
            )
            failed_units = [
                name for name in failed_raw.split()
                if re.match(r"^[\w@.+-]+\.(service|socket|mount|timer|path|target)$", name)
            ]
            failed_services = len(failed_units)

            # Ошибки журнала без sshd: у него это обрывы соединений сканеров, они уже в счётчике SSH.
            error_events_output = self._read_command_output(
                client,
                'sudo journalctl --since "24 hours ago" -p err..alert --no-pager -o json 2>/dev/null'
                ' | grep -vc \'"_COMM":"sshd"\'',
                timeout=20,
            )
            error_events_24h = (
                int(error_events_output) if error_events_output.isdigit() else 0
            )

            # Проверяем новые открытые порты
            baseline_file = "/var/tmp/open_ports_baseline.txt"
            baseline_exists = (
                self._read_command_output(
                    client,
                    f'test -f {baseline_file} && echo "exists" || echo "not_exists"',
                    timeout=10,
                )
                == "exists"
            )

            current_ports = self._get_listening_ports(client)

            new_open_ports = 0
            if not baseline_exists:
                # Создаем baseline
                self._write_remote_file(client, baseline_file, "\n".join(current_ports) + "\n")
            else:
                # Сравниваем с baseline
                _, stdout, _ = client.exec_command(f"cat {baseline_file}")
                baseline_ports = stdout.read().decode("utf-8").strip().split("\n")
                new_ports = set(current_ports) - set(baseline_ports)
                new_open_ports = len(new_ports)

            return {
                "ssh_failures_24h": ssh_failures,
                "top_failed_ips": top_failed_ips,
                "security_updates_available": security_updates,
                "days_since_update": days_since_update,
                "apt_update_known": apt_update_known,
                "new_open_ports": new_open_ports,
                "fail2ban_banned": fail2ban_banned,
                "failed_services": failed_services,
                "failed_units": failed_units,
                "error_events_24h": error_events_24h,
                "last_upgrade": " ".join((last_upgrade or "").split())[:16]
                if re.match(r"^\d{4}-\d{2}-\d{2}", last_upgrade or "") else "",
                "timestamp": int(time.time()),
            }

        except Exception as e:
            logger.error(f"Error getting security events from {ip}: {str(e)}")
            return {
                "ssh_failures_24h": 0,
                "top_failed_ips": [],
                "security_updates_available": 0,
                "days_since_update": None,
                "apt_update_known": False,
                "new_open_ports": 0,
                "fail2ban_banned": 0,
                "failed_services": 0,
                "failed_units": [],
                "error_events_24h": 0,
                "timestamp": int(time.time()),
                "error": str(e),
            }

    _secret_in_log = re.compile(
        r"(?i)(password|passwd|token|secret|api[_-]?key|authorization|bearer)\s*[=:]\s*\S+"
    )

    @classmethod
    def _redact_log_line(cls, line: str) -> str:
        if "PRIVATE KEY" in line or "BEGIN OPENSSH" in line:
            return "[скрыто: ключевой материал]"
        cleaned = cls._secret_in_log.sub(lambda match: match.group(1) + "=[скрыто]", line)
        return re.sub(r"\s+", " ", cleaned).strip()[:180]

    @classmethod
    def _summarize_journal_errors(cls, text: str, limit: int = 8) -> List[Dict]:
        """Свернуть повторяющиеся ошибки журнала, без IP и секретов."""
        counts = {}
        order = []
        for raw in (text or "").splitlines():
            line = cls._redact_log_line(raw)
            if not line or line.startswith("--"):
                continue
            message = re.sub(r"^\w{3}\s+\d+\s+\S+\s+\S+\s+", "", line)
            message = re.sub(r"\[\d+\]", "", message)
            message = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "IP", message)
            message = re.sub(r"\s+", " ", message).strip()
            if not message:
                continue
            unit_match = re.search(r"([\w.@+-]+\.(?:service|scope))", message)
            unit = unit_match.group(1) if unit_match else ""
            key = (unit, message[:140])
            if key not in counts:
                counts[key] = 0
                order.append(key)
            counts[key] += 1
        ranked = sorted(order, key=lambda item: counts[item], reverse=True)[:limit]
        return [
            {"unit": unit or "journal", "message": message, "count": counts[(unit, message)]}
            for unit, message in ranked
        ]

    def get_security_brief(
        self,
        ip: str,
        user: str,
        password: Optional[str],
        port: int = 22,
        timeout: int = 30,
        server_name: str = "",
        key: Optional[str] = None,
        key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Разбор ситуации и промпт для LLM. Секреты из журнала вырезаются."""
        facts = self.get_security_events(ip, user, password, port, timeout, **_key_kwargs(key, key_passphrase))
        try:
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))
            failed_raw = self._read_command_output(
                client,
                "systemctl --failed --no-legend --plain --no-pager 2>/dev/null | awk '{print $1}' | head -15",
                timeout=10,
            )
            facts["failed_units"] = [
                name
                for name in failed_raw.split()
                if re.match(r"^[\w@.+-]+\.(service|socket|mount|timer)$", name)
            ]
            journal_raw = self._read_command_output(
                client,
                'sudo journalctl --since "24 hours ago" -p err..alert --no-pager -o short -n 250 2>/dev/null',
                timeout=20,
            )
            facts["journal_samples"] = self._summarize_journal_errors(journal_raw)
            sshd_raw = self._read_command_output(
                client,
                "sudo sshd -T 2>/dev/null | grep -E '^(passwordauthentication|permitrootlogin|port) '",
                timeout=10,
            )
            sshd = {
                "password_authentication": "unknown",
                "permit_root_login": "unknown",
                "port": "unknown",
            }
            # Не key: это имя аргумента с SSH-ключом карточки, по нему решается совет про пароль
            for line in sshd_raw.splitlines():
                option, _, value = line.partition(" ")
                if option == "passwordauthentication":
                    sshd["password_authentication"] = value.strip() or "unknown"
                elif option == "permitrootlogin":
                    sshd["permit_root_login"] = value.strip() or "unknown"
                elif option == "port":
                    sshd["port"] = value.strip() or "unknown"
            facts["sshd"] = sshd
            fail2ban_bin = self._read_command_output(
                client,
                "command -v fail2ban-client >/dev/null 2>&1 && echo yes || echo no",
                timeout=10,
            )
            facts["fail2ban_installed"] = fail2ban_bin.strip() == "yes"
        except Exception:
            logger.exception("Security brief extras failed for %s", ip)
            facts.setdefault("failed_units", [])
            facts.setdefault("journal_samples", [])
            facts.setdefault("sshd", {})
            facts.setdefault("fail2ban_installed", None)
        return self.build_security_brief(
            facts, server_name=server_name, server_ip=ip,
            app_uses_key=bool(key), app_user=user,
        )

    @staticmethod
    def build_security_brief(
        facts: Dict, server_name: str = "", server_ip: str = "",
        app_uses_key: bool = False, app_user: str = "",
    ) -> Dict:
        """Текст разбора и промпт. Только защита этого хоста, без шагов атаки.

        app_uses_key / app_user — как само приложение входит на этот сервер: совет
        выключить вход по паролю не должен отрезать приложение от сервера.
        """
        ssh_failures = int(facts.get("ssh_failures_24h") or 0)
        top_ips = facts.get("top_failed_ips") or []
        failed_units = facts.get("failed_units") or []
        journal_samples = facts.get("journal_samples") or []
        error_events = int(facts.get("error_events_24h") or 0)
        banned = int(facts.get("fail2ban_banned") or 0)
        updates = int(facts.get("security_updates_available") or 0)
        apt_known = bool(facts.get("apt_update_known"))
        days = facts.get("days_since_update")
        sshd = facts.get("sshd") or {}
        fail2ban_installed = facts.get("fail2ban_installed")
        host = server_name or server_ip or "VPS"
        if server_name and server_ip:
            host = f"{server_name} ({server_ip})"

        ip_lines = [
            f"- {item.get('ip')}: {item.get('count')} неудачных попыток входа"
            for item in top_ips
            if item.get("ip")
        ] or ["- источников с Failed password не выделено"]
        unit_lines = [f"- {name}" for name in failed_units] or ["- имён failed-unit нет"]
        journal_lines = [
            f"- {item.get('count')}× {item.get('unit')}: {item.get('message')}"
            for item in journal_samples
        ] or ["- повторяющихся текстов ошибок нет"]

        if apt_known and days is not None:
            apt_line = f"штамп apt обновлялся {days} дн. назад"
        else:
            apt_line = "штампа успешного apt update нет, срок обновления неизвестен"

        password_auth = sshd.get("password_authentication", "unknown")
        root_login = sshd.get("permit_root_login", "unknown")
        ssh_port = sshd.get("port", "unknown")

        actions = []
        if ssh_failures > 0:
            actions.append(
                "Неудачные пароли SSH — это перебор с интернета, не доказанный вход. "
                "Смотреть нужно отказ, а не эти адреса как цель."
            )
        if ssh_failures >= 50 and banned == 0:
            if fail2ban_installed is True:
                actions.append(
                    "Fail2ban установлен, но сейчас никого не банит. Проверить jail sshd: он должен быть включён."
                )
            elif fail2ban_installed is False:
                actions.append(
                    "Fail2ban не найден. Для такого числа попыток его стоит поставить на jail sshd, а не банить адреса вручную."
                )
        if password_auth == "yes":
            if app_uses_key:
                actions.append(
                    "sshd принимает пароль. Приложение входит по SSH-ключу из карточки — "
                    "PasswordAuthentication можно выключить."
                )
            else:
                actions.append(
                    "sshd принимает пароль. PasswordAuthentication выключать только после того, "
                    "как в карточке сервера задан SSH-ключ и вход по нему проверен: приложение "
                    "сейчас входит паролем и без ключа потеряет доступ к серверу."
                )
        if root_login == "yes":
            advice = "Root по паролю разрешён. Оставить вход root только по ключу или запретить его."
            if app_user == "root" and not app_uses_key:
                advice += " Приложение входит как root по паролю: сначала задайте SSH-ключ в карточке."
            actions.append(advice)
        if failed_units:
            actions.append(
                "Один failed unit — отдельный сбой службы. Имя ниже; смотреть systemctl status и журнал этой службы, не перезапускать всё подряд."
            )
        if error_events > 20 and journal_samples:
            actions.append(
                "Большое число ошибок журнала часто одно и то же сообщение, повторённое много раз. Сначала смотреть список повторов ниже."
            )
        if updates > 0:
            actions.append(
                f"Доступно обновлений с пометкой security: {updates}. Их стоит поставить отдельно от разбора атак."
            )
        if not apt_known:
            actions.append(
                "Дата обновления пакетов неизвестна: нет /var/lib/apt/periodic/update-success-stamp."
            )
        if not actions:
            actions.append("За последние сутки явных атак и failed-служб в этих счётчиках нет.")

        summary = "\n".join(
            [
                f"Хост: {host}",
                f"Неудачные SSH за 24 ч: {ssh_failures}",
                "Источники:",
                *ip_lines,
                f"Fail2ban, сейчас в бане: {banned}"
                + (
                    " (клиент fail2ban не найден)"
                    if fail2ban_installed is False
                    else ""
                ),
                f"SSH: порт {ssh_port}, пароль {password_auth}, root {root_login}",
                f"Failed unit'ы: {len(failed_units) or facts.get('failed_services') or 0}",
                *unit_lines,
                f"Ошибок journal за 24 ч: {error_events}",
                "Повторы:",
                *journal_lines,
                f"Пакеты: {apt_line}. Обновлений security в списке apt: {updates}.",
                "",
                "Что делать:",
                *[f"{index}. {text}" for index, text in enumerate(actions, start=1)],
            ]
        )

        prompt = "\n".join(
            [
                "Проанализируй защищённость моего собственного VPS по фактам ниже.",
                "Нужен разбор обороны этого хоста: что уже происходит, что проверить и в каком порядке чинить.",
                "Не предлагай атаки, эксплойты, подбор паролей и действия против чужих IP.",
                "Не проси и не выдумывай секреты, ключи и содержимое .env.",
                "",
                "Факты за последние 24 часа:",
                summary,
                "",
                "Ответ дай по пунктам:",
                "1. Что это за ситуация обычным языком.",
                "2. Что срочно на этом сервере.",
                "3. Что можно отложить.",
                "4. Какие команды только для чтения имеют смысл, чтобы подтвердить вывод.",
            ]
        )
        has_incident = bool(
            ssh_failures or top_ips or failed_units or error_events or updates
        )
        return {
            "summary": summary,
            "prompt": prompt,
            "has_incident": has_incident,
            "facts": {
                "ssh_failures_24h": ssh_failures,
                "top_failed_ips": top_ips,
                "failed_units": failed_units,
                "error_events_24h": error_events,
                "fail2ban_banned": banned,
                "fail2ban_installed": fail2ban_installed,
                "sshd": sshd,
                "apt_update_known": apt_known,
                "days_since_update": days,
                "security_updates_available": updates,
            },
        }

    @staticmethod
    def _write_remote_file(client, path: str, text: str, timeout: int = 10) -> None:
        """Запись файла на сервер без подстановки данных в shell.

        Текст уходит одним аргументом в кавычках shlex. mktemp + mv заменяют сам файл, а не то,
        на что указывает чужая символическая ссылка в общем каталоге.
        """
        target = shlex.quote(path)
        _, stdout, _ = client.exec_command(
            f't=$(mktemp {target}.XXXXXX) && printf %s {shlex.quote(text)} > "$t" '
            f'&& chmod 644 "$t" && mv -f "$t" {target} || rm -f "$t"',
            timeout=timeout,
        )
        stdout.read()

    @staticmethod
    def _clean_history_points(raw: str) -> List[Dict]:
        """Точки истории из файла на сервере: остаются только числа, остальное отбрасывается."""
        try:
            data = json.loads(raw)
        except ValueError:
            return []
        points = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            values = [item.get(name) for name in ("timestamp", "cpu", "memory")]
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) == float("inf")
                   for v in values):
                continue
            points.append({"timestamp": int(values[0]), "cpu": float(values[1]), "memory": float(values[2])})
        return points

    def _history_script_state(self, client) -> str:
        """absent / ok / outdated: старый cron-скрипт считал CPU по top -bn1 и писал 0 или 100."""
        state = self._read_command_output(
            client,
            "f=/usr/local/bin/monitoring/update-metrics-history.sh; "
            "if [ ! -f $f ]; then echo absent; elif grep -q /proc/stat $f; then echo ok; else echo outdated; fi",
            timeout=10,
        )
        return state if state in ("absent", "ok", "outdated") else "unknown"

    def get_metrics_history(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> List[Dict]:
        """Получение истории метрик CPU/Memory"""
        import time

        try:
            # Используем connection pooling
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))

            history_file = "/var/tmp/metrics_history.json"
            max_points = 60

            # Получаем текущие метрики
            sample = self._sample_cpu(client)
            cpu_usage = sample["used"] if sample else self._get_cpu_used_pct(client, timeout=timeout)

            _, stdout, _ = client.exec_command(
                "free | grep Mem | awk '{printf \"%.1f\", $3/$2 * 100}'"
            )
            mem_usage = stdout.read().decode("utf-8").strip()
            mem_usage = float(mem_usage) if mem_usage else 0.0

            timestamp = int(time.time())

            # Читаем существующую историю. /var/tmp доступен на запись всем пользователям VPS,
            # поэтому содержимое файла — недоверенные данные: его нельзя подставлять в команду.
            _, stdout, _ = client.exec_command(
                f'test -f {history_file} && cat {history_file} || echo "[]"'
            )
            history = self._clean_history_points(stdout.read().decode("utf-8", "replace"))
            history.append({"timestamp": timestamp, "cpu": float(cpu_usage), "memory": mem_usage})

            # Оставляем только последние max_points точек
            history = history[-max_points:]
            self._write_remote_file(client, history_file, json.dumps(history))

            return {
                "points": history,
                "history_script": self._history_script_state(client),
                "diagnosis": self._read_load_diagnosis(client, cpu_usage, sample),
            }

        except Exception as e:
            logger.error(f"Error getting metrics history from {ip}: {str(e)}")
            import time

            return {
                "points": [
                    {
                        "timestamp": int(time.time()),
                        "cpu": 0.0,
                        "memory": 0.0,
                        "error": str(e),
                    }
                ],
                "diagnosis": {},
            }

    def _read_load_diagnosis(self, client, cpu_usage: float, sample: Optional[Dict] = None) -> Dict:
        """Load average и топ процессов. Процент CPU без очереди — не перегрузка.

        Топ берётся из той же секунды, что и CPU (sample); ps %cpu — среднее за всю жизнь
        процесса, оно остаётся только запасным вариантом."""
        raw = self._read_command_output(
            client,
            "echo LOAD $(cut -d' ' -f1-3 /proc/loadavg); "
            "echo NPROC $(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null); "
            "command -v htop >/dev/null && echo TOOL htop; "
            "command -v btop >/dev/null && echo TOOL btop; "
            "ps -eo comm,%cpu --sort=-%cpu | awk 'NR>1 && NR<=4 {printf \"PROC %s %s\\n\", $1, $2}'",
            timeout=10,
        )
        load = []
        nproc = None
        tools = set()
        top = []
        for line in (raw or "").splitlines():
            parts = line.split()
            if not parts:
                continue
            if parts[0] == "LOAD":
                load = parts[1:4]
            elif parts[0] == "NPROC" and len(parts) > 1 and parts[1].isdigit():
                nproc = int(parts[1])
            elif parts[0] == "TOOL" and len(parts) > 1:
                tools.add(parts[1])
            elif parts[0] == "PROC" and len(parts) >= 3:
                top.append({"cmd": parts[1], "cpu": parts[2]})
        if sample is not None:
            top = sample["top"]
        return {
            "cpu": cpu_usage,
            "steal": sample["steal"] if sample else None,
            "top_now": sample is not None,
            "load": load,
            "nproc": nproc,
            "top": top,
            "htop": "htop" in tools,
            "btop": "btop" in tools,
            "need_tools": "htop" not in tools and "btop" not in tools,
        }

    def check_required_tools(
        self, ip: str, user: str, password: Optional[str], port: int = 22, timeout: int = 30,
        key: Optional[str] = None, key_passphrase: Optional[str] = None,
    ) -> Dict:
        """Проверка наличия необходимых утилит для мониторинга"""

        try:
            # Используем connection pooling
            client = self.get_connection_pooled(ip, port, user, password, timeout, **_key_kwargs(key, key_passphrase))

            tools = {
                "vnstat": {
                    "name": "vnstat",
                    "description": "Статистика сетевого трафика за 24 часа",
                    "install_cmd": "sudo apt-get install -y vnstat && sudo systemctl enable vnstat && sudo systemctl start vnstat",
                    "category": "optional",
                    "installed": False,
                },
                "jq": {
                    "name": "jq",
                    "description": "JSON процессор для графиков истории",
                    "install_cmd": "sudo apt-get install -y jq",
                    "category": "optional",
                    "installed": False,
                },
                "ufw": {
                    "name": "ufw",
                    "description": "Брандмауэр: статус и правила на вкладке «Безопасность»",
                    "install_cmd": "sudo apt-get install -y ufw",
                    "category": "optional",
                    "installed": False,
                },
                "netstat": {
                    "name": "netstat",
                    "description": "Статистика сетевых соединений",
                    "install_cmd": "sudo apt-get install -y net-tools",
                    "category": "recommended",
                    "installed": False,
                },
            }

            # Проверяем каждую утилиту.
            # На Debian 12 (bookworm) команда `which` устарела и часто отсутствует,
            # а PATH в неинтерактивной SSH-сессии не включает /usr/sbin (где живёт ufw).
            # Поэтому используем POSIX-builtin `command -v` с явным PATH и фолбэком на прямой поиск файла.
            sbin_path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            for tool_key, tool_info in tools.items():
                name = tool_info["name"]
                detect_cmd = (
                    f'export PATH="{sbin_path}:$PATH"; '
                    f"command -v {name} 2>/dev/null "
                    f"|| ls /usr/sbin/{name} /sbin/{name} /usr/bin/{name} /bin/{name} 2>/dev/null | head -n1"
                )
                _, stdout, _ = client.exec_command(detect_cmd)
                tool_path = stdout.read().decode("utf-8").strip().splitlines()
                tool_path = tool_path[0].strip() if tool_path else ""
                tools[tool_key]["installed"] = bool(tool_path)
                if tool_path:
                    tools[tool_key]["path"] = tool_path

            # Проверяем, запущен ли vnstat
            if tools["vnstat"]["installed"]:
                _, stdout, _ = client.exec_command(
                    "systemctl is-active vnstat 2>/dev/null"
                )
                vnstat_status = stdout.read().decode("utf-8").strip()
                tools["vnstat"]["running"] = vnstat_status == "active"
                if vnstat_status != "active":
                    tools["vnstat"]["warning"] = "Установлен, но не запущен"
                    tools["vnstat"]["fix_cmd"] = (
                        "sudo systemctl enable vnstat && sudo systemctl start vnstat"
                    )

            # UFW: предупреждаем только если он включён, а правила ALLOW для SSH-порта нет.
            if tools["ufw"]["installed"]:
                ufw_raw = self._read_command_output(client, "sudo ufw status 2>/dev/null", timeout=10)
                tools["ufw"]["enabled"] = "Status: active" in ufw_raw
                tools["ufw"]["ssh_allowed"] = self.ufw_allows_port(ufw_raw, port)
                if tools["ufw"]["enabled"] and not tools["ufw"]["ssh_allowed"]:
                    tools["ufw"]["_warning_tmpl"] = (
                        "UFW включён, а правила ALLOW для SSH-порта %(port)s нет"
                    )
                    tools["ufw"]["_warning_port"] = port
                    tools["ufw"]["fix_cmd"] = (
                        f"sudo ufw allow {port}/tcp && sudo ufw status numbered"
                    )

            # Переводим описания и предупреждения под язык UI
            for tool_info in tools.values():
                if tool_info.get("description"):
                    tool_info["description"] = self._translate(tool_info["description"])
                tmpl = tool_info.pop("_warning_tmpl", None)
                if tmpl is not None:
                    port_val = tool_info.pop("_warning_port", port)
                    tool_info["warning"] = self._translate(tmpl) % {"port": port_val}
                elif tool_info.get("warning"):
                    tool_info["warning"] = self._translate(tool_info["warning"])
                if tool_info.get("fix_cmd") and tool_info["fix_cmd"].startswith("#"):
                    tool_info["fix_cmd"] = self._translate(tool_info["fix_cmd"])

            # Подсчитываем статистику
            total = len(tools)
            installed = sum(1 for t in tools.values() if t["installed"])
            missing = [t for t in tools.values() if not t["installed"]]
            warnings = [t for t in tools.values() if t.get("warning")]

            # Команды для копирования: root на сервере работает без sudo (его там может и не быть)
            if not self._sudo_prefix(client):
                for tool_info in tools.values():
                    for field in ("install_cmd", "fix_cmd"):
                        if tool_info.get(field):
                            tool_info[field] = tool_info[field].replace("sudo ", "")

            # Генерируем команду для установки всех недостающих
            if missing:
                install_all_cmd = ("sudo " if self._sudo_prefix(client) else "") + "apt-get update && " + " && ".join(
                    [t["install_cmd"] for t in missing]
                )
            else:
                install_all_cmd = None

            return {
                "total": total,
                "installed": installed,
                "missing_count": len(missing),
                "tools": tools,
                "missing": missing,
                "warnings": warnings,
                "install_all_cmd": install_all_cmd,
                "all_ok": installed == total and not warnings,
            }

        except Exception as e:
            logger.error(f"Error checking tools on {ip}: {str(e)}")
            return {
                "total": 0,
                "installed": 0,
                "missing_count": 0,
                "tools": {},
                "missing": [],
                "warnings": [],
                "install_all_cmd": None,
                "all_ok": False,
                "error": str(e),
            }
