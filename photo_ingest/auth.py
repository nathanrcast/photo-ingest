import hmac
import os
import secrets
import time

from flask import Blueprint, abort, current_app, jsonify, redirect, render_template, request, session, url_for

bp = Blueprint("auth", __name__)
OPEN_ENDPOINTS = {"auth.login", "auth.login_post", "health", "static"}
CSRF_HEADER = "X-Photo-Ingest"


def secret_key(state) -> bytes:
    path = state / "secret.key"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes()
    with os.fdopen(fd, "wb") as f:
        key = secrets.token_bytes(32)
        f.write(key)
    return key


@bp.before_app_request
def guard():
    host = request.host.rsplit(":", 1)[0].lower()
    if host not in current_app.config["CFG"].allowed_hosts:
        abort(400, "unknown host")
    if request.endpoint in OPEN_ENDPOINTS:
        return None
    is_api = request.path.startswith("/api/")
    if not session.get("ok"):
        if is_api:
            return jsonify(error="login required"), 401
        return redirect(url_for("auth.login"))
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "1":
        return jsonify(error=f"missing {CSRF_HEADER} header"), 403
    return None


@bp.get("/login")
def login():
    return render_template("login.html", failed=False)


@bp.post("/login")
def login_post():
    given = request.form.get("password", "").encode()
    if not hmac.compare_digest(given, current_app.config["CFG"].password.encode()):
        time.sleep(0.5)
        return render_template("login.html", failed=True), 401
    session.clear()
    session["ok"] = True
    session.permanent = True
    return redirect("/")
