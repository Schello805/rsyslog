#!/usr/bin/env bash
# 1-Befehl-Rollout für Proxmox VE: installiert/aktualisiert Syslog-Weiterleitung + Ressourcen-Monitor
# auf allen laufenden Debian-/Ubuntu-LXCs und optional VMs (mit QEMU Guest Agent).
set -euo pipefail

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
    echo "Bitte als root direkt auf dem Proxmox-VE-Host ausführen." >&2
    exit 1
fi

if ! command -v pvesh >/dev/null || ! command -v pct >/dev/null; then
    echo "pvesh / pct nicht gefunden – dieses Skript muss auf einem Proxmox-VE-Host laufen." >&2
    exit 1
fi

SERVER="${RSYSLOG_SERVER:-}"
PORT="${RSYSLOG_PORT:-5514}"
MONITOR_FLAG="--monitor"
WITH_HOST=0
EXTRA_ARGS=()

while (($#)); do
    case "$1" in
        --server)
            SERVER="${2:-}"
            shift 2
            ;;
        --port)
            PORT="${2:-5514}"
            shift 2
            ;;
        --forward-only)
            MONITOR_FLAG=""
            shift
            ;;
        --with-host)
            WITH_HOST=1
            shift
            ;;
        --only|--exclude)
            EXTRA_ARGS+=("$1" "${2:-}")
            shift 2
            ;;
        --dry-run)
            EXTRA_ARGS+=("--dry-run")
            shift
            ;;
        *)
            echo "Unbekannte Option: $1" >&2
            exit 1
            ;;
    esac
done

if [[ -z "$SERVER" ]]; then
    if [[ -t 0 || -r /dev/tty ]]; then
        read -r -p "RSyslog-Server IP oder Hostname [192.168.1.158]: " answer </dev/tty || true
        SERVER="${answer:-192.168.1.158}"
    else
        echo "Bitte --server <IP> übergeben." >&2
        exit 1
    fi
fi

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

BASE_URL="${RSYSLOG_RAW_BASE:-https://raw.githubusercontent.com/Schello805/rsyslog/main/scripts}"
echo "Lade aktuelle Rollout- und Monitor-Dateien nach $WORK_DIR …"
for f in install-pve-guests.py install-monitor.sh resource-monitor.py rsyslog-resource-monitor.service rsyslog-resource-monitor.timer; do
    curl -fsSL "$BASE_URL/$f" -o "$WORK_DIR/$f"
done
chmod +x "$WORK_DIR/install-pve-guests.py" "$WORK_DIR/install-monitor.sh" "$WORK_DIR/resource-monitor.py"

if ((WITH_HOST)); then
    echo "=== Aktualisiere zuerst den Proxmox-Host selbst ==="
    RSYSLOG_SERVER="$SERVER" RSYSLOG_PORT="$PORT" bash "$WORK_DIR/install-monitor.sh" --non-interactive ${MONITOR_FLAG:+ }
fi

echo "=== Starte Sammel-Rollout für laufende Proxmox-LXCs und VMs (Ziel: $SERVER:$PORT) ==="
CMD=(python3 "$WORK_DIR/install-pve-guests.py" --server "$SERVER" --port "$PORT")
if [[ -n "$MONITOR_FLAG" ]]; then
    CMD+=("$MONITOR_FLAG")
fi
if ((${#EXTRA_ARGS[@]})); then
    CMD+=("${EXTRA_ARGS[@]}")
fi

"${CMD[@]}" || true
echo ""
echo "Rollout abgeschlossen. Innerhalb von 1–2 Minuten erscheinen CPU, RAM, Updates, Dienste & Lebenszeichen im RSyslog-Dashboard."
