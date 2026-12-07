"""Signed button links: /a/<token> applies one action to one card without signing in.

The token names the card, the action and its argument, and is signed with the same database-stored
secret as every other email link (app/share.py), so it can't be altered to act on a different card. Button links
stay valid for 30 days; an action on a card that's already been handled just says so.
"""

from __future__ import annotations

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app import config

MAX_AGE = 30 * 24 * 3600


def _signer() -> URLSafeTimedSerializer:
    from app.share import _secret

    return URLSafeTimedSerializer(_secret(), salt="cos-action")


def make_token(card_id: int, verb: str, arg: str = "") -> str:
    return _signer().dumps({"c": int(card_id), "v": verb, "a": arg or ""})


def read_token(token: str) -> tuple[int, str, str] | None:
    try:
        data = _signer().loads(token, max_age=MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict) or "c" not in data or "v" not in data:
        return None
    return int(data["c"]), str(data["v"]), str(data.get("a", ""))


def action_url(card_id: int, verb: str, arg: str = "") -> str:
    return f"{config.BASE_URL}/a/{make_token(card_id, verb, arg)}"
