import csv
import itertools
import json
import os
import ssl
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

import mysql.connector

from ntl_backup import dump, export_csv, integrity
from ntl_backup.config import EMBEDDED_CA, BackupSettings, ConfigError, settings_from_config
from ntl_backup.results import report

PASSWORD_ENV = "NTL_TEST_BACKUP_PASSWORD"
BASE_CONFIG = {
    "backup": {
        "host": "localhost",
        "user": "ntl_backup",
        "password_env": PASSWORD_ENV,
        "database": "wms_test",
        "allow_insecure": True,
    }
}


def make_settings(directory, **changes) -> BackupSettings:
    values = dict(host="localhost", port=3306, user="ntl_backup", password_env=PASSWORD_ENV,
                  database="wms_test", output_dir=Path(directory))
    values.update(changes)
    return BackupSettings(**values)


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = settings_from_config(BASE_CONFIG)
        self.assertEqual(settings.port, 3306)
        self.assertEqual(settings.output_dir, Path("backups"))
        self.assertEqual(settings.csv_delimiter, ";")

    def test_environment_overrides_file(self):
        env = {"NTL_BACKUP_HOST": "192.168.10.21", "NTL_BACKUP_PORT": "3307", "NTL_BACKUP_DATABASE": "wms"}
        with mock.patch.dict(os.environ, env, clear=True):
            settings = settings_from_config(BASE_CONFIG)
        self.assertEqual((settings.host, settings.port, settings.database), ("192.168.10.21", 3307, "wms"))

    def test_invalid_environment_port(self):
        with mock.patch.dict(os.environ, {"NTL_BACKUP_PORT": "abc"}, clear=True):
            with self.assertRaises(ConfigError):
                settings_from_config(BASE_CONFIG)

    def test_unverified_tls_requires_explicit_opt_in(self):
        config = {"backup": dict(BASE_CONFIG["backup"], tls=False, allow_insecure=False)}
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError):
                settings_from_config(config)

    def test_tls_is_enabled_by_default(self):
        minimal = {key: value for key, value in BASE_CONFIG["backup"].items() if key != "allow_insecure"}
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = settings_from_config({"backup": minimal})
        self.assertTrue(settings.tls)
        self.assertEqual(Path(settings.ca_file), EMBEDDED_CA)

    def test_insecure_mode_must_be_explicit(self):
        config = {"backup": dict(BASE_CONFIG["backup"], tls=False, allow_insecure=True)}
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = settings_from_config(config)
        self.assertFalse(settings.tls)
        self.assertIsNone(settings.ca_file)

    def test_tls_uses_embedded_ca_by_default(self):
        config = {"backup": dict(BASE_CONFIG["backup"], tls=True)}
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = settings_from_config(config)
        self.assertEqual(Path(settings.ca_file), EMBEDDED_CA)

    def test_explicit_ca_file_overrides_embedded_ca(self):
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "autre-ca.pem"
            ca.write_text("x", encoding="utf-8")
            config = {"backup": dict(BASE_CONFIG["backup"], tls=True, ca_file=str(ca))}
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(settings_from_config(config).ca_file, str(ca))

    def test_embedded_ca_is_a_public_certificate(self):
        content = EMBEDDED_CA.read_text(encoding="ascii")
        self.assertTrue(content.startswith("-----BEGIN CERTIFICATE-----"))
        self.assertNotIn("PRIVATE KEY", content)          # la clé de la CA ne doit jamais être livrée
        ssl.create_default_context(cafile=str(EMBEDDED_CA))   # lève une erreur si le certificat est illisible

    def test_invalid_database_name(self):
        config = {"backup": dict(BASE_CONFIG["backup"], database="wms;DROP")}
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError):
                settings_from_config(config)


class IntegrityTests(unittest.TestCase):
    def test_checksum_detects_modification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.csv"
            path.write_text("id;code\n1;WH1\n", encoding="utf-8")
            integrity.write_checksum(path, integrity.sha256_file(path))
            self.assertEqual(integrity.verify_file(path).status, "OK")
            path.write_text("id;code\n1;WH9\n", encoding="utf-8")
            self.assertEqual(integrity.verify_file(path).status, "CRITICAL")

    def test_missing_checksum_is_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.csv"
            path.write_text("x\n", encoding="utf-8")
            self.assertEqual(integrity.verify_file(path).status, "UNKNOWN")

    def test_truncated_dump_is_critical(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wms.sql"
            path.write_text("CREATE TABLE t (id int);\n", encoding="utf-8")
            integrity.write_checksum(path, integrity.sha256_file(path))
            self.assertEqual(integrity.verify_file(path).status, "CRITICAL")


def table_of(query):
    return query.rsplit("FROM ", 1)[1].strip("`")


class FakeDumpCursor:
    """Simule les réponses de MySQL aux requêtes du dump."""

    def __init__(self, connection):
        self.connection = connection
        self.rows = []
        self.description = None

    def execute(self, query, params=None):
        db = self.connection
        db.queries.append(query)
        self.rows, self.description = [], None
        if query in db.failures:
            raise mysql.connector.Error(db.failures[query])
        if query.startswith("SET"):
            return
        if query == "SELECT VERSION()":
            self.rows = [("8.4.13",)]
        elif query.startswith("SELECT COUNT(*)"):
            table = table_of(query)
            self.rows = [(db.counts.get(table, len(db.data[table])),)]
        elif "information_schema.tables" in query:
            self.rows = [(name,) for name in db.data]
        elif "information_schema.columns" in query:
            self.rows = db.columns[params[1]]
        elif "information_schema.views" in query:
            self.rows = [("v_stock",)]
        elif "information_schema.routines" in query:
            self.rows = [("maj_stock", "PROCEDURE")]
        elif "information_schema.triggers" in query:
            self.rows = [("trg_stock",)]
        elif "information_schema" in query:          # view_table_usage, events
            self.rows = []
        elif query.startswith("SELECT `"):
            self.rows = list(db.data[table_of(query)])
        elif query.startswith("SHOW CREATE TABLE"):
            name = query.split()[-1].strip("`")
            self.description = [("Table",), ("Create Table",)]
            self.rows = [(name, f"CREATE TABLE `{name}` (\n  `id` int NOT NULL\n)")]
        elif query.startswith("SHOW CREATE VIEW"):
            self.description = [("View",), ("Create View",)]
            self.rows = [("v_stock", "CREATE VIEW `v_stock` AS select 1 AS `x`")]
        elif query.startswith("SHOW CREATE PROCEDURE"):
            self.description = [("Procedure",), ("sql_mode",), ("Create Procedure",)]
            self.rows = [("maj_stock", "STRICT_TRANS_TABLES", "CREATE PROCEDURE `maj_stock`() BEGIN SELECT 1; END")]
        elif query.startswith("SHOW CREATE TRIGGER"):
            self.description = [("Trigger",), ("sql_mode",), ("SQL Original Statement",)]
            self.rows = [("trg_stock", "", "CREATE TRIGGER `trg_stock` BEFORE INSERT ON `stocks` "
                                           "FOR EACH ROW SET NEW.id = NEW.id")]
        else:
            raise AssertionError(f"Requête inattendue : {query}")

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

    def fetchmany(self, size):
        rows, self.rows = self.rows[:size], self.rows[size:]
        return rows

    def close(self):
        pass


class FakeDumpConnection:
    def __init__(self):
        self.data = {
            "entrepots": [(1, "WH1", b"\x01"), (2, "L'Isle", None)],
            "stocks": [(1, Decimal("12.50"), datetime(2026, 12, 2, 10, 15))],
        }
        self.columns = {
            "entrepots": [("id", ""), ("code", ""), ("data", ""), ("total", "STORED GENERATED")],
            "stocks": [("id", ""), ("quantite", ""), ("maj", "DEFAULT_GENERATED on update CURRENT_TIMESTAMP")],
        }
        self.counts = {}
        self.failures = {}
        self.queries = []
        self.transaction = None
        self.closed = False

    def cursor(self):
        return FakeDumpCursor(self)

    def start_transaction(self, **options):
        self.transaction = options

    def rollback(self):
        pass

    def close(self):
        self.closed = True


class DumpTests(unittest.TestCase):
    SECRET = "s3cret!"

    def run_dump(self, directory, connection, **changes):
        with mock.patch.dict(os.environ, {PASSWORD_ENV: self.SECRET}), \
                mock.patch.object(dump, "connect", return_value=connection):
            return dump.run_dump(make_settings(directory, **changes))

    def test_sql_literals(self):
        cases = [
            (None, "NULL"), (True, "1"), (42, "42"), (Decimal("12.50"), "12.50"),
            ("l'a\\b\n", "'l\\'a\\\\b\\n'"), (b"\x01\xff", "X'01ff'"),
            (datetime(2026, 12, 2, 10, 15), "'2026-12-02 10:15:00'"), (date(2026, 12, 2), "'2026-12-02'"),
            (timedelta(days=1, hours=2), "'26:00:00'"), (timedelta(seconds=-90), "'-00:01:30'"),
            ({"b", "a"}, "'a,b'"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(dump.sql_literal(value), expected)

    def test_views_are_ordered_by_dependency(self):
        self.assertEqual(dump.order_views(["a", "b"], {"a": {"b"}}), ["b", "a"])

    def test_successful_dump(self):
        connection = FakeDumpConnection()
        with tempfile.TemporaryDirectory() as directory:
            check = self.run_dump(directory, connection)
            self.assertEqual(check.status, "OK", check.message)
            final = Path(check.details["file"])
            content = final.read_text(encoding="utf-8")
            self.assertEqual(integrity.verify_file(final).status, "OK")
            self.assertEqual(list(Path(directory).glob("*.partial")), [])
            metadata = json.loads(integrity.metadata_path(final).read_text(encoding="utf-8"))
            self.assertEqual(metadata["rows_per_table"], {"entrepots": 2, "stocks": 1})
        self.assertIn("DROP TABLE IF EXISTS `entrepots`;", content)
        # La colonne calculée `total` est exclue ; `maj` (DEFAULT_GENERATED) est conservée.
        self.assertIn("INSERT INTO `entrepots` (`id`,`code`,`data`) VALUES (1,'WH1',X'01'),(2,'L\\'Isle',NULL);",
                      content)
        self.assertIn("INSERT INTO `stocks` (`id`,`quantite`,`maj`) VALUES (1,12.50,'2026-12-02 10:15:00');", content)
        self.assertIn("CREATE VIEW `v_stock`", content)
        self.assertIn("DELIMITER ;;\nCREATE PROCEDURE `maj_stock`() BEGIN SELECT 1; END ;;\nDELIMITER ;", content)
        self.assertLess(content.index("INSERT INTO `stocks`"), content.index("CREATE TRIGGER"))
        self.assertNotIn("CREATE DATABASE", content)
        self.assertNotIn(self.SECRET, content)
        self.assertTrue(connection.transaction["consistent_snapshot"])
        self.assertTrue(connection.transaction["readonly"])
        self.assertIn("SET SESSION time_zone = '+00:00'", connection.queries)
        self.assertTrue(connection.closed)

    def test_unreadable_object_is_warning(self):
        connection = FakeDumpConnection()
        connection.failures["SHOW CREATE VIEW `v_stock`"] = "SHOW VIEW command denied"
        with tempfile.TemporaryDirectory() as directory:
            check = self.run_dump(directory, connection)
            self.assertEqual(check.status, "WARNING")
            self.assertIn("v_stock", " ".join(check.details["skipped"]))
            self.assertEqual(integrity.verify_file(Path(check.details["file"])).status, "OK")

    def test_row_count_mismatch_is_critical(self):
        connection = FakeDumpConnection()
        connection.counts["stocks"] = 5
        with tempfile.TemporaryDirectory() as directory:
            check = self.run_dump(directory, connection)
            self.assertEqual(check.status, "CRITICAL")
            self.assertEqual(check.details["expected_rows"], 5)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_mysql_error_midway_leaves_no_file(self):
        connection = FakeDumpConnection()
        connection.failures["SELECT `id`,`quantite`,`maj` FROM `stocks`"] = "Lost connection"
        with tempfile.TemporaryDirectory() as directory:
            check = self.run_dump(directory, connection)
            self.assertEqual(check.status, "CRITICAL")
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertTrue(connection.closed)

    def test_timeout_leaves_no_file(self):
        fake_time = mock.Mock()
        fake_time.monotonic.side_effect = itertools.count(0, 10)
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(dump, "time", fake_time):
            check = self.run_dump(directory, FakeDumpConnection(), dump_timeout=5)
            self.assertEqual(check.status, "CRITICAL")
            self.assertIn("interrompue", check.message)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_connection_failure_is_critical(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {PASSWORD_ENV: "x"}), \
                mock.patch.object(dump, "connect", side_effect=mysql.connector.Error("Connection refused")):
            check = dump.run_dump(make_settings(directory))
            self.assertEqual(check.status, "CRITICAL")
            self.assertEqual(list(Path(directory).iterdir()), [])


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []
        self.description = None

    def execute(self, query, params=None):
        self.connection.queries.append(query)
        if "information_schema" in query:
            self.rows = [("entrepots",), ("stocks",)]
        elif "COUNT(*)" in query:
            self.rows = [(self.connection.count,)]
        else:
            self.rows = [(1, "WH1", b"\x01"), (2, "WH2", None)]
            self.description = [("id",), ("code",), ("data",)]

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

    def fetchmany(self, size):
        rows, self.rows = self.rows[:size], self.rows[size:]
        return rows

    def close(self):
        pass


class FakeConnection:
    def __init__(self, count=2):
        self.count = count
        self.queries = []
        self.transaction = None
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def start_transaction(self, **options):
        self.transaction = options

    def rollback(self):
        pass

    def close(self):
        self.closed = True


class ExportTests(unittest.TestCase):
    def export(self, directory, table, connection):
        with mock.patch.dict(os.environ, {PASSWORD_ENV: "x"}), \
                mock.patch.object(export_csv, "connect", return_value=connection):
            return export_csv.export_table(make_settings(directory), table)

    def test_quote_identifier(self):
        self.assertEqual(export_csv.quote_identifier("a`b"), "`a``b`")

    def test_export_writes_csv_and_checksum(self):
        connection = FakeConnection()
        with tempfile.TemporaryDirectory() as directory:
            check = self.export(directory, "entrepots", connection)
            self.assertEqual(check.status, "OK")
            path = Path(check.details["file"])
            with open(path, encoding="utf-8-sig", newline="") as file:
                rows = list(csv.reader(file, delimiter=";"))
            self.assertEqual(rows, [["id", "code", "data"], ["1", "WH1", "01"], ["2", "WH2", ""]])
            self.assertEqual(integrity.verify_file(path).status, "OK")
            metadata = json.loads(integrity.metadata_path(path).read_text(encoding="utf-8"))
            self.assertEqual(metadata["rows"], 2)
        self.assertTrue(connection.transaction["consistent_snapshot"])
        self.assertTrue(connection.closed)

    def test_unknown_table_is_rejected_without_query(self):
        connection = FakeConnection()
        with tempfile.TemporaryDirectory() as directory:
            check = self.export(directory, "stocks`; DROP TABLE stocks; --", connection)
            self.assertEqual(check.status, "UNKNOWN")
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertFalse(any("SELECT *" in query for query in connection.queries))

    def test_row_count_mismatch_is_critical(self):
        connection = FakeConnection(count=3)
        with tempfile.TemporaryDirectory() as directory:
            check = self.export(directory, "entrepots", connection)
            self.assertEqual(check.status, "CRITICAL")
            self.assertEqual(list(Path(directory).iterdir()), [])


class IndependenceTests(unittest.TestCase):
    def test_report_priority_and_exit_code(self):
        from ntl_backup.results import Check
        payload = report([Check("a", "s", "OK", "ok"), Check("b", "s", "WARNING", "w")])
        self.assertEqual((payload["status"], payload["exit_code"], payload["module"]), ("WARNING", 1, "backup"))

    def test_text_output_does_not_repeat_status(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from ntl_backup.cli import emit
        from ntl_backup.results import Check
        output = StringIO()
        with redirect_stdout(output):
            code = emit([Check("cible", "sauvegarde-sql", "OK", "Sauvegarde créée")], None, "text", None)
        self.assertEqual(output.getvalue().strip(), "OK - sauvegarde-sql (cible) : Sauvegarde créée")
        self.assertEqual(code, 0)

    def test_module_imports_without_other_modules(self):
        code = (
            "import sys; sys.modules['ntl_diagnostic'] = None\n"
            "import ntl_backup.cli, ntl_backup.dump, ntl_backup.export_csv, ntl_backup.integrity\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
