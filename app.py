import json
import os
from datetime import datetime
from decimal import Decimal

from clock import utcnow
from flask import Flask, request, send_from_directory, url_for, jsonify, current_app, redirect, render_template
from flask_login import LoginManager, current_user
from flask_mail import Mail
from flask_wtf import CSRFProtect
from flask_socketio import join_room
from sqlalchemy import text
from werkzeug.middleware.proxy_fix import ProxyFix

from api.v1 import api_v1_bp
from api.v2 import api_v2_bp
from bootstrap import build_service_container
from config import config
from infrastructure import (
    configure_logging,
    init_sentry,
    register_error_handlers,
    register_request_hooks,
    register_sqlalchemy_observers,
)
from models import User, bcrypt, cache, celery, db, limiter, socketio
from utils import (
    address_query,
    apply_security_headers,
    map_embed_url,
    map_link_url,
    should_force_https,
)

try:
    from flask_jwt_extended import JWTManager
except ImportError:  # pragma: no cover
    class JWTManager:  # type: ignore
        def init_app(self, *args, **kwargs):
            return None

try:
    from flask_migrate import Migrate
except ImportError:  # pragma: no cover
    class Migrate:  # type: ignore
        def __init__(self, *args, **kwargs):
            pass

        def init_app(self, *args, **kwargs):
            return None

login_manager = LoginManager()
mail = Mail()
csrf = CSRFProtect()
migrate = Migrate()
jwt = JWTManager()
CREDENTIAL_REGISTRY_PATH = os.path.join(
    os.path.dirname(__file__), "output", "dev_credentials.json"
)
STARTUP_BANNER_CACHE = set()

PORTAL_PORTS = {
    "customer": 5000,
    "admin": 5001,
    "delivery": 5002,
    "audit": 5003,
    "branch": 5004,
    "staff": 5005,
}

LOCAL_PORTAL_URLS = {
    role: f"http://127.0.0.1:{port}" for role, port in PORTAL_PORTS.items()
}

DEMO_PORTAL_CREDENTIALS = {
    "customer": {
        "email": "customer@test.com",
        "password": "customer123",
        "label": "Customer Demo",
    },
    "admin": {
        "email": "admin@bakery.com",
        "password": "Admin@bakery",
        "label": "Admin Default",
    },
    "delivery": {
        "email": "delivery@bakery.com",
        "password": "delivery123",
        "label": "Delivery Default",
    },
    "audit": {
        "email": "auditor@bakery.com",
        "password": "Auditor123",
        "label": "Auditor Demo",
    },
    "branch": {
        "email": "branch.manager@bakery.com",
        "password": "Branch123",
        "label": "Branch Manager Demo",
    },
    "staff": {
        "email": "walkin.staff@bakery.com",
        "password": "Walkin123",
        "label": "Walk-in Staff Demo",
    },
}

ORDER_SCREEN_CREDENTIALS = {
    "email": "order@bakery.com",
    "password": "screen",
    "label": "Walk-in Order Screen",
}


@socketio.on("connect")
def handle_socket_connect():
    portal = (request.args.get("portal") or "customer").strip().lower()
    if portal in set(PORTAL_PORTS):
        join_room(portal)
    if portal == "customer" and current_user.is_authenticated:
        join_room(f"customer_{current_user.id}")
    if portal == "admin":
        join_room("kds")
    if portal == "delivery" and current_user.is_authenticated:
        from models import DeliveryAgent

        agent = DeliveryAgent.query.filter_by(user_id=current_user.id).first()
        if agent:
            join_room(f"delivery_{agent.id}")
    if portal == "branch" and current_user.is_authenticated:
        branch_id = getattr(current_user, "branch_id", None)
        if branch_id:
            join_room(f"branch_{branch_id}")
    if portal == "staff" and current_user.is_authenticated:
        join_room(f"staff_{current_user.id}")
    join_room("global")


def env_flag(name):
    value = os.environ.get(name)
    if value is None:
        return None
    return value.strip().lower() in {"1", "true", "yes", "on"}


def resolve_portal_role(portal_role=None):
    candidate = (portal_role or os.environ.get("PORTAL_ROLE") or "").strip().lower()
    if candidate in PORTAL_PORTS:
        return candidate
    return "customer"


def vercel_deployment_url():
    deployment_url = (os.environ.get("VERCEL_URL") or "").strip()
    if not deployment_url:
        return ""
    if not deployment_url.startswith(("http://", "https://")):
        deployment_url = f"https://{deployment_url}"
    return deployment_url.rstrip("/")


def render_deployment_url():
    deployment_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
    if not deployment_url:
        return ""
    if not deployment_url.startswith(("http://", "https://")):
        deployment_url = f"https://{deployment_url}"
    return deployment_url.rstrip("/")


def is_render_runtime():
    return bool(
        (os.environ.get("RENDER") or "").strip()
        or (os.environ.get("RENDER_SERVICE_ID") or "").strip()
        or render_deployment_url()
    )


def development_credentials_enabled(app=None):
    target_app = app or current_app
    if os.environ.get("PYTEST_CURRENT_TEST") or target_app.testing:
        return False
    if target_app.config.get("ENV") == "production" or is_render_runtime():
        return False
    return bool(
        target_app.config.get("SHOW_DEMO_ACCOUNTS", False)
        and target_app.config.get("DEVELOPMENT_CREDENTIALS_ENABLED", False)
    )


def configured_portal_url(role, config_name):
    env_key = f"{role.upper()}_PORTAL_URL"
    configured = (os.environ.get(env_key) or "").strip().rstrip("/")
    if configured:
        return configured
    if config_name == "production" and role == resolve_portal_role():
        deployment_url = render_deployment_url() or vercel_deployment_url()
        if deployment_url:
            return deployment_url
    if config_name == "production" and role == "customer":
        deployment_url = vercel_deployment_url()
        if deployment_url:
            return deployment_url
    if config_name != "production":
        return LOCAL_PORTAL_URLS[role]
    return ""


def _normalize_credential_entry(role, entry, default_source="default"):
    return {
        "role": role,
        "email": entry.get("email", ""),
        "password": entry.get("password", ""),
        "label": entry.get("label") or f"{role.title()} Account",
        "source": entry.get("source", default_source),
        "updated_at": entry.get("updated_at", ""),
    }


def _ensure_credential_registry_dir():
    os.makedirs(os.path.dirname(CREDENTIAL_REGISTRY_PATH), exist_ok=True)


def load_recorded_development_credentials():
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return {}

    _ensure_credential_registry_dir()
    if not os.path.exists(CREDENTIAL_REGISTRY_PATH):
        return {}

    try:
        with open(CREDENTIAL_REGISTRY_PATH, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}

    if not isinstance(payload, dict):
        return {}
    return payload


def save_recorded_development_credentials(payload):
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return

    _ensure_credential_registry_dir()
    with open(CREDENTIAL_REGISTRY_PATH, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)


def record_development_credential(role, email, password, label="", source="manual"):
    if not development_credentials_enabled():
        return

    email = (email or "").strip().lower()
    password = (password or "").strip()
    role = (role or "customer").strip().lower()
    if not email or not password or role not in PORTAL_PORTS:
        return

    registry = load_recorded_development_credentials()
    registry[email] = {
        "role": role,
        "email": email,
        "password": password,
        "label": label or f"{role.title()} Account",
        "source": source,
        "updated_at": utcnow().isoformat(timespec="seconds"),
    }
    save_recorded_development_credentials(registry)


def get_available_development_credentials():
    credentials = {
        entry["email"]: _normalize_credential_entry(role, entry)
        for role, entry in DEMO_PORTAL_CREDENTIALS.items()
    }

    for email, entry in load_recorded_development_credentials().items():
        role = (entry.get("role") or "customer").strip().lower()
        if role not in PORTAL_PORTS:
            role = "customer"
        credentials[email] = _normalize_credential_entry(
            role, entry, default_source="recorded"
        )

    return sorted(
        credentials.values(),
        key=lambda item: (
            (
                ["customer", "admin", "delivery", "audit", "branch", "staff"].index(item["role"])
                if item["role"] in set(PORTAL_PORTS)
                else 99
            ),
            item["email"],
        ),
    )


def print_development_startup_banner(app):
    if (
        not development_credentials_enabled(app)
        or os.environ.get("PORTAL_LAUNCHER_CHILD") == "1"
    ):
        return

    cache_key = (
        app.config.get("PORTAL_ROLE", "customer"),
        app.config.get("CUSTOMER_PORTAL_URL"),
        app.config.get("ADMIN_PORTAL_URL"),
        app.config.get("DELIVERY_PORTAL_URL"),
    )
    if cache_key in STARTUP_BANNER_CACHE:
        return

    STARTUP_BANNER_CACHE.add(cache_key)
    app.logger.info("SweetCrumbs local portals:")
    app.logger.info("  Customer: %s", app.config.get("CUSTOMER_PORTAL_URL"))
    app.logger.info("  Admin:    %s", app.config.get("ADMIN_PORTAL_URL"))
    app.logger.info("  Delivery: %s", app.config.get("DELIVERY_PORTAL_URL"))
    app.logger.info("Available login credentials:")
    for entry in get_available_development_credentials():
        app.logger.info(
            "  [%s] %s / %s%s",
            entry["role"].upper().ljust(8),
            entry["email"],
            entry["password"],
            f"  ({entry['label']})" if entry["label"] else "",
        )
    app.logger.info(
        "New customer signups and delivery password resets are also recorded here during development.",
    )


def configure_app(app, config_name="default", portal_role=None):
    config_name = (config_name or "default").strip().lower() or "default"
    if config_name not in config:
        config_name = "default"

    app.config.from_object(config[config_name])
    show_demo_override = env_flag("SHOW_DEMO_ACCOUNTS")
    if app.config.get("ENV") == "production" and show_demo_override:
        raise RuntimeError("SHOW_DEMO_ACCOUNTS cannot be enabled in production")

    if hasattr(config[config_name], "init_app"):
        config[config_name].init_app(app)
    app.config.setdefault(
        "IS_VERCEL",
        bool(
            (os.environ.get("VERCEL") or "").strip()
            or (os.environ.get("VERCEL_ENV") or "").strip()
            or (os.environ.get("VERCEL_URL") or "").strip()
        ),
    )
    app.config["PORTAL_ROLE"] = resolve_portal_role(portal_role)
    current_role = app.config["PORTAL_ROLE"]
    app.config["SESSION_COOKIE_NAME"] = f"sweetcrumbs_{current_role}_session"
    app.config["OFFLINE_SYNC_DB_PATH"] = app.config.get(
        "OFFLINE_SYNC_DB_TEMPLATE", ""
    ).format(portal_role=current_role)
    if app.config.get("ENV") == "production":
        app.config["SHOW_DEMO_ACCOUNTS"] = False
        app.config["DEVELOPMENT_CREDENTIALS_ENABLED"] = False
    elif show_demo_override is not None:
        app.config["SHOW_DEMO_ACCOUNTS"] = show_demo_override

    auto_init_override = env_flag("AUTO_INIT_DB")
    if auto_init_override is not None:
        app.config["AUTO_INIT_DB"] = auto_init_override

    for role in PORTAL_PORTS:
        app.config[f"{role.upper()}_PORTAL_URL"] = configured_portal_url(
            role, config_name
        )

    app.config.setdefault("JSON_SORT_KEYS", False)
    return config_name


def setup_middleware(app):
    if app.config.get("USE_PROXY_FIX"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)


def build_socketio_origins(app):
    configured_origins = app.config.get("SOCKETIO_CORS_ALLOWED_ORIGINS")
    if configured_origins and configured_origins != "*":
        if isinstance(configured_origins, str):
            return [item.strip() for item in configured_origins.split(",") if item.strip()]
        return configured_origins
    if app.config.get("ENV") == "production":
        origins = [
            app.config.get("CUSTOMER_PORTAL_URL"),
            app.config.get("ADMIN_PORTAL_URL"),
            app.config.get("DELIVERY_PORTAL_URL"),
            app.config.get("AUDIT_PORTAL_URL"),
            app.config.get("BRANCH_PORTAL_URL"),
            app.config.get("STAFF_PORTAL_URL"),
        ]
        filtered = [origin for origin in origins if origin]
        return filtered
    return "*"


def setup_celery(app):
    broker = app.config.get("CELERY_BROKER_URL")
    backend = app.config.get("CELERY_RESULT_BACKEND")
    if not broker or not backend:
        return celery

    celery.conf.update(
        broker_url=broker,
        result_backend=backend,
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        beat_schedule=app.config.get("CELERY_BEAT_SCHEDULE") or {},
        imports=("tasks",),
    )

    class ContextTask(celery.Task):
        def __call__(self, *args, **kwargs):
            with app.app_context():
                return self.run(*args, **kwargs)

    celery.Task = ContextTask
    app.extensions["celery"] = celery
    # configure celery worker logging to use JSON formatter
    try:
        from infrastructure.logging import configure_celery_logging

        configure_celery_logging()
    except Exception:
        app.logger.warning("Failed to configure Celery structured logging")
    return celery


def setup_extensions(app):
    db.init_app(app)
    bcrypt.init_app(app)
    limiter.init_app(app)
    cache.init_app(app)
    mail.init_app(app)
    csrf.init_app(app)
    jwt.init_app(app)
    message_queue = app.config.get("SOCKETIO_MESSAGE_QUEUE") or app.config.get("REDIS_URL")
    socketio.init_app(
        app,
        async_mode=app.config.get("SOCKETIO_ASYNC_MODE", "threading"),
        cors_allowed_origins=build_socketio_origins(app),
        message_queue=message_queue,
    )
    setup_celery(app)
    import tasks  # noqa: F401 — register Celery task modules

    migrate.init_app(app, db, compare_type=True)
    login_manager.init_app(app)
    login_manager.session_protection = app.config.get(
        "LOGIN_SESSION_PROTECTION", "basic"
    )
    login_manager.login_view = "auth.login"
    login_manager.login_message_category = "info"

    @app.before_request
    def enforce_https_in_production():
        if should_force_https(app, request):
            return redirect(request.url.replace("http://", "https://", 1), code=301)

    @app.before_request
    def enforce_required_password_change():
        if not getattr(current_user, "is_authenticated", False):
            return None
        if not getattr(current_user, "must_change_password", False):
            return None

        endpoint = request.endpoint or ""
        if (
            endpoint in {"auth.force_password_change", "auth.logout", "static"}
            or request.path.startswith("/static/")
        ):
            return None

        from routes.auth import forced_password_change_url

        return redirect(forced_password_change_url(current_user))

    @login_manager.user_loader
    def load_user(user_id):
        user = db.session.get(User, int(user_id))
        if user is None:
            return None
        try:
            from bootstrap import get_container

            if get_container().customer_risk_service.should_block_session(user):
                return None
        except Exception:
            pass
        return user


def setup_security(app):
    @app.after_request
    def attach_security_headers(response):
        return apply_security_headers(response, app)


def register_blueprints(app):
    from routes.auth import auth_bp, oauth
    from routes.customer import customer_bp
    from routes.admin import admin_bp
    from routes.delivery import delivery_bp
    from routes.audit import audit_bp
    from routes.branch import branch_bp
    try:
        from routes.staff import staff_bp
    except Exception:  # pragma: no cover
        staff_bp = None
    from routes.api import api_bp

    oauth.init_app(app)

    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(customer_bp, url_prefix="")
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(delivery_bp, url_prefix="/delivery")
    app.register_blueprint(audit_bp, url_prefix="/audit")
    app.register_blueprint(branch_bp, url_prefix="/branch")
    if staff_bp:
        app.register_blueprint(staff_bp, url_prefix="/staff")
    app.register_blueprint(api_bp, url_prefix="/api")
    app.register_blueprint(api_v1_bp, url_prefix="/api/v1")
    if app.config.get("FEATURE_FLAGS", {}).get("api.v2.enabled", False):
        app.register_blueprint(api_v2_bp, url_prefix="/api/v2")


def register_core_routes(app):
    @app.route("/robots.txt")
    def robots_txt():
        return send_from_directory(
            app.static_folder, "robots.txt", mimetype="text/plain"
        )

    @app.route("/admin/manifest.json")
    def admin_manifest():
        return jsonify(
            {
                "name": "SweetCrumbs Admin Portal",
                "short_name": "Sweet Admin",
                "start_url": "/admin/",
                "display": "standalone",
                "background_color": "#FDF6EC",
                "theme_color": "#5C3D2E",
                "icons": [
                    {
                        "src": url_for("static", filename="icons/bakery-app.svg"),
                        "sizes": "512x512",
                        "type": "image/svg+xml",
                    }
                ],
            }
        )

    @app.route("/delivery/manifest.json")
    def delivery_manifest():
        return jsonify(
            {
                "name": "SweetCrumbs Delivery Portal",
                "short_name": "Sweet Delivery",
                "start_url": "/delivery/",
                "display": "standalone",
                "background_color": "#FDF6EC",
                "theme_color": "#5C3D2E",
                "icons": [
                    {
                        "src": url_for("static", filename="icons/bakery-app.svg"),
                        "sizes": "512x512",
                        "type": "image/svg+xml",
                    }
                ],
            }
        )

    @app.route("/audit/manifest.json")
    def audit_manifest():
        return jsonify(
            {
                "name": "SweetCrumbs Auditor Portal",
                "short_name": "Sweet Audit",
                "start_url": "/audit/",
                "display": "standalone",
                "background_color": "#F7F8FA",
                "theme_color": "#263238",
                "icons": [
                    {
                        "src": url_for("static", filename="icons/bakery-app.svg"),
                        "sizes": "512x512",
                        "type": "image/svg+xml",
                    }
                ],
            }
        )

    @app.route("/branch/manifest.json")
    def branch_manifest():
        return jsonify(
            {
                "name": "SweetCrumbs Branch Portal",
                "short_name": "Sweet Branch",
                "start_url": "/branch/",
                "display": "standalone",
                "background_color": "#F7FBF8",
                "theme_color": "#1F5C47",
                "icons": [
                    {
                        "src": url_for("static", filename="icons/bakery-app.svg"),
                        "sizes": "512x512",
                        "type": "image/svg+xml",
                    }
                ],
            }
        )

    @app.route("/admin/offline")
    def admin_offline():
        return render_template("admin/offline.html")

    @app.route("/delivery/offline")
    def delivery_offline():
        return render_template("delivery/offline.html")

    @app.route("/audit/offline")
    def audit_offline():
        return render_template("audit/offline.html")

    @app.route("/branch/offline")
    def branch_offline():
        return render_template("branch/offline.html")

    @app.route("/admin/service-worker.js")
    def admin_service_worker():
        script = _build_service_worker_script(
            cache_name="sweetcrumbs-admin-v1",
            offline_url=url_for("admin_offline"),
            warm_urls=[
                url_for("admin.dashboard"),
                url_for("admin_offline"),
                url_for("static", filename="css/main.css"),
                url_for("static", filename="js/main.js"),
            ],
        )
        return app.response_class(script, mimetype="application/javascript")

    @app.route("/delivery/service-worker.js")
    def delivery_service_worker():
        script = _build_service_worker_script(
            cache_name="sweetcrumbs-delivery-v1",
            offline_url=url_for("delivery_offline"),
            warm_urls=[
                url_for("delivery.dashboard"),
                url_for("delivery_offline"),
                url_for("static", filename="css/main.css"),
                url_for("static", filename="js/main.js"),
            ],
        )
        return app.response_class(script, mimetype="application/javascript")

    @app.route("/audit/service-worker.js")
    def audit_service_worker():
        script = _build_sensitive_service_worker_script(
            cache_name="sweetcrumbs-audit-v1",
            offline_url=url_for("audit_offline"),
            warm_urls=[
                url_for("audit_offline"),
                url_for("static", filename="css/main.css"),
                url_for("static", filename="js/main.js"),
            ],
        )
        return app.response_class(script, mimetype="application/javascript")

    @app.route("/branch/service-worker.js")
    def branch_service_worker():
        script = _build_service_worker_script(
            cache_name="sweetcrumbs-branch-v1",
            offline_url=url_for("branch_offline"),
            warm_urls=[
                url_for("branch.dashboard"),
                url_for("branch_offline"),
                url_for("static", filename="css/main.css"),
                url_for("static", filename="js/main.js"),
            ],
        )
        return app.response_class(script, mimetype="application/javascript")

    @app.route("/livez")
    def livez():
        return jsonify(
            {
                "status": "ok",
                "service": "bakery",
                "environment": app.config.get("ENV"),
                "portal_role": app.config.get("PORTAL_ROLE"),
            }
        )

    def build_readiness_payload():
        database_state = "ok"
        migrations_state = "not_checked"
        redis_state = "ok"
        celery_state = "ok"
        storage_state = "ok"
        status_code = 200
        redis_required = bool(app.config.get("REDIS_REQUIRED", False))
        celery_required = bool(app.config.get("CELERY_REQUIRED", False))
        storage_required = bool(app.config.get("STORAGE_REQUIRED", False))
        migrations_required = bool(
            app.config.get("ENV") == "production"
            and app.config.get("MIGRATIONS_ENABLED", True)
        )
        try:
            db.session.execute(text("SELECT 1"))
            if migrations_required:
                version = db.session.execute(
                    text("SELECT version_num FROM alembic_version LIMIT 1")
                ).scalar()
                migrations_state = "ok" if version else "missing"
                if not version:
                    status_code = 503
        except Exception:
            database_state = "unhealthy"
            if migrations_required:
                migrations_state = "unhealthy"
            status_code = 503
        try:
            redis_url = app.config.get("REDIS_URL")
            if redis_url:
                from redis import Redis

                Redis.from_url(
                    redis_url,
                    **app.config.get("REDIS_CLIENT_OPTIONS", {}),
                ).ping()
            else:
                redis_state = "not_configured"
                if redis_required:
                    raise RuntimeError("REDIS_URL missing")
        except Exception:
            redis_state = "unhealthy"
            status_code = 503
        try:
            broker = app.config.get("CELERY_BROKER_URL")
            backend = app.config.get("CELERY_RESULT_BACKEND")
            if not broker or not backend:
                celery_state = "not_configured"
                if celery_required:
                    raise RuntimeError("Celery broker/backend not configured")
            else:
                from redis import Redis

                Redis.from_url(
                    broker,
                    **app.config.get("REDIS_CLIENT_OPTIONS", {}),
                ).ping()
                registered = list(celery.tasks.keys())
                if not any(name.startswith("tasks.") for name in registered):
                    celery_state = "degraded"
        except Exception:
            celery_state = "unhealthy"
            status_code = 503

        storage_check = (
            app.extensions["service_container"].storage_service.verify_connection()
        )
        storage_state = storage_check["status"]
        if storage_state == "not_configured" and not storage_required:
            storage_state = "not_configured"
        elif storage_state != "ok":
            status_code = 503

        payload = {
            "status": "ok" if status_code == 200 else "error",
            "service": "bakery",
            "environment": app.config.get("ENV"),
            "portal_role": app.config.get("PORTAL_ROLE"),
            "database": database_state,
            "migrations": migrations_state,
            "redis": redis_state,
            "celery": celery_state,
            "storage": storage_state,
            "requirements": {
                "redis": redis_required,
                "celery": celery_required,
                "storage": storage_required,
                "migrations": migrations_required,
            },
        }
        return payload, status_code

    @app.route("/healthz")
    @app.route("/readyz")
    @app.route("/api/health")
    def healthz():
        payload, status_code = build_readiness_payload()
        return jsonify(payload), status_code

    @app.route("/internal/trigger_offline_sync", methods=["POST"])
    @csrf.exempt
    def trigger_offline_sync():
        from flask_login import current_user

        # Only allow admin/delivery roles to trigger sync
        if not getattr(current_user, "is_authenticated", False):
            return jsonify({"status": "unauthenticated"}), 401
        if (current_user.role or "").strip().lower() not in {"admin", "delivery"}:
            return jsonify({"status": "forbidden"}), 403

        service = app.extensions.get("service_container").offline_sync_service
        try:
            if service and service.enabled:
                # Run in background to avoid blocking the client
                def _flush_pending_actions():
                    with app.app_context():
                        service.flush_pending_actions()

                socketio.start_background_task(_flush_pending_actions)
                return jsonify({"status": "started"}), 200
            else:
                # fallback to Celery scheduled retry
                try:
                    from tasks.operations import retry_offline_sync_actions

                    retry_offline_sync_actions.delay()
                    return jsonify({"status": "scheduled"}), 200
                except Exception:
                    return jsonify({"status": "not_configured"}), 500
        except Exception:
            app.logger.exception("trigger_offline_sync_failed")
            return jsonify({"status": "error"}), 500


def register_context_processors(app):
    @app.context_processor
    def inject_globals():
        from models import Category, Notification, get_loyalty_config
        from flask_login import current_user
        from sqlalchemy.exc import SQLAlchemyError

        current_portal_role = app.config.get("PORTAL_ROLE", "customer")

        def build_parallel_login_url():
            host, _, port = request.host.partition(":")
            if host not in {"127.0.0.1", "localhost"}:
                return None, None

            alternate_host = "localhost" if host == "127.0.0.1" else "127.0.0.1"
            port_suffix = f":{port}" if port else ""
            return (
                f'{request.scheme}://{alternate_host}{port_suffix}{url_for("auth.login")}',
                alternate_host,
            )

        def build_portal_urls():
            request_host = request.host.split(":", 1)[0].lower()
            if request_host in {"127.0.0.1", "localhost"}:
                return {
                    role: f"{request.scheme}://{request_host}:{port}"
                    for role, port in PORTAL_PORTS.items()
                }

            current_root = f"{request.scheme}://{request.host}"
            portal_urls = {}
            for role in PORTAL_PORTS:
                configured = (
                    app.config.get(f"{role.upper()}_PORTAL_URL") or ""
                ).rstrip("/")
                portal_urls[role] = configured or current_root
            return portal_urls

        def format_inr(amount):
            try:
                value = Decimal(str(amount))
            except Exception:
                value = Decimal("0")
            return f"₹{value:,.0f}"

        def default_page_url(page_number, endpoint=None, **overrides):
            args = request.args.to_dict(flat=True)
            args.update({key: value for key, value in overrides.items() if value is not None})
            args["page"] = page_number
            target_endpoint = endpoint or request.endpoint
            if not target_endpoint:
                query = "&".join(f"{key}={value}" for key, value in args.items())
                return f"{request.path}?{query}" if query else request.path
            return url_for(target_endpoint, **args)

        categories = []
        unread_count = 0
        try:
            categories = Category.query.all()
            if current_user.is_authenticated:
                unread_count = Notification.query.filter_by(
                    user_id=current_user.id, is_read=False
                ).count()
        except SQLAlchemyError:
            db.session.rollback()
        parallel_login_url, parallel_host = build_parallel_login_url()
        return dict(
            categories=categories,
            unread_notifs=unread_count,
            bakery_name=app.config["BAKERY_NAME"],
            site_meta_description=app.config.get("SITE_META_DESCRIPTION", ""),
            store_details=app.config["STORE_DETAILS"],
            analytics_config={
                "enabled": bool(app.config.get("ANALYTICS_ENABLED")),
                "require_consent": bool(app.config.get("ANALYTICS_REQUIRE_CONSENT", True)),
                "ga4_measurement_id": app.config.get("GA4_MEASUREMENT_ID", ""),
                "clarity_project_id": app.config.get("CLARITY_PROJECT_ID", ""),
            },
            current_portal_role=current_portal_role,
            parallel_login_url=parallel_login_url,
            parallel_host=parallel_host,
            current_year=datetime.now().year,
            portal_urls=build_portal_urls(),
            portal_demo_credentials={
                entry["role"]: entry for entry in get_available_development_credentials()
            },
            show_demo_accounts=app.config.get("SHOW_DEMO_ACCOUNTS", False),
            feature_flags=app.config.get("FEATURE_FLAGS", {}),
            loyalty_config=get_loyalty_config(),
            auth_admin_2fa_provision={
                "enabled": app.config.get("AUTH_ADMIN_2FA_PROVISION_ENABLED", False),
                "providers": app.config.get("AUTH_ADMIN_2FA_PROVIDERS", []),
                "enforcement": app.config.get("AUTH_ADMIN_2FA_ENFORCEMENT", "off"),
            },
            address_query=address_query,
            map_link_url=map_link_url,
            map_embed_url=map_embed_url,
            format_inr=format_inr,
            page_url=default_page_url,
        )


def is_sqlite_database(app):
    database_uri = str(app.config.get("SQLALCHEMY_DATABASE_URI") or "").lower()
    return database_uri.startswith("sqlite:")


def should_prepare_local_sqlite_database(app):
    if app.testing or app.config.get("ENV") == "production":
        return False
    if os.environ.get("PORTAL_LAUNCHER_CHILD") == "1":
        return False
    return is_sqlite_database(app)


def initialize_database(app, seed=False):
    with app.app_context():
        if app.config.get("ENV") == "production" and seed:
            raise RuntimeError("BOOTSTRAP_SEED_DATA is disabled in production")

        if app.config.get("ENV") != "production" and is_sqlite_database(app):
            from models import safe_create_all

            safe_create_all(app)
        else:
            from flask_migrate import upgrade

            upgrade()
        if seed:
            seed_data(app)


def _build_service_worker_script(cache_name, offline_url, warm_urls):
    precache = json.dumps(list(dict.fromkeys(warm_urls)))
    return f"""
const CACHE_NAME = "{cache_name}";
const OFFLINE_URL = "{offline_url}";
const PRECACHE_URLS = {precache};

self.addEventListener("install", (event) => {{
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS)).then(() => self.skipWaiting())
  );
}});

self.addEventListener("activate", (event) => {{
  event.waitUntil(self.clients.claim());
}});

self.addEventListener("fetch", (event) => {{
  if (event.request.method !== "GET") {{
    return;
  }}
  event.respondWith(
    fetch(event.request)
      .then((response) => {{
        const cloned = response.clone();
        caches.open(CACHE_NAME).then((cache) => cache.put(event.request, cloned));
        return response;
      }})
      .catch(() =>
        caches.match(event.request).then((cached) => cached || caches.match(OFFLINE_URL))
      )
  );
}});

self.addEventListener("push", (event) => {{
  const payload = event.data ? event.data.json() : {{}};
  const title = payload.title || "SweetCrumbs";
  const options = {{
    body: payload.body || "New bakery update available.",
    icon: "/static/icons/bakery-app.svg",
    data: payload.data || {{}},
  }};
  event.waitUntil(self.registration.showNotification(title, options));
}});

self.addEventListener("notificationclick", (event) => {{
  event.notification.close();
  const targetUrl = event.notification.data?.url || "/";
  event.waitUntil(clients.openWindow(targetUrl));
}});
"""


def _build_sensitive_service_worker_script(cache_name, offline_url, warm_urls):
    precache = json.dumps(list(dict.fromkeys(warm_urls)))
    return f"""
const CACHE_NAME = "{cache_name}";
const OFFLINE_URL = "{offline_url}";
const PRECACHE_URLS = {precache};

self.addEventListener("install", (event) => {{
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS)).then(() => self.skipWaiting())
  );
}});

self.addEventListener("activate", (event) => {{
  event.waitUntil(self.clients.claim());
}});

self.addEventListener("fetch", (event) => {{
  if (event.request.method !== "GET") {{
    return;
  }}
  const url = new URL(event.request.url);
  if (url.pathname.startsWith("/audit") && !PRECACHE_URLS.includes(url.pathname)) {{
    event.respondWith(fetch(event.request).catch(() => caches.match(OFFLINE_URL)));
    return;
  }}
  event.respondWith(
    caches.match(event.request).then((cached) => cached || fetch(event.request))
  );
}});
"""


def start_local_sync_worker(app):
    if (
        app.testing
        or not app.config.get("ENABLE_LOCAL_SYNC_WORKER", False)
        or app.config.get("PORTAL_ROLE") not in {"admin", "delivery", "branch"}
        or app.config.get("ENV") == "production"
    ):
        return

    if app.extensions.get("offline_sync_worker_started"):
        return

    app.extensions["offline_sync_worker_started"] = True
    sync_service = app.extensions["service_container"].offline_sync_service

    def _runner():
        with app.app_context():
            while True:
                try:
                    result = sync_service.flush_pending_actions()
                    if any(result.values()):
                        app.logger.info("offline_sync_flush %s", result)
                except Exception:
                    app.logger.exception("offline_sync_flush_failed")
                socketio.sleep(app.config.get("SYNC_RETRY_INTERVAL_SECONDS", 30))

    socketio.start_background_task(_runner)


def create_app(config_name="default", portal_role=None):
    app = Flask(__name__)
    configure_app(app, config_name, portal_role)
    configure_logging(app)
    setup_middleware(app)
    setup_extensions(app)
    init_sentry(app)
    setup_security(app)
    build_service_container(app)
    register_request_hooks(app)
    register_error_handlers(app)
    register_blueprints(app)
    register_core_routes(app)
    register_context_processors(app)
    with app.app_context():
        register_sqlalchemy_observers(app)
    if app.config.get("AUTO_INIT_DB"):
        initialize_database(app, seed=app.config.get("SHOW_DEMO_ACCOUNTS", False))
    elif should_prepare_local_sqlite_database(app):
        initialize_database(app, seed=app.config.get("SHOW_DEMO_ACCOUNTS", False))
    start_local_sync_worker(app)
    print_development_startup_banner(app)

    return app


def seed_data(app):
    """Seed demo data"""
    with app.app_context():
        from models import (
            User,
            Category,
            Product,
            ProductVariant,
            Coupon,
            DeliveryAgent,
            RawMaterial,
            ProductMaterial,
            Branch,
        )

        # Admin user
        admin = User.query.filter_by(
            email=DEMO_PORTAL_CREDENTIALS["admin"]["email"]
        ).first()
        if not admin:
            admin = User(
                name="Baker Admin",
                email=DEMO_PORTAL_CREDENTIALS["admin"]["email"],
                role="admin",
                phone="9999999999",
            )
            db.session.add(admin)
        admin.name = "Baker Admin"
        admin.role = "admin"
        admin.admin_tier = "owner"
        admin.phone = "9999999999"
        admin.is_active = True
        admin.email_locked = True
        admin.rbac_enabled = True
        admin.employee_status = "active"
        admin.set_password(DEMO_PORTAL_CREDENTIALS["admin"]["password"])
        record_development_credential(
            "admin",
            DEMO_PORTAL_CREDENTIALS["admin"]["email"],
            DEMO_PORTAL_CREDENTIALS["admin"]["password"],
            label=DEMO_PORTAL_CREDENTIALS["admin"]["label"],
            source="seeded",
        )

        # Seed default RBAC roles and approval workflows.
        from bootstrap import get_container

        get_container().rbac_service.ensure_default_roles(commit=False)
        get_container().rbac_service.ensure_default_approval_workflows(commit=False)

        # Dedicated walk-in order-taking login for the POS/order screen.
        order_screen_user = User.query.filter_by(
            email=ORDER_SCREEN_CREDENTIALS["email"]
        ).first()
        if not order_screen_user:
            order_screen_user = User(
                name="Order Taking Screen",
                email=ORDER_SCREEN_CREDENTIALS["email"],
                role="cashier",
                phone="6666666666",
            )
            db.session.add(order_screen_user)
        order_screen_user.name = "Order Taking Screen"
        order_screen_user.role = "cashier"
        order_screen_user.admin_tier = "staff"
        order_screen_user.phone = "6666666666"
        order_screen_user.is_active = True
        order_screen_user.email_locked = True
        order_screen_user.set_password(ORDER_SCREEN_CREDENTIALS["password"])

        # Delivery user
        duser = User.query.filter_by(
            email=DEMO_PORTAL_CREDENTIALS["delivery"]["email"]
        ).first()
        if not duser:
            duser = User(
                name="Delivery Staff",
                email=DEMO_PORTAL_CREDENTIALS["delivery"]["email"],
                role="delivery",
                phone="8888888888",
            )
            db.session.add(duser)
            db.session.flush()
        duser.name = "Delivery Staff"
        duser.role = "delivery"
        duser.phone = "8888888888"
        duser.is_active = True
        duser.email_locked = True
        duser.set_password(DEMO_PORTAL_CREDENTIALS["delivery"]["password"])
        agent = DeliveryAgent.query.filter_by(user_id=duser.id).first()
        if not agent:
            agent = DeliveryAgent(
                user_id=duser.id, name="Delivery Staff", phone="8888888888"
            )
            db.session.add(agent)
        agent.name = "Delivery Staff"
        agent.phone = "8888888888"
        record_development_credential(
            "delivery",
            DEMO_PORTAL_CREDENTIALS["delivery"]["email"],
            DEMO_PORTAL_CREDENTIALS["delivery"]["password"],
            label=DEMO_PORTAL_CREDENTIALS["delivery"]["label"],
            source="seeded",
        )

        default_branch = Branch.query.filter_by(name="Anna Nagar").first()
        if not default_branch:
            default_branch = Branch(
                name="Anna Nagar",
                manager_name="Branch Manager",
                phone="9000001001",
                address="Anna Nagar, Chennai",
                is_active=True,
            )
            db.session.add(default_branch)
            db.session.flush()

        auditor = User.query.filter_by(
            email=DEMO_PORTAL_CREDENTIALS["audit"]["email"]
        ).first()
        if not auditor:
            auditor = User(
                name="Audit Reviewer",
                email=DEMO_PORTAL_CREDENTIALS["audit"]["email"],
                role="auditor",
                phone="9000002001",
            )
            db.session.add(auditor)
        auditor.name = "Audit Reviewer"
        auditor.role = "auditor"
        auditor.admin_tier = "staff"
        auditor.is_active = True
        auditor.email_locked = True
        auditor.set_password(DEMO_PORTAL_CREDENTIALS["audit"]["password"])
        record_development_credential(
            "audit",
            DEMO_PORTAL_CREDENTIALS["audit"]["email"],
            DEMO_PORTAL_CREDENTIALS["audit"]["password"],
            label=DEMO_PORTAL_CREDENTIALS["audit"]["label"],
            source="seeded",
        )

        branch_user = User.query.filter_by(
            email=DEMO_PORTAL_CREDENTIALS["branch"]["email"]
        ).first()
        if not branch_user:
            branch_user = User(
                name="Anna Nagar Manager",
                email=DEMO_PORTAL_CREDENTIALS["branch"]["email"],
                role="branch_manager",
                phone="9000003001",
            )
            db.session.add(branch_user)
        branch_user.name = "Anna Nagar Manager"
        branch_user.role = "branch_manager"
        branch_user.admin_tier = "manager"
        branch_user.branch_id = default_branch.id
        branch_user.is_active = True
        branch_user.email_locked = True
        branch_user.set_password(DEMO_PORTAL_CREDENTIALS["branch"]["password"])
        record_development_credential(
            "branch",
            DEMO_PORTAL_CREDENTIALS["branch"]["email"],
            DEMO_PORTAL_CREDENTIALS["branch"]["password"],
            label=DEMO_PORTAL_CREDENTIALS["branch"]["label"],
            source="seeded",
        )

        # Sample customer
        cust = User.query.filter_by(
            email=DEMO_PORTAL_CREDENTIALS["customer"]["email"]
        ).first()
        if not cust:
            cust = User(
                name="Test Customer",
                email=DEMO_PORTAL_CREDENTIALS["customer"]["email"],
                role="customer",
                phone="7777777777",
            )
            db.session.add(cust)
        cust.name = "Test Customer"
        cust.role = "customer"
        cust.phone = "7777777777"
        cust.is_active = True
        cust.set_password(DEMO_PORTAL_CREDENTIALS["customer"]["password"])
        record_development_credential(
            "customer",
            DEMO_PORTAL_CREDENTIALS["customer"]["email"],
            DEMO_PORTAL_CREDENTIALS["customer"]["password"],
            label=DEMO_PORTAL_CREDENTIALS["customer"]["label"],
            source="seeded",
        )

        # Categories
        cats_data = [
            ("Cakes", "🎂"),
            ("Pastries", "🥐"),
            ("Cookies", "🍪"),
            ("Breads", "🍞"),
            ("Cupcakes", "🧁"),
            ("Pies", "🥧"),
            ("Party Add-ons", "🎉"),
        ]
        categories = {}
        for cname, icon in cats_data:
            category = Category.query.filter_by(name=cname).first()
            if not category:
                category = Category(name=cname, icon=icon)
                db.session.add(category)
                db.session.flush()
            categories[cname] = category

        products_file = os.path.join(os.path.dirname(__file__), "data", "products.json")
        if os.path.exists(products_file):
            with open(products_file, "r", encoding="utf-8") as handle:
                products_data = json.load(handle)
        else:
            products_data = []

        placeholder_images = {None, "", "default-product.jpg"}
        for pd in products_data:
            category_name = pd.get("category") or "Cakes"
            category = categories.get(category_name)
            if category is None:
                category = Category(name=category_name, icon="🎂")
                db.session.add(category)
                db.session.flush()
                categories[category_name] = category

            existing_product = Product.query.filter_by(name=pd["name"]).first()
            if existing_product:
                if existing_product.image in placeholder_images and pd.get("image"):
                    existing_product.image = pd["image"]
                existing_product.category_id = category.id
                existing_product.description = pd.get("description", existing_product.description)
                existing_product.ingredients = pd.get("ingredients", existing_product.ingredients)
                existing_product.preparation = pd.get("preparation", existing_product.preparation)
                existing_product.base_price = Decimal(str(pd.get("base_price", existing_product.base_price)))
                existing_product.is_eggless = pd.get("is_eggless", existing_product.is_eggless)
                existing_product.is_featured = pd.get("is_featured", existing_product.is_featured)
                existing_product.occasion_tags = pd.get("occasion_tags", existing_product.occasion_tags)
                continue

            product_payload = {
                "name": pd.get("name"),
                "description": pd.get("description"),
                "ingredients": pd.get("ingredients"),
                "preparation": pd.get("preparation"),
                "base_price": Decimal(str(pd.get("base_price", 0))),
                "image": pd.get("image"),
                "category_id": category.id,
                "is_eggless": pd.get("is_eggless", False),
                "is_active": pd.get("is_active", True),
                "is_featured": pd.get("is_featured", False),
                "occasion_tags": pd.get("occasion_tags", ""),
            }
            prod = Product(**product_payload)
            db.session.add(prod)
            db.session.flush()
            for variant in pd.get("variants", []):
                db.session.add(
                    ProductVariant(
                        product_id=prod.id,
                        name=variant.get("name", "Default"),
                        price=Decimal(str(variant.get("price", 0))),
                        stock=int(variant.get("stock", 0)),
                    )
                )

        raw_materials_data = [
            ("All-Purpose Flour", "kg", 40, 8, 62),
            ("Butter", "kg", 18, 4, 540),
            ("Sugar", "kg", 30, 6, 48),
            ("Dark Chocolate", "kg", 16, 4, 760),
            ("Heavy Cream", "litre", 12, 3, 220),
            ("Cream Cheese", "kg", 9, 2, 410),
            ("Vanilla Extract", "litre", 4, 1, 980),
            ("Cherries", "kg", 10, 2, 260),
            ("Yeast", "kg", 5, 1, 180),
            ("Chocolate Chips", "kg", 8, 2, 420),
        ]
        for name, unit, stock, reorder_level, cost in raw_materials_data:
            if not RawMaterial.query.filter_by(name=name).first():
                db.session.add(
                    RawMaterial(
                        name=name,
                        unit=unit,
                        stock=stock,
                        reorder_level=reorder_level,
                        cost_per_unit=cost,
                    )
                )
        db.session.flush()

        recipe_map = {
            "Classic Chocolate Cake": {
                "All-Purpose Flour": Decimal("0.35"),
                "Butter": Decimal("0.18"),
                "Sugar": Decimal("0.22"),
                "Dark Chocolate": Decimal("0.20"),
                "Heavy Cream": Decimal("0.15"),
            },
            "Red Velvet Cake": {
                "All-Purpose Flour": Decimal("0.32"),
                "Butter": Decimal("0.16"),
                "Sugar": Decimal("0.20"),
                "Cream Cheese": Decimal("0.18"),
                "Vanilla Extract": Decimal("0.03"),
            },
            "Eggless Vanilla Sponge": {
                "All-Purpose Flour": Decimal("0.28"),
                "Sugar": Decimal("0.19"),
                "Butter": Decimal("0.12"),
                "Vanilla Extract": Decimal("0.02"),
                "Heavy Cream": Decimal("0.08"),
            },
            "Butter Croissant": {
                "All-Purpose Flour": Decimal("0.12"),
                "Butter": Decimal("0.08"),
                "Yeast": Decimal("0.01"),
                "Sugar": Decimal("0.02"),
            },
            "Choco Chip Cookies": {
                "All-Purpose Flour": Decimal("0.10"),
                "Butter": Decimal("0.06"),
                "Sugar": Decimal("0.05"),
                "Chocolate Chips": Decimal("0.07"),
            },
            "Black Forest Cake": {
                "All-Purpose Flour": Decimal("0.34"),
                "Butter": Decimal("0.16"),
                "Sugar": Decimal("0.20"),
                "Heavy Cream": Decimal("0.18"),
                "Cherries": Decimal("0.10"),
                "Dark Chocolate": Decimal("0.12"),
            },
        }

        for product_name, material_requirements in recipe_map.items():
            product = Product.query.filter_by(name=product_name).first()
            if not product:
                continue

            for material_name, quantity_required in material_requirements.items():
                material = RawMaterial.query.filter_by(name=material_name).first()
                if not material:
                    continue

                existing_requirement = ProductMaterial.query.filter_by(
                    product_id=product.id, raw_material_id=material.id
                ).first()
                if existing_requirement:
                    continue

                db.session.add(
                    ProductMaterial(
                        product_id=product.id,
                        raw_material_id=material.id,
                        quantity_required=quantity_required,
                    )
                )

        # Coupons
        if not Coupon.query.filter_by(code="WELCOME10").first():
            from datetime import datetime, timedelta

            db.session.add(
                Coupon(
                    code="WELCOME10",
                    discount_type="percentage",
                    discount_value=10,
                    min_order_value=300,
                    max_uses=500,
                    valid_until=utcnow() + timedelta(days=365),
                )
            )
        if not Coupon.query.filter_by(code="FLAT50").first():
            from datetime import datetime, timedelta

            db.session.add(
                Coupon(
                    code="FLAT50",
                    discount_type="flat",
                    discount_value=50,
                    min_order_value=500,
                    max_uses=200,
                    valid_until=utcnow() + timedelta(days=365),
                )
            )

        db.session.commit()
        print("✅ Seed data inserted successfully.")

if __name__ == "__main__":
    config_name = os.environ.get("FLASK_ENV", "development").strip().lower()
    portal_role = resolve_portal_role()
    port = int(os.environ.get("PORT") or PORTAL_PORTS[portal_role])

    flask_app = create_app(config_name, portal_role=portal_role)
    if config_name != "production":
        initialize_database(
            flask_app,
            seed=flask_app.config.get("SHOW_DEMO_ACCOUNTS", False),
        )
    socketio.run(
        flask_app,
        debug=False,
        use_reloader=False,
        host="0.0.0.0",
        port=port,
        allow_unsafe_werkzeug=True,
    )
