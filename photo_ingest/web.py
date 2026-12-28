from flask import current_app, g

from photo_ingest import db
from photo_ingest.config import Config


def cfg() -> Config:
    return current_app.config["CFG"]


def conn():
    if "conn" not in g:
        g.conn = db.connect(cfg().db_path)
    return g.conn
