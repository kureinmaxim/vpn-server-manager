"""Tests for runtime IP switching API, fallback in stats/monitoring, and multi-IP UI rendering."""
from unittest.mock import Mock

import pytest

from app.services import registry, ssh_address


@pytest.fixture
def multi_ip_client(client):
    ssh_address.forget()
    servers = [
        {
            'id': 1,
            'name': 'tnas',
            'kind': 'nas',
            'provider': 'Home',
            'ip_address': '192.0.2.10',
            'extra_addresses': [{'address': '100.64.0.12', 'label': 'mesh'}],
            'status': 'Active',
            'os': 'TOS7',
            'os_icon': 'bi-hdd',
            'card_color': '#ffc107',
            'panel_url': 'http://192.0.2.10:8181/tos',
            'payment_info': {'amount': 0, 'currency': 'USD', 'formatted_date': 'N/A'},
            'hoster_credentials': {'login_method': 'password', 'user_decrypted': '', 'password_decrypted': ''},
            'panel_credentials': {'user_decrypted': '', 'password_decrypted': ''},
            'ssh_credentials': {
                'user': 'operator',
                'port': 9222,
                'password': 'encrypted',
                'password_decrypted': 'fixture-pass',
                'root_login_allowed': True,
            },
        },
        {
            'id': 2,
            'name': 'single-vps',
            'kind': 'vps',
            'provider': 'TestHost',
            'ip_address': '198.51.100.5',
            'extra_addresses': [],
            'status': 'Active',
            'os': 'Ubuntu',
            'os_icon': 'bi-ubuntu',
            'card_color': '#ffc107',
            'panel_url': '',
            'payment_info': {'amount': 5, 'currency': 'USD', 'formatted_date': 'N/A'},
            'hoster_credentials': {'login_method': 'password', 'user_decrypted': '', 'password_decrypted': ''},
            'panel_credentials': {'user_decrypted': '', 'password_decrypted': ''},
            'ssh_credentials': {
                'user': 'root',
                'port': 22,
                'password': 'encrypted',
                'password_decrypted': 'fixture-pass',
            },
        },
    ]
    manager = Mock()
    manager.load_servers.return_value = servers
    manager.load_dns.return_value = {'providers': [], 'domains': [], 'own_dns': []}
    manager.decrypt_data.return_value = 'fixture-pass'
    registry.register('data_manager', manager)
    registry.register('ssh', Mock())

    with client.session_transaction() as sess:
        sess.update(authenticated=True, pin_verified=True, csrf_token='test-csrf-token', language='ru')
    yield client
    ssh_address.forget()


def test_address_endpoint_requires_auth_and_csrf(client):
    assert client.get('/api/server/1/address').status_code in (302, 401)
    manager = Mock()
    manager.load_servers.return_value = [{'id': 1, 'ip_address': '192.0.2.10'}]
    registry.register('data_manager', manager)
    with client.session_transaction() as sess:
        sess.update(authenticated=True, pin_verified=True, csrf_token='expected-token')
    resp = client.post('/api/server/1/address', json={'address': '100.64.0.12'})
    assert resp.status_code in (400, 403)


def test_address_endpoint_pin_probe_and_panel_rewrite(multi_ip_client, monkeypatch):
    monkeypatch.setattr(ssh_address, '_reachable', lambda addr, port, timeout: addr == '100.64.0.12')

    # Probe via GET ?probe=1 picks reachable mesh address and rewrites panel_url + SSH commands
    resp = multi_ip_client.get('/api/server/1/address?probe=1')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['success'] is True
    assert body['mode'] == 'auto'
    assert body['active_address'] == '100.64.0.12'
    assert body['panel_url'] == 'http://100.64.0.12:8181/tos'
    assert 'operator@100.64.0.12' in body['ssh_commands']['login']
    assert 'root@100.64.0.12' in body['ssh_commands']['root']
    assert body['reachability']['100.64.0.12']['reachable'] is True
    assert body['reachability']['192.0.2.10']['reachable'] is False

    # Pin main IP manually via POST
    resp = multi_ip_client.post(
        '/api/server/1/address',
        json={'address': '192.0.2.10'},
        headers={'X-CSRF-Token': 'test-csrf-token'},
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['mode'] == 'manual'
    assert body['active_address'] == '192.0.2.10'
    assert body['panel_url'] == 'http://192.0.2.10:8181/tos'

    # Reject foreign IP
    bad = multi_ip_client.post(
        '/api/server/1/address',
        json={'address': '203.0.113.99'},
        headers={'X-CSRF-Token': 'test-csrf-token'},
    )
    assert bad.status_code == 400

    # Switch back to Auto with probe -> picks mesh IP again
    auto = multi_ip_client.post(
        '/api/server/1/address',
        json={'mode': 'auto', 'probe': True},
        headers={'X-CSRF-Token': 'test-csrf-token'},
    )
    assert auto.status_code == 200
    assert auto.get_json()['mode'] == 'auto'
    assert auto.get_json()['active_address'] == '100.64.0.12'


def test_server_stats_falls_back_to_extra_address_and_reports_active_ip(multi_ip_client, monkeypatch):
    # Pretend TCP probe answered on main IP, then SSH fails with TimeoutError -> must fall back to mesh IP.
    monkeypatch.setattr(ssh_address, '_reachable', lambda addr, port, timeout: True)
    seen = []

    def fake_stats(**kwargs):
        seen.append(kwargs['ip'])
        if kwargs['ip'] == '192.0.2.10':
            raise TimeoutError('router subnet mismatch')
        return {'uptime': 'up 2 days', 'cpu': {'cores': 4, 'used_pct': 12.0, 'kernel': '6.1'}}

    monkeypatch.setattr(registry.get('ssh'), 'get_server_stats', fake_stats)

    resp = multi_ip_client.get('/api/server/1/stats?timeout=10')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['success'] is True
    assert body['active_address'] == '100.64.0.12'
    assert body['address_mode'] == 'auto'
    assert seen == ['192.0.2.10', '100.64.0.12']


def test_pages_render_address_switcher_only_for_multi_ip_cards(multi_ip_client):
    # Pin mesh address and verify index, monitoring and server_control reflect it
    multi_ip_client.post(
        '/api/server/1/address',
        json={'address': '100.64.0.12'},
        headers={'X-CSRF-Token': 'test-csrf-token'},
    )

    index_html = multi_ip_client.get('/').get_data(as_text=True)
    assert 'data-card-address-bar' in index_html
    assert 'http://100.64.0.12:8181/tos' in index_html
    assert 'operator@100.64.0.12' in index_html

    mon_multi = multi_ip_client.get('/monitoring/1').get_data(as_text=True)
    assert 'data-address-switcher' in mon_multi
    mon_single = multi_ip_client.get('/monitoring/2').get_data(as_text=True)
    assert 'data-address-switcher' not in mon_single

    ctrl_multi = multi_ip_client.get('/servers/1/control').get_data(as_text=True)
    assert 'data-address-switcher' in ctrl_multi
    ctrl_single = multi_ip_client.get('/servers/2/control').get_data(as_text=True)
    assert 'data-address-switcher' not in ctrl_single
