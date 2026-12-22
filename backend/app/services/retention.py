"""Optional pruning of stored webhook payloads.

Every webhook SignalWire sends is kept as a WebhookEvent row, payload and
all, which includes what callers said. Nothing removes them unless
WEBHOOK_EVENT_RETENTION_DAYS is set; then rows older than that many days
are deleted about once an hour. A call's event timeline is drawn from these
rows, so a pruned call keeps its transcript, summary and notes but shows an
empty timeline.

``ai_session`` rows are kept: they record which AI agent had the call and
when, and the call history's route is built from them.
"""
import logging
import os
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

CHECK_EVERY_SECONDS = 300
PRUNE_EVERY_SECONDS = 3600
BATCH = 5000
MAX_BATCHES = 20
KEPT_EVENT_TYPES = ('ai_session',)
LOCK_KEY = 'retention:webhook_events'


def retention_days():
    """Days to keep webhook events, or None to keep them all."""
    raw = (os.getenv('WEBHOOK_EVENT_RETENTION_DAYS') or '').strip()
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError:
        logger.warning("WEBHOOK_EVENT_RETENTION_DAYS=%r is not a number; keeping all events", raw)
        return None
    return days if days > 0 else None


def prune_webhook_events(now=None) -> int:
    """Delete webhook events past the retention period. Needs an app context."""
    days = retention_days()
    if days is None:
        return 0
    from app import db
    from app.models.webhook_event import WebhookEvent
    cutoff = (now or datetime.utcnow()) - timedelta(days=days)
    removed = 0
    for _ in range(MAX_BATCHES):
        ids = [row.id for row in db.session.query(WebhookEvent.id)
               .filter(WebhookEvent.created_at < cutoff,
                       WebhookEvent.event_type.notin_(KEPT_EVENT_TYPES))
               .order_by(WebhookEvent.id).limit(BATCH)]
        if not ids:
            break
        db.session.query(WebhookEvent).filter(WebhookEvent.id.in_(ids)).delete(
            synchronize_session=False)
        db.session.commit()
        removed += len(ids)
    return removed


def _claim_this_hour(redis_client) -> bool:
    """One worker prunes per hour: the first to set the key, which then
    expires. With no Redis nobody prunes."""
    try:
        return bool(redis_client.set(LOCK_KEY, '1', nx=True, ex=PRUNE_EVERY_SECONDS))
    except Exception:
        return False


def run_once(app, redis_client) -> int:
    if retention_days() is None or not _claim_this_hour(redis_client):
        return 0
    with app.app_context():
        from app import db
        try:
            removed = prune_webhook_events()
            if removed:
                logger.warning("[retention] removed %d webhook events older than %d days",
                               removed, retention_days())
            return removed
        except Exception:
            db.session.rollback()
            logger.exception("[retention] pruning webhook events failed")
            return 0


def _run_loop(app) -> None:
    from app import socketio
    from app.services.redis_service import get_redis_client
    while True:
        try:
            run_once(app, get_redis_client())
        except Exception:
            logger.exception("[retention] pass failed")
        socketio.sleep(CHECK_EVERY_SECONDS)


def start(app) -> None:
    """Its own background task, so a long delete cannot hold up the call
    watchdog. Does nothing while no retention period is set."""
    from app import socketio
    socketio.start_background_task(_run_loop, app)
