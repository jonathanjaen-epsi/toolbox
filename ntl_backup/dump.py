"""Sauvegarde logique complète de la base au format SQL via mysqldump."""
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from ntl_diagnostic.config import ConfigError
from ntl_diagnostic.results import Check

from .config import BackupSettings, password
from .integrity import is_dump_complete, sha256_file, write_checksum, write_metadata

SERVICE = "sauvegarde-sql"
# --single-transaction : instantané cohérent InnoDB sans verrouiller les tables (le WMS reste disponible).
DUMP_OPTIONS = [
    "--single-transaction",
    "--quick",
    "--routines",
    "--triggers",
    "--events",
    "--no-tablespaces",
    "--hex-blob",
    "--default-character-set=utf8mb4",
]


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def option_file_value(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_defaults_file(secret: str) -> str:
    """Fichier d'options temporaire (droits 0600) : le mot de passe n'apparaît pas dans la ligne de commande."""
    descriptor, path = tempfile.mkstemp(prefix="ntl-backup-", suffix=".cnf")
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(f"[client]\npassword={option_file_value(secret)}\n")
    return path


def build_command(executable: str, settings: BackupSettings, defaults_file: str, result_file: Path) -> list[str]:
    command = [
        executable,
        f"--defaults-extra-file={defaults_file}",  # doit être la première option
        f"--host={settings.host}",
        f"--port={settings.port}",
        f"--user={settings.user}",
        *DUMP_OPTIONS,
        f"--result-file={result_file}",
    ]
    if settings.tls:
        command += ["--ssl-mode=VERIFY_IDENTITY", f"--ssl-ca={settings.ca_file}"]
    command.append(settings.database)
    return command


def run_dump(settings: BackupSettings) -> Check:
    started = time.monotonic()
    started_at = datetime.now(timezone.utc)
    target = settings.target

    try:
        secret = password(settings)
    except ConfigError as exc:
        return Check(target, SERVICE, "UNKNOWN", str(exc))

    executable = shutil.which(settings.mysqldump)
    if executable is None:
        return Check(target, SERVICE, "UNKNOWN",
                     f"Exécutable {settings.mysqldump} introuvable (installer le client MySQL)")

    try:
        settings.output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return Check(target, SERVICE, "UNKNOWN", f"Dossier de sortie inutilisable : {exc}")

    final = settings.output_dir / f"{settings.database}_{started_at:%Y%m%dT%H%M%SZ}.sql"
    partial = final.with_name(final.name + ".partial")

    defaults_file = write_defaults_file(secret)
    try:
        process = subprocess.run(
            build_command(executable, settings, defaults_file, partial),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=settings.dump_timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Sauvegarde interrompue après {settings.dump_timeout:g} s")
    except OSError as exc:
        _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Lancement de mysqldump impossible : {exc}")
    finally:
        _remove(Path(defaults_file))

    stderr = process.stderr.strip()[-2000:]
    if process.returncode != 0:
        _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"mysqldump a échoué (code {process.returncode})",
                     {"stderr": stderr})

    try:
        if not partial.is_file() or not is_dump_complete(partial):
            _remove(partial)
            return Check(target, SERVICE, "CRITICAL", "Dump incomplet : marqueur de fin absent")
        os.replace(partial, final)
        digest = sha256_file(final)
        write_checksum(final, digest)
        status = "WARNING" if stderr else "OK"
        message = f"Sauvegarde SQL créée : {final.name}" + (" (avertissements mysqldump)" if stderr else "")
        details = {
            "file": str(final.resolve()),
            "database": settings.database,
            "size_bytes": final.stat().st_size,
            "sha256": digest,
            "started_at": started_at.isoformat(),
            "duration_s": round(time.monotonic() - started, 3),
            "tool": "mysqldump",
            "options": DUMP_OPTIONS,
        }
        if stderr:
            details["stderr"] = stderr
        write_metadata(final, {"service": SERVICE, "target": target, "status": status, "message": message, **details})
    except OSError as exc:
        _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Finalisation de la sauvegarde impossible : {exc}")
    return Check(target, SERVICE, status, message, details)
