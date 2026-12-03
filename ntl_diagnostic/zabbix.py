import json
import subprocess
from pathlib import Path
from typing import Any

from .results import Check, CODES


class ZabbixError(Exception):
    """Exception levée en cas d'erreur lors de l'envoi à Zabbix."""
    pass


def prepare_zabbix_items(checks: list[Check], hostname: str = None) -> list[dict[str, str]]:
    """
    Prépare les données pour envoi à Zabbix au format zabbix_sender.
    
    Format : chaque contrôle génère un item avec clé 'diagnostic.<service>' et valeur JSON.
    
    Args:
        checks: Liste des contrôles effectués
        hostname: Nom de l'hôte Zabbix (utilise le premier check.target si None)
    
    Returns:
        Liste de dictionnaires {host, key, value} pour zabbix_sender
    """
    if not checks:
        return []
    
    if hostname is None:
        hostname = checks[0].target if checks[0].target != "-" else "diagnostic-local"
    
    items = []
    for check in checks:
        key = f"diagnostic.{check.service}".replace(" ", "_").replace("/", "_").lower()
        value = json.dumps({
            "status": check.status,
            "message": check.message,
            "timestamp": check.timestamp,
            "details": check.details if check.details else {}
        }, ensure_ascii=False)
        
        items.append({
            "host": hostname,
            "key": key,
            "value": value
        })
    
    return items


def send_to_zabbix(items: list[dict[str, str]], server: str, port: int = 10051,
                   timeout: int = 5, verbose: bool = False) -> dict[str, Any]:
    """
    Envoie les données à un serveur Zabbix via zabbix_sender.
    
    Args:
        items: Liste de dictionnaires {host, key, value}
        server: Adresse IP ou nom d'hôte du serveur Zabbix
        port: Port Zabbix (défaut 10051)
        timeout: Délai d'expiration en secondes
        verbose: Afficher la sortie de zabbix_sender
    
    Returns:
        Dictionnaire contenant {success, processed, failed, spent_time, error}
    
    Raises:
        ZabbixError: En cas d'erreur lors de l'exécution de zabbix_sender
    """
    if not items:
        return {"success": True, "processed": 0, "failed": 0, "error": ""}
    
    result = {"success": False, "processed": 0, "failed": 0, "spent_time": 0, "error": ""}
    
    try:
        import tempfile
        
        zabbix_path = Path("/usr/bin/zabbix_sender")
        if not zabbix_path.exists():
            raise ZabbixError("zabbix_sender not found at /usr/bin/zabbix_sender")
        
        # Créer un fichier temporaire avec le format correct pour zabbix_sender
        # Format : <host> <key> <value>
        with tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.txt') as f:
            temp_file = f.name
            for item in items:
                # La valeur JSON doit être écrite directement sans guillemets additionnels
                # zabbix_sender parse le reste de la ligne comme la valeur
                value = item.get("value", "")
                # Écrire au format : host[TAB]key[TAB]value[NEWLINE]
                # La valeur peut contenir espaces, caractères spéciaux, JSON, etc.
                line = f"{item['host']}\t{item['key']}\t{value}\n"
                f.write(line)
        
        try:
            # Construire la commande zabbix_sender
            cmd = [str(zabbix_path), "-z", server, "-p", str(port), "-i", temp_file]
            if timeout:
                cmd.extend(["-t", str(timeout)])
            
            # Exécuter zabbix_sender
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout + 5
            )
            
            if verbose or process.returncode != 0:
                if process.stdout:
                    print(f"Zabbix output: {process.stdout}")
                if process.stderr:
                    print(f"Zabbix error: {process.stderr}")
            
            # Parser la sortie de zabbix_sender
            output = process.stdout + process.stderr
            result["success"] = process.returncode == 0
            
            # Extraire les informations de la sortie
            for line in output.split("\n"):
                if "Processed:" in line:
                    try:
                        result["processed"] = int(line.split()[-1])
                    except (ValueError, IndexError):
                        pass
                elif "Failed:" in line:
                    try:
                        result["failed"] = int(line.split()[-1])
                    except (ValueError, IndexError):
                        pass
                elif "Spent time:" in line:
                    try:
                        result["spent_time"] = float(line.split()[-2])
                    except (ValueError, IndexError):
                        pass
            
            if process.returncode != 0:
                result["error"] = output.strip() if output else "Unknown error"
            
            return result
        
        finally:
            # Nettoyer le fichier temporaire
            import os
            if os.path.exists(temp_file):
                os.unlink(temp_file)
    
    except subprocess.TimeoutExpired as exc:
        result["error"] = f"zabbix_sender timeout: {exc}"
        return result
    except FileNotFoundError as exc:
        result["error"] = f"zabbix_sender not found: {exc}"
        return result
    except Exception as exc:
        result["error"] = str(exc)
        return result


def send_checks_to_zabbix(checks: list[Check], config: dict) -> None:
    """
    Envoie les résultats de diagnostic à Zabbix si configuré.
    
    Args:
        checks: Liste des contrôles effectués
        config: Configuration du diagnostic contenant zabbix.*
    """
    zabbix_config = config.get("zabbix", {})
    if not isinstance(zabbix_config, dict) or not zabbix_config.get("enabled", False):
        return
    
    server = zabbix_config.get("server")
    hostname = zabbix_config.get("hostname")
    port = zabbix_config.get("port", 10051)
    timeout = zabbix_config.get("timeout", 5)
    verbose = zabbix_config.get("verbose", False)
    
    if not server:
        if verbose:
            print("Zabbix non configuré ou serveur absent")
        return
    
    items = prepare_zabbix_items(checks, hostname)
    result = send_to_zabbix(items, server, port, timeout, verbose)
    
    if verbose:
        status = "✓" if result["success"] else "✗"
        print(f"{status} Zabbix: {result['processed']} envoyés, "
              f"{result['failed']} en erreur ({result.get('spent_time', 0):.2f}s)")
        if result.get("error"):
            print(f"  Erreur: {result['error']}")
