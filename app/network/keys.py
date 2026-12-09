import argparse
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat


def generate(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    paths = [directory / f"{node}.{suffix}" for node in "ABC" for suffix in ("key", "pub")]
    if any(path.exists() for path in paths):
        raise ValueError("Refusing to overwrite existing node keys")
    for node in "ABC":
        key = Ed25519PrivateKey.generate()
        for suffix, raw in (("key", key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())),
                            ("pub", key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))):
            path = directory / f"{node}.{suffix}"
            with path.open("xb") as stream:
                stream.write(raw)
            if suffix == "key":
                path.chmod(0o600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create A/B/C Ed25519 raw keys in an ignored secrets directory")
    parser.add_argument("--directory", type=Path, default=Path("secrets/nodes"))
    generate(parser.parse_args().directory)
