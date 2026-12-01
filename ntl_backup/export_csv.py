"""Export d'une table de la base WMS au format CSV."""
import csv
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import mysql.connector

from ntl_diagnostic.config import ConfigError
from ntl_diagnostic.results import Check

from .config import BackupSettings, password
from .integrity import sha256_file, write_checksum, write_metadata

SERVICE = "export-csv"
BATCH_SIZE = 1000
# utf-8-sig + « ; » : le fichier s'ouvre correctement dans un Excel français.
CSV_ENCODING = "utf-8-sig"


def connect(settings: BackupSettings, secret: str):
    options: dict[str, Any] = {
        "host": settings.host,
        "port": settings.port,
        "user": settings.user,
        "password": secret,
        "database": settings.database,
        "connection_timeout": max(1, int(settings.timeout)),
        "charset": "utf8mb4",
        "autocommit": True,
    }
    if settings.tls:
        options.update(ssl_ca=settings.ca_file, ssl_verify_cert=True, ssl_verify_identity=True)
    return mysql.connector.connect(**options)


def quote_identifier(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def fetch_tables(connection, database: str) -> list[str]:
    cursor = connection.cursor()
    try:
        cursor.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY table_name",
            (database,),
        )
        return [row[0] for row in cursor.fetchall()]
    finally:
        cursor.close()


def list_tables(settings: BackupSettings) -> Check:
    try:
        secret = password(settings)
    except ConfigError as exc:
        return Check(settings.target, "tables", "UNKNOWN", str(exc))
    try:
        connection = connect(settings, secret)
        try:
            tables = fetch_tables(connection, settings.database)
        finally:
            connection.close()
    except mysql.connector.Error as exc:
        return Check(settings.target, "tables", "CRITICAL", f"Erreur MySQL : {exc}")
    return Check(settings.target, "tables", "OK", f"{len(tables)} table(s) dans {settings.database}",
                 {"tables": tables})


def csv_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    return value


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def export_table(settings: BackupSettings, table: str) -> Check:
    started = time.monotonic()
    started_at = datetime.now(timezone.utc)
    target = f"{settings.target}.{table}"

    try:
        secret = password(settings)
    except ConfigError as exc:
        return Check(target, SERVICE, "UNKNOWN", str(exc))

    try:
        settings.output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return Check(target, SERVICE, "UNKNOWN", f"Dossier de sortie inutilisable : {exc}")

    try:
        connection = connect(settings, secret)
    except mysql.connector.Error as exc:
        return Check(target, SERVICE, "CRITICAL", f"Connexion MySQL impossible : {exc}")

    partial = None
    try:
        # Le nom de table n'est accepté que s'il existe réellement dans la base (pas d'injection SQL possible).
        if table not in fetch_tables(connection, settings.database):
            return Check(target, SERVICE, "UNKNOWN", f"Table « {table} » inexistante dans {settings.database}")

        final = settings.output_dir / f"{settings.database}_{table}_{started_at:%Y%m%dT%H%M%SZ}.csv"
        partial = final.with_name(final.name + ".partial")
        quoted = quote_identifier(table)

        # Même instantané pour le comptage et la lecture : le contrôle du nombre de lignes est fiable.
        connection.start_transaction(consistent_snapshot=True, isolation_level="REPEATABLE READ", readonly=True)
        cursor = connection.cursor()
        try:
            cursor.execute(f"SELECT COUNT(*) FROM {quoted}")
            expected = cursor.fetchall()[0][0]
            cursor.execute(f"SELECT * FROM {quoted}")
            columns = [column[0] for column in cursor.description]
            written = 0
            with open(partial, "w", encoding=CSV_ENCODING, newline="") as file:
                writer = csv.writer(file, delimiter=settings.csv_delimiter)
                writer.writerow(columns)
                while rows := cursor.fetchmany(BATCH_SIZE):
                    writer.writerows([csv_value(value) for value in row] for row in rows)
                    written += len(rows)
        finally:
            cursor.close()
        connection.rollback()

        if written != expected:
            _remove(partial)
            return Check(target, SERVICE, "CRITICAL",
                         f"Export incomplet : {written} ligne(s) écrite(s) sur {expected}",
                         {"expected_rows": expected, "written_rows": written})

        os.replace(partial, final)
        digest = sha256_file(final)
        write_checksum(final, digest)
        message = f"Export CSV créé : {final.name} ({written} ligne(s))"
        details = {
            "file": str(final.resolve()),
            "database": settings.database,
            "table": table,
            "rows": written,
            "columns": columns,
            "size_bytes": final.stat().st_size,
            "sha256": digest,
            "encoding": CSV_ENCODING,
            "delimiter": settings.csv_delimiter,
            "started_at": started_at.isoformat(),
            "duration_s": round(time.monotonic() - started, 3),
        }
        write_metadata(final, {"service": SERVICE, "target": target, "status": "OK", "message": message, **details})
        return Check(target, SERVICE, "OK", message, details)
    except mysql.connector.Error as exc:
        if partial:
            _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Erreur MySQL : {exc}")
    except OSError as exc:
        if partial:
            _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Écriture du fichier impossible : {exc}")
    finally:
        connection.close()
