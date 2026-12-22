#!/bin/sh
# Backend container entrypoint.
#
# Runs the one-time boot sequence before gunicorn forks its workers, so
# migrations and the admin seed happen exactly once, not once per worker.
#
#   1. Wait for Redis (the app assumes it at import time in a few places).
#   2. flask db upgrade: apply all Alembic migrations to head. On a fresh
#      volume init.sql bootstraps the base schema and stamps a mid-chain
#      revision; this step runs every revision after it (queues, callbacks,
#      user_permissions and the rest).
#   3. Seed the first admin from ADMIN_EMAIL/ADMIN_PASSWORD if provided
#      (no committed default password).
#   4. exec gunicorn (replaces PID 1 so signals/return codes propagate).
#
# The gunicorn invocation is passed as arguments to this script from compose,
# so the dev and prod overlays can each specify their own worker config.
set -e

echo "[entrypoint] waiting for redis..."
python wait-for-redis.py

# One id per container start, inherited by every gunicorn worker: the boot
# Fabric sync runs once per boot (the first worker to claim this id), so a
# restart soon after the last one, e.g. right after editing PUBLIC_URL, still
# syncs instead of finding the previous boot's lock. Set before the commands
# below so a boot notice (app._first_in_boot) prints once for the whole start.
APP_BOOT_ID="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || date +%s%N)"
export APP_BOOT_ID

# SKIP_BOOT_TASKS=1 keeps these short-lived app loads from starting the
# long-lived background tasks (queue monitor / fabric sync / watchdog / demo
# seed). Otherwise the migrate process would grab their Redis singleton locks
# and then exit, making the real gunicorn workers skip them. The var is scoped
# to each command so the gunicorn exec below runs without it.
echo "[entrypoint] applying database migrations (flask db upgrade)..."
SKIP_BOOT_TASKS=1 flask db upgrade

echo "[entrypoint] seeding first admin (if configured)..."
SKIP_BOOT_TASKS=1 python seed_first_admin.py || echo "[entrypoint] no admin account was created (see the line above); starting anyway"

echo "[entrypoint] starting app: $*"
exec "$@"
