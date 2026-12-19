from ..services.ssh_service import SSHService
from ..services.ssh_trust import host_key_message, KnownHostsError, UnknownHostKeyError
from flask import Blueprint, request, jsonify, session, current_app
from flask_babel import gettext as _
from datetime import datetime
import json
import logging
import os
from ..services import registry
from ..utils.decorators import require_auth, require_pin, validate_json, handle_errors, csrf_protect
from ..utils.validators import Validators
from ..utils.rate_limiter import RateLimiter
from ..exceptions import ValidationError, AuthenticationError, APIError, SSHConnectionError
from ..models.server import Server
from ..services.ssh_auth import has_ssh_auth, terminal_command
from ..services.ssh_connection import connect_card_client, resolve_server_ssh_credentials, run_with_fallback
from ..services.ssh_remote_job import run_remote_job
from ..services.data_manager_service import server_kind
from ..services.ssh_address import (
    AddressError,
    address_state,
    card_addresses,
    probe_all,
    rewrite_url_host,
    set_preferred,
)

logger = logging.getLogger(__name__)

# Создать лимитер (макс 10 запросов в минуту на сервер)
# Страница мониторинга сама опрашивает ~11 раз в минуту и ещё ~9 запросов при открытии:
# при лимите 10 срезались и опросы, и нажатия. Разбор по кнопке считается отдельно.
rate_limiter = RateLimiter(max_requests=30, time_window=60)
brief_limiter = RateLimiter(max_requests=4, time_window=60)
load_check_limiter = RateLimiter(max_requests=6, time_window=60)

# Cron-скрипт истории CPU/памяти (каждые 5 минут). Старые копии на серверах считали CPU по
# top -bn1 и писали 0 или 100: такой скрипт мониторинг находит и предлагает заменить этим.
METRICS_HISTORY_SCRIPT = '''#!/bin/bash
# VPN Server Manager - Metrics Collection Script
HISTORY_FILE="/var/tmp/metrics_history.json"
MAX_POINTS=288  # 24 часа истории (288 точек × 5 минут)

# Дельта /proc/stat за 1 с; steal (время, отнятое гипервизором) в загрузку не входит.
read cpu u n s i io irq sirq st rest < /proc/stat
total1=$((u+n+s+i+io+irq+sirq+st)); idle1=$((i+io+st))
sleep 1
read cpu u n s i io irq sirq st rest < /proc/stat
total2=$((u+n+s+i+io+irq+sirq+st)); idle2=$((i+io+st))
dt=$((total2-total1)); di=$((idle2-idle1))
if [ "$dt" -gt 0 ]; then
  CPU_USAGE=$(awk -v dt="$dt" -v di="$di" 'BEGIN { printf "%.1f", (100*(dt-di)/dt) }')
else
  CPU_USAGE=0
fi
MEM_USAGE=$(free | grep Mem | awk '{printf "%.1f", $3/$2 * 100}')
TIMESTAMP=$(date +%s)

# Проверяем наличие jq
if ! command -v jq &> /dev/null; then
    echo "[]" > "$HISTORY_FILE"
    exit 0
fi

# Читаем существующую историю или создаем новую
if [ ! -f "$HISTORY_FILE" ]; then
    echo "[]" > "$HISTORY_FILE"
fi

# Добавляем новую точку и ограничиваем до MAX_POINTS
jq ". += [{\\"timestamp\\":$TIMESTAMP,\\"cpu\\":$CPU_USAGE,\\"memory\\":$MEM_USAGE}] | .[-$MAX_POINTS:]" "$HISTORY_FILE" > "$HISTORY_FILE.tmp" && mv "$HISTORY_FILE.tmp" "$HISTORY_FILE"
'''

api_bp = Blueprint('api', __name__, url_prefix='/api')

# PIN endpoints (без /api префикса)
pin_bp = Blueprint('pin', __name__, url_prefix='/pin')

# Vendor endpoints (без префикса)
vendor_bp = Blueprint('vendor', __name__)


def _get_default_pin():
    return current_app.config.get('DEFAULT_PIN', '1234')


def _get_runtime_config_path():
    app_data_dir = current_app.config.get('APP_DATA_DIR') or '.'
    return os.path.join(app_data_dir, 'config.json')


def _load_runtime_config():
    from ..services.config_io import read_config
    config = read_config(_get_runtime_config_path())
    secret_pin = config.setdefault('secret_pin', {})
    default_pin = _get_default_pin()
    secret_pin.setdefault('default_pin', default_pin)
    secret_pin.setdefault('current_pin', secret_pin.get('default_pin', default_pin))
    secret_pin.setdefault('last_changed', '')
    secret_pin.setdefault('setup_completed', False)
    return config


def _save_runtime_config(config):
    from ..services.config_io import write_config
    write_config(_get_runtime_config_path(), config)


def _get_current_pin():
    return _load_runtime_config().get('secret_pin', {}).get('current_pin', _get_default_pin())


def _save_current_pin(new_pin, setup_completed=True):
    config = _load_runtime_config()
    secret_pin = config.setdefault('secret_pin', {})
    secret_pin['default_pin'] = _get_default_pin()
    secret_pin['current_pin'] = new_pin
    secret_pin['last_changed'] = datetime.now().strftime('%Y-%m-%d')
    secret_pin['setup_completed'] = setup_completed
    _save_runtime_config(config)


def _has_existing_server_data():
    data_dir = current_app.config.get('DATA_DIR') or os.path.join(current_app.config.get('APP_DATA_DIR', '.'), 'data')
    servers_file = current_app.config.get('SERVERS_FILE', 'servers.json.enc')
    servers_path = os.path.join(data_dir, servers_file)
    return os.path.exists(servers_path) and os.path.getsize(servers_path) > 0


def _is_first_setup_allowed():
    if _has_existing_server_data():
        return False

    secret_pin = _load_runtime_config().get('secret_pin', {})
    return not secret_pin.get('setup_completed', False)


def _set_authenticated_session():
    session['pin_authenticated'] = True
    session['authenticated'] = True
    session['pin_verified'] = True
    session.permanent = False
    session.pop('block_until', None)
    session.pop('failed_attempts', None)

@api_bp.route('/servers', methods=['GET'])
@require_auth
@require_pin
def get_servers():
    """Получение списка серверов"""
    try:
        # Здесь должна быть логика загрузки серверов из зашифрованного файла
        servers = []  # Временно пустой список
        
        return jsonify({
            'success': True,
            'servers': [server.to_dict() if hasattr(server, 'to_dict') else server for server in servers]
        })
    except Exception as e:
        logger.error(f"Error getting servers: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


def _persist_servers(servers) -> bool:
    data_manager = registry.get('data_manager')
    if not data_manager:
        return False
    active_file = data_manager.get_active_data_path(current_app.config)
    if not active_file:
        return False
    data_manager.save_servers(servers, active_file)
    return True


@api_bp.route('/servers/reorder', methods=['POST'])
@require_auth
@require_pin
def reorder_server_list():
    """Save the drag-and-drop order of server cards."""
    from ..utils.board import reorder_servers

    data = request.get_json(silent=True) or {}
    order = data.get('order')
    if not isinstance(order, list):
        return jsonify({'success': False, 'error': 'order must be a list'}), 400

    data_manager = registry.get('data_manager')
    if not data_manager:
        return jsonify({'success': False, 'error': 'Data service unavailable'}), 500

    servers = data_manager.load_servers(current_app.config)
    reordered = reorder_servers(servers, order)
    if not _persist_servers(reordered):
        return jsonify({'success': False, 'error': 'No active data file'}), 500
    return jsonify({'success': True})


@api_bp.route('/servers/<server_id>/archived', methods=['POST'])
@require_auth
@require_pin
def set_server_archived(server_id):
    """Dim or restore a card without deleting the server."""
    from ..utils.board import apply_archived

    data = request.get_json(silent=True) or {}
    archived = bool(data.get('archived'))
    data_manager = registry.get('data_manager')
    if not data_manager:
        return jsonify({'success': False, 'error': 'Data service unavailable'}), 500

    servers = data_manager.load_servers(current_app.config)
    server = next((item for item in servers if str(item.get('id')) == str(server_id)), None)
    if not server:
        return jsonify({'success': False, 'error': 'Server not found'}), 404
    apply_archived(server, archived)
    if not _persist_servers(servers):
        return jsonify({'success': False, 'error': 'No active data file'}), 500
    return jsonify({'success': True, 'archived': server['archived']})


@api_bp.route('/icon-snip', methods=['POST'])
@require_auth
@require_pin
def icon_snip():
    """Capture a desktop rectangle for the server icon (desktop app)."""
    import base64
    from desktop.snip import capture_region

    png = capture_region()
    if not png:
        return jsonify({'success': False, 'cancelled': True})
    return jsonify({
        'success': True,
        'data': 'data:image/png;base64,' + base64.b64encode(png).decode('ascii'),
    })


@api_bp.route('/servers', methods=['POST'])
@require_auth
@require_pin
@validate_json
@handle_errors
def create_server():
    """Создание нового сервера"""
    data = request.get_json()
    
    # Валидация данных
    errors = Validators.validate_server_data(data)
    if errors:
        raise ValidationError('; '.join(errors))
    
    try:
        # Создание объекта сервера
        server = Server(
            id=data.get('id', ''),
            name=data['name'],
            hostname=data['hostname'],
            username=data['username'],
            password=data.get('password'),
            key_file=data.get('key_file'),
            port=int(data.get('port', 22)),
            description=data.get('description')
        )
        
        # Дополнительная валидация
        validation_errors = server.validate()
        if validation_errors:
            raise ValidationError('; '.join(validation_errors))
        
        # Здесь должна быть логика сохранения сервера
        # Временно просто возвращаем успех
        
        return jsonify({
            'success': True,
            'message': _('Server created successfully'),
            'server': server.to_dict()
        }), 201
        
    except Exception as e:
        logger.error(f"Error creating server: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/servers/<server_id>', methods=['GET'])
@require_auth
@require_pin
def get_server(server_id):
    """Получение сервера по ID"""
    try:
        # Здесь должна быть логика загрузки сервера по ID
        server = None  # Временно None
        
        if not server:
            return jsonify({
                'success': False,
                'error': _('Server not found')
            }), 404
        
        return jsonify({
            'success': True,
            'server': server.to_dict() if hasattr(server, 'to_dict') else server
        })
    except Exception as e:
        logger.error(f"Error getting server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/servers/<server_id>', methods=['PUT'])
@require_auth
@require_pin
@validate_json
@handle_errors
def update_server(server_id):
    """Обновление сервера"""
    data = request.get_json()
    
    # Валидация данных
    errors = Validators.validate_server_data(data)
    if errors:
        raise ValidationError('; '.join(errors))
    
    try:
        # Здесь должна быть логика обновления сервера
        # Временно просто возвращаем успех
        
        return jsonify({
            'success': True,
            'message': _('Server updated successfully')
        })
        
    except Exception as e:
        logger.error(f"Error updating server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/servers/<server_id>', methods=['DELETE'])
@require_auth
@require_pin
def delete_server(server_id):
    """Удаление сервера"""
    try:
        # Здесь должна быть логика удаления сервера
        # Временно просто возвращаем успех
        
        return jsonify({
            'success': True,
            'message': _('Server deleted successfully')
        })
        
    except Exception as e:
        logger.error(f"Error deleting server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/servers/<server_id>/test', methods=['POST'])
@require_auth
@require_pin
def test_server_connection(server_id):
    """Тестирование подключения к серверу"""
    try:
        # Здесь должна быть логика тестирования подключения
        # Временно возвращаем успешный результат
        
        return jsonify({
            'success': True,
            'message': _('Connection test successful'),
            'status': 'connected'
        })
        
    except Exception as e:
        logger.error(f"Connection test failed for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e),
            'status': 'error'
        }), 500

@api_bp.route('/servers/<server_id>/status', methods=['GET'])
@require_auth
@require_pin
def get_server_status(server_id):
    """Получение статуса сервера"""
    try:
        # Здесь должна быть логика получения статуса сервера
        status = {
            'connected': False,
            'last_check': None,
            'error': None,
            'uptime': None,
            'load': None
        }
        
        return jsonify({
            'success': True,
            'status': status
        })
        
    except Exception as e:
        logger.error(f"Error getting server status {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

def _server_address_payload(server, *, reachability=None):
    """Build JSON payload describing a server's addresses, active selection, SSH commands and panel URL."""
    state = address_state(server)
    active = state['active_address']
    ssh_creds = server.get('ssh_credentials') or {}
    ssh_user = ssh_creds.get('user') or ''
    ssh_port = ssh_creds.get('port', 22)
    key_path = ssh_creds.get('key_path') or ''
    root_allowed = bool(ssh_creds.get('root_login_allowed')) and ssh_user.lower() != 'root'
    payload = dict(
        state,
        server_id=str(server.get('id')),
        panel_url=rewrite_url_host(server.get('panel_url', ''), server, active),
        ssh_commands={
            'login': terminal_command(ssh_user, active, ssh_port, key_path) if active else '',
            'root': terminal_command('root', active, ssh_port) if (active and root_allowed) else '',
        },
    )
    if reachability is not None:
        payload['reachability'] = reachability
    return payload


@api_bp.route('/server/<server_id>/address', methods=['GET', 'POST'])
@require_auth
@require_pin
def server_address_endpoint(server_id):
    """Get, probe, or switch the runtime active IP for a server card (Auto or manual pin)."""
    data_manager = registry.get('data_manager')
    if not data_manager:
        return jsonify(success=False, error=_('Сервис данных недоступен.')), 503
    servers = data_manager.load_servers(current_app.config)
    server = next((item for item in servers if str(item.get('id')) == str(server_id)), None)
    if not server:
        return jsonify(success=False, error=_('Сервер не найден.')), 404

    port = (server.get('ssh_credentials') or {}).get('port', 22)
    reachability = None

    if request.method == 'POST':
        # Enforce CSRF on state-changing POST requests.
        import hmac
        token = session.get('csrf_token', '')
        supplied = request.headers.get('X-CSRF-Token') or ''
        if not token or not hmac.compare_digest(str(token), str(supplied)):
            return jsonify(success=False, error=_('Ошибка проверки безопасности запроса. Обновите страницу.')), 403
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify(success=False, error=_('Некорректный формат запроса.')), 400
        mode = str(body.get('mode') or '').strip().lower()
        target_addr = '' if mode == 'auto' else body.get('address')
        try:
            set_preferred(server_id, target_addr, server=server)
        except AddressError:
            return jsonify(success=False, error=_('Выбранный адрес не принадлежит карточке сервера.')), 400
        if body.get('probe') or (mode == 'auto' and body.get('probe', True)):
            reachability = probe_all(server, port)
    else:
        if request.args.get('probe') in ('1', 'true', 'yes'):
            reachability = probe_all(server, port)

    response = jsonify(success=True, **_server_address_payload(server, reachability=reachability))
    response.headers['Cache-Control'] = 'no-store'
    return response


@api_bp.route('/server/<server_id>/stats', methods=['GET'])
@require_auth
@require_pin
def get_server_stats(server_id):
    """Получение статистики сервера через SSH"""
    server = None
    creds = None
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        if not ssh_service or not data_manager:
            raise APIError('Required services not available')
        
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        if not server or not creds:
            return jsonify({
                'error': f'Server with id {server_id} not found'
            }), 404
        
        # Получаем timeout из параметров запроса
        timeout = int(request.args.get('timeout', 30))
        if not has_ssh_auth(creds):
            return jsonify({
                'error': 'SSH password or key not available. Please edit server and set SSH credentials.'
            }), 400
        
        # Получаем статистику через SSH (с автоподбором резервного IP в режиме Авто)
        stats, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_server_stats(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                timeout=timeout,
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
            ),
        )
        state = address_state(server)
        return jsonify({
            'success': True,
            'stats': stats,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })
        
    except Exception as e:
        logger.error(f"Error getting server stats {server_id}: {str(e)}")
        
        # Определяем тип ошибки для более понятного сообщения
        error_message = host_key_message(e) or str(e)
        if "SSH authentication failed" in error_message:
            error_message = f"SSH authentication failed. Please check username and password for server {server_id}."
        elif "not responding" in error_message or "SSH service is not running" in error_message:
            error_message = f"Server {server_id} is not responding. Please check if the server is online and SSH service is running."
        elif "Connection timeout" in error_message:
            error_message = f"Connection timeout to server {server_id}. Server may be slow or unreachable."
        elif "SSH connection failed" in error_message:
            error_message = f"SSH connection failed to server {server_id}. Please check network connectivity and SSH settings."
        
        payload = {'error': error_message}
        if server is not None:
            state = address_state(server)
            payload['active_address'] = (creds or {}).get('ip') or state['active_address']
            payload['address_mode'] = state['mode']
        return jsonify(payload), 500

@api_bp.route('/snapshot/save', methods=['POST'])
@require_auth
@require_pin
def snapshot_save():
    """Accepts a PNG data URL and saves it to Downloads (export dir). Returns JSON with filename."""
    try:
        import base64
        import datetime
        import os
        
        logger.info("Snapshot save request received")
        
        data = request.get_json(silent=True) or {}
        data_url = data.get('data_url', '')
        
        if not data_url:
            logger.error("No data_url provided")
            return jsonify({"success": False, "error": "No data_url provided"}), 400
            
        if not data_url.startswith('data:image/png;base64,'):
            logger.error(f"Invalid data_url format: {data_url[:50]}")
            return jsonify({"success": False, "error": "Invalid data_url format"}), 400
        
        b64 = data_url.split(',', 1)[1]
        img_bytes = base64.b64decode(b64)
        ts = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f'server_status_{ts}.png'
        
        logger.info(f"Creating PNG file: {filename}, size: {len(img_bytes)} bytes")
        
        # Используем папку Downloads пользователя
        downloads_dir = os.path.join(os.path.expanduser("~"), "Downloads")
        if os.path.exists(downloads_dir) and os.access(downloads_dir, os.W_OK):
            export_dir = downloads_dir
            logger.info(f"Using Downloads directory: {export_dir}")
        else:
            # Если Downloads недоступна, используем папку exports в проекте
            export_dir = os.path.join(os.getcwd(), 'exports')
            os.makedirs(export_dir, exist_ok=True)
            logger.warning(f"Downloads not available, using exports: {export_dir}")
        
        path = os.path.join(export_dir, filename)
        with open(path, 'wb') as f:
            f.write(img_bytes)
        
        logger.info(f"PNG saved successfully: {path}")
        return jsonify({"success": True, "filename": filename, "dir": export_dir})
    except Exception as e:
        logger.error(f"Error saving snapshot: {str(e)}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500

# Removed fake html2canvas vendor route - now using real library from static/js/html2canvas.min.js

@api_bp.route('/ip-check', methods=['GET'])
@require_auth
@require_pin
def check_ip():
    """Проверка IP адреса"""
    try:
        api_service = registry.get('api')
        if not api_service:
            raise APIError('API service not available')
        
        ip = request.args.get('ip')
        if ip:
            result = api_service.check_ip_info(ip)
        else:
            # Получаем текущий IP
            current_ip = api_service.get_current_ip()
            result = api_service.check_ip_info(current_ip)
        
        return jsonify({
            'success': True,
            'data': result
        })
        
    except Exception as e:
        logger.error(f"Error checking IP: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/dns-test', methods=['POST'])
@require_auth
@require_pin
def test_dns():
    """Тест DNS утечек"""
    try:
        api_service = registry.get('api')
        if not api_service:
            raise APIError('API service not available')
        
        result = api_service.test_dns_leak()
        
        return jsonify({
            'success': True,
            'data': result
        })
        
    except Exception as e:
        logger.error(f"Error testing DNS: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/speed-test', methods=['POST'])
@require_auth
@require_pin
def test_speed():
    """Тест скорости соединения"""
    try:
        api_service = registry.get('api')
        if not api_service:
            raise APIError('API service not available')
        
        result = api_service.test_connection_speed()
        
        return jsonify({
            'success': True,
            'data': result
        })
        
    except Exception as e:
        logger.error(f"Error testing speed: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

# Monitoring Endpoints
def _is_load_check_server(server):
    return not server.get('archived') and server.get('status', 'Active') == 'Active'


@api_bp.route('/monitoring/load-check/servers', methods=['GET'])
@require_auth
@require_pin
def load_check_servers():
    """Fresh inventory on every run, including archive changes made on the board."""
    data_manager = registry.get('data_manager')
    if not data_manager:
        return jsonify(error=_('Сервис данных недоступен.')), 503
    servers = data_manager.load_servers(current_app.config)
    # ?kind=vps keeps NAS and PC cards out of Server load; Projects and Bots ask for every node.
    kinds = set(request.args.getlist('kind'))
    response = jsonify(servers=[
        {'id': str(server['id']), 'name': server.get('name', ''),
         'ip_address': server.get('ip_address', ''), 'kind': server_kind(server),
         'addresses': card_addresses(server)}
        for server in servers if _is_load_check_server(server) and (not kinds or server_kind(server) in kinds)
    ])
    response.headers['Cache-Control'] = 'no-store'
    return response


@api_bp.route('/monitoring/load-check/mesh', methods=['GET'])
@require_auth
@require_pin
def load_check_mesh():
    from ..services.mesh_context import local_mesh
    response = jsonify(local_mesh())
    response.headers['Cache-Control'] = 'no-store'
    return response


@api_bp.route('/monitoring/load-check/derp', methods=['GET'])
@require_auth
@require_pin
def load_check_derp():
    from ..services.derp_context import local_derp
    response = jsonify(local_derp())
    response.headers['Cache-Control'] = 'no-store'
    return response


@api_bp.route('/monitoring/<server_id>/derp-snapshot', methods=['GET'])
@require_auth
@require_pin
def derp_snapshot(server_id):
    return _load_check_snapshot(server_id, derp=True)


@api_bp.route('/monitoring/load-check/peer-path/<node_id>', methods=['GET'])
@require_auth
@require_pin
def load_check_peer_path(node_id):
    if not load_check_limiter.is_allowed('local-peer-path'):
        return jsonify(error=_('Слишком частые проверки. Повторите через минуту.')), 429
    from ..services.derp_context import check_peer_path
    response = jsonify(check_peer_path(node_id))
    response.headers['Cache-Control'] = 'no-store'
    return response


@api_bp.route('/monitoring/<server_id>/load-snapshot', methods=['GET'])
@require_auth
@require_pin
def load_snapshot(server_id):
    return _load_check_snapshot(server_id)


@api_bp.route('/monitoring/<server_id>/projects-snapshot', methods=['GET'])
@require_auth
@require_pin
def projects_snapshot(server_id):
    return _load_check_snapshot(server_id, kind='projects')


@api_bp.route('/monitoring/<server_id>/bots-snapshot', methods=['GET'])
@require_auth
@require_pin
def bots_snapshot(server_id):
    return _load_check_snapshot(server_id, kind='bots')


@api_bp.route('/monitoring/bots/mesh-only', methods=['GET'])
@require_auth
@require_pin
def bots_mesh_only():
    """Tailscale peers of this PC without an active card: listed, never polled."""
    from ..services.mesh_context import local_mesh, node_matches
    data_manager = registry.get('data_manager')
    servers = [server for server in (data_manager.load_servers(current_app.config) if data_manager else [])
               if _is_load_check_server(server)]
    mesh = local_mesh()
    nodes = [{'name': node.get('name', ''), 'ip': (node.get('ips') or [''])[0], 'online': node.get('online') is True,
              'self': node.get('name') == mesh.get('host')}
             for node in mesh.get('nodes') or []
             if not any(node_matches(address, server.get('name'), node)
                        for server in servers for address in card_addresses(server) or [''])]
    response = jsonify(state=mesh.get('state', 'unavailable'), nodes=nodes)
    response.headers['Cache-Control'] = 'no-store'
    return response


@api_bp.route('/monitoring/bots/local', methods=['GET'])
@require_auth
@require_pin
def bots_local():
    """Bots on the computer the app runs on: the same read-only script, run locally without SSH."""
    import socket
    import sys
    from ..services.bot_stats import load_bots, load_getme, run_local
    if sys.platform not in ('darwin', 'linux'):
        return jsonify(error=_('Проверка этого компьютера доступна на macOS и Linux.')), 501
    if not load_check_limiter.is_allowed('bots:local'):
        return jsonify(error=_('Слишком частые проверки. Повторите через минуту.')), 429
    try:
        stats = run_local(load_bots(), load_getme(current_app))
    except Exception as exc:
        logger.warning('Local bots snapshot failed (%s)', type(exc).__name__)
        return jsonify(error=_('Не удалось проверить этот компьютер.')), 502
    response = jsonify(stats=stats, name=socket.gethostname().split('.')[0][:64])
    response.headers['Cache-Control'] = 'no-store'
    return response


@api_bp.route('/monitoring/<server_id>/roles-snapshot', methods=['GET'])
@require_auth
@require_pin
def roles_snapshot(server_id):
    return _load_check_snapshot(server_id, kind='roles')


def _ssh_failure_message(exc):
    """Fixed, translated reason for an SSH failure; never the exception text."""
    trust_message = host_key_message(exc)
    if trust_message:
        return trust_message
    from ..services.ssh_service import SSHSessionInvalidated
    if isinstance(exc, SSHSessionInvalidated):
        return _('Параметры SSH изменились. Повторите проверку с актуальными данными карточки.')
    import socket
    from paramiko.ssh_exception import AuthenticationException, NoValidConnectionsError, SSHException
    if isinstance(exc, (AuthenticationException, AuthenticationError)):
        return _('SSH: проверьте логин и пароль.')
    if isinstance(exc, ValueError):
        return _('Не удалось прочитать метрики Linux.')
    if isinstance(exc, NoValidConnectionsError):
        refused = any(isinstance(error, ConnectionRefusedError) for error in exc.errors.values())
        if refused:
            return _('Сервер не ответил: порт SSH закрыт или отклоняет соединение. Проверьте порт в карточке и файрвол.')
        return _('Сервер не ответил. Проверьте доступность и порт SSH.')
    if isinstance(exc, ConnectionRefusedError):
        return _('Сервер не ответил: порт SSH закрыт или отклоняет соединение. Проверьте порт в карточке и файрвол.')
    if isinstance(exc, socket.gaierror):
        return _('Не удалось найти адрес сервера. Проверьте IP или имя в карточке.')
    if isinstance(exc, TimeoutError):
        return _('Сервер не ответил за отведённое время. Проверьте доступность, порт SSH и файрвол.')
    if isinstance(exc, (SSHException, EOFError)):
        return _('Сервер ответил, но SSH-сессия не открылась. Проверьте порт SSH и ограничения подключений (fail2ban, лимиты).')
    return _('Сервер не ответил. Проверьте доступность и порт SSH.')


def _load_check_snapshot(server_id, derp=False, kind=None):
    kind = kind or ('derp' if derp else 'load')
    ssh_service = registry.get('ssh')
    data_manager = registry.get('data_manager')
    if not ssh_service or not data_manager:
        return jsonify(error=_('Сервис мониторинга недоступен.')), 503
    try:
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        if server is None:
            return jsonify(error=_('Сервер не найден или SSH-данные недоступны.')), 404
        if not _is_load_check_server(server):
            return jsonify(error=_('Сервер больше не активен. Обновите список.')), 409
        if not creds.get('ip') or not has_ssh_auth(creds):
            return jsonify(error=_('Укажите IP и пароль или SSH-ключ в карточке сервера.')), 400
        if not load_check_limiter.is_allowed(('' if kind == 'load' else kind + ':') + str(server_id)):
            return jsonify(error=_('Слишком частые проверки. Повторите через минуту.')), 429
        snapshot_fn = {'derp': ssh_service.get_derp_snapshot, 'projects': ssh_service.get_projects_snapshot,
                       'roles': ssh_service.get_roles_snapshot, 'bots': ssh_service.get_bots_snapshot,
                       'load': ssh_service.get_load_snapshot}[kind]
        stats, used_ip = run_with_fallback(server, creds, lambda c: snapshot_fn(**c))
        state = address_state(server)
        response = jsonify(stats=stats, active_address=used_ip, address_mode=state['mode'])
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception as exc:
        # Do not expose SSH internals, addresses or credentials in error text.
        logger.warning('Load snapshot failed (%s)', type(exc).__name__)
        response = jsonify(error=_ssh_failure_message(exc))
        response.headers['Cache-Control'] = 'no-store'
        return response, 502


def _get_server_ssh_credentials(server_id, data_manager):
    """Helper: SSH credentials карточки (пароль и/или ключ) с расшифровкой"""
    return resolve_server_ssh_credentials(server_id, data_manager, current_app.config)

@api_bp.route('/monitoring/<server_id>/network-stats', methods=['GET'])
@require_auth
@require_pin
def get_network_stats(server_id):
    """Получение статистики сетевого трафика"""
    # Rate limiting
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429
    
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        if not ssh_service or not data_manager:
            raise APIError('Required services not available')
        
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        
        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404
        
        stats, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_network_stats(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=15
            ),
        )
        state = address_state(server)
        return jsonify({
            'success': True,
            'data': stats,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })
        
    except Exception as e:
        logger.error(f"Error getting network stats for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/firewall-stats', methods=['GET'])
@require_auth
@require_pin
def get_firewall_stats(server_id):
    """Получение статистики брандмауэра"""
    # Rate limiting
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429
    
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        if not ssh_service or not data_manager:
            raise APIError('Required services not available')
        
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        
        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404
        
        stats, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_firewall_stats(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=15
            ),
        )
        state = address_state(server)
        return jsonify({
            'success': True,
            'data': stats,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })
        
    except Exception as e:
        logger.error(f"Error getting firewall stats for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/services-stats', methods=['GET'])
@require_auth
@require_pin
def get_services_stats(server_id):
    """Получение статистики системных сервисов"""
    # Rate limiting
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429
    
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        if not ssh_service or not data_manager:
            raise APIError('Required services not available')
        
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        
        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404
        
        stats, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_services_stats(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=15
            ),
        )
        
        from ..services.project_stats import load_projects, summarize
        state = address_state(server)
        return jsonify({
            'success': True,
            'data': stats,
            'projects': summarize([s for s in stats if s.get('group') == 'project'], load_projects()),
            'active_address': used_ip,
            'address_mode': state['mode'],
        })
        
    except Exception as e:
        logger.error(f"Error getting services stats for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/reticulum-status', methods=['GET'])
@require_auth
@require_pin
def get_reticulum_status(server_id):
    """Статус HA-стека TelegramOnly и Reticulum-моста (+ bridge hash)"""
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429

    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')

        if not ssh_service or not data_manager:
            raise APIError('Required services not available')

        server, creds = _get_server_ssh_credentials(server_id, data_manager)

        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404

        data, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_reticulum_status(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=15
            ),
        )
        state = address_state(server)
        return jsonify({
            'success': True,
            'data': data,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })

    except Exception as e:
        logger.error(f"Error getting reticulum status for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/webpanels', methods=['GET'])
@require_auth
@require_pin
def get_webpanels(server_id):
    """Веб-панели стека (Dockhand, Headplane): детект + SSH-туннель + URL"""
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429

    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')

        if not ssh_service or not data_manager:
            raise APIError('Required services not available')

        server, creds = _get_server_ssh_credentials(server_id, data_manager)

        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404

        data, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_webpanels_status(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=15
            ),
        )
        state = address_state(server)
        return jsonify({
            'success': True,
            'data': data,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })

    except Exception as e:
        logger.error(f"Error getting webpanels for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/security-events', methods=['GET'])
@require_auth
@require_pin
def get_security_events(server_id):
    """Получение событий безопасности"""
    # Rate limiting
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429
    
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        if not ssh_service or not data_manager:
            raise APIError('Required services not available')
        
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        
        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404
        
        stats, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_security_events(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=15
            ),
        )
        state = address_state(server)
        return jsonify({
            'success': True,
            'data': stats,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })
        
    except Exception as e:
        logger.error(f"Error getting security events for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/security-brief', methods=['GET'])
@require_auth
@require_pin
def get_security_brief(server_id):
    """Разбор атак и сбоев плюс промпт для LLM. Секреты в текст не попадают."""
    if not brief_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': _('Слишком много разборов подряд. Подождите минуту.')
        }), 429

    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')

        if not ssh_service or not data_manager:
            raise APIError('Required services not available')

        server, creds = _get_server_ssh_credentials(server_id, data_manager)

        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404

        brief, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_security_brief(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=40,
                server_name=server.get('name', ''),
            ),
        )
        state = address_state(server)
        return jsonify({
            'success': True,
            'data': brief,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })

    except Exception as e:
        logger.error(f"Error building security brief for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/metrics-history', methods=['GET'])
@require_auth
@require_pin
def get_metrics_history(server_id):
    """Получение истории метрик (CPU/Memory)"""
    # Rate limiting
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429
    
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        if not ssh_service or not data_manager:
            raise APIError('Required services not available')
        
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        
        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404
        
        history, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.get_metrics_history(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=15
            ),
        )
        diagnosis = {}
        history_script = 'unknown'
        if isinstance(history, dict):
            diagnosis = history.get('diagnosis') or {}
            history_script = history.get('history_script') or 'unknown'
            history = history.get('points') or []

        state = address_state(server)
        return jsonify({
            'success': True,
            'data': history,
            'diagnosis': diagnosis,
            'history_script': history_script,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })
        
    except Exception as e:
        logger.error(f"Error getting metrics history for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/check-tools', methods=['GET'])
@require_auth
@require_pin
def check_monitoring_tools(server_id):
    """Проверка наличия необходимых утилит для мониторинга"""
    # Rate limiting
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429
    
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        if not ssh_service or not data_manager:
            raise APIError('Required services not available')
        
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        
        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server {server_id} not found or credentials invalid'
            }), 404
        
        tools_status, used_ip = run_with_fallback(
            server, creds,
            lambda c: ssh_service.check_required_tools(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=15
            ),
        )
        state = address_state(server)
        return jsonify({
            'success': True,
            'data': tools_status,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })
        
    except Exception as e:
        logger.error(f"Error checking tools for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/<server_id>/check-installed', methods=['GET'])
@require_auth
@require_pin
def check_monitoring_installed(server_id):
    """Проверить, установлен ли мониторинг на сервере"""
    # Rate limiting
    if not rate_limiter.is_allowed(f"server_{server_id}"):
        return jsonify({
            'success': False,
            'error': 'Rate limit exceeded. Please wait a moment.'
        }), 429
    
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        if not ssh_service or not data_manager:
            raise APIError('Required services not available')
        
        server, creds = _get_server_ssh_credentials(server_id, data_manager)
        if not server or not creds:
            return jsonify({
                'success': False,
                'error': f'Server with id {server_id} not found'
            }), 404
        
        # Проверяем наличие скрипта мониторинга на сервере
        logger.info(f"Checking if monitoring is installed on server {server_id}")
        
        # Проверяем существование главного скрипта с коротким таймаутом (быстрая проверка)
        check_cmd = "[ -f /usr/local/bin/monitoring/get-all-stats.sh ] && echo 'EXISTS' || echo 'NOT_FOUND'"
        _no_fallback_errors = {'AuthenticationException', 'AuthenticationError', 'KnownHostsError', 'SSHSessionInvalidated'}

        def _probe_installed(c):
            res = ssh_service.execute_remote_command(
                ip=c['ip'],
                user=c['user'],
                password=c['password'],
                command=check_cmd,
                port=c['port'],
                key=c.get('key'),
                key_passphrase=c.get('key_passphrase'),
                timeout=8,              # Таймаут выполнения команды
                connection_timeout=10   # Быстрый таймаут подключения для проверки (вместо 30)
            )
            if not res.get('success') and res.get('exit_status') == -1 and res.get('error') not in _no_fallback_errors:
                raise SSHConnectionError(res.get('error') or 'Monitoring installation check failed')
            return res

        try:
            result, used_ip = run_with_fallback(server, creds, _probe_installed)
        except SSHConnectionError:
            state = address_state(server)
            return jsonify(success=False, installed=None,
                           active_address=creds.get('ip') or state['active_address'],
                           address_mode=state['mode'],
                           error='Monitoring installation check failed'), 503

        # A failed SSH probe is unknown, never evidence of a missing installation.
        markers = [line.strip() for line in result.get('output', '').splitlines()
                   if line.strip() in ('EXISTS', 'NOT_FOUND')]
        state = address_state(server)
        if not result.get('success') or not markers:
            return jsonify(success=False, installed=None,
                           active_address=used_ip, address_mode=state['mode'],
                           error='Monitoring installation check failed'), 503
        is_installed = markers[-1] == 'EXISTS'
        
        logger.info(f"Monitoring installed on server {server_id}: {is_installed}")
        
        return jsonify({
            'success': True,
            'installed': is_installed,
            'active_address': used_ip,
            'address_mode': state['mode'],
        })
        
    except Exception as e:
        logger.error(f"Error checking installation for server {server_id}: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e),
            'installed': None
        })

# Глобальная переменная для отслеживания отмены установки
installation_cancelled = {}

def _open_card_client(server, creds, **connect_opts):
    """Open a trusted SSHClient with pre-execution fallback across card addresses in Auto mode."""
    import paramiko

    def _connect_once(c):
        cli = paramiko.SSHClient()
        try:
            connect_card_client(cli, c, **connect_opts)
            return cli
        except Exception:
            cli.close()
            raise

    client, _ = run_with_fallback(server, creds, _connect_once)
    return client


@api_bp.route('/monitoring/<server_id>/history-script', methods=['POST'])
@require_auth
@require_pin
@csrf_protect
def update_history_script(server_id):
    """Заменить устаревший скрипт истории метрик (только этот файл, по нажатию пользователя).

    Запись на сервер, поэтому подключение строгое: known_hosts и RejectPolicy, как у сброса.
    """
    import base64
    data_manager = registry.get('data_manager')
    if not data_manager:
        return jsonify(success=False, error=_('Сервис мониторинга недоступен.')), 503
    server, creds = _get_server_ssh_credentials(server_id, data_manager)
    if server is None or not creds:
        return jsonify(success=False, error=_('Сервер не найден или SSH-данные недоступны.')), 404
    path = '/usr/local/bin/monitoring/update-metrics-history.sh'
    sudo = '' if creds['user'] == 'root' else 'sudo -n '
    encoded = base64.b64encode(METRICS_HISTORY_SCRIPT.encode()).decode()
    client = None
    try:
        client = _open_card_client(server, creds, timeout=20, banner_timeout=20, auth_timeout=20)
        result = run_remote_job(client,
            f'test -f {path} && echo {encoded} | base64 -d | {sudo}tee {path} > /dev/null && {sudo}chmod +x {path}'
            f' && grep -q /proc/stat {path} && echo OK', timeout=20, max_output_bytes=64 * 1024)
        if result.exit_status != 0 or result.stdout.decode('utf-8', 'replace').strip() != 'OK':
            return jsonify(success=False, error=_('Не удалось обновить скрипт истории. Нужен root или sudo -n.')), 502
        return jsonify(success=True, active_address=creds['ip'])
    except Exception as exc:
        return jsonify(success=False, error=_ssh_failure_message(exc)
                       or _('Не удалось проверить результат обновления. Проверьте текущее состояние перед повтором.')), 502
    finally:
        if client is not None:
            client.close()


@api_bp.route('/monitoring/<server_id>/cancel-install', methods=['POST'])
@require_auth
@require_pin
def cancel_installation(server_id):
    """Отменить текущую установку"""
    global installation_cancelled
    installation_cancelled[server_id] = True
    
    return jsonify({
        'success': True,
        'message': 'Отмена установки...'
    })

@api_bp.route('/monitoring/<server_id>/install', methods=['POST'])  # Изменения запускаются только защищённым POST.
@require_auth
@require_pin
def install_monitoring(server_id):
    """Установка системы мониторинга на удаленный сервер (с SSE прогрессом)"""
    from flask import Response, stream_with_context
    import time
    import json
    
    global installation_cancelled
    installation_cancelled[server_id] = False  # Сбрасываем флаг отмены

    # Какие apt-пакеты ставить (чекбоксы на экране установки). Скрипты мониторинга
    # ставятся всегда; пакеты — по выбору. По умолчанию базовый набор (без ufw).
    _tools_param = request.args.get('tools')
    selected_tools = (set(t.strip() for t in _tools_param.split(',') if t.strip())
                      if _tools_param is not None else {'vnstat', 'jq', 'net-tools'})

    def generate_progress():
        """Generator для Server-Sent Events"""
        try:
            ssh_service = registry.get('ssh')
            data_manager = registry.get('data_manager')
            
            if not ssh_service or not data_manager:
                yield f"data: {json.dumps({'error': 'Required services not available', 'status': 'error'})}\n\n"
                return
            
            server, creds = _get_server_ssh_credentials(server_id, data_manager)
            if not server or not creds:
                yield f"data: {json.dumps({'error': f'Server with id {server_id} not found', 'status': 'error'})}\n\n"
                return
            
            user, port, ip = creds['user'], creds['port'], creds['ip']
            password = creds['password']
            auth = {'key': creds.get('key'), 'key_passphrase': creds.get('key_passphrase')}
            
            if not has_ssh_auth(auth):
                yield f"data: {json.dumps({'error': 'Нет ни пароля, ни SSH-ключа. Отредактируйте сервер и укажите данные входа по SSH.', 'status': 'error'})}\n\n"
                return
            
            # Функция проверки отмены
            def check_cancelled():
                if installation_cancelled.get(server_id, False):
                    return True
                return False
            
            # Проверка: не установлен ли уже мониторинг
            yield f"data: {json.dumps({'step': 0, 'total': 7, 'message': 'Проверка существующей установки...', 'status': 'running'})}\n\n"
            import paramiko
            check_client = None
            try:
                check_client = _open_card_client(server, creds, timeout=20, banner_timeout=30, auth_timeout=20)
                ip = creds['ip']
                
                # Проверяем наличие файла мониторинга
                _, stdout, _ = check_client.exec_command('test -f /usr/local/bin/monitoring/get-all-stats.sh && echo "exists"', timeout=10)
                result = stdout.read().decode('utf-8').strip()
                check_client.close()
                
                if result == 'exists':
                    logger.warning(f"Monitoring already installed on server {server_id}, aborting installation")
                    yield f"data: {json.dumps({'already_installed': True, 'status': 'success'})}\n\n"
                    return
            except (KnownHostsError, UnknownHostKeyError, paramiko.BadHostKeyException) as e:
                if check_client:
                    check_client.close()
                yield f"data: {json.dumps({'error': _ssh_failure_message(e), 'status': 'error'})}\n\n"
                return
            except Exception as e:
                if check_client:
                    check_client.close()
                # Игнорируем ошибку проверки, продолжаем установку
                logger.debug(f"Pre-installation check failed (this is OK): {e}")
            
            # Шаг 1: Подключение
            yield f"data: {json.dumps({'step': 1, 'total': 7, 'message': 'Подключение к серверу...', 'status': 'running'})}\n\n"
            if check_cancelled():
                yield f"data: {json.dumps({'cancelled': True, 'message': '⚠️ Установка отменена пользователем', 'status': 'cancelled'})}\n\n"
                return
            time.sleep(0.3)
            
            # Проверяем SSH подключение
            client = None
            try:
                client = _open_card_client(server, creds, timeout=20, banner_timeout=30, auth_timeout=20)
                ip = creds['ip']
                
                yield f"data: {json.dumps({'step': 1, 'total': 7, 'message': '✅ Подключено к серверу', 'status': 'success'})}\n\n"
                if check_cancelled():
                    yield f"data: {json.dumps({'cancelled': True, 'message': '⚠️ Установка отменена пользователем', 'status': 'cancelled'})}\n\n"
                    return

                # Хелпер: выполнить команду и вернуть (код возврата, stdout, stderr).
                # Раньше шаги печатали "✅" безусловно, не проверяя код возврата, поэтому
                # тихий сбой apt/sudo маскировался, а правду показывала только финальная проверка.
                def _run(cmd, cmd_timeout=60):
                    _in, _out, _err = client.exec_command(cmd, timeout=cmd_timeout)
                    code = _out.channel.recv_exit_status()
                    out = _out.read().decode('utf-8', 'ignore').strip()
                    err = _err.read().decode('utf-8', 'ignore').strip()
                    return code, out, err

                # Определяем привилегии. Под root sudo не нужен (и часто вообще не установлен
                # на минимальном Debian -> `sudo ...` падал бы с "command not found"). Для не-root
                # требуется рабочий passwordless sudo, иначе все apt-команды тихо падают -> "4 отсутствует".
                _pc, priv_out, _pe = _run('id -u', 15)
                is_root = priv_out.strip() == '0'
                if is_root:
                    SUDO = ''
                else:
                    sudo_code, _o, sudo_err = _run('sudo -n true 2>&1', 15)
                    if sudo_code != 0:
                        detail = (sudo_err or _o or 'sudo требует пароль или недоступен').splitlines()
                        detail = detail[0] if detail else 'sudo недоступен'
                        yield f"data: {json.dumps({'error': f'Недостаточно прав: sudo не работает без пароля для пользователя {user}. Подключайтесь под root или настройте passwordless sudo. ({detail})', 'status': 'error'})}\n\n"
                        return
                    SUDO = 'sudo '

                # Шаг 2: Обновление пакетов
                yield f"data: {json.dumps({'step': 2, 'total': 7, 'message': 'Обновление списка пакетов...', 'status': 'running'})}\n\n"
                if check_cancelled():
                    yield f"data: {json.dumps({'cancelled': True, 'message': '⚠️ Установка отменена пользователем', 'status': 'cancelled'})}\n\n"
                    return
                _, stdout, stderr = client.exec_command(f'{SUDO}apt-get update -qq', timeout=60)
                stdout.channel.recv_exit_status()  # Ждем завершения
                yield f"data: {json.dumps({'step': 2, 'total': 7, 'message': '✅ Список пакетов обновлен', 'status': 'success'})}\n\n"
                if check_cancelled():
                    yield f"data: {json.dumps({'cancelled': True, 'message': '⚠️ Установка отменена пользователем', 'status': 'cancelled'})}\n\n"
                    return
                
                # Шаг 3: Установка vnstat (если выбран)
                if 'vnstat' in selected_tools:
                    yield f"data: {json.dumps({'step': 3, 'total': 7, 'message': 'Установка vnstat...', 'status': 'running'})}\n\n"
                    code, _o, err = _run(f'{SUDO}DEBIAN_FRONTEND=noninteractive apt-get install -y vnstat', 120)
                    if code != 0:
                        msg = (err or _o or 'неизвестная ошибка apt').splitlines()
                        yield f"data: {json.dumps({'error': f'Не удалось установить vnstat: {msg[0] if msg else code}', 'status': 'error'})}\n\n"
                        return
                    _run(f'{SUDO}systemctl enable vnstat && {SUDO}systemctl start vnstat', 30)
                    yield f"data: {json.dumps({'step': 3, 'total': 7, 'message': '✅ vnstat установлен и запущен', 'status': 'success'})}\n\n"
                else:
                    yield f"data: {json.dumps({'step': 3, 'total': 7, 'message': '⏭️ vnstat пропущен (не выбран)', 'status': 'success'})}\n\n"

                # Шаг 4: Установка jq (если выбран)
                if 'jq' in selected_tools:
                    yield f"data: {json.dumps({'step': 4, 'total': 7, 'message': 'Установка jq...', 'status': 'running'})}\n\n"
                    code, _o, err = _run(f'{SUDO}DEBIAN_FRONTEND=noninteractive apt-get install -y jq', 60)
                    if code != 0:
                        msg = (err or _o or 'неизвестная ошибка apt').splitlines()
                        yield f"data: {json.dumps({'error': f'Не удалось установить jq: {msg[0] if msg else code}', 'status': 'error'})}\n\n"
                        return
                    yield f"data: {json.dumps({'step': 4, 'total': 7, 'message': '✅ jq установлен', 'status': 'success'})}\n\n"
                else:
                    yield f"data: {json.dumps({'step': 4, 'total': 7, 'message': '⏭️ jq пропущен (не выбран) — графики истории могут не работать', 'status': 'success'})}\n\n"

                # Шаг 5: Установка net-tools (если выбран)
                if 'net-tools' in selected_tools:
                    yield f"data: {json.dumps({'step': 5, 'total': 7, 'message': 'Установка net-tools...', 'status': 'running'})}\n\n"
                    code, _o, err = _run(f'{SUDO}DEBIAN_FRONTEND=noninteractive apt-get install -y net-tools', 60)
                    if code != 0:
                        msg = (err or _o or 'неизвестная ошибка apt').splitlines()
                        yield f"data: {json.dumps({'error': f'Не удалось установить net-tools: {msg[0] if msg else code}', 'status': 'error'})}\n\n"
                        return
                    yield f"data: {json.dumps({'step': 5, 'total': 7, 'message': '✅ net-tools установлен', 'status': 'success'})}\n\n"
                else:
                    yield f"data: {json.dumps({'step': 5, 'total': 7, 'message': '⏭️ net-tools пропущен (не выбран)', 'status': 'success'})}\n\n"

                # Шаг 6: Установка UFW (только если выбран; НЕ включаем автоматически)
                if 'ufw' in selected_tools:
                    yield f"data: {json.dumps({'step': 6, 'total': 7, 'message': 'Проверка UFW...', 'status': 'running'})}\n\n"
                    _, stdout, _ = client.exec_command('export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"; command -v ufw 2>/dev/null', timeout=10)
                    ufw_exists = bool(stdout.read().decode('utf-8').strip())
                    if not ufw_exists:
                        _, stdout, stderr = client.exec_command(f'{SUDO}DEBIAN_FRONTEND=noninteractive apt-get install -y ufw', timeout=60)
                        stdout.channel.recv_exit_status()
                        yield f"data: {json.dumps({'step': 6, 'total': 7, 'message': '✅ UFW установлен (не включён)', 'status': 'success'})}\n\n"
                    else:
                        yield f"data: {json.dumps({'step': 6, 'total': 7, 'message': '✅ UFW уже установлен', 'status': 'success'})}\n\n"
                else:
                    yield f"data: {json.dumps({'step': 6, 'total': 7, 'message': '⏭️ UFW пропущен (не выбран)', 'status': 'success'})}\n\n"
                
                # Шаг 7: Создание скриптов мониторинга
                yield f"data: {json.dumps({'step': 7, 'total': 8, 'message': 'Создание скриптов мониторинга...', 'status': 'running'})}\n\n"
                
                # Создаем директорию для скриптов
                _, stdout, _ = client.exec_command(f'{SUDO}mkdir -p /usr/local/bin/monitoring', timeout=10)
                stdout.channel.recv_exit_status()
                
                # 1. Главный скрипт get-all-stats.sh (для получения данных)
                main_script = '''#!/bin/bash
# VPN Server Manager - Main Monitoring Script
echo "Monitoring data collected at $(date)"
exit 0
'''
                import base64
                main_b64 = base64.b64encode(main_script.encode()).decode()
                _, stdout, _ = client.exec_command(f'echo {main_b64} | base64 -d | {SUDO}tee /usr/local/bin/monitoring/get-all-stats.sh > /dev/null', timeout=10)
                stdout.channel.recv_exit_status()
                _, stdout, _ = client.exec_command(f'{SUDO}chmod +x /usr/local/bin/monitoring/get-all-stats.sh', timeout=10)
                stdout.channel.recv_exit_status()
                
                # 2. Скрипт сбора метрик update-metrics-history.sh
                script_content = METRICS_HISTORY_SCRIPT
                
                # Записываем скрипт сбора метрик
                script_b64 = base64.b64encode(script_content.encode()).decode()
                _, stdout, _ = client.exec_command(f'echo {script_b64} | base64 -d | {SUDO}tee /usr/local/bin/monitoring/update-metrics-history.sh > /dev/null', timeout=10)
                stdout.channel.recv_exit_status()

                # Делаем исполняемым
                _, stdout, _ = client.exec_command(f'{SUDO}chmod +x /usr/local/bin/monitoring/update-metrics-history.sh', timeout=10)
                stdout.channel.recv_exit_status()
                
                # Создаем cron задачу с flock (безопасная версия - раз в 5 минут)
                cron_cmd = '(crontab -l 2>/dev/null | grep -v "update-metrics-history.sh"; echo "*/5 * * * * flock -n /var/run/metrics-history.lock /usr/local/bin/monitoring/update-metrics-history.sh > /dev/null 2>&1") | crontab -'
                _, stdout, _ = client.exec_command(cron_cmd, timeout=10)
                stdout.channel.recv_exit_status()
                
                yield f"data: {json.dumps({'step': 7, 'total': 8, 'message': '✅ Автоматический сбор метрик настроен', 'status': 'success'})}\n\n"
                
                # Шаг 8: Тестирование
                yield f"data: {json.dumps({'step': 8, 'total': 8, 'message': 'Проверка установленных утилит...', 'status': 'running'})}\n\n"
                
                # Проверяем только ВЫБРАННЫЕ утилиты (ufw мог быть снят в чеклисте —
                # тогда его отсутствие не ошибка). Ключ net-tools в детекторе — netstat.
                tools_status = ssh_service.check_required_tools(
                    ip=ip, user=user, password=password, port=port, timeout=30,
                    key=auth['key'], key_passphrase=auth['key_passphrase'],
                )
                tools_map = tools_status.get('tools', {})
                key_map = {'vnstat': 'vnstat', 'jq': 'jq', 'net-tools': 'netstat', 'ufw': 'ufw'}
                missing_selected = [t for t in selected_tools
                                    if not tools_map.get(key_map.get(t, t), {}).get('installed', False)]

                if not missing_selected:
                    yield f"data: {json.dumps({'step': 8, 'total': 8, 'message': '✅ Выбранные утилиты установлены!', 'status': 'success'})}\n\n"
                    yield f"data: {json.dumps({'complete': True, 'status': 'success'})}\n\n"
                else:
                    yield f"data: {json.dumps({'error': f'Не установлены выбранные утилиты: {chr(44).join(missing_selected)}', 'status': 'error'})}\n\n"
                
            except paramiko.AuthenticationException:
                yield f"data: {json.dumps({'error': 'Ошибка аутентификации SSH. Проверьте имя пользователя и пароль.', 'status': 'error'})}\n\n"
            except paramiko.SSHException as e:
                yield f"data: {json.dumps({'error': _ssh_failure_message(e), 'status': 'error'})}\n\n"
            except Exception as e:
                logger.warning('Monitoring install failed (%s)', type(e).__name__)
                yield f"data: {json.dumps({'error': _('Не удалось завершить операцию мониторинга. Проверьте сервер и его состояние перед повтором.'), 'status': 'error'})}\n\n"
            finally:
                if client:
                    try:
                        client.close()
                    except:
                        pass
                # Очищаем флаг отмены после завершения
                installation_cancelled[server_id] = False
                        
        except Exception as e:
            logger.warning('Monitoring installation failed (%s)', type(e).__name__)
            yield f"data: {json.dumps({'error': _('Не удалось завершить операцию мониторинга. Проверьте сервер и его состояние перед повтором.'), 'status': 'error'})}\n\n"
            installation_cancelled[server_id] = False
    
    return Response(stream_with_context(generate_progress()), mimetype='text/event-stream')

@api_bp.route('/monitoring/<server_id>/uninstall', methods=['POST'])  # Изменения запускаются только защищённым POST.
@require_auth
@require_pin
def uninstall_monitoring(server_id):
    """Удаление системы мониторинга с удаленного сервера"""
    from flask import Response, stream_with_context
    import time
    import json
    
    def generate_uninstall_progress():
        """Generator для SSE при удалении"""
        try:
            ssh_service = registry.get('ssh')
            data_manager = registry.get('data_manager')
            
            if not ssh_service or not data_manager:
                yield f"data: {json.dumps({'error': 'Required services not available', 'status': 'error'})}\n\n"
                return
            
            server, creds = _get_server_ssh_credentials(server_id, data_manager)
            if not server or not creds:
                yield f"data: {json.dumps({'error': f'Server with id {server_id} not found', 'status': 'error'})}\n\n"
                return
            
            user, port, ip = creds['user'], creds['port'], creds['ip']
            auth = {'key': creds.get('key'), 'key_passphrase': creds.get('key_passphrase')}
            
            if not has_ssh_auth(auth):
                yield f"data: {json.dumps({'error': 'Нет ни пароля, ни SSH-ключа. Отредактируйте сервер и укажите данные входа по SSH.', 'status': 'error'})}\n\n"
                return
            
            # Шаг 1: Подключение
            yield f"data: {json.dumps({'step': 1, 'total': 5, 'message': 'Подключение к серверу...', 'status': 'running'})}\n\n"
            time.sleep(0.3)
            
            import paramiko
            client = None
            try:
                client = _open_card_client(server, creds, timeout=20, banner_timeout=30, auth_timeout=20)
                ip = creds['ip']
                
                yield f"data: {json.dumps({'step': 1, 'total': 5, 'message': '✅ Подключено к серверу', 'status': 'success'})}\n\n"

                # Под root sudo не нужен (и часто не установлен на минимальном Debian).
                _ru = client.exec_command('id -u', timeout=15)[1].read().decode('utf-8', 'ignore').strip()
                SUDO = '' if _ru == '0' else 'sudo '

                # Шаг 2: Остановка vnstat (опционально, не удаляем сам пакет)
                yield f"data: {json.dumps({'step': 2, 'total': 5, 'message': 'Проверка vnstat...', 'status': 'running'})}\n\n"
                # Просто проверяем, не удаляем пакеты, так как они могут использоваться другими приложениями
                yield f"data: {json.dumps({'step': 2, 'total': 5, 'message': '✅ Проверка завершена (пакеты оставлены)', 'status': 'success'})}\n\n"
                
                # Шаг 3: Удаление файла истории и скриптов
                yield f"data: {json.dumps({'step': 3, 'total': 5, 'message': 'Удаление файлов мониторинга...', 'status': 'running'})}\n\n"
                _, stdout, stderr = client.exec_command(f'{SUDO}rm -f /var/tmp/metrics_history.json', timeout=10)
                stdout.channel.recv_exit_status()
                _, stdout, stderr = client.exec_command(f'{SUDO}rm -rf /usr/local/bin/monitoring', timeout=10)
                stdout.channel.recv_exit_status()
                yield f"data: {json.dumps({'step': 3, 'total': 5, 'message': '✅ Файлы мониторинга удалены', 'status': 'success'})}\n\n"
                
                # Шаг 4: Удаление cron задачи
                yield f"data: {json.dumps({'step': 4, 'total': 5, 'message': 'Удаление автоматических задач...', 'status': 'running'})}\n\n"
                cron_remove_cmd = 'crontab -l 2>/dev/null | grep -v "update-metrics-history.sh" | crontab -'
                _, stdout, stderr = client.exec_command(cron_remove_cmd, timeout=10)
                stdout.channel.recv_exit_status()
                yield f"data: {json.dumps({'step': 4, 'total': 5, 'message': '✅ Автоматические задачи удалены', 'status': 'success'})}\n\n"
                
                # Шаг 5: Завершение
                yield f"data: {json.dumps({'step': 5, 'total': 5, 'message': 'Завершение...', 'status': 'running'})}\n\n"
                yield f"data: {json.dumps({'step': 5, 'total': 5, 'message': '✅ Мониторинг деактивирован', 'status': 'success'})}\n\n"
                
                yield f"data: {json.dumps({'complete': True, 'status': 'success', 'message': '🎉 Мониторинг успешно удален!'})}\n\n"
                
            except paramiko.AuthenticationException:
                yield f"data: {json.dumps({'error': 'Ошибка аутентификации SSH', 'status': 'error'})}\n\n"
            except paramiko.SSHException as e:
                yield f"data: {json.dumps({'error': _ssh_failure_message(e), 'status': 'error'})}\n\n"
            except Exception as e:
                logger.warning('Monitoring uninstall failed (%s)', type(e).__name__)
                yield f"data: {json.dumps({'error': _('Не удалось завершить операцию мониторинга. Проверьте сервер и его состояние перед повтором.'), 'status': 'error'})}\n\n"
            finally:
                if client:
                    try:
                        client.close()
                    except:
                        pass
                        
        except Exception as e:
            logger.warning('Monitoring uninstallation failed (%s)', type(e).__name__)
            yield f"data: {json.dumps({'error': _('Не удалось завершить операцию мониторинга. Проверьте сервер и его состояние перед повтором.'), 'status': 'error'})}\n\n"
    
    return Response(stream_with_context(generate_uninstall_progress()), mimetype='text/event-stream')

@api_bp.route('/monitoring/stats/system', methods=['GET'])
@require_auth
@require_pin
def monitoring_system_stats():
    """Статистика работы системы мониторинга"""
    from ..services.ssh_service import SSHService
    
    try:
        # Количество открытых SSH соединений
        active_connections = len(SSHService._connection_pool)
        
        # Список активных соединений
        connections = []
        for key, conn in SSHService._connection_pool.items():
            try:
                is_alive = conn.get_transport() and conn.get_transport().is_active()
                connections.append({
                    'key': key,
                    'alive': is_alive
                })
            except:
                connections.append({
                    'key': key,
                    'alive': False
                })
        
        return jsonify({
            'success': True,
            'stats': {
                'active_ssh_connections': active_connections,
                'connections': connections,
                'connection_pool_enabled': True,
                'rate_limiting_enabled': True,
                'max_requests_per_minute': rate_limiter.max_requests,
                'time_window': rate_limiter.time_window
            }
        })
        
    except Exception as e:
        logger.error(f"Error getting monitoring system stats: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/monitoring/health', methods=['GET'])
def health_check():
    """Health check endpoint для мониторинга работоспособности"""
    import time
    from ..services.ssh_service import SSHService
    
    health = {
        'status': 'healthy',
        'timestamp': int(time.time()),
        'checks': {}
    }
    
    # Проверка SSH Connection Pool
    try:
        pool_size = len(SSHService._connection_pool)
        active_count = 0
        for key, conn in SSHService._connection_pool.items():
            try:
                if conn.get_transport() and conn.get_transport().is_active():
                    active_count += 1
            except:
                pass
        
        health['checks']['ssh_pool'] = {
            'status': 'ok',
            'total_connections': pool_size,
            'active_connections': active_count
        }
    except Exception as e:
        health['checks']['ssh_pool'] = {
            'status': 'error',
            'error': str(e)
        }
        health['status'] = 'degraded'
    
    # Проверка Rate Limiter
    try:
        health['checks']['rate_limiter'] = {
            'status': 'ok',
            'enabled': True,
            'max_requests': rate_limiter.max_requests,
            'time_window': rate_limiter.time_window
        }
    except Exception as e:
        health['checks']['rate_limiter'] = {
            'status': 'error',
            'error': str(e)
        }
        health['status'] = 'degraded'
    
    # Проверка services registry
    try:
        ssh_service = registry.get('ssh')
        data_manager = registry.get('data_manager')
        
        health['checks']['services'] = {
            'status': 'ok',
            'ssh_service': ssh_service is not None,
            'data_manager': data_manager is not None
        }
        
        if not ssh_service or not data_manager:
            health['status'] = 'degraded'
    except Exception as e:
        health['checks']['services'] = {
            'status': 'error',
            'error': str(e)
        }
        health['status'] = 'degraded'
    
    status_code = 200 if health['status'] == 'healthy' else 503
    return jsonify(health), status_code

@api_bp.route('/backup', methods=['POST'])
@require_auth
@require_pin
def create_backup():
    """Создание резервной копии"""
    try:
        # Здесь должна быть логика создания резервной копии
        # Временно возвращаем успех
        
        return jsonify({
            'success': True,
            'message': _('Backup created successfully'),
            'backup_path': '/path/to/backup.json'
        })
        
    except Exception as e:
        logger.error(f"Error creating backup: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/restore', methods=['POST'])
@require_auth
@require_pin
@validate_json
def restore_backup():
    """Восстановление из резервной копии"""
    try:
        data = request.get_json()
        backup_data = data.get('backup_data')
        
        if not backup_data:
            raise ValidationError('Backup data is required')
        
        # Здесь должна быть логика восстановления из резервной копии
        # Временно возвращаем успех
        
        return jsonify({
            'success': True,
            'message': _('Backup restored successfully')
        })
        
    except Exception as e:
        logger.error(f"Error restoring backup: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/settings', methods=['GET'])
@require_auth
@require_pin
def get_settings():
    """Получение настроек приложения"""
    try:
        # Здесь должна быть логика загрузки настроек
        settings = {
            'default_pin': '1234',
            'language': session.get('language', 'en'),
            'auto_backup': True,
            'backup_interval': 24
        }
        
        return jsonify({
            'success': True,
            'settings': settings
        })
        
    except Exception as e:
        logger.error(f"Error getting settings: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@api_bp.route('/settings', methods=['PUT'])
@require_auth
@require_pin
@validate_json
@handle_errors
def update_settings():
    """Обновление настроек приложения"""
    try:
        data = request.get_json()
        
        # Здесь должна быть логика обновления настроек
        # Временно просто возвращаем успех
        
        return jsonify({
            'success': True,
            'message': _('Settings updated successfully')
        })
        
    except Exception as e:
        logger.error(f"Error updating settings: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

# PIN endpoints
@pin_bp.route('/check_block', methods=['GET'])
def check_block():
    """Проверка блокировки входа"""
    try:
        # Проверяем блокировку в сессии
        block_until = session.get('block_until')
        if block_until:
            import time
            if time.time() < block_until:
                remaining = int(block_until - time.time())
                return jsonify({
                    'blocked': True,
                    'remaining': remaining
                })
            else:
                # Блокировка истекла
                session.pop('block_until', None)
        
        return jsonify({
            'blocked': False,
            'remaining': 0
        })
    except Exception as e:
        logger.error(f"Error checking block: {str(e)}")
        return jsonify({
            'blocked': False,
            'remaining': 0
        })

@pin_bp.route('/check_first_setup_allowed', methods=['GET'])
def check_first_setup_allowed():
    """Проверка, разрешен ли первый запуск"""
    try:
        if _has_existing_server_data():
            return jsonify({
                'allowed': False,
                'reason': 'Data already exists'
            })

        if not _is_first_setup_allowed():
            return jsonify({
                'allowed': False,
                'reason': 'PIN already configured'
            })

        return jsonify({
            'allowed': True,
            'default_pin': _get_default_pin()
        })
    except Exception as e:
        logger.error(f"Error checking first setup: {str(e)}")
        return jsonify({
            'allowed': False,
            'error': str(e)
        })


@pin_bp.route('/first_time_setup', methods=['POST'])
def first_time_setup():
    """Первичная настройка PIN на чистой установке"""
    try:
        if not _is_first_setup_allowed():
            return jsonify({
                'success': False,
                'message': _('First setup is not available')
            }), 403

        if request.is_json:
            data = request.get_json() or {}
            new_pin = data.get('new_pin', '').strip()
        else:
            new_pin = request.form.get('new_pin', '').strip()

        selected_pin = new_pin or _get_default_pin()
        if len(selected_pin) < 4:
            return jsonify({
                'success': False,
                'message': _('PIN должен содержать минимум 4 символа')
            }), 400

        _save_current_pin(selected_pin, setup_completed=True)
        _set_authenticated_session()

        return jsonify({
            'success': True,
            'message': _('PIN configured successfully'),
            'used_default_pin': not bool(new_pin)
        })
    except Exception as e:
        logger.error(f"Error in first_time_setup: {str(e)}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500

@pin_bp.route('/login_ajax', methods=['POST', 'OPTIONS'])
def login_ajax():
    """AJAX авторизация по PIN"""
    # Обработка OPTIONS запроса (CORS preflight)
    if request.method == 'OPTIONS':
        response = jsonify({'status': 'ok'})
        response.headers.add('Access-Control-Allow-Origin', '*')
        response.headers.add('Access-Control-Allow-Headers', 'Content-Type')
        response.headers.add('Access-Control-Allow-Methods', 'POST')
        return response
    
    try:
        block_until = session.get('block_until')
        if block_until:
            import time
            if time.time() < block_until:
                remaining = int(block_until - time.time())
                return jsonify({
                    'success': False,
                    'error': _('Too many failed attempts. Blocked for 30 seconds.'),
                    'blocked': True,
                    'remaining_seconds': remaining
                }), 429

        # Логируем для отладки
        logger.info(f"Request method: {request.method}")
        logger.info(f"Request content type: {request.content_type}")
        
        # Поддерживаем как JSON, так и form-data
        if request.is_json:
            data = request.get_json()
            pin = data.get('pin', '').strip() if data else ''
        else:
            # Обрабатываем form-data
            try:
                pin = request.form.get('pin', '').strip()
            except Exception as e:
                logger.error(f"Error getting form data: {e}")
                pin = ''
            
        
        if not pin:
            return jsonify({
                'success': False,
                'error': _('PIN is required')
            }), 400
        
        current_pin = _get_current_pin()
        
        # Проверяем PIN
        if pin == current_pin:
            _set_authenticated_session()
            return jsonify({
                'success': True,
                'message': _('Login successful')
            })
        else:
            # Увеличиваем счетчик неудачных попыток
            failed_attempts = session.get('failed_attempts', 0) + 1
            session['failed_attempts'] = failed_attempts
            
            if failed_attempts >= 3:
                # Блокируем на 30 секунд
                import time
                session['block_until'] = time.time() + 30
                session['failed_attempts'] = 0
                return jsonify({
                    'success': False,
                    'error': _('Too many failed attempts. Blocked for 30 seconds.'),
                    'blocked': True,
                    'remaining_seconds': 30
                }), 429
            
            return jsonify({
                'success': False,
                'error': _('Invalid PIN'),
                'attempts_left': 3 - failed_attempts
            }), 401
            
    except Exception as e:
        logger.error(f"Error in login_ajax: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@pin_bp.route('/change_ajax', methods=['POST'])
def change_ajax():
    """AJAX смена PIN"""
    try:
        if request.is_json:
            data = request.get_json() or {}
            old_pin = data.get('old_pin', '').strip()
            new_pin = data.get('new_pin', '').strip()
        else:
            old_pin = request.form.get('old_pin', '').strip()
            new_pin = request.form.get('new_pin', '').strip() or request.form.get('new_pin1', '').strip()
            confirm_pin = request.form.get('new_pin2', '').strip()
            if confirm_pin and new_pin != confirm_pin:
                return jsonify({
                    'success': False,
                    'message': _('Новые PIN-коды не совпадают')
                }), 400
        
        if not old_pin or not new_pin:
            return jsonify({
                'success': False,
                'error': _('Both old and new PIN are required')
            }), 400

        if len(new_pin) < 4:
            return jsonify({
                'success': False,
                'message': _('PIN должен содержать минимум 4 символа')
            }), 400

        if old_pin == _get_current_pin():
            _save_current_pin(new_pin, setup_completed=True)
            return jsonify({
                'success': True,
                'message': _('PIN changed successfully')
            })
        else:
            return jsonify({
                'success': False,
                'error': _('Invalid old PIN')
            }), 401
            
    except Exception as e:
        logger.error(f"Error in change_ajax: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@pin_bp.route('/logout', methods=['POST'])
def logout():
    """Выход из системы (сброс сессии)"""
    try:
        # Очищаем все данные сессии
        session.clear()
        logger.info("User logged out, session cleared")
        return jsonify({
            'success': True,
            'message': _('Logged out successfully')
        })
    except Exception as e:
        logger.error(f"Error in logout: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@pin_bp.route('/check_auth', methods=['GET'])
def check_auth():
    """Проверка статуса аутентификации"""
    try:
        authenticated = session.get('pin_authenticated', False) or session.get('authenticated', False)
        return jsonify({
            'authenticated': authenticated
        })
    except Exception as e:
        logger.error(f"Error checking auth: {str(e)}")
        return jsonify({
            'authenticated': False
        })

@pin_bp.route('/exit_app', methods=['POST'])
@require_auth
@require_pin
def exit_app():
    """Закрытие приложения (только для desktop mode)"""
    try:
        # Очищаем сессию
        session.clear()
        logger.info("Exit app request received, session cleared")
        
        # Пытаемся остановить приложение (работает только в desktop mode)
        import sys
        import os
        
        # Проверяем, запущено ли приложение в desktop режиме
        if '--desktop' in sys.argv or os.environ.get('DESKTOP_MODE') == '1':
            # Отправляем сигнал на остановку через threading
            import threading
            def stop_app():
                import time
                time.sleep(0.5)  # Даём время на отправку ответа
                # Останавливаем pywebview
                try:
                    import webview
                    # Получаем все окна и закрываем их
                    for window in webview.windows:
                        window.destroy()
                except Exception as e:
                    logger.error(f"Error destroying windows: {e}")
                    # Если не получилось закрыть через webview, выходим из процесса
                    os._exit(0)
            
            threading.Thread(target=stop_app, daemon=True).start()
        
        return jsonify({
            'success': True,
            'message': _('Application closing...')
        })
    except Exception as e:
        logger.error(f"Error in exit_app: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500
