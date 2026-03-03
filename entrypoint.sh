#!/bin/bash
set -e

echo "============================================"
echo "  🎨 MalDruck - Ausmalbilder Drucker"
echo "============================================"

# ---- Start D-Bus (required for Avahi) ----
if [ ! -d /run/dbus ]; then
    mkdir -p /run/dbus
fi
dbus-daemon --system --nofork &
sleep 1

# ---- Start Avahi (printer/mDNS discovery) ----
echo "[*] Starting Avahi daemon..."
avahi-daemon --daemonize --no-chroot 2>/dev/null || echo "[!] Avahi start failed (non-critical)"

# ---- Set CUPS admin password ----
CUPS_PASSWORD="${CUPS_PASSWORD:-maldruck-cups}"
echo "root:${CUPS_PASSWORD}" | chpasswd
usermod -aG lpadmin root 2>/dev/null || true

# ---- Start CUPS ----
echo "[*] Starting CUPS..."
cupsd

# Wait for CUPS to be ready
for i in $(seq 1 10); do
    if lpstat -H > /dev/null 2>&1; then
        echo "[✓] CUPS is ready"
        break
    fi
    sleep 1
done

# ---- Auto-add HP P1606dn if configured ----
if [ -n "$PRINTER_URI" ]; then
    echo "[*] Adding printer: $PRINTER_NAME at $PRINTER_URI"
    PRINTER_NAME="${PRINTER_NAME:-HP_P1606dn}"
    lpadmin -p "$PRINTER_NAME" \
            -E \
            -v "$PRINTER_URI" \
            -m everywhere \
            -D "HP LaserJet P1606dn" \
            -L "Netzwerkdrucker" \
            2>/dev/null || \
    # Fallback: try with generic PCL driver
    lpadmin -p "$PRINTER_NAME" \
            -E \
            -v "$PRINTER_URI" \
            -m drv:///hp/hpcups.drv/hp-laserjet_p1606dn.ppd \
            -D "HP LaserJet P1606dn" \
            -L "Netzwerkdrucker" \
            2>/dev/null || \
    echo "[!] Could not add printer automatically"

    # Set as default
    lpadmin -d "$PRINTER_NAME" 2>/dev/null || true
    echo "[✓] Printer configured: $PRINTER_NAME"
fi

# ---- Discover network printers via Avahi (IPP/AirPrint) ----
echo "[*] Discovering network printers..."
sleep 2
avahi-browse -tpr _ipp._tcp 2>/dev/null | grep "^=" | head -5 | while IFS=";" read _ _ _ name _ _ host _ port txt; do
    echo "    Found: $name ($host:$port)"
done || echo "    No IPP printers discovered via mDNS"

# ---- Show CUPS printers ----
echo "[*] Configured CUPS printers:"
lpstat -p 2>/dev/null || echo "    None configured yet"

echo ""
echo "[✓] Starting MalDruck web server on port 8000..."
echo "    Web UI:  http://localhost:8000"
echo "    CUPS:    http://localhost:631"
echo "============================================"

# ---- Start FastAPI ----
exec uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1 --log-level info
