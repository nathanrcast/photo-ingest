import os
from dataclasses import dataclass
from pathlib import Path

CHUNK_SIZE = 16 * 1024 * 1024
HEADER_SIZE = 256 * 1024
MIN_FREE_BYTES = 50 * 1024**3
PART_DIR = ".photo-ingest"


@dataclass(frozen=True)
class Config:
    library: Path
    state: Path
    password: str
    allowed_hosts: frozenset[str]
    cookie_secure: bool = True
    timezone: str = "UTC"
    min_free_bytes: int = MIN_FREE_BYTES
    seed_name: str = ""
    seed_folder: str = ""

    @property
    def db_path(self) -> Path:
        return self.state / "photo-ingest.db"


def from_env() -> Config:
    password = os.environ.get("PHOTO_INGEST_PASSWORD", "")
    if len(password) < 8:
        raise SystemExit("PHOTO_INGEST_PASSWORD must be set to at least 8 characters")
    hosts = os.environ.get("PHOTO_INGEST_HOSTS", "localhost,127.0.0.1")
    return Config(
        library=Path(os.environ.get("PHOTO_INGEST_LIBRARY", "/library")),
        state=Path(os.environ.get("PHOTO_INGEST_STATE", "/state")),
        password=password,
        allowed_hosts=frozenset(h.strip().lower() for h in hosts.split(",") if h.strip()),
        cookie_secure=os.environ.get("PHOTO_INGEST_COOKIE_SECURE", "1") != "0",
        timezone=os.environ.get("PHOTO_INGEST_TZ", "UTC"),
        seed_name=os.environ.get("PHOTO_INGEST_SEED_NAME", ""),
        seed_folder=os.environ.get("PHOTO_INGEST_SEED_FOLDER", ""),
    )
