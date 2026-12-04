"""Personal access tokens for the remote MCP server.

A token is ``pwa_`` followed by 43 random URL-safe characters (256 bits).  Only its
SHA-256 is stored, so a copy of the database cannot be used to sign in; the token
itself is shown to its owner once.  A token acts as its owner, within the owner's
permissions, and can only read unless it was made with "can change things".
"""
import datetime
import hashlib
import secrets

from . import models as m
from .services import audit

PREFIX = "pwa_"
EXPIRY_CHOICES = (7, 30, 90, 180, 365)       # days, offered on the People page
DEFAULT_DAYS = 90
MAX_DAYS = 365
MAX_ACTIVE = 20                              # per person
USE_RECORDED_EVERY = 300                     # seconds between updates of last_used


class TokenError(ValueError):
    pass


def _hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create(session, owner, name, can_change=False, days=DEFAULT_DAYS, by=None):
    """Make a token for `owner`.  Returns (ApiToken, the token text, shown once)."""
    name = (name or "").strip()
    if not name:
        raise TokenError("Give the token a name, such as the computer or assistant that will use it.")
    if len(name) > 120:
        raise TokenError("Keep the name under 120 characters.")
    try:
        days = int(days)
    except (TypeError, ValueError):
        raise TokenError("Choose how many days the token lasts.")
    if not 1 <= days <= MAX_DAYS:
        raise TokenError("A token lasts between 1 and %d days." % MAX_DAYS)
    if owner.is_placeholder or not owner.active:
        raise TokenError("This account cannot have tokens.")
    if len(active_for(session, owner)) >= MAX_ACTIVE:
        raise TokenError("You already have %d tokens in use; revoke one first." % MAX_ACTIVE)
    text = PREFIX + secrets.token_urlsafe(32)
    now = datetime.datetime.utcnow()
    tok = m.ApiToken(user_id=owner.id, name=name, prefix=text[:len(PREFIX) + 6], token_hash=_hash(text),
                     can_change=bool(can_change), created=now, expires=now + datetime.timedelta(days=days))
    session.add(tok)
    session.flush()
    audit(session, by or owner, "create-token", object_type="user", label=owner.label,
          detail={"token": name, "prefix": tok.prefix, "can_change": tok.can_change,
                  "expires": tok.expires.date().isoformat()})
    return tok, text


def verify(session, text):
    """The active ApiToken for a presented token, or None.  Records when it was last used."""
    if not text or not text.startswith(PREFIX) or len(text) > 200:
        return None
    tok = session.query(m.ApiToken).filter_by(token_hash=_hash(text)).one_or_none()
    if tok is None or not tok.active:
        return None
    user = tok.user
    if user is None or not user.active or user.is_placeholder:
        return None
    now = datetime.datetime.utcnow()
    if tok.last_used is None or (now - tok.last_used).total_seconds() > USE_RECORDED_EVERY:
        tok.last_used = now
        session.commit()
    return tok


def revoke(session, tok, by):
    if tok.revoked is None:
        tok.revoked = datetime.datetime.utcnow()
        audit(session, by, "revoke-token", object_type="user", label=tok.user.label if tok.user else None,
              detail={"token": tok.name, "prefix": tok.prefix})


def active_for(session, user):
    return [t for t in session.query(m.ApiToken).filter_by(user_id=user.id).order_by(m.ApiToken.created.desc())
            if t.active]


def listed_for(session, user):
    """The person's tokens for their page: active ones, then those that ended in the last 30 days."""
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(days=30)
    rows = session.query(m.ApiToken).filter_by(user_id=user.id).order_by(m.ApiToken.created.desc()).all()
    return [t for t in rows if t.active or (t.revoked or t.expires) > cutoff]
