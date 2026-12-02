# Intégration NTL-SysToolbox avec Zabbix — Guide Opérationnel

## Vue d'ensemble

Le NTL-SysToolbox produit les trois formes de sortie conformes à la MSPR :

1. **Sortie console** pour les administrateurs (texte lisible ou JSON)
2. **Rapport JSON horodaté** archivable et interopérable
3. **Code retour standardisé** (0/1/2/3) pour les scripts de supervision

Ces sorties sont complétées par une **transmission automatique à Zabbix** pour centraliser la supervision.

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│          NTL-SysToolbox (ntl-diagnostic CLI)            │
└─────────────────────────────────────────────────────────┘
                              │
              ┌───────────────┼───────────────┐
              │               │               │
              ▼               ▼               ▼
        (1) Console      (2) JSON File    (3) Exit Code
        (stdout/stderr)   (archivage)      (0/1/2/3)
              │               │               │
              └───────────────┼───────────────┘
                              │
                              ▼
                        (4) zabbix_sender
                              │
                              ▼
                    ┌──────────────────────┐
                    │   Serveur Zabbix     │
                    │  (Supervision)       │
                    └──────────────────────┘
```

## Configuration

### Exemple de configuration complète

```json
{
  "timeout": 5,
  "zabbix": {
    "enabled": true,
    "server": "zabbix.example.com",
    "port": 10051,
    "hostname": "ntl-toolbox",
    "timeout": 5,
    "verbose": true
  },
  "ad": { ... },
  "dns": { ... },
  "mysql": { ... },
  "windows": { ... },
  "linux": { ... }
}
```

### Paramètres Zabbix

| Paramètre | Obligatoire | Défaut | Description |
|-----------|-------------|--------|-------------|
| `enabled` | Non | `false` | Activer/désactiver l'intégration |
| `server` | Oui* | — | Adresse IP ou FQDN du serveur Zabbix |
| `port` | Non | `10051` | Port de communication Zabbix |
| `hostname` | Non | Premier target | Nom d'hôte dans Zabbix |
| `timeout` | Non | `5` | Délai max d'attente (secondes) |
| `verbose` | Non | `false` | Mode bavard (affiche détails) |

*Si `enabled: true`

## Données transmises

### Format des items Zabbix

Chaque diagnostic génère un item au format standard Zabbix :

```
Host: ntl-toolbox
Key: diagnostic.{service}
Value: JSON structuré
Timestamp: UTC ISO 8601
```

### Exemple de données transmises

```json
{
  "request": "sender data",
  "data": [
    {
      "host": "ntl-toolbox",
      "key": "diagnostic.active_directory",
      "value": "{\"status\":\"OK\",\"message\":\"Connexion réussie\",\"timestamp\":\"2025-01-15T10:30:45.123456+00:00\",\"details\":{\"dc\":\"dc01.example.test\",\"ldaps_port\":636}}"
    },
    {
      "host": "ntl-toolbox",
      "key": "diagnostic.dns",
      "value": "{\"status\":\"WARNING\",\"message\":\"Résolution lente\",\"timestamp\":\"2025-01-15T10:30:46.234567+00:00\",\"details\":{\"server\":\"192.0.2.10\",\"response_time_ms\":250}}"
    },
    {
      "host": "ntl-toolbox",
      "key": "diagnostic.mysql",
      "value": "{\"status\":\"OK\",\"message\":\"Connexion établie\",\"timestamp\":\"2025-01-15T10:30:47.345678+00:00\",\"details\":{\"version\":\"8.0.32\",\"uptime_seconds\":3600000}}"
    }
  ]
}
```

## Cas d'usage

### Exécution du diagnostic global avec synchronisation Zabbix

```bash
cd /home/clienttoolbox/toolbox
.venv/bin/ntl-diagnostic --config config.json global
```

Output :
```
OK - OK active_directory (dc01.example.test): LDAPS accessible; OK dns (192.0.2.10): Résolution OK; ...
Rapport JSON enregistré : rapport-diagnostic-20250115T103045123456Z.json
✓ Zabbix: 7 envoyés, 0 en erreur (0.45s)
```

### Diagnostic ciblé sans Zabbix

```bash
.venv/bin/ntl-diagnostic --config config.json --no-zabbix ad
```

### Diagnostic avec rapport JSON et synchronisation Zabbix

```bash
.venv/bin/ntl-diagnostic --config config.json --format json --report rapport.json global
```

Output (sur stdout) :
```json
{
  "timestamp": "2025-01-15T10:30:45.123456+00:00",
  "status": "OK",
  "exit_code": 0,
  "checks": [
    {
      "target": "dc01.example.test",
      "service": "active_directory",
      "status": "OK",
      "message": "LDAPS accessible",
      "details": {...},
      "timestamp": "2025-01-15T10:30:45.123456+00:00"
    }
  ]
}
```

Le rapport est aussi écrit dans `rapport.json` et les données sont transmises à Zabbix.

## Prérequis Zabbix

### Installation de zabbix_sender

Sur Debian/Ubuntu :
```bash
apt-get update
apt-get install zabbix-sender
```

Sur CentOS/RHEL :
```bash
yum install zabbix-sender
```

Vérifier l'installation :
```bash
zabbix_sender --version
```

### Configuration Zabbix côté serveur

1. **Créer un hôte** dans Zabbix pour le toolbox
   - Nom : `ntl-toolbox` (doit correspondre à `zabbix.hostname` dans config.json)
   - Type d'interface : Agent (Zabbix)
   - Adresse IP/DNS : adresse du serveur Zabbix
   - Port : 10051 (par défaut)

2. **Créer les items** pour chaque diagnostic
   - Type : Zabbix trapper
   - Clé : `diagnostic.active_directory` (doit correspondre à `diagnostic.{service}`)
   - Type de données : Text (accepte JSON)
   - Mise à jour : passif (Push)

   Items requis :
   - `diagnostic.active_directory`
   - `diagnostic.dns`
   - `diagnostic.mysql`
   - `diagnostic.windows`
   - `diagnostic.linux`

3. **Optionnel : Parsing JSON dans Zabbix**
   - Ajouter des préprocesseurs pour extraire les champs JSON
   - Exemple : Clé de dépendance `$.status` pour extraire le statut

## Codes de retour et statuts Zabbix

Mapper les codes de retour aux statuts Zabbix dans les dashboards :

| Code | Statut | Signification | Action recommandée |
|------|--------|---------------|--------------------|
| 0 | ✓ OK | Tous les diagnostics réussis | Pas d'action |
| 1 | ⚠ WARNING | Au moins un avertissement | Enquêter |
| 2 | ✗ CRITICAL | Au moins une défaillance | Intervention urgente |
| 3 | ? UNKNOWN | Erreur de config/indéterminé | Vérifier config |

## Dépannage

### zabbix_sender introuvable

```
Erreur : zabbix_sender not found at /usr/bin/zabbix_sender
```

**Solution :** Installer zabbix-sender sur la machine (voir section Installation de zabbix_sender)

### Timeout lors de la transmission à Zabbix

```
Erreur : zabbix_sender timeout
```

**Solutions possibles :**
- Vérifier la connectivité réseau vers le serveur Zabbix
- Augmenter `zabbix.timeout` dans config.json
- Vérifier que le port 10051 (ou le port configuré) est ouvert

### Le serveur Zabbix refuse les données

```
Erreur : Data processing failed: ...
```

**Solutions possibles :**
- Vérifier que l'hôte `zabbix.hostname` existe dans Zabbix
- Vérifier que les items `diagnostic.*` existent et acceptent les données Zabbix trapper
- Consulter les logs de Zabbix server : `/var/log/zabbix/zabbix_server.log`

### Mode verbose pour déboguer

Activer le mode verbose pour voir les détails d'envoi :

```json
{
  "zabbix": {
    "verbose": true,
    ...
  }
}
```

Output avec verbose :
```
✓ Zabbix: 7 envoyés, 0 en erreur (0.45s)
  Zabbix output: Processed: 7; Failed: 0; Total time: 0.045 sec
```

## Intégration avec systèmes externes

### Exemple : Synchronisation avec Nagios/Icinga

Les fichiers de rapport JSON peuvent être consommés par d'autres systèmes :

```bash
# Exécuter le diagnostic avec rapport
.venv/bin/ntl-diagnostic --config config.json --format json --report rapport.json global

# Lire le rapport dans un autre outil
cat rapport.json | jq '.status' # Extrait le statut global
```

### Exemple : Alerting sur fichier JSON

Monitorer l'exit code du diagnostic :

```bash
#!/bin/bash
.venv/bin/ntl-diagnostic --config config.json global
exit_code=$?

case $exit_code in
  0) logger -t ntl-diagnostic "INFO: Tous les diagnostics OK" ;;
  1) logger -t ntl-diagnostic "WARN: Avertissements détectés" ;;
  2) logger -t ntl-diagnostic "CRIT: Défaillance détectée"; \
     mail -s "NTL Diagnostic CRITICAL" admin@example.com < rapport.txt ;;
  3) logger -t ntl-diagnostic "UNKNOWN: Erreur dans les diagnostics" ;;
esac
exit $exit_code
```

## Conformité MSPR

Cette implémentation respecte les trois formes de sortie demandées :

| Exigence | Implémentation | Vérification |
|----------|-----------------|--------------|
| Sortie console pour admin | Mode texte lisible ou JSON sur stdout | ✓ |
| Rapport JSON horodaté | Option `--report` écrit JSON avec timestamp UTC | ✓ |
| Code retour standardisé | Codes 0/1/2/3 selon statut | ✓ |
| Transmission Zabbix | Module `zabbix.py` + `zabbix_sender` | ✓ |

Vérification des sorties :
```bash
# Sortie console (texte)
.venv/bin/ntl-diagnostic --config config.json global

# Sortie JSON (stdout)
.venv/bin/ntl-diagnostic --config config.json --format json global

# Rapport JSON (fichier)
.venv/bin/ntl-diagnostic --config config.json --report rapport.json global
cat rapport.json | jq '.timestamp'

# Code retour
.venv/bin/ntl-diagnostic --config config.json global ; echo $?
```
