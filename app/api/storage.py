import hashlib
import os
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import UploadFile

from app.api.config import Settings

CHUNK_SIZE = 64 * 1024


class FileTooLargeError(ValueError):
    pass


def clean_filename(filename: str | None) -> str:
    name = (filename or "file").replace("\\", "/").split("/")[-1]
    name = "".join(character for character in name if character.isprintable())
    return name.strip()[:255] or "file"


async def store_upload(file: UploadFile, settings: Settings) -> tuple[str, int, str]:
    root = settings.file_storage_path.resolve()
    root.mkdir(parents=True, exist_ok=True)
    storage_key = str(uuid4())
    temporary_path: Path | None = None
    digest = hashlib.blake2b(digest_size=32)
    size = 0

    try:
        with tempfile.NamedTemporaryFile(dir=root, prefix=".upload-", delete=False) as output:
            temporary_path = Path(output.name)
            while chunk := await file.read(CHUNK_SIZE):
                size += len(chunk)
                if size > settings.max_upload_bytes:
                    raise FileTooLargeError("Файл превышает допустимый размер")
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())

        os.replace(temporary_path, root / storage_key)
        return storage_key, size, digest.hexdigest()
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()


def file_path(settings: Settings, storage_key: str) -> Path:
    try:
        if str(UUID(storage_key)) != storage_key:
            raise ValueError
    except ValueError as exception:
        raise ValueError("Некорректный ключ файла") from exception
    return settings.file_storage_path.resolve() / storage_key


def hash_file(path: Path) -> str:
    digest = hashlib.blake2b(digest_size=32)
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()
