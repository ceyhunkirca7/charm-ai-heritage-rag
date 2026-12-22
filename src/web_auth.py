"""
web_auth.py — sign-in, sign-up, guest sessions and access rules for the Flask app

Every route says who may use it with @allow(...). A route without @allow is refused for
everyone, so a new route can never become public by mistake.

The session is a signed cookie that JavaScript cannot read (HttpOnly, SameSite=Lax).
On every request the account is read again from the database, so a deleted account, a
changed password or role, or an expired guest is signed out at once.
"""
import logging
import math
import os
import threading
import time
from collections import deque
from urllib.parse import urlparse

from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, session, url_for

import auth

log = logging.getLogger("charm")

LINK_DOWNLOADS_PER_HOUR = 20          # documents an account may add from links in an hour
# Questions in an hour; admins have no limit. The limit per address counts all its users and guests
# together, so that starting new guest sessions does not get around the limit per account.
QUESTIONS_PER_HOUR = {"guest": 50, "user": 100, "address": 200}
RATINGS_PER_HOUR = 200                # likes and dislikes of an account in an hour
ANYONE = "anyone"                     # no sign-in needed
SIGNED_IN = ("admin", "user", "guest")

bp = Blueprint("auth", __name__)


def allow(*roles):
    """Marks which roles may use a route; @allow(ANYONE) makes it public."""
    def decorator(view):
        view.allowed_roles = frozenset(roles)
        return view
    return decorator


def env_flag(name, default):
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def init_app(app, store):
    """Connects the account database, the session cookie settings and the access check to app."""
    app.config["USER_STORE"] = store
    app.config.setdefault("ALLOW_REGISTRATION", env_flag("ALLOW_REGISTRATION", True))
    app.config.setdefault("ALLOW_GUESTS", env_flag("ALLOW_GUESTS", True))
    app.config.update(
        SESSION_COOKIE_NAME="charm_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # Set SESSION_COOKIE_SECURE=1 when the site is served over HTTPS
        SESSION_COOKIE_SECURE=env_flag("SESSION_COOKIE_SECURE", False),
        PERMANENT_SESSION_LIFETIME=max(auth.SESSION_LIFETIME.values()),
    )
    reset_limits(app)

    # Behind a reverse proxy (e.g. nginx), the client's address arrives in X-Forwarded-For.
    # Trust it only when TRUSTED_PROXY_COUNT says how many proxies are in front of the app.
    proxies = int(os.getenv("TRUSTED_PROXY_COUNT", "0") or 0)
    if proxies > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxies, x_proto=proxies)

    app.register_blueprint(bp)
    app.before_request(_check_access)


# ── Attempt limits ─────────────────────────────────────────────────────────────
# Counted in memory, so they start from zero when the app restarts; enough for the single
# server process the app runs as.
# Above this many keys, keys whose events have all expired are dropped
_MAX_KEYS = 10_000


class SlidingWindowLimiter:
    """Allows at most `limit` events per `window` seconds for each key (for example an IP address)."""

    def __init__(self, limit, window, clock=time.time):
        self.limit = limit
        self.window = window
        self.clock = clock
        self._events = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        """Events of key still inside the window; drops the key when none are left."""
        events = self._events.get(key)
        if events is None:
            return None
        while events and events[0] <= now - self.window:
            events.popleft()
        if not events:
            del self._events[key]
            return None
        return events

    def retry_after(self, key):
        """Seconds until key may have another event; 0 when it may have one now."""
        now = self.clock()
        with self._lock:
            events = self._recent(key, now)
            if events is None or len(events) < self.limit:
                return 0
            return max(1, math.ceil(events[0] + self.window - now))

    def hit(self, key):
        """Records one event for key."""
        now = self.clock()
        with self._lock:
            self._recent(key, now)
            # maxlen keeps memory bounded even if hit() is called while the key is blocked
            self._events.setdefault(key, deque(maxlen=self.limit)).append(now)
            if len(self._events) > _MAX_KEYS:
                for other in list(self._events):
                    self._recent(other, now)

    def reset(self, key):
        """Forgets the events of key (for example after a successful sign-in)."""
        with self._lock:
            self._events.pop(key, None)


def reset_limits(app, clock=time.time):
    """Fresh attempt counters (the tests pass a fake clock)."""
    app.extensions["charm_limits"] = {
        "login_user": SlidingWindowLimiter(5, 15 * 60, clock),   # failed sign-ins per address + username
        "login_ip":   SlidingWindowLimiter(20, 15 * 60, clock),  # failed sign-ins per address
        "register":   SlidingWindowLimiter(5, 3600, clock),      # sign-ups per address
        "guest":      SlidingWindowLimiter(20, 3600, clock),     # guest sessions per address
        "link":       SlidingWindowLimiter(LINK_DOWNLOADS_PER_HOUR, 3600, clock),  # link downloads per account
        "feedback":   SlidingWindowLimiter(RATINGS_PER_HOUR, 3600, clock),  # ratings per account
        **{f"ask_{who}": SlidingWindowLimiter(limit, 3600, clock) for who, limit in QUESTIONS_PER_HOUR.items()},
    }


def store():
    return current_app.config["USER_STORE"]


def current_user():
    return g.get("user")


def _limits():
    return current_app.extensions["charm_limits"]


def _client_ip():
    return request.remote_addr or "unknown"


def error(status, code, message):
    """JSON error with a stable code the web page translates."""
    return jsonify({"error": message, "code": code}), status


def count_link_download(account_id):
    """Counts one document added from a link. Each link makes the server connect somewhere, so an
    account may add only LINK_DOWNLOADS_PER_HOUR per hour: returns a 429 response once it has, else None."""
    return _count("link", account_id)


def count_rating(account_id):
    return _count("feedback", account_id)


def _count(name, key):
    limiter = _limits()[name]
    wait = limiter.retry_after(key)
    if wait:
        return _too_many(wait)
    limiter.hit(key)
    return None


def count_question(user):
    """Counts one question against QUESTIONS_PER_HOUR: returns a 429 response when a limit is reached, else None."""
    if user.is_admin:
        return None
    counters = [(_limits()[f"ask_{user.role}"], user.id), (_limits()["ask_address"], _client_ip())]
    wait = max(limiter.retry_after(key) for limiter, key in counters)
    if wait:
        return _too_many(wait, "too_many_questions", "You have reached the hourly question limit.")
    for limiter, key in counters:
        limiter.hit(key)
    return None


def _too_many(wait, code="too_many_attempts", reason="Too many attempts."):
    minutes = max(1, math.ceil(wait / 60))
    response = jsonify({
        "error": f"{reason} Please try again in {minutes} minute(s).",
        "code": code,
        "retry_after": wait,
    })
    response.status_code = 429
    response.headers["Retry-After"] = str(wait)
    return response


# ── Access check (runs before every request) ──────────────────────────────────
def _same_origin():
    """False for requests another website makes the browser send (CSRF)."""
    origin = request.headers.get("Origin")
    if origin:
        return urlparse(origin).netloc == request.host
    # Browsers that send no Origin still mark cross-site requests in Sec-Fetch-Site
    return request.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")


def _session_user():
    """(account, problem) for the session cookie; problem is 'session_expired' or None."""
    user_id = session.get("uid")
    if not user_id:
        return None, None
    users = store()
    user = users.get(user_id)
    now = users.clock()
    valid = (
        user is not None
        and user.session_version == session.get("sv")
        and not user.is_expired(now)
        and now - session.get("iat", 0) <= auth.SESSION_LIFETIME.get(user.role, 0)
    )
    if not valid:
        if user is not None and user.role == "guest" and user.is_expired(now):
            delete_guest(user)
        session.clear()
        return None, "session_expired"
    return user, None


def _check_access():
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin():
        return error(403, "bad_origin", "Cross-site requests are not allowed.")
    if request.endpoint == "static":
        return None

    g.user, problem = _session_user()

    view = current_app.view_functions.get(request.endpoint)
    if view is None:  # unknown address: Flask answers 404/405
        return None
    roles = getattr(view, "allowed_roles", frozenset())
    if ANYONE in roles:
        return None

    if g.user is None:
        if request.path.startswith("/api/"):
            if problem:
                return error(401, problem, "Your session has expired. Please sign in again.")
            return error(401, "login_required", "Please sign in.")
        return redirect(url_for("auth.login_page", expired=1) if problem else url_for("auth.login_page"))

    if g.user.role not in roles:
        return error(403, "forbidden", "You do not have access to this.")
    return None


def _start_session(user):
    session.clear()
    session.permanent = True
    session["uid"] = user.id
    session["sv"] = user.session_version
    session["iat"] = store().clock()


def delete_guest(user):
    """A guest cannot sign in again, so their account goes when the session ends."""
    store().delete_user(user.id)
    accounts_deleted([user.id])


def accounts_deleted(ids):
    """Tells the rest of the app that these accounts are gone, so their uploaded documents are
    deleted too (app.py sets ON_ACCOUNTS_DELETED)."""
    hook = current_app.config.get("ON_ACCOUNTS_DELETED")
    if hook and ids:
        hook(list(ids))


def _credentials():
    data = request.get_json(silent=True) or {}
    username = data.get("username")
    password = data.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        return None, None
    username = username.strip()
    if not username or not password:
        return None, None
    return username, password


# ── Routes ────────────────────────────────────────────────────────────────────
@bp.route("/login")
@allow(ANYONE)
def login_page():
    if current_user() is not None:
        return redirect(url_for("index"))
    return render_template(
        "login.html",
        registration_open=current_app.config["ALLOW_REGISTRATION"],
        guests_open=current_app.config["ALLOW_GUESTS"],
        expired=request.args.get("expired") == "1",
    )


@bp.route("/legal")
@allow(ANYONE)
def legal_page():
    """Privacy notice (KVKK) and terms of use, in Turkish, or in English with ?lang=en."""
    return render_template("legal.html", lang="en" if request.args.get("lang") == "en" else "tr")


@bp.route("/api/auth/login", methods=["POST"])
@allow(ANYONE)
def login():
    username, password = _credentials()
    if username is None:
        return error(400, "missing_fields", "Enter your username and password.")

    ip = _client_ip()
    pair = (ip, username.lower())
    limits = _limits()
    wait = max(limits["login_user"].retry_after(pair), limits["login_ip"].retry_after(ip))
    if wait:
        return _too_many(wait)

    user = store().authenticate(username, password)
    if user is None:
        limits["login_user"].hit(pair)
        limits["login_ip"].hit(ip)
        log.warning("Failed sign-in from %s", ip)
        return error(401, "invalid_credentials", "Wrong username or password.")

    limits["login_user"].reset(pair)
    _start_session(user)
    return jsonify({"ok": True, "user": user.public()})


@bp.route("/api/auth/register", methods=["POST"])
@allow(ANYONE)
def register():
    if not current_app.config["ALLOW_REGISTRATION"]:
        return error(403, "registration_closed", "Sign-up is closed. Ask an administrator for an account.")
    username, password = _credentials()
    if username is None:
        return error(400, "missing_fields", "Enter a username and a password.")
    # The account's created_at is when the terms of use were accepted (/legal)
    if (request.get_json(silent=True) or {}).get("accept_terms") is not True:
        return error(400, "terms_not_accepted", "Accept the terms of use to sign up.")

    ip = _client_ip()
    limiter = _limits()["register"]
    wait = limiter.retry_after(ip)
    if wait:
        return _too_many(wait)

    try:
        user = store().create_user(username, password, role="user")
    except auth.AuthError as e:
        if e.code == "username_taken":
            limiter.hit(ip)  # counted, so the form cannot be used to list existing usernames quickly
            return error(409, e.code, str(e))
        return error(400, e.code, str(e))

    limiter.hit(ip)
    _start_session(user)
    log.info("New account '%s' from %s", user.username, ip)
    return jsonify({"ok": True, "user": user.public()}), 201


@bp.route("/api/auth/guest", methods=["POST"])
@allow(ANYONE)
def guest():
    if not current_app.config["ALLOW_GUESTS"]:
        return error(403, "guests_closed", "Guest access is turned off.")

    ip = _client_ip()
    limiter = _limits()["guest"]
    wait = limiter.retry_after(ip)
    if wait:
        return _too_many(wait)

    users = store()
    accounts_deleted(users.purge_expired_guests())
    try:
        user = users.create_guest()
    except auth.AuthError as e:
        return error(500, e.code, str(e))

    limiter.hit(ip)
    _start_session(user)
    return jsonify({"ok": True, "user": user.public()}), 201


@bp.route("/api/auth/logout", methods=["POST"])
@allow(ANYONE)
def logout():
    user = current_user()
    if user is not None and user.role == "guest":
        delete_guest(user)
    session.clear()
    return jsonify({"ok": True})


@bp.route("/api/auth/me")
@allow(*SIGNED_IN)
def me():
    return jsonify({"user": current_user().public()})
