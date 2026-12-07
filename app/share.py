"""The signing secret for button links in emails and the Strava connect flow.

It lives in the database ("share_secret" setting), not in an environment variable: emails are sent by
the scheduled job and links are checked by the web service, and both must use the same secret.
Deleting that setting revokes every outstanding email button (a new secret is made).
"""

from __future__ import annotations

import secrets

from sqlalchemy.exc import IntegrityError

_cache: dict = {"secret": None}


def _secret() -> str:
    """The shared signing secret, created once and stored in the database."""
    if _cache["secret"]:
        return _cache["secret"]
    from app import settings_store
    from app.db import SessionLocal

    with SessionLocal() as s:
        value = settings_store.get(s, "share_secret")
        if not value:
            try:
                value = secrets.token_urlsafe(32)
                settings_store.set(s, "share_secret", value)
                s.commit()
            except IntegrityError:  # another process made it first; use theirs
                s.rollback()
                value = settings_store.get(s, "share_secret")
    _cache["secret"] = value
    return value
