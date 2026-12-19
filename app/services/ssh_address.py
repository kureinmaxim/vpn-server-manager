"""Card addresses for SSH and services: main ip_address plus extra addresses (mesh, LAN, direct).

All addresses share the card's SSH port and credentials.
- In Auto mode (default), addresses are probed in parallel with priority preference so a dead
  LAN address does not stall switching to a reachable mesh/direct IP, and the winning address is
  remembered until it stops answering or the app restarts.
- Users can also pin any address on the fly (manual mode) without modifying the saved card, and
  switch back to Auto at any time.
"""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import ipaddress
import re
import socket
import threading
import time
from urllib.parse import urlsplit, urlunsplit

LABELS = ('mesh', 'lan', 'direct')
MAX_EXTRA = 4
# Hostnames, IPv4 and IPv6: passed to socket/paramiko only, never to a shell.
_ADDRESS = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9.:-]{0,251}[A-Za-z0-9])?')
PROBE_TIMEOUT = 3.5
FAST_RECHECK_TIMEOUT = 1.5
PRIORITY_GRACE = 0.25

_last_good = {}
_preferred = {}
_lock = threading.Lock()


class AddressError(ValueError):
    pass


def clean_addresses(rows, main=''):
    """Validated extra addresses; empty rows and duplicates of the main address are dropped."""
    if not isinstance(rows, (list, tuple)):
        return []
    result, seen = [], {str(main or '').strip().lower()}
    for row in rows:
        if not isinstance(row, dict):
            continue
        address = str(row.get('address') or '').strip()
        if not address:
            continue
        if not _ADDRESS.fullmatch(address):
            raise AddressError(address)
        if address.lower() in seen:
            continue
        seen.add(address.lower())
        label = row.get('label') if row.get('label') in LABELS else 'direct'
        result.append({'address': address, 'label': label})
    if len(result) > MAX_EXTRA:
        raise AddressError('too many')
    return result


def card_address_entries(server):
    """Structured address list for a card: main address first, then validated extra addresses."""
    if not isinstance(server, dict):
        return []
    main = str(server.get('ip_address') or server.get('ip') or '').strip()
    entries = [{'address': main, 'label': 'main', 'is_main': True}] if main else []
    try:
        extras = clean_addresses(server.get('extra_addresses') or [], main)
    except AddressError:
        extras = []
    for row in extras:
        entries.append({'address': row['address'], 'label': row['label'], 'is_main': False})
    return entries


def card_addresses(server):
    """Main address first, then the extra ones in their saved order."""
    return [entry['address'] for entry in card_address_entries(server)]


def _server_key(server_id):
    return None if server_id is None else str(server_id)


def get_preferred(server_id):
    key = _server_key(server_id)
    if key is None:
        return None
    with _lock:
        return _preferred.get(key)


def set_preferred(server_id, address, server=None):
    """Pin an address for runtime use, or pass None/''/'auto' to return to Auto mode."""
    key = _server_key(server_id)
    if key is None:
        raise AddressError('missing server id')
    raw = '' if address is None else str(address).strip()
    if not raw or raw.lower() == 'auto':
        with _lock:
            _preferred.pop(key, None)
        return None
    if server is not None:
        allowed = card_addresses(server)
        match = next((item for item in allowed if item.lower() == raw.lower()), None)
        if not match:
            raise AddressError(raw)
        raw = match
    elif not _ADDRESS.fullmatch(raw):
        raise AddressError(raw)
    with _lock:
        _preferred[key] = raw
        _last_good[key] = raw
    return raw


def record_success(server_id, address):
    """Remember an address that succeeded in connecting."""
    key = _server_key(server_id)
    addr = str(address or '').strip()
    if key is None or not addr:
        return
    with _lock:
        _last_good[key] = addr


def record_failure(server_id, address):
    """Drop a remembered auto address after a connection failure (manual pin stays untouched)."""
    key = _server_key(server_id)
    addr = str(address or '').strip()
    if key is None or not addr:
        return
    with _lock:
        if _last_good.get(key) == addr:
            _last_good.pop(key, None)


def current_address(server):
    """Non-blocking active address and mode ('manual' or 'auto') for UI rendering."""
    addresses = card_addresses(server)
    if not addresses:
        return '', 'auto'
    key = _server_key(server.get('id'))
    with _lock:
        preferred = _preferred.get(key) if key is not None else None
        last = _last_good.get(key) if key is not None else None
    if preferred in addresses:
        return preferred, 'manual'
    if last in addresses:
        return last, 'auto'
    return addresses[0], 'auto'


def address_state(server):
    """Snapshot of the card's addresses and current runtime selection (non-blocking)."""
    entries = card_address_entries(server)
    addresses = [item['address'] for item in entries]
    key = _server_key(server.get('id'))
    with _lock:
        preferred = _preferred.get(key) if key is not None else None
        last = _last_good.get(key) if key is not None else None
    if preferred not in addresses:
        preferred = None
    if last not in addresses:
        last = None
    active = preferred or last or (addresses[0] if addresses else '')
    active_entry = next((item for item in entries if item['address'] == active), None)
    return {
        'mode': 'manual' if preferred else 'auto',
        'active_address': active,
        'active_label': active_entry['label'] if active_entry else 'main',
        'preferred_address': preferred,
        'last_good_address': last,
        'main_address': addresses[0] if addresses else '',
        'addresses': entries,
    }


def fallback_order(server, failed_address):
    """Remaining candidate addresses to try on SSH failure; empty when manually pinned."""
    addresses = card_addresses(server)
    if len(addresses) <= 1:
        return []
    key = _server_key(server.get('id'))
    with _lock:
        preferred = _preferred.get(key) if key is not None else None
    if preferred in addresses:
        return []
    return [addr for addr in addresses if addr != failed_address]


def rewrite_url_host(url, server, target_address):
    """Replace the hostname in a service/panel URL when it points to any of the card's addresses."""
    raw_url = str(url or '').strip()
    target = str(target_address or '').strip()
    if not raw_url or not target:
        return raw_url
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return raw_url
    host = parsed.hostname
    if not host:
        return raw_url
    known = {addr.lower() for addr in card_addresses(server)}
    if host.lower() not in known or host.lower() == target.lower():
        return raw_url
    formatted_host = target
    try:
        if isinstance(ipaddress.ip_address(target), ipaddress.IPv6Address):
            formatted_host = f'[{target}]'
    except ValueError:
        pass
    auth = ''
    if parsed.username is not None:
        auth = parsed.username
        if parsed.password is not None:
            auth += f':{parsed.password}'
        auth += '@'
    try:
        port_part = f':{parsed.port}' if parsed.port is not None else ''
    except ValueError:
        return raw_url
    netloc = f'{auth}{formatted_host}{port_part}'
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _reachable(address, port, timeout):
    try:
        socket.create_connection((address, int(port)), timeout=timeout).close()
        return True
    except (OSError, ValueError):
        return False


def _probe_parallel(candidates, port, timeout):
    """Probe candidates in parallel, preferring earlier entries within PRIORITY_GRACE."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0] if _reachable(candidates[0], port, timeout) else None

    executor = ThreadPoolExecutor(max_workers=len(candidates))
    futures = {executor.submit(_reachable, addr, port, timeout): idx for idx, addr in enumerate(candidates)}
    pending = set(futures)
    results = {}
    grace_deadline = None

    try:
        while pending:
            wait_timeout = None
            if grace_deadline is not None:
                wait_timeout = max(0.0, grace_deadline - time.monotonic())
                if wait_timeout == 0.0:
                    break
            done, pending = wait(pending, timeout=wait_timeout, return_when=FIRST_COMPLETED)
            if not done:
                break
            for fut in done:
                idx = futures[fut]
                try:
                    ok = bool(fut.result())
                except Exception:
                    ok = False
                results[idx] = ok

            # Highest-priority reachable index so far
            reachable_indices = [idx for idx, ok in results.items() if ok]
            if reachable_indices:
                best = min(reachable_indices)
                higher_pending = [futures[fut] for fut in pending if futures[fut] < best]
                if not higher_pending:
                    return candidates[best]
                if grace_deadline is None:
                    grace_deadline = time.monotonic() + min(PRIORITY_GRACE, timeout)

        reachable_indices = [idx for idx, ok in results.items() if ok]
        if reachable_indices:
            return candidates[min(reachable_indices)]
        return None
    finally:
        # Never block on sockets still timing out against a blackholed LAN IP.
        executor.shutdown(wait=False, cancel_futures=True)


def probe_all(server, port=22, timeout=PROBE_TIMEOUT):
    """Probe every address on the card in parallel; returns reachability map and updates auto choice."""
    addresses = card_addresses(server)
    if not addresses:
        return {}

    def _measure(addr):
        started = time.monotonic()
        ok = _reachable(addr, port, timeout)
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        return addr, {'reachable': ok, 'latency_ms': elapsed_ms if ok else None}

    if len(addresses) == 1:
        addr, info = _measure(addresses[0])
        return {addr: info}

    results = {}
    with ThreadPoolExecutor(max_workers=len(addresses)) as executor:
        for addr, info in executor.map(_measure, addresses):
            results[addr] = info

    key = _server_key(server.get('id'))
    winner = next((addr for addr in addresses if results.get(addr, {}).get('reachable')), None)
    if key is not None:
        with _lock:
            if winner:
                _last_good[key] = winner
            elif _last_good.get(key) in addresses:
                _last_good.pop(key, None)
    return results


def ssh_address(server, port=22, timeout=PROBE_TIMEOUT, *, forced=None):
    """Address to connect to. Single-address cards and manually pinned cards skip probing."""
    addresses = card_addresses(server)
    if not addresses:
        return ''
    if forced:
        forced_clean = str(forced).strip()
        match = next((item for item in addresses if item.lower() == forced_clean.lower()), None)
        if match:
            return match
    if len(addresses) == 1:
        return addresses[0]

    key = _server_key(server.get('id'))
    with _lock:
        preferred = _preferred.get(key) if key is not None else None
        last = _last_good.get(key) if key is not None else None

    if preferred in addresses:
        return preferred

    if last in addresses:
        if _reachable(last, port, min(timeout, FAST_RECHECK_TIMEOUT)):
            return last
        rest = [addr for addr in addresses if addr != last]
        winner = _probe_parallel(rest, port, timeout)
        if winner:
            if key is not None:
                with _lock:
                    _last_good[key] = winner
            return winner
        if key is not None:
            with _lock:
                if _last_good.get(key) == last:
                    _last_good.pop(key, None)
        return addresses[0]

    winner = _probe_parallel(addresses, port, timeout)
    if winner:
        if key is not None:
            with _lock:
                _last_good[key] = winner
        return winner
    # Nothing answered: keep the main address so the usual error is reported.
    return addresses[0]


def forget(server_id=None):
    """Drop remembered and pinned choices (after the card is edited, or in tests)."""
    with _lock:
        if server_id is None:
            _last_good.clear()
            _preferred.clear()
        else:
            key = _server_key(server_id)
            _last_good.pop(key, None)
            _preferred.pop(key, None)
