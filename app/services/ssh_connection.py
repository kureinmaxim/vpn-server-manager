"""Resolve a server card and open a trusted SSH client with one auth policy."""
import logging
import socket

import paramiko

from ..exceptions import AuthenticationError, SSHConnectionError
from .ssh_address import fallback_order, record_failure, record_success, ssh_address
from .ssh_auth import connect_kwargs, has_ssh_auth
from .ssh_trust import KnownHostsError, RejectUnknownHost, UnknownHostKeyError, load_known_hosts

logger = logging.getLogger(__name__)


def prepare_trusted_client(client):
    """Load the active trust store and reject every unknown SSH host key."""
    load_known_hosts(client)
    client.set_missing_host_key_policy(RejectUnknownHost())


def decrypt_card_auth(ssh_credentials, data_manager):
    """Return short lived SSH credentials decrypted from one server card."""
    def secret(field):
        value = ssh_credentials.get(field + '_decrypted', '')
        if not value and ssh_credentials.get(field):
            value = data_manager.decrypt_data(ssh_credentials[field])
        return value or ''

    return {
        'password': secret('password'),
        'key': secret('private_key'),
        'key_passphrase': secret('key_passphrase'),
    }


def resolve_server_ssh_credentials(server_id, data_manager, config, *, address=None):
    """Load one card, select its current address, and decrypt credentials for use."""
    servers = data_manager.load_servers(config)
    server = next((item for item in servers if str(item.get('id')) == str(server_id)), None)
    if not server:
        return None, None

    ssh_credentials = server.get('ssh_credentials', {})
    try:
        auth = decrypt_card_auth(ssh_credentials, data_manager)
    except Exception as exc:
        # Decryption errors can contain implementation details. Keep logs non-secret.
        logger.error('Failed to decrypt SSH credentials for server %s (%s)',
                     server_id, type(exc).__name__)
        return None, None

    port = ssh_credentials.get('port', 22)
    selected_ip = ssh_address(server, port) if address is None else ssh_address(server, port, forced=address)
    creds = {
        'ip': selected_ip,
        'user': ssh_credentials.get('user', 'root'),
        'password': auth['password'],
        'port': port,
    }
    if auth['key']:
        creds.update(key=auth['key'], key_passphrase=auth['key_passphrase'])
    return server, creds


def _iter_exception_chain(exc):
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def is_fallback_eligible(exc):
    """Return True if an SSH failure should try the card's next address in Auto mode.

    Never bypasses host-key verification: each fallback address is still verified strictly
    against ~/.ssh/known_hosts. Never retries on local known_hosts errors, invalidated
    sessions, or authentication rejections.
    """
    from .ssh_service import SSHSessionInvalidated

    chain = list(_iter_exception_chain(exc))
    for item in chain:
        if isinstance(item, (KnownHostsError, SSHSessionInvalidated,
                             paramiko.AuthenticationException, AuthenticationError)):
            return False
        if getattr(item, 'reason', None) in ('auth', 'connection_changed'):
            return False

    for item in chain:
        if getattr(item, 'reason', None) in ('timeout', 'unreachable', 'unknown_host', 'changed_host'):
            return True
        if isinstance(item, (TimeoutError, socket.timeout, socket.gaierror, OSError, EOFError,
                             paramiko.ssh_exception.NoValidConnectionsError,
                             UnknownHostKeyError, paramiko.BadHostKeyException,
                             paramiko.SSHException, SSHConnectionError)):
            return True
    return False


def _has_host_key_error(exc):
    return any(isinstance(item, (UnknownHostKeyError, paramiko.BadHostKeyException))
               for item in _iter_exception_chain(exc))


def run_with_fallback(server, creds, operation):
    """Run an SSH operation with automatic fallback across the card's addresses in Auto mode.

    In manual mode (user pinned an IP), tries only the pinned IP.
    Updates `creds['ip']` in place if a fallback address succeeds, and returns `(result, used_ip)`.
    """
    from .ssh_service import SSHService

    server_id = server.get('id') if isinstance(server, dict) else None
    first_ip = creds.get('ip', '')
    try:
        result = operation(creds)
        record_success(server_id, first_ip)
        return result, first_ip
    except Exception as first_exc:
        if not is_fallback_eligible(first_exc):
            raise
        alternatives = fallback_order(server, first_ip)
        if not alternatives:
            raise
        record_failure(server_id, first_ip)
        if first_ip:
            SSHService.invalidate_hosts([first_ip])

        best_error = first_exc
        for alt_ip in alternatives:
            alt_creds = dict(creds, ip=alt_ip)
            try:
                result = operation(alt_creds)
                creds['ip'] = alt_ip
                record_success(server_id, alt_ip)
                logger.info('SSH fallback succeeded for server %s via alternate address', server_id)
                return result, alt_ip
            except Exception as alt_exc:
                if not is_fallback_eligible(alt_exc):
                    raise
                record_failure(server_id, alt_ip)
                SSHService.invalidate_hosts([alt_ip])
                # Prefer surfacing a host-key error over a generic timeout so the user sees actionable guidance.
                if _has_host_key_error(alt_exc) and not _has_host_key_error(best_error):
                    best_error = alt_exc
        raise best_error


def connect_card_client(client, creds, *, timeout=20, banner_timeout=None,
                        auth_timeout=None, local_keys_when_card_empty=False,
                        key_filename=None, key_passphrase=None):
    """Prepare strict host trust and connect with card credentials first.

    Local OpenSSH keys and ssh-agent are considered only when the card has neither
    a password nor a private key, and only when the caller allows that fallback.
    The caller owns the client lifecycle and must close it, including on failure.
    """
    prepare_trusted_client(client)
    use_local_keys = local_keys_when_card_empty and not has_ssh_auth(creds)
    auth = connect_kwargs(creds.get('password'), creds.get('key'),
                          creds.get('key_passphrase'), use_local_keys=use_local_keys)
    auth['key_filename'] = key_filename
    if key_filename and not creds.get('key'):
        if key_passphrase:
            auth['passphrase'] = key_passphrase
    from .ssh_service import SSHService
    SSHService.connect_managed(
        client,
        hostname=creds['ip'],
        port=int(creds.get('port', 22)),
        username=creds.get('user', 'root'),
        timeout=timeout,
        banner_timeout=banner_timeout if banner_timeout is not None else timeout,
        auth_timeout=auth_timeout if auth_timeout is not None else timeout,
        **auth,
    )
    return client
