import os
import sys
import json
import logging
from logging.handlers import RotatingFileHandler
from flask import Flask, request
from flask_babel import Babel
from .config import config_by_name
from .exceptions import AppException
from .services import registry
from .services.ssh_service import SSHService
from .services.crypto_service import CryptoService
from .services.api_service import APIService
from .services.data_manager_service import DataManagerService

def get_translations_path() -> str:
    """Возвращает путь к каталогу переводов с учётом упакованного приложения (PyInstaller)."""
    try:
        is_frozen = getattr(sys, 'frozen', False)
        if is_frozen:
            base_path = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
            candidates = [os.path.join(base_path, 'translations')]
        else:
            base_dir = os.path.dirname(__file__)
            candidates = [
                os.path.join(base_dir, '..', 'translations'),
                'translations',
            ]
        for candidate in candidates:
            if os.path.isdir(candidate):
                return candidate
    except Exception:
        pass
    # Фолбэк — относительный путь; Flask-Babel поддерживает одиночный путь
    return 'translations'

def compile_translations(translations_dir: str) -> None:
    """Компилирует .po → .mo, если .mo отсутствует или устарел.

    Без .mo flask_babel отдаёт исходные (русские) строки, и переключение языков
    «не работает». .mo лежат в .gitignore (артефакты сборки), поэтому в свежем
    клоне их нет — компилируем при старте, чтобы не требовать ручного
    `pybabel compile`. В упакованном (frozen) режиме каталог может быть только
    для чтения — тогда тихо пропускаем (ошибки проглатываются).
    """
    try:
        from babel.messages.pofile import read_po
        from babel.messages.mofile import write_mo
    except Exception:
        return
    if not os.path.isdir(translations_dir):
        return
    for lang in os.listdir(translations_dir):
        lc_dir = os.path.join(translations_dir, lang, 'LC_MESSAGES')
        po_path = os.path.join(lc_dir, 'messages.po')
        mo_path = os.path.join(lc_dir, 'messages.mo')
        if not os.path.isfile(po_path):
            continue
        try:
            if os.path.isfile(mo_path) and os.path.getmtime(mo_path) >= os.path.getmtime(po_path):
                continue  # .mo уже свежий
            with open(po_path, 'rb') as f:
                catalog = read_po(f)
            with open(mo_path, 'wb') as f:
                write_mo(f, catalog)
        except Exception:
            continue

def get_locale():
    """Определяет язык для текущего запроса."""
    from flask import session, current_app
    from .services.ui_preferences import load_ui_preferences, save_ui_preferences

    supported = list(current_app.config.get('BABEL_SUPPORTED_LOCALES') or ['ru', 'en', 'zh'])
    default = current_app.config.get('BABEL_DEFAULT_LOCALE') or 'en'
    if default not in supported:
        default = 'en'

    lang = request.args.get('lang')
    if lang in supported:
        session['language'] = lang
        session.permanent = True
        save_ui_preferences(current_app, language=lang)
        return lang

    stored = session.get('language')
    if stored in supported:
        return stored

    prefs = load_ui_preferences(current_app)
    preferred = prefs.get('language')
    if preferred in supported:
        session['language'] = preferred
        session.permanent = True
        session.modified = True
        return preferred

    session['language'] = default
    session.permanent = True
    session.modified = True
    return default

def setup_logging(app):
    """Настройка логирования"""
    if not app.debug and not app.testing:
        # Создаем директорию для логов если её нет
        log_dir = os.path.dirname(app.config['LOG_FILE'])
        if not os.path.exists(log_dir):
            os.makedirs(log_dir)
        
        file_handler = RotatingFileHandler(
            app.config['LOG_FILE'],
            maxBytes=10240000,  # 10MB
            backupCount=10
        )
        file_handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s: %(message)s '
            '[in %(pathname)s:%(lineno)d]'
        ))
        file_handler.setLevel(getattr(logging, app.config['LOG_LEVEL']))
        app.logger.addHandler(file_handler)
        app.logger.setLevel(getattr(logging, app.config['LOG_LEVEL']))
        app.logger.info('Application startup')

def register_error_handlers(app):
    """Регистрация обработчиков ошибок"""
    @app.errorhandler(AppException)
    def handle_app_exception(error):
        response = {
            'error': error.__class__.__name__,
            'message': str(error)
        }
        if request.is_json:
            return response, error.status_code
        else:
            from flask import flash, redirect, url_for
            flash(str(error), 'error')
            return redirect(url_for('main.index'))
    
    @app.errorhandler(404)
    def handle_not_found(error):
        if request.is_json:
            return {'error': 'Not found'}, 404
        else:
            from flask import render_template
            return render_template('404.html'), 404
    
    @app.errorhandler(500)
    def handle_internal_error(error):
        app.logger.error(f'Internal error: {str(error)}')
        if request.is_json:
            return {'error': 'Internal server error'}, 500
        else:
            from flask import render_template
            return render_template('500.html'), 500


def _load_json_if_exists(path):
    if not path or not os.path.exists(path):
        return None

    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def _get_release_config_candidates(base_path):
    if not base_path:
        return []

    return [
        os.path.join(base_path, 'config', 'config.json.template'),
        os.path.join(base_path, 'config.json'),
    ]

def manage_user_config(app):
    """
    Управляет конфигурационным файлом пользователя (config.json) в APP_DATA_DIR.
    При первом запуске копирует config.json из бандла и удаляет active_data_file.
    """
    if not getattr(sys, 'frozen', False):
        return  # В режиме разработки ничего не делаем

    import json
    import shutil
    
    app_data_dir = app.config.get('APP_DATA_DIR')
    user_config_path = os.path.join(app_data_dir, 'config.json')

    if not os.path.exists(user_config_path):
        try:
            bundle_base_path = getattr(sys, '_MEIPASS', '.')
            for bundle_config_path in _get_release_config_candidates(bundle_base_path):
                if os.path.exists(bundle_config_path):
                    shutil.copy2(bundle_config_path, user_config_path)
                    app.logger.info(f"Copied config.json to {user_config_path}")

                    # Удаляем ключ active_data_file, чтобы заставить пользователя выбрать файл
                    with open(user_config_path, 'r+', encoding='utf-8') as f:
                        config = json.load(f)
                        if 'active_data_file' in config:
                            del config['active_data_file']
                            f.seek(0)
                            json.dump(config, f, indent=2, ensure_ascii=False)
                            f.truncate()
                            app.logger.info("Removed 'active_data_file' from user config on first run.")
                    break
        except Exception as e:
            app.logger.error(f"Failed to manage user config on first run: {e}")


def load_app_info(app):
    """Загрузка release-метаданных приложения с приоритетом релизного шаблона."""
    try:
        if getattr(sys, 'frozen', False):
            base_path = getattr(sys, '_MEIPASS', None)
        else:
            base_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        release_config = None
        for config_path in _get_release_config_candidates(base_path):
            release_config = _load_json_if_exists(config_path)
            if release_config is not None:
                app.logger.info(f"Loaded release metadata from {config_path}")
                break

        runtime_config_path = os.path.join(app.config.get('APP_DATA_DIR', '.'), 'config.json')
        runtime_config = _load_json_if_exists(runtime_config_path) or {}

        app_info = (release_config or {}).get('app_info') or {
            "version": app.config.get('APP_VERSION', '5.3.0'),
            "release_date": "19.12.2026",
            "last_updated": "2026-12-19",
            "developer": "Куреин М.Н."
        }
        app.config['app_info'] = app_info

        active_data_file = runtime_config.get('active_data_file')
        if not active_data_file and release_config:
            active_data_file = release_config.get('active_data_file')

        if active_data_file:
            app.config['active_data_file'] = active_data_file
            app.logger.info(f"Loaded active_data_file: {active_data_file}")
    except Exception as e:
        app.logger.warning(f"Could not load app_info: {e}")
        app.config['app_info'] = {
            "version": "5.3.0",
            "release_date": "19.12.2026",
            "last_updated": "2026-12-19",
            "developer": "Куреин М.Н."
        }

def register_services(app):
    """Регистрация сервисов в реестре"""
    import logging
    logger = logging.getLogger(__name__)
    
    registry.register('ssh', SSHService())
    registry.register('crypto', CryptoService())
    registry.register('api', APIService())
    
    # DataManagerService требует secret_key и app_data_dir
    secret_key = app.config.get('SECRET_KEY')
    app_data_dir = app.config.get('APP_DATA_DIR')
    
    logger.info(f"Attempting to register DataManagerService...")
    logger.info(f"  SECRET_KEY exists: {secret_key is not None}")
    logger.info(f"  SECRET_KEY length: {len(secret_key) if secret_key else 0}")
    logger.info(f"  APP_DATA_DIR: {app_data_dir}")
    
    # Проверяем, что ключ валидный для Fernet
    if secret_key and app_data_dir:
        try:
            from cryptography.fernet import Fernet
            # Проверяем формат ключа
            logger.info(f"  Validating Fernet key...")
            Fernet(secret_key.encode() if isinstance(secret_key, str) else secret_key)
            logger.info(f"  Fernet key is valid ✓")
            data_manager = DataManagerService(secret_key, app_data_dir)
            registry.register('data_manager', data_manager)
            logger.info(f"✅ DataManagerService registered successfully")
        except Exception as e:
            # Если ключ невалидный, логируем предупреждение но не падаем
            logger.error(f"❌ Cannot initialize DataManagerService: {e}")
            logger.error(f"   SECRET_KEY type: {type(secret_key)}")
    else:
        logger.error(f"❌ DataManagerService NOT registered: missing SECRET_KEY or APP_DATA_DIR")
        if not secret_key:
            logger.error(f"   SECRET_KEY is missing!")
        if not app_data_dir:
            logger.error(f"   APP_DATA_DIR is missing!")

def create_app(config_name='development'):
    """Application Factory"""
    # Определяем путь к корневой директории проекта
    import os
    current_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(current_dir)
    
    app = Flask(__name__, 
                template_folder=os.path.join(project_root, 'templates'),
                static_folder=os.path.join(project_root, 'static'))
    from .utils.credentials import encode_secret_attr
    app.jinja_env.filters['secret_attr'] = encode_secret_attr

    # Загрузка конфигурации
    app.config.from_object(config_by_name[config_name])
    app.config['IS_DESKTOP_APP'] = '--desktop' in sys.argv or os.environ.get('DESKTOP_MODE') == '1'

    
    # Настройка переводов
    app.config['BABEL_TRANSLATION_DIRECTORIES'] = get_translations_path()
    # Гарантируем наличие свежих .mo (иначе переключение языков не работает)
    compile_translations(app.config['BABEL_TRANSLATION_DIRECTORIES'])

    # Инициализация расширений
    babel = Babel(app, locale_selector=get_locale)
    
    # Настройка логирования
    setup_logging(app)
    
    # Read a coherent profile generation before exposing services to any request.
    from .services.profile_transaction import profile_lock, recover_profile, generation
    from dotenv import dotenv_values
    profile_dir = app.config['APP_DATA_DIR']
    with profile_lock(profile_dir, allow_pending=True):
        recovered = recover_profile(profile_dir)
        manage_user_config(app)
        if getattr(sys, 'frozen', False):
            from .services.private_catalog_seed import seed_private_catalogs
            try:
                seed_private_catalogs(app)
            except Exception as exc:
                app.logger.warning('Optional private catalog seed was not applied (%s)', type(exc).__name__)
        if recovered or generation(profile_dir):
            profile_key = dotenv_values(os.path.join(profile_dir, '.env')).get('SECRET_KEY')
            if not profile_key:
                from .services.vault_io import VaultError
                raise VaultError('Profile key is missing after rotation; startup stopped.')
            app.config['SECRET_KEY'] = profile_key
        load_app_info(app)
        register_services(app)
    
    from .services.http_security import install as install_http_security
    install_http_security(app)

    # Регистрация blueprints
    from .routes import main_bp, api_bp, pin_bp, vendor_bp
    app.register_blueprint(main_bp)
    from .routes.receipts import receipts_bp
    app.register_blueprint(receipts_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(pin_bp)
    app.register_blueprint(vendor_bp)
    from .routes.reset import reset_bp
    app.register_blueprint(reset_bp)
    from .routes.server_control import control_bp
    app.register_blueprint(control_bp)
    from .routes.net_tools import net_tools_bp
    app.register_blueprint(net_tools_bp)
    from .routes.dns_mail import dns_mail_bp
    app.register_blueprint(dns_mail_bp)
    from .routes.dns import dns_bp
    app.register_blueprint(dns_bp)
    
    # Обработчики ошибок
    register_error_handlers(app)
    
    # Настройка сессий
    # SESSION_COOKIE_SECURE должен быть False для локального HTTP-сервера
    app.config['SESSION_COOKIE_SECURE'] = False
    # Для pywebview на Windows нужно отключить HTTPONLY и SAMESITE
    app.config['SESSION_COOKIE_HTTPONLY'] = False  # pywebview требует доступ к cookies
    app.config['SESSION_COOKIE_SAMESITE'] = None  # Иначе не работает в desktop режиме
    # НЕ используем filesystem - сессии хранятся только в cookie и сбрасываются при закрытии
    # app.config['SESSION_TYPE'] = 'filesystem'  # Закомментировано: сохраняет сессии между запусками!
    app.config['PERMANENT_SESSION_LIFETIME'] = 3600  # 1 час (если session.permanent = True)
    
    # Уникальное имя cookie для изоляции сессий при параллельном запуске
    app.config['SESSION_COOKIE_NAME'] = 'vpn_manager_session_clean'
    
    # Настройка загрузки файлов
    app.config['MAX_CONTENT_LENGTH'] = app.config.get('MAX_CONTENT_LENGTH', 16 * 1024 * 1024)
    
    # Создаём необходимые директории - используем пути из конфига
    upload_dir = app.config.get('UPLOAD_FOLDER')
    data_dir = app.config.get('DATA_DIR')
    
    # Создаём директории, если указаны
    if upload_dir:
        os.makedirs(upload_dir, exist_ok=True)
    if data_dir:
        os.makedirs(data_dir, exist_ok=True)
    
    # Создаём директорию для логов (если не frozen)
    if not getattr(sys, 'frozen', False):
        os.makedirs('logs', exist_ok=True)
    
    
    # Окно «Боты» проверяет и этот компьютер (локально, без SSH) там, где есть /bin/sh и ps
    app.jinja_env.globals['bots_local_check'] = sys.platform in ('darwin', 'linux')

    # Контекстный процессор для app_info
    from .services.ssh_address import address_state, rewrite_url_host
    from .services.ssh_auth import terminal_command
    app.jinja_env.globals['ssh_terminal_command'] = terminal_command
    app.jinja_env.globals['server_address_state'] = address_state
    app.jinja_env.globals['rewrite_panel_url'] = rewrite_url_host

    @app.context_processor
    def inject_app_info():
        """Инжектирует информацию о приложении во все шаблоны."""
        from flask import request
        
        # Определяем адрес и порт сервера
        server_host = request.host.split(':')[0] if ':' in request.host else request.host
        server_port = request.host.split(':')[1] if ':' in request.host else '5000'
        server_url = f"http://{request.host}"
        
        from flask_babel import gettext as _
        from flask_babel import get_locale as babel_get_locale
        from .services.ui_preferences import (DEFAULT_ZOOM, ZOOM_STEPS, load_ui_features,
                                              load_ui_preferences, ui_features_configured)

        from .services.project_stats import ADGUARD, CHATMAIL, FILE_MANAGER, load_projects
        from .services.bot_stats import load_bots

        ui_prefs = load_ui_preferences(app)
        projects = load_projects(app)
        bots = load_bots(app)
        from .services.dns_mail_probe import ROLE_NAMES
        from .services.remote_derp import derp_display_name
        return {
            'app_info': app.config.get('app_info', {}),
            'file_manager_name': FILE_MANAGER['name'],
            'file_manager_hints': FILE_MANAGER['units'],
            'dns_name': ADGUARD['name'],
            'dns_hints': ADGUARD['units'],
            'chatmail_name': CHATMAIL['name'],
            'chatmail_hints': CHATMAIL['units'],
            'tracked_projects': list(dict.fromkeys(
                [project['name'] for project in projects] + list(ROLE_NAMES.values()) + [derp_display_name()])),
            'tracked_processes': list(dict.fromkeys(name for project in projects for name in project['processes'])),
            'developer_name': _('Куреин М.Н.'),
            'current_locale': str(babel_get_locale()),
            'ui_zoom': ui_prefs.get('zoom', DEFAULT_ZOOM),
            'ui_default_zoom': DEFAULT_ZOOM,
            'zoom_steps': list(ZOOM_STEPS),
            'ui_features': load_ui_features(app),
            'ui_features_configured': ui_features_configured(app),
            'tracked_bot_containers': any(bot['containers'] for bot in bots),
            'is_desktop_app': app.config.get('IS_DESKTOP_APP', False),
            'server_info': None if app.config.get('IS_DESKTOP_APP', False) else {
                'host': server_host,
                'port': server_port,
                'url': server_url
            }
        }
    
    # Jinja фильтр для форматирования даты
    @app.template_filter('format_datetime')
    def format_datetime_filter(iso_str):
        """Jinja фильтр для форматирования ISO-строки с датой и временем."""
        if not iso_str:
            return "N/A"
        try:
            import datetime
            dt = datetime.datetime.fromisoformat(iso_str)
            return dt.strftime('%Y-%m-%d %H:%M')
        except (ValueError, TypeError):
            return iso_str
    
    app.logger.info(f'Application created with config: {config_name}')
    return app
