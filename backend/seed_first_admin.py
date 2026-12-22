#!/usr/bin/env python3
"""Idempotently seed the first admin user from environment variables.

The credential comes from the environment and there is no default, so
nobody who reads the repo knows the admin password:

  * If ``ADMIN_PASSWORD`` (and optionally ``ADMIN_EMAIL``) are set, create the
    admin only if it doesn't already exist. Existing admins are never
    overwritten (safe to run on every boot).
  * If ``ADMIN_PASSWORD`` is unset, do nothing and log a warning. A real
    operator provisions the admin explicitly; we never fall back to a known
    password.

Run by entrypoint.sh after ``flask db upgrade``.
"""

import os
import sys


def main() -> int:
    email = (os.getenv('ADMIN_EMAIL') or 'admin@callcenter.com').strip().lower()
    password = os.getenv('ADMIN_PASSWORD')

    if not password:
        print(
            "[seed_first_admin] ADMIN_PASSWORD is not set, so no admin account "
            "was created. If none exists yet, set ADMIN_EMAIL and "
            "ADMIN_PASSWORD in .env and bring the stack up again with the "
            "same docker compose command you started it with.",
            flush=True,
        )
        return 0

    if len(password) < 12:
        print(
            "[seed_first_admin] ADMIN_PASSWORD is shorter than 12 characters, "
            "so no admin account was created. Choose a longer one in .env and "
            "bring the stack up again with the same docker compose command "
            "you started it with.",
            flush=True,
        )
        return 1
    if len(password.encode('utf-8')) > 72:
        print(
            "[seed_first_admin] ADMIN_PASSWORD is longer than 72 bytes, bcrypt's "
            "limit. Choose a shorter one.",
            flush=True,
        )
        return 1

    # Import inside main so a bad env doesn't blow up at module load.
    from app import create_app, db
    from app.models.user import User

    app = create_app()
    with app.app_context():
        existing = User.query.filter_by(email=email).first()
        if existing:
            if existing.role == 'admin' and existing.is_active:
                print(f"[seed_first_admin] admin '{email}' already exists; "
                      "left as it is.", flush=True)
            else:
                print(f"[seed_first_admin] '{email}' is already an account that "
                      "is not an active admin; left as it is. To seed an admin, "
                      "set ADMIN_EMAIL to an address no account uses.", flush=True)
            return 0

        admin = User(email=email, name='Administrator', role='admin', is_active=True)
        admin.set_password(password)
        db.session.add(admin)
        db.session.commit()
        print(f"[seed_first_admin] created admin '{email}'.", flush=True)
        return 0


if __name__ == '__main__':
    sys.exit(main())
