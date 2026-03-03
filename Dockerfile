FROM python:3.12-slim

# ---- System Dependencies ----
RUN apt-get update && apt-get install -y --no-install-recommends \
    # CUPS for printing
    cups \
    cups-client \
    cups-bsd \
    # HP Printer drivers (for P1606dn and other HP printers)
    printer-driver-hpcups \
    hplip \
    # PDF to image conversion (thumbnails)
    poppler-utils \
    # Printer discovery via mDNS/Avahi
    avahi-daemon \
    avahi-utils \
    libnss-mdns \
    # Misc
    dbus \
    && rm -rf /var/lib/apt/lists/*

# ---- Configure CUPS ----
RUN sed -i 's/Listen localhost:631/Listen 0.0.0.0:631/' /etc/cups/cupsd.conf && \
    sed -i 's/<Location \/>/<Location \/>\n  Allow All/' /etc/cups/cupsd.conf && \
    sed -i 's/<Location \/admin>/<Location \/admin>\n  Allow All/' /etc/cups/cupsd.conf && \
    sed -i 's/<Location \/admin\/conf>/<Location \/admin\/conf>\n  Allow All/' /etc/cups/cupsd.conf && \
    echo "ServerAlias *" >> /etc/cups/cupsd.conf && \
    echo "DefaultEncryption Never" >> /etc/cups/cupsd.conf

# ---- Configure Avahi ----
RUN sed -i 's/#enable-dbus=yes/enable-dbus=yes/' /etc/avahi/avahi-daemon.conf || true

# ---- App Setup ----
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ /app/

# Ensure directories exist
RUN mkdir -p /app/static/thumbnails /app/config /data/coloring-pages

# ---- Startup Script ----
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Ports: 8000 = Web UI/API, 631 = CUPS Admin (optional)
EXPOSE 8000 631

ENV COLORING_DIR=/data/coloring-pages \
    THUMBNAIL_DIR=/app/static/thumbnails \
    CONFIG_FILE=/app/config/config.json \
    API_TOKEN=maldruck-secret-token \
    DAILY_LIMIT=10 \
    DEFAULT_PRINTER="" \
    LOG_LEVEL=INFO

ENTRYPOINT ["/entrypoint.sh"]
