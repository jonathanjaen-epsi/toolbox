import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ntl_backup import dump, export_csv, integrity
from ntl_backup.config import BackupSettings, ConfigError, settings_from_config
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
        config = {"backup": dict(BASE_CONFIG["backup"], allow_insecure=False)}
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError):
                settings_from_config(config)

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


class DumpTests(unittest.TestCase):
    def fake_run(self, content, returncode=0, stderr=""):
        def run(command, **kwargs):
            options = dict(arg.split("=", 1) for arg in command if arg.startswith("--") and "=" in arg)
            self.defaults_path = Path(options["--defaults-extra-file"])
            self.defaults_content = self.defaults_path.read_text(encoding="utf-8")
            self.command = command
            Path(options["--result-file"]).write_text(content, encoding="utf-8")
            return subprocess.CompletedProcess(command, returncode, "", stderr)
        return run

    def run_dump(self, directory, content, returncode=0, password='pa"ss\\word'):
        with mock.patch.dict(os.environ, {PASSWORD_ENV: password}), \
                mock.patch.object(dump.shutil, "which", return_value="/usr/bin/mysqldump"), \
                mock.patch.object(dump.subprocess, "run", side_effect=self.fake_run(content, returncode)):
            return dump.run_dump(make_settings(directory))

    def test_successful_dump(self):
        with tempfile.TemporaryDirectory() as directory:
            check = self.run_dump(directory, "-- MySQL dump\n-- Dump completed on 2026-12-01\n")
            self.assertEqual(check.status, "OK")
            final = Path(check.details["file"])
            self.assertTrue(final.is_file())
            self.assertEqual(integrity.verify_file(final).status, "OK")
            self.assertTrue(integrity.metadata_path(final).is_file())
            self.assertEqual(list(Path(directory).glob("*.partial")), [])
            self.assertIn("--single-transaction", self.command)
            self.assertIn('password="pa\\"ss\\\\word"', self.defaults_content)
            self.assertFalse(self.defaults_path.exists())
            self.assertNotIn("pa\"ss", " ".join(self.command))

    def test_failed_dump_leaves_no_file(self):
        with tempfile.TemporaryDirectory() as directory:
            check = self.run_dump(directory, "partiel", returncode=2)
            self.assertEqual(check.status, "CRITICAL")
            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertFalse(self.defaults_path.exists())

    def test_incomplete_dump_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            check = self.run_dump(directory, "CREATE TABLE t (id int);\n")
            self.assertEqual(check.status, "CRITICAL")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_missing_executable(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {PASSWORD_ENV: "x"}), \
                mock.patch.object(dump.shutil, "which", return_value=None):
            self.assertEqual(dump.run_dump(make_settings(directory)).status, "UNKNOWN")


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

    def test_module_imports_without_other_modules(self):
        code = (
            "import sys; sys.modules['ntl_diagnostic'] = None\n"
            "import ntl_backup.cli, ntl_backup.dump, ntl_backup.export_csv, ntl_backup.integrity\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
