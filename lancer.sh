#!/bin/sh
cd "$(dirname "$0")/dist" || exit 1
exec sh lancer.sh "$@"
