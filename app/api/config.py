import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_url: str
    jwt_secret: str
    jwt_ttl_seconds: int
    cors_origins: tuple[str, ...]
    file_storage_path: Path
    max_upload_bytes: int


def load_settings() -> Settings:
    database_url = os.getenv("DATABASE_URL", "")
    jwt_secret = os.getenv("JWT_SECRET", "")
    if not database_url:
        raise RuntimeError("DATABASE_URL не задан")
    if len(jwt_secret.encode("utf-8")) < 32:
        raise RuntimeError("JWT_SECRET должен содержать не менее 32 байт")

    origins = tuple(
        origin.strip()
        for origin in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")
        if origin.strip()
    )
    return Settings(
        database_url=database_url,
        jwt_secret=jwt_secret,
        jwt_ttl_seconds=int(os.getenv("JWT_TTL_SECONDS", "86400")),
        cors_origins=origins,
        file_storage_path=Path(os.getenv("FILE_STORAGE_PATH", "storage/files")),
        max_upload_bytes=int(os.getenv("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024))),
    )
