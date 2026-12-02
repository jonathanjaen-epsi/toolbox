"""Sauvegarde logique complète de la base au format SQL, en Python pur (sans mysqldump).

Le fichier produit se restaure avec le client MySQL : mysql <base_cible> < fichier.sql
"""
import os
import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO

import mysql.connector

from .config import BackupSettings, ConfigError, password
from .db import connect, fetch_tables, quote_identifier
from .integrity import DUMP_MARKER, is_dump_complete, sha256_file, write_checksum, write_metadata
from .results import Check

SERVICE = "sauvegarde-sql"
TOOL = "ntl-backup (Python pur, mysql-connector)"
BATCH_ROWS = 1000
# Taille visée d'une instruction INSERT : très en dessous du max_allowed_packet par défaut de MySQL (64 Mo).
MAX_INSERT_CHARS = 1024 * 1024

_ESCAPES = str.maketrans({"\\": "\\\\", "'": "\\'", "\0": "\\0", "\n": "\\n", "\r": "\\r", "\x1a": "\\Z"})


class DumpTimeout(Exception):
    pass


class RowCountMismatch(Exception):
    def __init__(self, table: str, expected: int, written: int):
        super().__init__(f"Table « {table} » : {written} ligne(s) écrite(s) sur {expected}")
        self.details = {"table": table, "expected_rows": expected, "written_rows": written}


# --- Conversion des valeurs Python en littéraux SQL -------------------------------------------

def quote_string(value: str) -> str:
    return "'" + value.translate(_ESCAPES) + "'"


def format_timedelta(value: timedelta) -> str:
    """Colonne TIME : peut être négative ou dépasser 24 h (ex. '-00:01:30', '26:00:00')."""
    total = (value.days * 86400 + value.seconds) * 1_000_000 + value.microseconds
    sign = "-" if total < 0 else ""
    hours, rest = divmod(abs(total), 3_600_000_000)
    minutes, rest = divmod(rest, 60_000_000)
    seconds, micro = divmod(rest, 1_000_000)
    return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}" + (f".{micro:06d}" if micro else "")


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (bytes, bytearray)):
        return "X'" + bytes(value).hex() + "'"
    if isinstance(value, datetime):
        return quote_string(value.isoformat(sep=" "))
    if isinstance(value, (date, clock_time)):
        return quote_string(value.isoformat())
    if isinstance(value, timedelta):
        return quote_string(format_timedelta(value))
    if isinstance(value, (set, frozenset)):
        return quote_string(",".join(sorted(value)))
    return quote_string(str(value))


def _text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


def order_views(names: list[str], dependencies: dict[str, set[str]]) -> list[str]:
    """Une vue qui en utilise une autre doit être créée après elle."""
    ordered: list[str] = []
    done: set[str] = set()

    def visit(name: str, path: set[str]) -> None:
        if name in done or name in path:
            return
        path.add(name)
        for dependency in sorted(dependencies.get(name, ())):
            visit(dependency, path)
        path.discard(name)
        done.add(name)
        ordered.append(name)

    for name in sorted(names):
        visit(name, set())
    return ordered


# --- Écriture du dump -------------------------------------------------------------------------

class _Dumper:
    def __init__(self, connection, settings: BackupSettings, out: TextIO, deadline: float):
        self.connection = connection
        self.settings = settings
        self.database = settings.database
        self.out = out
        self.deadline = deadline
        self.cursor = connection.cursor()
        self.summary: dict[str, Any] = {
            "rows_per_table": {}, "views": [], "routines": [], "triggers": [], "events": [], "skipped": [],
        }

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise DumpTimeout()

    def names(self, query: str, params: tuple) -> list[tuple]:
        self.cursor.execute(query, params)
        return self.cursor.fetchall()

    def show_create(self, statement: str) -> dict[str, Any]:
        self.cursor.execute(statement)
        rows = self.cursor.fetchall()
        if not rows:
            raise LookupError("objet introuvable")
        return {column[0]: value for column, value in zip(self.cursor.description, rows[0])}

    def run(self, started_at: datetime) -> dict[str, Any]:
        # Les TIMESTAMP sont lus et réécrits en UTC : la restauration redonne exactement les mêmes instants.
        self.cursor.execute("SET SESSION time_zone = '+00:00'")
        self.cursor.execute("SELECT VERSION()")
        version = _text(self.cursor.fetchall()[0][0])
        self.summary["server_version"] = version

        # Instantané cohérent, en lecture seule : le WMS continue de travailler pendant la sauvegarde.
        self.connection.start_transaction(consistent_snapshot=True, isolation_level="REPEATABLE READ",
                                          readonly=True)
        self.header(version, started_at)
        for table in fetch_tables(self.connection, self.database):
            self.table(table)
            self.check_time()
        self.views()
        self.routines()
        self.triggers()   # après les données : ils ne se déclenchent pas pendant la restauration
        self.events()
        self.footer()
        self.connection.rollback()
        self.cursor.close()
        return self.summary

    def header(self, version: str, started_at: datetime) -> None:
        settings = self.settings
        self.out.write(
            f"-- NTL-SysToolbox — sauvegarde SQL de {quote_identifier(self.database)}\n"
            f"-- Serveur : {settings.host}:{settings.port} (MySQL {version})\n"
            f"-- Début : {started_at.isoformat()}\n"
            f"-- Outil : {TOOL}\n"
            "-- Restauration : mysql <base_cible> < ce_fichier.sql\n\n"
            "SET NAMES utf8mb4;\n"
            "SET @OLD_FOREIGN_KEY_CHECKS=@@FOREIGN_KEY_CHECKS, FOREIGN_KEY_CHECKS=0;\n"
            "SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0;\n"
            "SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO';\n"
            "SET @OLD_TIME_ZONE=@@TIME_ZONE, TIME_ZONE='+00:00';\n"
        )

    def footer(self) -> None:
        self.out.write(
            "\nSET TIME_ZONE=@OLD_TIME_ZONE;\n"
            "SET SQL_MODE=@OLD_SQL_MODE;\n"
            "SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS;\n"
            "SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS;\n\n"
            f"{DUMP_MARKER.decode()} on {datetime.now(timezone.utc).isoformat()}\n"
        )

    def columns(self, table: str) -> list[str]:
        rows = self.names(
            "SELECT column_name, extra FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
            (self.database, table),
        )
        # Les colonnes calculées (VIRTUAL/STORED GENERATED) refusent toute valeur à l'insertion.
        # « DEFAULT_GENERATED » (valeur par défaut CURRENT_TIMESTAMP) est une colonne normale : on la garde.
        return [_text(name) for name, extra in rows
                if not any(kind in _text(extra or "").upper() for kind in ("VIRTUAL GENERATED", "STORED GENERATED"))]

    def table(self, table: str) -> None:
        quoted = quote_identifier(table)
        create = self.show_create(f"SHOW CREATE TABLE {quoted}")["Create Table"]
        self.out.write(f"\n--\n-- Table {quoted}\n--\n\nDROP TABLE IF EXISTS {quoted};\n{_text(create)};\n\n")

        columns = self.columns(table)
        self.cursor.execute(f"SELECT COUNT(*) FROM {quoted}")
        expected = self.cursor.fetchall()[0][0]
        written = 0
        if columns:
            names = ",".join(quote_identifier(column) for column in columns)
            prefix = f"INSERT INTO {quoted} ({names}) VALUES "
            pending: list[str] = []
            size = 0
            self.cursor.execute(f"SELECT {names} FROM {quoted}")
            while rows := self.cursor.fetchmany(BATCH_ROWS):
                for row in rows:
                    values = "(" + ",".join(sql_literal(value) for value in row) + ")"
                    if pending and size + len(values) > MAX_INSERT_CHARS:
                        self.out.write(prefix + ",".join(pending) + ";\n")
                        pending, size = [], 0
                    pending.append(values)
                    size += len(values) + 1
                written += len(rows)
                self.check_time()
            if pending:
                self.out.write(prefix + ",".join(pending) + ";\n")

        if written != expected:
            raise RowCountMismatch(table, expected, written)
        self.summary["rows_per_table"][table] = written

    def program(self, key: str, label: str, name: str, drop: str, show: str, column: str,
                delimiter: bool = True) -> None:
        """Vue, procédure, fonction, trigger ou événement. Un objet illisible est signalé, pas bloquant."""
        try:
            info = self.show_create(show)
        except (mysql.connector.Error, LookupError) as exc:
            self.summary["skipped"].append(f"{label} {name} : {exc}")
            return
        body = info.get(column)
        if body is None:
            self.summary["skipped"].append(f"{label} {name} : définition illisible (droits insuffisants)")
            return
        lines = [drop]
        if info.get("sql_mode") is not None:
            lines.append(f"SET SESSION sql_mode = {quote_string(_text(info['sql_mode']))};")
        if info.get("time_zone"):
            lines.append(f"SET SESSION time_zone = {quote_string(_text(info['time_zone']))};")
        if delimiter:
            lines += ["DELIMITER ;;", f"{_text(body)} ;;", "DELIMITER ;"]
        else:
            lines.append(f"{_text(body)};")
        self.out.write("\n" + "\n".join(lines) + "\n")
        self.summary[key].append(name)

    def section(self, title: str) -> None:
        self.out.write(f"\n--\n-- {title}\n--\n")

    def views(self) -> None:
        names = [_text(row[0]) for row in self.names(
            "SELECT table_name FROM information_schema.views WHERE table_schema = %s ORDER BY table_name",
            (self.database,))]
        if not names:
            return
        dependencies: dict[str, set[str]] = {}
        try:
            for view, used in self.names(
                    "SELECT view_name, table_name FROM information_schema.view_table_usage "
                    "WHERE view_schema = %s AND table_schema = %s", (self.database, self.database)):
                if _text(used) in names:
                    dependencies.setdefault(_text(view), set()).add(_text(used))
        except mysql.connector.Error:
            dependencies = {}   # ordre alphabétique à défaut
        self.section("Vues")
        for name in order_views(names, dependencies):
            quoted = quote_identifier(name)
            self.program("views", "vue", name, f"DROP VIEW IF EXISTS {quoted};", f"SHOW CREATE VIEW {quoted}",
                         "Create View", delimiter=False)

    def routines(self) -> None:
        rows = self.names(
            "SELECT routine_name, routine_type FROM information_schema.routines "
            "WHERE routine_schema = %s ORDER BY routine_type, routine_name", (self.database,))
        if rows:
            self.section("Procédures et fonctions")
        for name, kind in rows:
            name, kind = _text(name), _text(kind).upper()
            quoted = quote_identifier(name)
            self.program("routines", kind.lower(), name, f"DROP {kind} IF EXISTS {quoted};",
                         f"SHOW CREATE {kind} {quoted}", f"Create {kind.capitalize()}")

    def triggers(self) -> None:
        rows = self.names(
            "SELECT trigger_name FROM information_schema.triggers "
            "WHERE trigger_schema = %s ORDER BY event_object_table, action_order", (self.database,))
        if rows:
            self.section("Triggers")
        for (name,) in rows:
            quoted = quote_identifier(_text(name))
            self.program("triggers", "trigger", _text(name), f"DROP TRIGGER IF EXISTS {quoted};",
                         f"SHOW CREATE TRIGGER {quoted}", "SQL Original Statement")

    def events(self) -> None:
        rows = self.names(
            "SELECT event_name FROM information_schema.events WHERE event_schema = %s ORDER BY event_name",
            (self.database,))
        if rows:
            self.section("Événements")
        for (name,) in rows:
            quoted = quote_identifier(_text(name))
            self.program("events", "événement", _text(name), f"DROP EVENT IF EXISTS {quoted};",
                         f"SHOW CREATE EVENT {quoted}", "Create Event")


# --- Point d'entrée ---------------------------------------------------------------------------

def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _close(connection) -> None:
    try:
        connection.close()
    except mysql.connector.Error:
        pass


def run_dump(settings: BackupSettings) -> Check:
    started = time.monotonic()
    started_at = datetime.now(timezone.utc)
    target = settings.target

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

    final = settings.output_dir / f"{settings.database}_{started_at:%Y%m%dT%H%M%SZ}.sql"
    partial = final.with_name(final.name + ".partial")
    try:
        with open(partial, "w", encoding="utf-8", newline="\n") as out:
            summary = _Dumper(connection, settings, out, started + settings.dump_timeout).run(started_at)
        if not is_dump_complete(partial):
            _remove(partial)
            return Check(target, SERVICE, "CRITICAL", "Dump incomplet : marqueur de fin absent")
        os.replace(partial, final)
        digest = sha256_file(final)
        write_checksum(final, digest)
    except DumpTimeout:
        _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Sauvegarde interrompue après {settings.dump_timeout:g} s")
    except RowCountMismatch as exc:
        _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Dump incomplet : {exc}", exc.details)
    except mysql.connector.Error as exc:
        _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Erreur MySQL : {exc}")
    except OSError as exc:
        _remove(partial)
        return Check(target, SERVICE, "CRITICAL", f"Écriture du fichier impossible : {exc}")
    except BaseException:
        _remove(partial)   # Ctrl+C pendant la sauvegarde : pas de fichier partiel abandonné
        raise
    finally:
        _close(connection)

    rows = summary["rows_per_table"]
    skipped = summary.pop("skipped")
    status = "WARNING" if skipped else "OK"
    message = f"Sauvegarde SQL créée : {final.name} ({len(rows)} table(s), {sum(rows.values())} ligne(s))"
    if skipped:
        message += f" — {len(skipped)} objet(s) non sauvegardé(s)"
    details: dict[str, Any] = {
        "file": str(final.resolve()),
        "database": settings.database,
        "size_bytes": final.stat().st_size,
        "sha256": digest,
        "started_at": started_at.isoformat(),
        "duration_s": round(time.monotonic() - started, 3),
        "tool": TOOL,
        **summary,
    }
    if skipped:
        details["skipped"] = skipped
    try:
        write_metadata(final, {"service": SERVICE, "target": target, "status": status, "message": message, **details})
    except OSError as exc:
        return Check(target, SERVICE, "WARNING", f"{message} — métadonnées non écrites : {exc}", details)
    return Check(target, SERVICE, status, message, details)
