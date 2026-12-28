import logging
import os
from datetime import timedelta

from flask import Flask, g, jsonify
from werkzeug.exceptions import HTTPException

from photo_ingest import auth, config, db, pages, profiles, sessions


def create_app(cfg: config.Config) -> Flask:
    app = Flask(__name__)
    if not cfg.library.is_dir():
        raise SystemExit(f"library folder {cfg.library} is missing")
    db.init(cfg.db_path)
    app.config.update(
        CFG=cfg,
        SECRET_KEY=auth.secret_key(cfg.state),
        SESSION_COOKIE_SECURE=cfg.cookie_secure,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(days=90),
        MAX_CONTENT_LENGTH=config.CHUNK_SIZE + 1024 * 1024,
    )
    for module in (auth, pages, profiles, sessions):
        app.register_blueprint(module.bp)
    profiles.seed(cfg)
    sessions.startup(cfg)

    @app.get("/healthz")
    def health():
        return ("ok", 200) if cfg.library.is_dir() else ("library missing", 503)

    @app.teardown_appcontext
    def close(_exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.errorhandler(HTTPException)
    def http_error(e):
        return jsonify(error=e.description), e.code

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob: data:; worker-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    return app


def main() -> None:
    import waitress

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.umask(0o002)
    app = create_app(config.from_env())
    waitress.serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threads=12,
                   channel_timeout=300, max_request_body_size=config.CHUNK_SIZE + 2 * 1024 * 1024)


if __name__ == "__main__":
    main()
