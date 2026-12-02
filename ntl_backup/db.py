"""Connexion MySQL commune au dump SQL et à l'export CSV (interne au module de sauvegarde)."""
from typing import Any

import mysql.connector

from .config import BackupSettings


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
