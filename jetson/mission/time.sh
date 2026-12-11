#!/bin/bash

SSID="ssid"
PASSWORD="passwd"

# Ensure script runs with root privileges
if [ "$EUID" -ne 0 ]; then
    exec sudo "$0" "$@"
fi

# Wait 10 seconds at boot for Wi-Fi driver to load
sleep 10

# Make sure Wi-Fi radio is enabled
nmcli radio wifi on
sleep 2

# Keep trying until connected; reset Wi-Fi radio if SSID is not found
until nmcli dev wifi connect "$SSID" password "$PASSWORD"; do
    nmcli radio wifi off
    sleep 2
    nmcli radio wifi on
    sleep 4
    nmcli dev wifi rescan 2>/dev/null
    sleep 3
done

# Wait until internet responds and fetch exact UTC time
HTTP_DATE=""
until [ -n "$HTTP_DATE" ]; do
    HTTP_DATE=$(curl -sI --connect-timeout 5 https://www.google.com | grep -i '^date:' | sed 's/^[Dd]ate: //g' | tr -d '\r')
    sleep 2
done

# Set system clock (and hardware clock if present)
date -u -s "$HTTP_DATE"
hwclock -w 2>/dev/null || true
