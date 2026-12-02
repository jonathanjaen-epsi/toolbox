"""Configuration du module de sauvegarde : section "backup" du JSON, surchargeable par NTL_BACKUP_*."""
import ipaddress
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    pass


def load_config(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Configuration illisible : {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("La configuration doit être un objet JSON")
    return data


def section(config: dict[str, Any], name: str) -> dict[str, Any]:
    value = config.get(name)
    if not isinstance(value, dict):
        raise ConfigError(f"Section {name} absente ou invalide")
    return value


def text(data: dict[str, Any], name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Paramètre {name} absent ou invalide")
    return value.strip()


def host(data: dict[str, Any], name: str = "host") -> str:
    value = text(data, name)
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    if len(value) > 253 or not all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
        for part in value.rstrip(".").split(".")
    ):
        raise ConfigError(f"Nom d'hôte {name} invalide")
    return value


def port(data: dict[str, Any], default: int) -> int:
    value = data.get("port", default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ConfigError("Port invalide : entier entre 1 et 65535 attendu")
    return value


def timeout(config: dict[str, Any]) -> float:
    value = config.get("timeout", 5)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 60:
        raise ConfigError("timeout doit être compris entre 0 et 60 secondes")
    return float(value)


def existing_file(data: dict[str, Any], name: str) -> str:
    path = text(data, name)
    if not Path(path).is_file():
        raise ConfigError(f"Fichier {name} introuvable ou inaccessible")
    return path


ENV_PREFIX = "NTL_BACKUP_"
# CA publique du labo, livrée avec le module (et donc avec l'exécutable) : aucun fichier à copier sur les postes.
# En production, la CA de l'entreprise serait déployée par GPO ; « ca_file » permet d'en désigner une autre.
EMBEDDED_CA = Path(__file__).with_name("certs") / "ca.pem"
_IDENTIFIER = re.compile(r"[A-Za-z0-9_$]{1,64}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TRUE = {"1", "true", "yes", "oui", "on"}
_FALSE = {"0", "false", "no", "non", "off"}

# Paramètres surchargeables : NTL_BACKUP_<CLÉ EN MAJUSCULES>, par exemple NTL_BACKUP_HOST.
_OVERRIDES = {
    "host": str,
    "port": int,
    "user": str,
    "password_env": str,
    "database": str,
    "output_dir": str,
    "tls": bool,
    "allow_insecure": bool,
    "ca_file": str,
    "dump_timeout": float,
    "csv_delimiter": str,
}


@dataclass
class BackupSettings:
    host: str
    port: int
    user: str
    password_env: str
    database: str
    output_dir: Path
    tls: bool = True
    ca_file: str | None = None
    timeout: float = 5.0
    dump_timeout: float = 3600.0
    csv_delimiter: str = ";"

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}:{self.port}/{self.database}"


def _convert(name: str, raw: str, kind: type) -> Any:
    if kind is bool:
        value = raw.strip().lower()
        if value in _TRUE:
            return True
        if value in _FALSE:
            return False
        raise ConfigError(f"Variable {name} : booléen attendu (true/false)")
    if kind in (int, float):
        try:
            return kind(raw)
        except ValueError:
            raise ConfigError(f"Variable {name} : nombre attendu") from None
    return raw


def apply_env_overrides(data: dict[str, Any]) -> dict[str, Any]:
    result = dict(data)
    for key, kind in _OVERRIDES.items():
        name = ENV_PREFIX + key.upper()
        raw = os.environ.get(name)
        if raw:
            result[key] = _convert(name, raw, kind)
    return result


def _flag(data: dict[str, Any], name: str, default: bool = False) -> bool:
    value = data.get(name, default)
    if not isinstance(value, bool):
        raise ConfigError(f"Paramètre {name} : booléen attendu")
    return value


def _non_empty(data: dict[str, Any], name: str, default: str) -> str:
    value = data.get(name, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Paramètre {name} absent ou invalide")
    return value.strip()


def _duration(data: dict[str, Any], name: str, default: float, maximum: float) -> float:
    value = data.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= maximum:
        raise ConfigError(f"Paramètre {name} doit être compris entre 0 et {maximum:g} secondes")
    return float(value)


def settings_from_config(config: dict[str, Any]) -> BackupSettings:
    data = apply_env_overrides(section(config, "backup"))

    database = text(data, "database")
    if not _IDENTIFIER.fullmatch(database):
        raise ConfigError("Nom de base invalide (lettres, chiffres, _ et $ uniquement)")

    password_env = text(data, "password_env")
    if not _ENV_NAME.fullmatch(password_env):
        raise ConfigError("Nom de variable d'environnement invalide")

    # Sécurisé par défaut : TLS vérifié sauf si "tls": false ET "allow_insecure": true sont écrits explicitement.
    tls = _flag(data, "tls", default=True)
    ca_file = None
    if tls and data.get("ca_file"):
        ca_file = existing_file(data, "ca_file")
    elif tls:
        if not EMBEDDED_CA.is_file():
            raise ConfigError("CA intégrée introuvable : renseigner ca_file")
        ca_file = str(EMBEDDED_CA)
    elif not _flag(data, "allow_insecure"):
        raise ConfigError('TLS non vérifié : définir explicitement "allow_insecure": true (laboratoire ou hôte local)')

    delimiter = data.get("csv_delimiter", ";")
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        raise ConfigError("csv_delimiter : un seul caractère attendu")

    return BackupSettings(
        host=host(data),
        port=port(data, 3306),
        user=text(data, "user"),
        password_env=password_env,
        database=database,
        output_dir=Path(_non_empty(data, "output_dir", "backups")),
        tls=tls,
        ca_file=ca_file,
        timeout=timeout(config),
        dump_timeout=_duration(data, "dump_timeout", 3600, 86400),
        csv_delimiter=delimiter,
    )


def load_settings(path: str) -> BackupSettings:
    return settings_from_config(load_config(path))


def password(settings: BackupSettings) -> str:
    value = os.environ.get(settings.password_env)
    if not value:
        raise ConfigError(f"Variable d'environnement {settings.password_env} absente ou vide")
    return value
