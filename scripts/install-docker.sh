#!/usr/bin/env bash
# Richtet die globale Docker-Syslog-Weiterleitung für alle Container eines Hosts
# verlustfrei in /etc/docker/daemon.json ein (Containername erscheint als Dienst docker/<Name>).
set -euo pipefail

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
    echo "Bitte als root (oder mit sudo) auf dem Docker-Host ausführen." >&2
    exit 1
fi

SERVER="${RSYSLOG_SERVER:-}"
PORT="${RSYSLOG_PORT:-5514}"
PROTO="udp"
NO_RELOAD=0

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
        --tcp)
            PROTO="tcp"
            shift
            ;;
        --no-reload)
            NO_RELOAD=1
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

[[ $SERVER =~ ^[a-zA-Z0-9][a-zA-Z0-9.:-]*$ ]] || { echo "Ungültige Serveradresse: $SERVER" >&2; exit 1; }
[[ $PORT =~ ^[0-9]+$ ]] && ((PORT > 0 && PORT <= 65535)) || { echo "Ungültiger Port: $PORT" >&2; exit 1; }

if ((NO_RELOAD == 0)) && ! command -v docker >/dev/null 2>&1; then
    echo "Docker wurde auf diesem Host nicht gefunden." >&2
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update && apt-get install -y python3
    else
        echo "python3 wird zum sicheren Aktualisieren von /etc/docker/daemon.json benötigt." >&2
        exit 1
    fi
fi

DAEMON_DIR="${DOCKER_CONFIG_DIR:-/etc/docker}"
DAEMON_JSON="$DAEMON_DIR/daemon.json"
install -d -m 0755 "$DAEMON_DIR"

if [[ -f "$DAEMON_JSON" ]]; then
    cp -p "$DAEMON_JSON" "$DAEMON_JSON.bak"
fi

python3 - "$DAEMON_JSON" "$PROTO://$SERVER:$PORT" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
address = sys.argv[2]

cfg = {}
if path.is_file():
    raw = path.read_text(encoding="utf-8").strip()
    if raw:
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            raise SystemExit("Bestehende daemon.json enthält kein JSON-Objekt.")
        cfg = loaded

opts = cfg.get("log-opts")
if not isinstance(opts, dict):
    opts = {}

# Entferne inkompatible json-file Optionen, wenn auf syslog gewechselt wird
for stale_key in ("max-size", "max-file", "compress", "labels-regex"):
    if cfg.get("log-driver") != "syslog":
        opts.pop(stale_key, None)

cfg["log-driver"] = "syslog"
opts["syslog-address"] = address
opts["syslog-facility"] = "daemon"
opts["tag"] = "docker/{{.Name}}"
cfg["log-opts"] = opts

tmp = path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
tmp.replace(path)
PY

if ((NO_RELOAD == 0)); then
    if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
        systemctl reload docker 2>/dev/null || systemctl restart docker
    elif command -v service >/dev/null 2>&1; then
        service docker reload 2>/dev/null || service docker restart
    fi
fi

echo "Docker-Weiterleitung aktiv ($PROTO://$SERVER:$PORT, Tag: docker/{{.Name}})."
echo "Hinweis: Neue Container senden sofort. Bereits laufende Compose-Stacks übernehmen den Treiber mit: docker compose up -d --force-recreate"
