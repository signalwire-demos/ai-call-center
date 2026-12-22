import logging
import os
import sys
from flask import Flask, request
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_socketio import SocketIO
from flask_bcrypt import Bcrypt
from flask_jwt_extended import JWTManager
import redis

db = SQLAlchemy()
migrate = Migrate()
socketio = SocketIO(async_mode='threading', logger=True, engineio_logger=False)
bcrypt = Bcrypt()
jwt = JWTManager()
redis_client = None
_app_instance = None


def _configure_logging(app):
    """Honour LOG_LEVEL for the application's own loggers.

    Without this the root logger has no handler, so Python's last-resort
    handler applies and every ``logger.info`` in the app is discarded,
    including the routing decisions an investigation needs.

    Defaults to WARNING.
    """
    level_name = (os.environ.get('LOG_LEVEL') or 'WARNING').upper()
    level = getattr(logging, level_name, None)
    if not isinstance(level, int):
        level = logging.WARNING

    # The handler goes on the root so records from anywhere reach stdout,
    # but the root level stays at WARNING. Raising root to INFO would
    # switch on every library that inherits it, including SQLAlchemy, which
    # logs statements and their bound parameters. In this app those
    # parameters are caller phone numbers and names.
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(
            '[%(asctime)s] %(levelname)s in %(name)s: %(message)s'
        ))
        root.addHandler(handler)
    root.setLevel(logging.WARNING)

    # LOG_LEVEL applies to this app's own diagnostics. Application modules use
    # getLogger(__name__), which are children of 'app', and Flask's own
    # app.logger is 'app' as well, so this one line covers all of them.
    logging.getLogger('app').setLevel(level)

    # SocketIO is constructed with logger=True, which puts python-socketio's
    # logger at INFO: an emit-by-emit narration once a root handler exists.
    # It is pinned no lower than WARNING so asking for our diagnostics does
    # not drag that back in, and engineio is held at ERROR to respect the
    # engineio_logger=False the SocketIO constructor already asked for.
    socket_level = max(level, logging.WARNING)
    for name in ('socketio', 'socketio.server'):
        logging.getLogger(name).setLevel(socket_level)
    for name in ('engineio', 'engineio.server'):
        logging.getLogger(name).setLevel(logging.ERROR)

    app.logger.info('Logging configured at %s', level_name)

def create_app_context():
    """Return the Flask app context for use in background threads."""
    if _app_instance is None:
        raise RuntimeError("App not initialized yet")
    return _app_instance.app_context()


def _require_env(key: str) -> str:
    """Read a required env var or fail loudly. Beats silently running with a
    well-known default secret in production."""
    val = os.getenv(key)
    if not val:
        raise RuntimeError(
            f"Missing required environment variable: {key}. "
            f"Set it in your .env (generate with: "
            f"python -c 'import secrets; print(secrets.token_urlsafe(32))')"
        )
    return val


def _require_fernet_key() -> None:
    """SUBSCRIBER_PASSWORD_KEY must be a usable Fernet key. Checked at boot
    because a blank or placeholder value otherwise starts fine and fails
    later, inside the first request that stores an agent's phone password."""
    from cryptography.fernet import Fernet
    hint = ("Generate one with: python -c \"from cryptography.fernet import "
            "Fernet; print(Fernet.generate_key().decode())\" and set it in "
            "your .env.")
    key = (os.getenv('SUBSCRIBER_PASSWORD_KEY') or '').strip()
    if not key:
        raise RuntimeError(
            f"Missing required environment variable: SUBSCRIBER_PASSWORD_KEY. {hint}")
    try:
        Fernet(key.encode())
    except Exception:
        raise RuntimeError(
            f"SUBSCRIBER_PASSWORD_KEY is not a valid Fernet key. {hint}") from None


def _require_callback_signing_secret() -> None:
    """Callback URLs carry a token signed with INTERNAL_AUTH_PASSWORD (the
    default WEBHOOK_URL_AUTH=token). Without that secret they would quietly go
    back to the webhook password written into every rendered SWML, so refuse
    to boot instead; WEBHOOK_URL_AUTH=basic is the way to ask for that."""
    from app.utils.url_utils import webhook_url_auth_mode
    if webhook_url_auth_mode() == 'token' and not os.getenv('INTERNAL_AUTH_PASSWORD'):
        raise RuntimeError(
            "Missing required environment variable: INTERNAL_AUTH_PASSWORD. "
            "Callback URLs are signed with it; set it in your .env to a value "
            "distinct from WEBHOOK_AUTH_PASSWORD (generate with: python -c "
            "'import secrets; print(secrets.token_urlsafe(32))'), or set "
            "WEBHOOK_URL_AUTH=basic to put the webhook password in callback "
            "URLs instead."
        )


def _first_in_boot(name: str) -> bool:
    """True for one process per container start, so a boot notice prints once
    and not once per gunicorn worker.

    The migration and seed commands that entrypoint.sh runs before gunicorn
    count as part of the boot. Without entrypoint.sh's APP_BOOT_ID (flask
    run, tests) every process gets True.
    """
    boot_id = os.getenv('APP_BOOT_ID', '').strip()
    if not boot_id:
        return True
    import tempfile
    marker = os.path.join(tempfile.gettempdir(), f'callcenter-{name}-{boot_id}')
    try:
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False
    except OSError:
        return True


def _cors_origins() -> list[str]:
    """Browser origins allowed to call the API and open the Socket.IO
    connection: CORS_ORIGINS (comma-separated; localhost for dev when unset or
    empty), plus the deployment's own public origin from the environment.
    Socket.IO refuses an origin not on the list, same-origin included, and
    docker-compose.prod.yml passes PUBLIC_URL but not CORS_ORIGINS, so the
    public origin has to be added here. ``*`` is rejected
    because it's incompatible with ``supports_credentials=True`` per the CORS
    spec."""
    raw = os.getenv('CORS_ORIGINS') or (
        'http://localhost,http://localhost:3000,http://localhost:3100,http://localhost:5173')
    origins = [o.strip() for o in raw.split(',') if o.strip()]
    if '*' in origins:
        raise RuntimeError(
            "CORS_ORIGINS cannot contain '*' when credentials are enabled. "
            "List specific origins instead (browsers reject wildcard+credentials)."
        )
    from urllib.parse import urlsplit
    from app.utils.url_utils import env_public_url
    public = urlsplit(env_public_url() or '')
    try:
        port = public.port
    except ValueError:
        port = None
        public = urlsplit('')
    if public.scheme in ('http', 'https') and public.hostname:
        # As a browser sends it: no default port, host lowercased.
        host = f'[{public.hostname}]' if ':' in public.hostname else public.hostname
        default = 80 if public.scheme == 'http' else 443
        own = f'{public.scheme}://{host}' + ('' if port in (None, default) else f':{port}')
        if own not in origins:
            origins.append(own)
    return origins


def create_app(boot_tasks=False):
    """The Flask app. ``boot_tasks`` starts the long-lived background tasks
    (queue monitor, socket heartbeat, Fabric webhook sync, call watchdog,
    knowledge seed and indexing, hosted boot tasks): only the server does
    that (wsgi.py, which gunicorn loads). A script, the flask CLI or a
    ``docker exec`` that loads the app must not: it would run a second
    watchdog, re-sync the account's webhook URLs to whatever its environment
    says, and leave Redis singleton locks behind when it exits.
    SKIP_BOOT_TASKS=1 still turns them off for a server load."""
    global _app_instance
    app = Flask(__name__)
    _configure_logging(app)
    _app_instance = app

    # Honor X-Forwarded-For/-Proto from a known number of trusted
    # reverse-proxy hops (e.g. 1 for kamal-proxy/nginx, 2 with Cloudflare in
    # front). Fixes request.is_secure behind TLS termination so the demo
    # session cookie gets its Secure flag, and makes request.remote_addr the
    # real client IP for rate limiting. Default 0 (off) is for a server
    # exposed directly. X-Forwarded-Host is never trusted: the configured
    # public URL is the only trusted host source (see the note below).
    try:
        trusted_proxies = int(os.getenv('TRUSTED_PROXY_COUNT', '0').strip() or '0')
    except ValueError:
        trusted_proxies = 0
    if trusted_proxies > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=trusted_proxies,
            x_proto=trusted_proxies,
            x_host=0,
            x_port=0,
        )

    # Configuration. Secrets are required, with no fallback to a known string.
    app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL')
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SECRET_KEY'] = _require_env('SECRET_KEY')
    app.config['JWT_SECRET_KEY'] = _require_env('JWT_SECRET_KEY')
    _require_fernet_key()

    # Matches jwt_utils.decode_token's options={'verify_sub': False}, for the
    # same reason: the check only asserts that `sub` is a string, and
    # identity is always read from the `user_id` claim. Tokens from builds
    # that put an integer in `sub` would otherwise get a 422 from every
    # @jwt_required() route (Call Fabric token mint, AI control, contacts)
    # for up to the 30-day refresh window. Signature, exp and algorithm
    # verification are unaffected.
    app.config['JWT_VERIFY_SUB'] = False
    # Token lifetimes, stated rather than inherited from Flask-JWT-Extended's
    # defaults: the page refreshes the access token when a call is refused.
    from datetime import timedelta
    app.config['JWT_ACCESS_TOKEN_EXPIRES'] = timedelta(minutes=15)
    app.config['JWT_REFRESH_TOKEN_EXPIRES'] = timedelta(days=30)

    # Webhook and internal auth credentials. SignalWire-facing webhooks and
    # the private routes between the backend and ai-agents authenticate via
    # HTTP Basic (see app/utils/webhook_auth.py). Require the creds at boot unless
    # the operator has explicitly opted into soft-mode for a migration window
    # (WEBHOOK_AUTH_REQUIRED=false). The /api/internal/* routes always enforce
    # regardless of that flag, so missing creds there fail loud at request time.
    if os.getenv('WEBHOOK_AUTH_REQUIRED', 'true').strip().lower() != 'false':
        _require_env('WEBHOOK_AUTH_USER')
        _require_env('WEBHOOK_AUTH_PASSWORD')

    _require_callback_signing_secret()
    if os.getenv('SIGNALWIRE_SIGNING_KEY') and not os.getenv('SIGNALWIRE_SIGNING_KEY').strip():
        # Set, but to nothing: the check would be off while the setting
        # looks filled in (and passes the production compose file's test).
        raise RuntimeError(
            "SIGNALWIRE_SIGNING_KEY is set but blank. Put your project's "
            "Signing Key in it, or remove the line.")
    if not os.getenv('SIGNALWIRE_SIGNING_KEY') and _first_in_boot('signing_key_warning'):
        logging.getLogger(__name__).warning(
            "SIGNALWIRE_SIGNING_KEY is not set: the phone-number routes "
            "(/api/swml/initial-call, /ai-specialist, /direct-inbound) accept "
            "requests SignalWire didn't sign. Set it for a public host.")

    # The configured public URL (PUBLIC_URL, or EXTERNAL_URL / AGENT_BASE_URL)
    # is the only trusted source for callback URLs handed to SignalWire.
    # X-Forwarded-Host is attacker-controllable on an inbound request: an
    # attacker who could reach a webhook endpoint could set the callback host
    # SignalWire uses for later legs of the call and redirect them. Fail at
    # boot so the stack never runs without it.
    if not any(os.getenv(k) for k in ('PUBLIC_URL', 'EXTERNAL_URL', 'AGENT_BASE_URL')):
        raise RuntimeError(
            "Missing required environment variable: PUBLIC_URL. Set it in your "
            ".env to the public https origin SignalWire reaches this stack at "
            "(your ngrok URL in dev). EXTERNAL_URL is accepted as a legacy name."
        )

    # Initialize extensions
    db.init_app(app)
    migrate.init_app(app, db)

    # Register the tenancy ORM listeners (do_orm_execute auto-scope +
    # flush-time workspace stamping) before any session is used. Models
    # import this module too; the explicit import just guarantees order.
    # (``from``-form on purpose: ``import app.tenancy`` would rebind the
    # local name ``app`` to the package and shadow the Flask instance.)
    from app import tenancy as _tenancy  # noqa: F401

    cors_origins = _cors_origins()
    CORS(app, resources={r"/*": {"origins": cors_origins}}, supports_credentials=True)
    app.logger.info("CORS enabled for origins: %s", cors_origins)

    redis_url = os.getenv('REDIS_URL', 'redis://redis:6379/0')
    socketio.init_app(app,
                     cors_allowed_origins=cors_origins,
                     message_queue=redis_url,
                     async_mode='threading',
                     ping_timeout=60,
                     ping_interval=25)
    bcrypt.init_app(app)
    jwt.init_app(app)

    # Stale-token revocation for the flask-jwt-extended path: @jwt_required()
    # routes (Call Fabric token mint, contacts, …) don't go through our
    # custom verify_token, so without this loader a hosted-demo visitor
    # whose workspace was released or expired could still mint live
    # subscriber tokens. The blocklist loader runs on every
    # @jwt_required() request and treats a stale visitor token as
    # revoked (401). It is also this path's only per-request hook, so the
    # tenancy scope (g.workspace_id) is resolved here from the token's
    # wsid claim, as require_auth/admin before_request do on the
    # custom-verify path (wired in both places, like the revocation check).
    @jwt.token_in_blocklist_loader
    def _visitor_token_revoked(_jwt_header, jwt_payload):
        from flask import g
        from app.utils.jwt_utils import persona_claims_are_stale, token_user_is_gone
        if persona_claims_are_stale(jwt_payload):
            return True
        if token_user_is_gone(jwt_payload):
            return True
        wsid = jwt_payload.get('wsid')
        if wsid:
            from app.hosted import hooks
            ws_id = hooks.resolve_workspace_id(wsid)
            if ws_id is None:
                # A token claiming a workspace that no longer exists must
                # be rejected, not downgraded to unscoped: g.workspace_id
                # = None disables the tenancy auto-filter, so falling
                # through here would show this token rows from every
                # workspace (e.g. nightly reset deleted the rows but the
                # Redis flush failed, leaving the session key alive).
                return True
            g.workspace_id = ws_id
        else:
            g.workspace_id = None
        return False

    # Initialize Redis with connection pooling and retries
    global redis_client
    from redis.connection import ConnectionPool

    pool = ConnectionPool.from_url(
        os.getenv('REDIS_URL', 'redis://redis:6379/0'),
        decode_responses=True,
        socket_timeout=10,
        socket_connect_timeout=10,
        socket_keepalive=True,
        retry_on_timeout=True,
        health_check_interval=30,
        max_connections=50
    )

    redis_client = redis.Redis(connection_pool=pool)

    # Test connection
    try:
        redis_client.ping()
        app.logger.info(f"Redis connected successfully")
    except Exception as e:
        app.logger.warning(f"Initial Redis connection failed: {str(e)} - will retry on demand")

    # Register blueprints
    from app.api import auth_bp, calls_bp, swml_bp, webhooks_bp, admin_bp, contacts_bp, conferences_bp, call_control_bp
    from app.api.queues import queues_bp
    from app.api.fabric import fabric_bp
    from app.api.ai_control import ai_control_bp
    from app.api.internal import internal_bp
    from app.api.runtime import runtime_bp
    from app.api.callbacks import callbacks_bp
    app.register_blueprint(auth_bp, url_prefix='/api/auth')
    app.register_blueprint(calls_bp, url_prefix='/api/calls')
    app.register_blueprint(contacts_bp, url_prefix='/api/contacts')
    app.register_blueprint(swml_bp, url_prefix='/api/swml')
    app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    app.register_blueprint(queues_bp, url_prefix='/api/queues')
    app.register_blueprint(fabric_bp, url_prefix='/api/fabric')
    app.register_blueprint(ai_control_bp, url_prefix='/api/ai')
    app.register_blueprint(admin_bp, url_prefix='/api/admin')
    app.register_blueprint(conferences_bp, url_prefix='/api/conferences')
    app.register_blueprint(call_control_bp, url_prefix='/api/call-control')
    app.register_blueprint(internal_bp, url_prefix='/api/internal')
    app.register_blueprint(callbacks_bp, url_prefix='/api/callbacks')
    # Public runtime config (GET /api/config/runtime).
    app.register_blueprint(runtime_bp, url_prefix='/api')
    # Hosted-mode extension (private package, present only on the
    # operator's deployment): registers its own blueprints and hooks.
    from app.hosted import install_extension
    if install_extension(app):
        app.logger.warning("[hosted] extension installed")

    # Synthetic-caller test harness (driven by testing/run_scenario.py).
    # Operator opt-in: with the flag unset the blueprint is never imported,
    # so a standard deployment carries none of these routes.
    if os.getenv('TESTING_HARNESS_ENABLED', '').strip().lower() in ('1', 'true', 'yes'):
        from app.api.testing_harness import harness_bp
        app.register_blueprint(harness_bp, url_prefix='/api/testing')
        app.logger.info("Testing harness enabled at /api/testing")

    # Initialize tap audio relay WebSocket routes
    from app.services.tap_relay import init_tap_relay
    init_tap_relay(app)

    # Import WebSocket handlers (must be after socketio.init_app)
    with app.app_context():
        from app.services import socketio_events  # Basic connection handlers
        from app.services import callcenter_socketio  # Call center specific handlers

    # Long-lived background boot tasks (queue monitor, fabric sync, stale-call
    # watchdog, demo-persona seed) must not run when the app object is loaded
    # for a short-lived command like `flask db upgrade` or a script. The
    # process exits immediately, but any Redis singleton lock it grabbed would
    # linger and make the real gunicorn workers skip the task (leaving e.g.
    # the watchdog unstarted). Only a server load asks for them (boot_tasks);
    # entrypoint.sh also sets SKIP_BOOT_TASKS=1 for the migrate/seed phase.
    _skip_boot_tasks = not boot_tasks or os.getenv('SKIP_BOOT_TASKS', '').strip() == '1'

    if not _skip_boot_tasks:
        with app.app_context():
            # Start queue monitor after imports
            callcenter_socketio.start_queue_monitor()
        # This process's heartbeat: the agents' tabs it holds are alive while
        # it beats (app/services/agent_sockets).
        try:
            from app.services.agent_sockets import start_heartbeat
            start_heartbeat(app)
        except Exception as e:
            app.logger.error(f"[agent_sockets] heartbeat start failed (non-fatal): {e}")

    # Health check route
    @app.route('/health')
    def health():
        return {'status': 'healthy'}

    # Sync managed Fabric webhook URLs to the current public URL. Idempotent:
    # a no-op if URLs already match. Keeps the agent-conference-swml resource
    # pointing at the live tunnel after rotation, without manual Dashboard edits.
    #
    # This hits the SignalWire REST API and every gunicorn worker runs this
    # code, so a Redis SET NX lock lets only the first worker perform the
    # boot sync; the rest skip it. Also skipped entirely during the
    # CLI/migrate phase (_skip_boot_tasks).
    if not _skip_boot_tasks:
        try:
            _do_fabric_sync = True
            try:
                from app.services.redis_service import get_redis_client
                _rc = get_redis_client()
                if _rc is not None:
                    # Keyed on the boot (entrypoint.sh's APP_BOOT_ID, shared
                    # by this boot's workers). A fixed key would outlive its
                    # boot, and a restart inside that window, like a
                    # recreate right after editing PUBLIC_URL, would skip the
                    # sync. Without an id (no entrypoint) the fixed key with
                    # a 120 s expiry is used.
                    _boot_id = os.getenv('APP_BOOT_ID', '').strip()
                    _do_fabric_sync = bool(
                        _rc.set(f'fabric_sync_boot_lock:{_boot_id}', '1', nx=True, ex=600)
                        if _boot_id else
                        _rc.set('fabric_sync_boot_lock', '1', nx=True, ex=120)
                    )
            except Exception:
                _do_fabric_sync = True  # Redis unavailable: better to sync than skip.
            if _do_fabric_sync:
                from app.services.fabric_lock import fabric_url_mutation
                from app.services.deployment_url import sync_on_boot
                # The NX flag above picks one worker per boot; the mutation
                # lock additionally keeps that worker from interleaving with
                # an admin sync/rehost already in flight.
                # The live URL: a runtime-set value in SystemConfig wins over
                # the environment (an app context is needed to read it).
                from app.utils.url_utils import get_base_url
                with app.app_context(), fabric_url_mutation():
                    try:
                        boot_url = get_base_url(fresh=True)
                    except RuntimeError:
                        boot_url = ''
                    # Also re-hosts what still points at the previous host
                    # when the URL changed since the last sync (.env rotation).
                    result = sync_on_boot(boot_url)
                # Warning level so it surfaces in gunicorn's default log config.
                # The result echoes the status-callback URLs SignalWire now
                # stores, which under WEBHOOK_URL_AUTH=basic carry
                # ``user:pass@``, so scrub them to keep credentials out of
                # `docker compose logs`.
                from app.utils.request_logging import scrub_embedded_credentials
                app.logger.warning(
                    f"[fabric_sync] startup sync: {scrub_embedded_credentials(result)}")
            else:
                app.logger.info("[fabric_sync] startup sync already done by another worker: skipping")
        except Exception as e:
            app.logger.warning(f"[fabric_sync] startup sync failed (non-fatal): {e}")

    # Start the stale-call watchdog. Background greenlet that reaps Call rows
    # whose SWML heartbeat key has expired in Redis, our only reliable signal
    # that a parked caller has dropped (see app/services/call_watchdog.py for
    # full rationale).
    if not _skip_boot_tasks:
        try:
            from app.services.call_watchdog import start as start_call_watchdog
            start_call_watchdog(app)
        except Exception as e:
            app.logger.error(f"[call_watchdog] start failed (non-fatal): {e}")
        try:
            from app.services import retention
            retention.start(app)
        except Exception as e:
            app.logger.error(f"[retention] start failed (non-fatal): {e}")

    # Tenancy boot tasks. The default/template workspace must exist in
    # every mode (migrations create it; this covers db.create_all() dev
    # paths).
    if not _skip_boot_tasks:
        try:
            with app.app_context():
                from app.services.workspace_provision import ensure_default_workspace
                ensure_default_workspace()
        except Exception as e:
            app.logger.error(f"[tenancy] default-workspace ensure failed (non-fatal): {e}")

        # The bundled DemoShop connection's stored login follows the one the
        # gateway checks (DEMO_MCP_*), however it was seeded or copied.
        try:
            with app.app_context():
                from app.services.bundled_gateway import sync_bundled_gateway_login
                sync_bundled_gateway_login()
        except Exception as e:
            app.logger.error(f"[bundled_gateway] login sync failed (non-fatal): {e}")

        # Knowledge base: seed the template workspace's example documents
        # (once, tracked by a SystemConfig marker) and embed them into
        # pgvector in the background. Without it both KB collections are
        # empty (no documents, no chunk tables) and every specialist's
        # search_knowledge finds nothing. The
        # seed is a plain DB write; the indexing waits on the ai-agents
        # service, so it retries on its own greenlet rather than here.
        try:
            with app.app_context():
                from app.services.knowledge_seed import seed_template_knowledge
                seed_template_knowledge()
            from app.services.kb_index import start_template_indexing
            start_template_indexing(app)
        except Exception as e:
            app.logger.error(f"[knowledge_seed] boot seed failed (non-fatal): {e}")

        # Hosted-mode boot tasks (seat pool, workspace reaper) live in the
        # extension; no-op in the public build.
        try:
            from app.hosted import hooks
            hooks.on_boot(app)
        except Exception as e:
            app.logger.error(f"[hosted] extension boot failed (non-fatal): {e}")

    # Last line of defence for anything a handler did not catch. Without
    # this an unhandled exception renders Werkzeug's HTML error page:
    # unparseable to a frontend expecting JSON, and a leak besides.
    # HTTPExceptions keep their own status rather than becoming a 500.
    from app.utils.errors import register_error_handlers
    register_error_handlers(app)

    return app