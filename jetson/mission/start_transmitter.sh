#!/bin/bash
# Started by the transmitter systemd service on boot.

SCRIPT_DIR="/home/narimonjon/Desktop/mnm_mission"

# Send every Python print() to the journal immediately (no output buffering).
export PYTHONUNBUFFERED=1

cd "$SCRIPT_DIR" || { echo "[Fatal] Folder $SCRIPT_DIR not found"; exit 1; }

exec python3 air_transmitter.py
