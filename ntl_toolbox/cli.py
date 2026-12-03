"""Menu principal de NTL-SysToolbox : lance le module choisi par l'utilisateur.

Seul point de contact entre le lanceur et les modules (le « contrat ») :

    <paquet>.cli.menu(config_path: str, destination: str | None) -> int

Un module n'est importé qu'au moment où il est choisi. Un module absent, cassé ou qui
plante n'empêche donc pas les autres de fonctionner : les modules restent indépendants.
"""
import argparse
import os
import sys
from dataclasses import dataclass
from importlib import import_module, metadata
from importlib.util import find_spec
from pathlib import Path
from typing import Callable

DISTRIBUTION = "ntl-systoolbox"
DEFAULT_CONFIG = "config.json"


@dataclass(frozen=True)
class Module:
    key: str
    label: str
    package: str

    @property
    def entry_point(self) -> str:
        return f"{self.package}.cli"


# Ajouter un module = ajouter une ligne.
MODULES = (
    Module("1", "Diagnostic", "ntl_diagnostic"),
    Module("2", "Sauvegarde WMS", "ntl_backup"),
    Module("3", "Audit d'obsolescence", "ntl_audit"),
)


class ModuleUnavailable(Exception):
    pass


def version() -> str:
    try:
        return metadata.version(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return "dev"


def is_installed(module: Module) -> bool:
    """Vérifie que le paquet existe, sans exécuter son code."""
    try:
        return find_spec(module.package) is not None
    except (ImportError, ValueError):
        return False


def load_menu(module: Module) -> Callable[[str, str | None], int]:
    try:
        imported = import_module(module.entry_point)
    except Exception as exc:   # ImportError, erreur de syntaxe, erreur à l'initialisation du module…
        raise ModuleUnavailable(f"chargement impossible ({type(exc).__name__} : {exc})") from exc
    menu = getattr(imported, "menu", None)
    if not callable(menu):
        raise ModuleUnavailable("fonction menu() absente")
    return menu


def run_module(module: Module, config_path: str, destination: str | None) -> int:
    try:
        module_menu = load_menu(module)
    except ModuleUnavailable as exc:
        print(f"Module {module.label} indisponible : {exc}")
        return 3
    try:
        code = module_menu(config_path, destination)
    except KeyboardInterrupt:
        print("\nRetour au menu principal.")
        return 3
    except Exception as exc:   # un module qui plante ne doit pas fermer l'outil
        print(f"Erreur inattendue dans le module {module.label} : {type(exc).__name__} : {exc}")
        return 3
    return code if isinstance(code, int) else 0


def print_menu() -> None:
    print(f"\nNTL-SysToolbox {version()}")
    for module in MODULES:
        suffix = "" if is_installed(module) else "      (non installé)"
        print(f"{module.key}. {module.label}{suffix}")
    print("0. Quitter")
    print("(dans un module, « 0 » ramène à ce menu)")


def menu(config_path: str, destination: str | None) -> int:
    modules = {module.key: module for module in MODULES}
    last_code = 0
    while True:
        print_menu()
        try:
            choice = input("Choix : ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nInterrompu.")
            return 3
        if choice == "0":
            return last_code
        module = modules.get(choice)
        if module is None:
            print("Choix invalide.")
            continue
        if not is_installed(module):
            print(f"Module {module.label} non installé.")
            continue
        last_code = run_module(module, config_path, destination)


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ntl-toolbox", description="NTL-SysToolbox — menu principal")
    parser.add_argument("--config", help=f"fichier JSON de configuration (défaut : {DEFAULT_CONFIG})")
    parser.add_argument("--report", help="écrire aussi le rapport JSON de chaque opération à ce chemin")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version()}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    config_path, destination = args.config, args.report
    if getattr(sys, "frozen", False):
        # Exécutable : on travaille dans son dossier, pour trouver config.json à côté de lui et y créer
        # backups/, même lancé par un double-clic ou un raccourci. Les chemins donnés en option
        # restent relatifs au dossier d'où l'utilisateur a lancé la commande.
        if config_path:
            config_path = os.path.abspath(config_path)
        if destination:
            destination = os.path.abspath(destination)
        os.chdir(Path(sys.executable).resolve().parent)
    return menu(config_path or DEFAULT_CONFIG, destination)


if __name__ == "__main__":
    sys.exit(main())
