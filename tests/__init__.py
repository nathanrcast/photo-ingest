import tempfile
from pathlib import Path

from photo_ingest.app import create_app
from photo_ingest.config import Config

PASSWORD = "test-password"
HEADERS = {"X-Photo-Ingest": "1"}


def make_config(base: Path, **kw) -> Config:
    library, state = base / "library", base / "state"
    library.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    return Config(library=library, state=state, password=PASSWORD, allowed_hosts=frozenset({"localhost"}),
                  **{"cookie_secure": False, "min_free_bytes": 0, "timezone": "Etc/GMT+7", **kw})


def temp_config(case, **kw) -> Config:
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    return make_config(Path(tmp.name).resolve(), **kw)


def client_for(cfg: Config, login: bool = True):
    client = create_app(cfg).test_client()
    if login:
        client.post("/login", data={"password": PASSWORD})
    return client
