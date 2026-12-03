import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from ntl_toolbox import cli


def fake_module(menu=None):
    module = types.ModuleType("faux_module")
    if menu is not None:
        module.menu = menu
    return module


def refuse_import(name):
    raise AssertionError(f"import inattendu : {name}")


class LauncherMenuTests(unittest.TestCase):
    def run_menu(self, inputs, importer=refuse_import, installed=True, report=None):
        output = io.StringIO()
        with mock.patch("builtins.input", side_effect=inputs), \
                mock.patch.object(cli, "is_installed", return_value=installed), \
                mock.patch.object(cli, "import_module", side_effect=importer) as imported, \
                redirect_stdout(output):
            code = cli.menu("config.json", report)
        return code, output.getvalue(), imported

    def test_choice_calls_module_menu(self):
        module_menu = mock.Mock(return_value=0)
        code, _, imported = self.run_menu(["2", "0"], lambda name: fake_module(module_menu), report="r.json")
        imported.assert_called_once_with("ntl_backup.cli")
        module_menu.assert_called_once_with("config.json", "r.json")
        self.assertEqual(code, 0)

    def test_quit_returns_last_module_code(self):
        code, _, _ = self.run_menu(["1", "0"], lambda name: fake_module(mock.Mock(return_value=2)))
        self.assertEqual(code, 2)

    def test_missing_module_is_reported(self):
        code, output, imported = self.run_menu(["3", "0"], installed=False)
        self.assertIn("(non installé)", output)
        self.assertIn("non installé.", output)
        imported.assert_not_called()
        self.assertEqual(code, 0)

    def test_import_error_keeps_launcher_alive(self):
        def broken(name):
            raise ImportError("dépendance manquante")
        code, output, _ = self.run_menu(["1", "0"], broken)
        self.assertIn("Module Diagnostic indisponible", output)
        self.assertIn("dépendance manquante", output)
        self.assertEqual(code, 3)

    def test_module_without_menu_is_unavailable(self):
        _, output, _ = self.run_menu(["2", "0"], lambda name: fake_module())
        self.assertIn("fonction menu() absente", output)

    def test_crashing_module_does_not_close_the_tool(self):
        crashing = mock.Mock(side_effect=RuntimeError("panne"))
        working = mock.Mock(return_value=0)
        modules = {"ntl_diagnostic.cli": fake_module(crashing), "ntl_backup.cli": fake_module(working)}
        code, output, _ = self.run_menu(["1", "2", "0"], modules.__getitem__)
        self.assertIn("Erreur inattendue dans le module Diagnostic", output)
        working.assert_called_once()        # l'autre module fonctionne toujours
        self.assertEqual(code, 0)

    def test_ctrl_c_in_module_returns_to_main_menu(self):
        interrupted = mock.Mock(side_effect=KeyboardInterrupt)
        _, output, _ = self.run_menu(["2", "0"], lambda name: fake_module(interrupted))
        self.assertIn("Retour au menu principal", output)

    def test_invalid_choice(self):
        _, output, _ = self.run_menu(["9", "0"])
        self.assertIn("Choix invalide.", output)

    def test_ctrl_c_in_main_menu_quits(self):
        code, output, _ = self.run_menu(KeyboardInterrupt)
        self.assertIn("Interrompu", output)
        self.assertEqual(code, 3)


class LauncherStartupTests(unittest.TestCase):
    def setUp(self):
        self.cwd = os.getcwd()
        self.addCleanup(os.chdir, self.cwd)

    def test_source_install_keeps_current_folder(self):
        with mock.patch.object(cli, "menu", return_value=0) as launched:
            self.assertEqual(cli.main([]), 0)
        launched.assert_called_once_with("config.json", None)
        self.assertEqual(os.getcwd(), self.cwd)

    def test_frozen_executable_works_in_its_own_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "ntl-toolbox.exe"
            seen = {}

            def launched(config_path, destination):
                seen.update(cwd=os.getcwd(), config=config_path, report=destination)
                return 0

            with mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(sys, "executable", str(executable)), \
                    mock.patch.object(cli, "menu", side_effect=launched):
                cli.main(["--report", "rapport.json"])
            os.chdir(self.cwd)
        self.assertEqual(Path(seen["cwd"]).resolve(), Path(directory).resolve())
        self.assertEqual(seen["config"], "config.json")
        # Un chemin donné en option reste relatif au dossier de lancement.
        self.assertEqual(seen["report"], os.path.join(self.cwd, "rapport.json"))

    def test_launcher_loads_no_module_before_choice(self):
        code = (
            "import sys, io, contextlib\n"
            "import ntl_toolbox.cli as cli\n"
            "with contextlib.redirect_stdout(io.StringIO()):\n"
            "    cli.print_menu()\n"
            "loaded = [m for m in ('ntl_diagnostic', 'ntl_backup', 'ntl_audit') if m in sys.modules]\n"
            "assert not loaded, loaded\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
