"""Intégrité et traçabilité des fichiers produits : SHA-256, métadonnées JSON, contrôle de complétude."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from ntl_diagnostic.results import Check

CHUNK_SIZE = 1024 * 1024
DUMP_MARKER = b"-- Dump completed"
_SHA256 = re.compile(r"[0-9a-f]{64}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checksum_path(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def metadata_path(path: Path) -> Path:
    return path.with_name(path.name + ".json")


def write_text_atomic(path: Path, content: str) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
            file.write(content)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def write_json(path: Path, data: dict[str, Any]) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def write_checksum(path: Path, digest: str) -> None:
    # Format compatible avec « sha256sum -c » sous Linux.
    write_text_atomic(checksum_path(path), f"{digest}  {path.name}\n")


def write_metadata(path: Path, data: dict[str, Any]) -> None:
    write_json(metadata_path(path), data)


def read_checksum(path: Path) -> str:
    fields = checksum_path(path).read_text(encoding="utf-8").split()
    if not fields or not _SHA256.fullmatch(fields[0].lower()):
        raise ValueError("Empreinte SHA-256 illisible")
    return fields[0].lower()


def is_dump_complete(path: Path) -> bool:
    size = path.stat().st_size
    if size == 0:
        return False
    with open(path, "rb") as file:
        file.seek(max(0, size - 4096))
        return DUMP_MARKER in file.read()


def verify_file(path: Path) -> Check:
    target = str(path)
    if not path.is_file():
        return Check(target, "verification", "CRITICAL", "Fichier introuvable")
    if not checksum_path(path).is_file():
        return Check(target, "verification", "UNKNOWN", "Fichier d'empreinte .sha256 absent")
    try:
        expected = read_checksum(path)
        actual = sha256_file(path)
        details = {"expected_sha256": expected, "actual_sha256": actual, "size_bytes": path.stat().st_size}
        if expected != actual:
            return Check(target, "verification", "CRITICAL",
                         "Empreinte différente : fichier modifié ou corrompu", details)
        if path.suffix == ".sql" and not is_dump_complete(path):
            return Check(target, "verification", "CRITICAL", "Dump incomplet : marqueur de fin absent", details)
    except (OSError, UnicodeError, ValueError) as exc:
        return Check(target, "verification", "UNKNOWN", f"Vérification impossible : {exc}")
    return Check(target, "verification", "OK", "Intégrité vérifiée", details)
