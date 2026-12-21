import os
from pathlib import Path


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "postgresql+psycopg://postgres:postgres@localhost:5432/golden")
    # Hosts (Render, Railway, Neon) hand out postgres:// URLs; SQLAlchemy needs the driver name.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _api_keys() -> dict[str, str]:
    """API_KEYS="key1:tenant_a,key2:tenant_b" -> {key: tenant}."""
    raw = os.getenv("API_KEYS", "dev-palmetto-key:palmetto,dev-other-key:other")
    pairs = (item.split(":", 1) for item in raw.split(",") if ":" in item)
    return {key.strip(): tenant.strip() for key, tenant in pairs}


DATABASE_URL = _database_url()
API_KEYS = _api_keys()
SEED_TENANT = os.getenv("SEED_TENANT", "palmetto")  # empty string disables startup ingest
DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
ACCEPT_V2 = os.getenv("ACCEPT_V2", "true").strip().lower() in ("1", "true", "yes")  # false: ignore v2 files
DEFAULT_SOURCE = "atlasyn"  # used when a row carries no `source` field
