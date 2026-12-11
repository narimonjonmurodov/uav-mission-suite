#!/bin/bash
# Started by the vision systemd service on boot.

# --- CONFIGURATION (CHANGE THESE) ---
CAMERA_IP="192.168.144.25"
SCRIPT_DIR="/home/narimonjon/Desktop/mnm_mission"
# ------------------------------------

# Send every Python print() to the journal immediately (no output buffering).
export PYTHONUNBUFFERED=1

echo "Waiting for SIYI camera ($CAMERA_IP) to power on..."
# Loop endlessly until a ping succeeds
while ! ping -c 1 -W 1 "$CAMERA_IP" &> /dev/null; do
    sleep 2
done
echo "Camera is online!"

cd "$SCRIPT_DIR" || { echo "[Fatal] Folder $SCRIPT_DIR not found"; exit 1; }

python3 zr10_gimbal.py --pitch=-45 --yaw=90 || echo "[Warn] zr10_gimbal.py failed (continuing)"
sleep 2
python3 zr10_setup.py --zoom 2 --fx 960 --fy 540 || echo "[Warn] zr10_setup.py failed (continuing)"

# exec: run.py replaces this shell, so systemd stop/restart signals reach it directly.
exec python3 run.py
