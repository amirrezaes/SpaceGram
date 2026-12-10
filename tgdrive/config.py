"""Service configuration (environment variables, prefix ``TGDRIVE_``)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TGDRIVE_", env_file=".env", extra="ignore", env_ignore_empty=True)

    # Paths ---------------------------------------------------------------
    data_dir: Path = Path("/data")
    """Persistent volume: database, Telegram session, vault, caches."""
    sync_root: Path = Path("/sync")
    """Folder Sync mappings may only point inside this directory (mounted volume)."""

    # HTTP ----------------------------------------------------------------
    host: str = "0.0.0.0"
    port: int = 8080
    public_url: str | None = None
    """External base URL (e.g. https://drive.example.com) used for share/WebDAV links."""
    trust_proxy_headers: bool = False
    """Honour X-Forwarded-* (set when behind a reverse proxy)."""
    secure_cookies: bool = False
    """Mark the UI session cookie Secure (enable when served over HTTPS)."""

    # Web UI login ----------------------------------------------------------
    admin_password: str | None = None
    """If set, overrides the password configured on first run."""
    session_secret: str | None = None
    """Cookie signing key; generated and persisted in data_dir when omitted."""
    session_ttl_hours: int = 24 * 7

    # Telegram (optional: can also be entered in the UI) -------------------
    api_id: int | None = None
    api_hash: str | None = None

    # Transfers -------------------------------------------------------------
    max_concurrent_uploads: int = Field(3, ge=1, le=32)
    max_concurrent_downloads: int = Field(3, ge=1, le=32)
    upload_part_kb: int = 512

    # Caches ----------------------------------------------------------------
    thumbnail_cache_mb: int = 256
    staging_min_free_mb: int = 256

    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "tgdrive.db"

    @property
    def session_path(self) -> Path:
        return self.data_dir / "telegram.session"

    @property
    def vault_path(self) -> Path:
        return self.data_dir / "vault.tdvault"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    @property
    def thumb_dir(self) -> Path:
        return self.data_dir / "cache" / "thumbnails"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.staging_dir, self.thumb_dir):
            d.mkdir(parents=True, exist_ok=True)
        try:  # the data directory holds credentials; existing volumes may have been created world-readable
            self.data_dir.chmod(0o700)
        except OSError:
            pass


@lru_cache
def get_settings() -> Settings:
    return Settings()
