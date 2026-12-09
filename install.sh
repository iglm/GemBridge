#!/usr/bin/env bash
# Instalador de un comando — fork iglm/GemBridge rama casa.
# Uso: bash install.sh [directorio-destino]
set -euo pipefail
DEST="${1:-$HOME/GemBridge-casa}"
REPO="https://github.com/iglm/GemBridge.git"
command -v python3 >/dev/null || { echo "Falta python3 (>=3.11)"; exit 1; }
python3 -c 'import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)' \
  || { echo "Se requiere Python >= 3.11"; exit 1; }
if [ -d "$DEST/.git" ]; then
  git -C "$DEST" fetch origin casa && git -C "$DEST" checkout casa && git -C "$DEST" pull --ff-only origin casa
else
  git clone --branch casa --single-branch "$REPO" "$DEST"
fi
cd "$DEST"
python3 scripts/doctor_casa.py
python3 -m unittest tests.test_mission_queue tests.test_memory_bank tests.test_failure_modes -q
echo "Listo en $DEST — nucleo: mission_queue + memory_bank; ver docs/CORE-EXPERIMENTAL.md"
