#!/bin/bash

# Script de test pour vérifier l'envoi Zabbix
# Usage: ./test-zabbix-send.sh <zabbix_server> [port]

ZABBIX_SERVER="${1:-192.168.10.21}"
ZABBIX_PORT="${2:-10051}"
HOSTNAME="ntl-toolbox"

echo "Teste de transmission Zabbix"
echo "============================="
echo "Serveur Zabbix : $ZABBIX_SERVER:$ZABBIX_PORT"
echo "Hostname : $HOSTNAME"
echo

# Créer un fichier temporaire avec un item de test
TEMP_FILE=$(mktemp)
echo -e "$HOSTNAME\tdiagnostic.test\t{\"status\":\"OK\",\"message\":\"Test successful\"}" > "$TEMP_FILE"

echo "Contenu du fichier :"
cat "$TEMP_FILE"
echo

# Tester la connexion avec zabbix_sender
echo "Exécution de zabbix_sender..."
/usr/bin/zabbix_sender -z "$ZABBIX_SERVER" -p "$ZABBIX_PORT" -i "$TEMP_FILE" -t 5 -v

EXIT_CODE=$?

echo
echo "Résultat : exit code $EXIT_CODE"
[ $EXIT_CODE -eq 0 ] && echo "✓ Envoi réussi" || echo "✗ Envoi échoué"

# Nettoyer
rm -f "$TEMP_FILE"

exit $EXIT_CODE
