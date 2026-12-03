"""Menu interactif et commandes du module de sauvegarde WMS."""
import argparse
import getpass
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import BackupSettings, ConfigError, load_settings
from .dump import run_dump
from .export_csv import export_table, list_tables
from .integrity import checksum_path, verify_file, write_json
from .results import Check, report

ARTIFACT_SUFFIXES = (".sql", ".csv")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(3, f"Erreur : {message}\n")


def make_parser() -> Parser:
    parser = Parser(prog="ntl-backup", description="Sauvegarde de la base WMS — NTL-SysToolbox")
    parser.add_argument("--config", default="config.json", help="fichier JSON de configuration")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="format de sortie")
    parser.add_argument("--report", help="écrire aussi le rapport JSON à ce chemin")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("backup", help="sauvegarde complète de la base au format SQL")
    export = commands.add_parser("export", help="export d'une table au format CSV")
    export.add_argument("table")
    commands.add_parser("tables", help="lister les tables de la base")
    verify = commands.add_parser("verify", help="vérifier l'intégrité d'un fichier produit")
    verify.add_argument("file")
    commands.add_parser("list", help="lister les sauvegardes et exports présents")
    return parser


def list_artifacts(settings: BackupSettings) -> list[Path]:
    if not settings.output_dir.is_dir():
        return []
    files = [p for p in settings.output_dir.iterdir() if p.is_file() and p.suffix in ARTIFACT_SUFFIXES]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def artifacts_check(settings: BackupSettings) -> Check:
    files = []
    for path in list_artifacts(settings):
        stat = path.stat()
        files.append({
            "file": path.name,
            "size_bytes": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            "checksum": checksum_path(path).is_file(),
        })
    return Check(str(settings.output_dir), "inventaire", "OK", f"{len(files)} fichier(s) produit(s)",
                 {"output_dir": str(settings.output_dir.resolve()), "files": files})


def execute(command: str, settings: BackupSettings, argument: str | None = None) -> list[Check]:
    if command == "backup":
        return [run_dump(settings)]
    if command == "export":
        return [export_table(settings, argument or "")]
    if command == "tables":
        return [list_tables(settings)]
    return [artifacts_check(settings)]


def mask_secrets(checks: list[Check], settings: BackupSettings | None) -> None:
    secret = os.environ.get(settings.password_env) if settings else None
    if not secret:
        return

    def mask(value):
        if isinstance(value, str):
            return value.replace(secret, "[masqué]")
        if isinstance(value, list):
            return [mask(item) for item in value]
        if isinstance(value, dict):
            return {key: mask(item) for key, item in value.items()}
        return value

    for check in checks:
        check.target = mask(check.target)
        check.message = mask(check.message)
        check.details = mask(check.details)


def emit(checks: list[Check], settings: BackupSettings | None, output_format: str,
         destination: str | None) -> int:
    mask_secrets(checks, settings)
    payload = report(checks)
    if destination:
        try:
            write_json(Path(destination), payload)
        except OSError as exc:
            checks.append(Check("-", "rapport", "UNKNOWN", f"Écriture du rapport impossible : {exc}"))
            payload = report(checks)
    if output_format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if len(checks) == 1:
            check = checks[0]
            line = f"{check.status} - {check.service} ({check.target}) : {check.message}"
        else:
            # Plusieurs résultats : statut global d'abord, puis le détail de chacun.
            items = [f"{c.status} {c.service} ({c.target}) : {c.message}" for c in checks]
            line = f"{payload['status']} - " + "; ".join(items)
        print(line.replace("\n", " ").replace("\r", " "))
    return payload["exit_code"]


def print_details(checks: list[Check]) -> None:
    for check in checks:
        for key, value in check.details.items():
            if key == "files":
                for item in value:
                    mark = "sha256 ✓" if item["checksum"] else "sha256 absent"
                    print(f"    {item['file']}  {item['size_bytes']} o  {item['modified']}  {mark}")
            elif key == "tables":
                print("    " + ", ".join(value))
            elif key != "columns":
                print(f"    {key} : {value}")


def ensure_password(settings: BackupSettings) -> None:
    if not os.environ.get(settings.password_env):
        value = getpass.getpass(f"Mot de passe MySQL de {settings.user} ({settings.password_env}) : ")
        if value:
            os.environ[settings.password_env] = value


def choose(prompt: str, items: list[str]) -> str | None:
    for index, item in enumerate(items, 1):
        print(f"  {index}. {item}")
    answer = input(prompt).strip()
    if answer.isdigit() and 1 <= int(answer) <= len(items):
        return items[int(answer) - 1]
    if answer in items:
        return answer
    print("Choix invalide.")
    return None


def menu(config_path: str, destination: str | None) -> int:
    last_code = 0
    while True:
        print("\nNTL-SysToolbox — Sauvegarde WMS")
        print("1. Sauvegarde complète (SQL)    2. Export d'une table (CSV)")
        print("3. Vérifier un fichier          4. Lister les fichiers produits")
        print("0. Quitter")
        try:
            choice = input("Choix : ").strip()
            if choice == "0":
                return last_code
            if choice not in ("1", "2", "3", "4"):
                print("Choix invalide.")
                continue
            try:
                settings = load_settings(config_path)
            except ConfigError as exc:
                print(f"Erreur de configuration : {exc}")
                continue

            if choice == "1":
                ensure_password(settings)
                print(f"Sauvegarde de {settings.database} en cours…")
                checks = [run_dump(settings)]
            elif choice == "2":
                ensure_password(settings)
                tables = list_tables(settings)
                if tables.status != "OK":
                    checks = [tables]
                else:
                    table = choose("Table à exporter (numéro ou nom) : ", tables.details["tables"])
                    if table is None:
                        continue
                    checks = [export_table(settings, table)]
            elif choice == "3":
                files = [path.name for path in list_artifacts(settings)]
                if not files:
                    print(f"Aucun fichier dans {settings.output_dir.resolve()}")
                    continue
                name = choose("Fichier à vérifier (numéro ou nom) : ", files)
                if name is None:
                    continue
                checks = [verify_file(settings.output_dir / name)]
            else:
                checks = [artifacts_check(settings)]

            last_code = emit(checks, settings, "text", destination)
            print_details(checks)
        except (EOFError, KeyboardInterrupt):
            print("\nInterrompu.")
            return 3


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    if args.command is None:
        return menu(args.config, args.report)
    if args.command == "verify":
        return emit([verify_file(Path(args.file))], None, args.format, args.report)
    try:
        settings = load_settings(args.config)
    except ConfigError as exc:
        return emit([Check("-", "configuration", "UNKNOWN", str(exc))], None, args.format, args.report)
    return emit(execute(args.command, settings, getattr(args, "table", None)), settings, args.format, args.report)


if __name__ == "__main__":
    sys.exit(main())
