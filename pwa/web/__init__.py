"""The web application (Flask, as in pScheduler's API server)."""
import datetime
import os
import secrets

from flask import Flask, abort, flash, g, redirect, request, session as cookie, url_for

from .. import authz, branding, config, db
from .. import models as m
from .. import publish as publisher
from ..services import audit


def create_app(overrides=None):
    cfg = config.load(overrides)
    app = Flask(__name__)
    app.debug = False          # the Werkzeug debugger must never be reachable (CVE-2024-34069)
    app.config.update(cfg)
    if not cfg["SECRET_KEY"] and cfg["AUTH"] != "dev" and not cfg.get("TESTING"):
        # A random key per process would log people out whenever Apache picks
        # another worker, so refuse to start without one.
        raise RuntimeError("PWA_SECRET_KEY is not set (see /etc/pwa/pwa.env)")
    app.secret_key = cfg["SECRET_KEY"] or secrets.token_hex(32)
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    if cfg["AUTH"] != "dev" and not cfg.get("TESTING"):
        # Our own cookie name, with the __Host- prefix: browsers only accept such a cookie from
        # this host over HTTPS with Path=/ and no Domain, so no other site can set one with the
        # same name.  With Flask's default name, "session", a cookie of that name set for a
        # whole parent domain (or left by an earlier application on this host) can reach us
        # first; Werkzeug then reads that one, the CSRF token is never found, and every form
        # fails with "Your session expired" (production, 2026-12-09).
        app.config["SESSION_COOKIE_NAME"] = "__Host-pwa-next"
        app.config["SESSION_COOKIE_SECURE"] = True
        app.config["SESSION_COOKIE_PATH"] = "/"
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024        # largest form post (logo upload)

    if cfg["DATABASE_URL"].startswith("sqlite:///"):
        os.makedirs(os.path.dirname(cfg["DATABASE_URL"][10:]) or ".", exist_ok=True)
    engine = db.make_engine(cfg["DATABASE_URL"])
    db.create_all(engine)
    Session = db.make_session_factory(engine)
    app.extensions["pwa_session"] = Session
    app.extensions["pwa_engine"] = engine

    @app.after_request
    def _headers(resp):
        h = resp.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("X-Frame-Options", "DENY")
        public = request.path.startswith(("/pub/", "/static/")) or request.endpoint in ("ui.brand_logo", "ui.favicon")
        if not public:
            # Pages are per person (sign-in, CSRF token). Never let a shared
            # cache keep one, whatever the Flask version does about Vary
            # (CVE-2023-30861, CVE-2026-27205 in the EL9 Flask 2.0.3).
            h["Cache-Control"] = "private, no-store"
            h.add("Vary", "Cookie")
        return resp

    @app.teardown_appcontext
    def _cleanup(exc):
        Session.remove()

    @app.before_request
    def _identify():
        g.db = Session()
        g.user = _current_user(app, g.db)
        g.access = authz.Access(g.db, g.user)
        if request.endpoint in ("static", "pub.config_index", "pub.config", "pub.auto",
                                "dev.login", "dev.login_as", "ui.brand_logo", "ui.favicon"):
            return None
        if request.endpoint == "mcp_http.endpoint":      # a bearer token, checked there; no cookie, no CSRF
            return None
        if g.user is None:
            if app.config["AUTH"] == "dev":
                return redirect(url_for("dev.login"))
            abort(401)
        if not g.user.active:
            abort(403, "This account has been disabled.")
        if request.method == "POST":
            sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token")
            if not sent or not secrets.compare_digest(sent, cookie.get("csrf", "")):
                abort(400, "Your session expired; reload the page and try again.")
        return None

    @app.context_processor
    def _helpers():
        if "csrf" not in cookie:
            cookie["csrf"] = secrets.token_hex(16)
        brand = branding.get(g.db, app.config["SITE_NAME"]) if g.get("db") is not None else \
            dict(branding.DEFAULTS, site_name=app.config["SITE_NAME"], has_logo=False)
        return {"user": g.get("user"), "access": g.get("access"), "csrf": cookie["csrf"],
                "brand": brand, "site_name": brand["site_name"], "auth_mode": app.config["AUTH"],
                "app_version": __import__("pwa").__version__, "issues_url": app.config["ISSUES_URL"], "about_paragraphs": branding.paragraphs,
                "scopes": authz.SCOPES, "public_url": app.config["PUBLIC_URL"].rstrip("/"),
                "signout_url": _signout_url()}

    def _signout_url():
        """The sign-out link, only for people signed in through mod_auth_openidc.

        It passes the CILogon claims to each request (OIDCPassClaimsAs environment), so their
        presence says the sign-in is an OIDC session that can be ended. Password sign-in (Apache
        Basic) cannot be ended by a link, and dev mode has its own "switch user".
        """
        if app.config["AUTH"] != "oidc" or not app.config.get("SIGNOUT_URL"):
            return None
        if not any(k.startswith("OIDC_CLAIM_") for k in request.environ):
            return None
        return app.config["SIGNOUT_URL"]

    @app.template_filter("ago")
    def _ago(when):
        if not when:
            return "never"
        s = (datetime.datetime.utcnow() - when).total_seconds()
        for unit, size in (("year", 31536000), ("month", 2592000), ("day", 86400),
                           ("hour", 3600), ("minute", 60)):
            if s >= size:
                n = int(s // size)
                return "%d %s%s ago" % (n, unit, "" if n == 1 else "s")
        return "just now"

    @app.template_filter("duration")
    def _duration(iso):
        from ..specforms import iso_to_seconds
        try:
            s = iso_to_seconds(iso)
        except (ValueError, TypeError):
            return iso or ""
        for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
            if s >= size and s % size == 0:
                n = int(s // size)
                return "%d %s%s" % (n, unit, "" if n == 1 else "s")
        return "%g seconds" % s

    from werkzeug.exceptions import Forbidden
    from .. import ops

    @app.errorhandler(405)
    def _form_replayed_as_get(exc):
        """A GET to an address that only takes form posts.

        This is what a form submission turns into when the sign-in had expired: Apache sends the
        browser to CILogon, and on the way back the browser asks for the same address with GET,
        without the form.  Say so and go to the nearest page instead of a bare 405.
        """
        if request.method != "GET" or g.get("user") is None:
            return exc
        adapter = app.url_map.bind_to_environ(request.environ)
        path = request.path.rstrip("/")
        while path:
            path = path.rsplit("/", 1)[0]
            try:
                adapter.match(path or "/", method="GET")
                break
            except Exception:
                continue
        flash("That form was not saved: your sign-in had expired. Please fill it in and send it again.", "error")
        return redirect(path or "/")

    @app.errorhandler(ops.Denied)
    def _denied(e):          # a permission check in pwa.ops: the same page as abort(403, ...)
        return Forbidden(str(e))

    from . import mcp_http, views
    for bp in views.blueprints + [mcp_http.bp]:
        app.register_blueprint(bp)
    return app


def _current_user(app, session):
    """The signed-in person, created on first sight.  None if nobody is signed in."""
    cfg = app.config
    if cfg["AUTH"] == "dev":
        uid = cookie.get("uid")
        return session.get(m.User, uid) if uid else None
    env = request.environ
    subject = env.get(cfg["OIDC_SUBJECT"])
    if not subject:
        return None
    name, email, idp = (env.get(cfg[k]) for k in ("OIDC_NAME", "OIDC_EMAIL", "OIDC_IDP"))
    user = session.query(m.User).filter_by(subject=subject).one_or_none()
    if user is None:
        alias = session.get(m.UserIdentity, subject)
        user = alias.user if alias else None
    if user is None:
        user = m.User(subject=subject, name=name, email=email, idp=idp,
                      is_admin=subject in cfg["ADMINS"] or (email or "") in cfg["ADMINS"])
        session.add(user)
        audit(session, user, "first-login", object_type="user", label=name or email or subject,
              detail={"idp": idp, "admin": user.is_admin})
    else:
        user.name, user.email, user.idp = name or user.name, email or user.email, idp or user.idp
    now = datetime.datetime.utcnow()
    if not user.last_login or (now - user.last_login).total_seconds() > 300:
        user.last_login = now
    session.commit()
    return user


def publish_now(app, session):
    """Re-render and publish after a change.  Returns the publisher's result."""
    return publisher.publish_all(session, app.config["PUBLISH_DIR"], app.config["PUBLIC_URL"],
                                 merge=app.config.get("MERGE_DUPLICATES") or ())
