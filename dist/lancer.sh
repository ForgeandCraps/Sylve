#!/bin/sh
# Lance le serveur local et ouvre l'atelier dans le navigateur par défaut.
cd "$(dirname "$0")" || exit 1
exec python3 atelier_local.py --open "$@"
