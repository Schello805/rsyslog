"""Fast syslog-based OOM-Killer, crash, and reboot detection across VMs and LXCs."""
from __future__ import annotations

import re
from typing import Any, Dict, List


_OOM_RE = re.compile(
    r"(Out of memory:\s*Killed process|Memory cgroup out of memory|oom-kill:|oom_reaper:|Killed process \d+ \()",
    re.IGNORECASE,
)
_REBOOT_RE = re.compile(
    r"(Startup finished in |Linux version \d+\.\d+|System is rebooting|Reached target (?:Reboot|Multi-User System)|Shutting down\.)",
    re.IGNORECASE,
)
_CRASH_RE = re.compile(
    r"(Main process exited, code=(?:exited, status=[1-9]\d*|killed|dumped)|Failed with result '(?!success)[^']+'|Entered failed state|\bsegfault at [0-9a-f]+\b)",
    re.IGNORECASE,
)


def classify_lifecycle_message(app: str, level: str, message: str) -> str | None:
    """Classifies a syslog line as 'oom', 'reboot', or 'crash' (or None)."""
    msg = message or ""
    if _OOM_RE.search(msg):
        return "oom"
    app_l = (app or "").lower()
    if app_l in ("systemd", "kernel", "systemd-logind", "systemd-shutdown", "init") and _REBOOT_RE.search(msg):
        return "reboot"
    lvl_u = (level or "").upper()
    if lvl_u in ("WARN", "WARNING", "ERROR", "CRITICAL", "ALERT", "EMERGENCY") and _CRASH_RE.search(msg):
        return "crash"
    return None


def get_lifecycle_summary(conn, aliases: Dict[str, str], hours: int = 24, limit: int = 12) -> Dict[str, Any]:
    """Scans only recent indexed warning/error and kernel/systemd rows to detect OOMs, reboots, and crashes."""
    from database import _resolve_receipt_id_bounds, RECEIPT_SQL

    min_id, _, is_empty = _resolve_receipt_id_bounds(conn, hours=hours)
    if is_empty or min_id is None:
        return {"oom_count": 0, "reboot_count": 0, "crash_count": 0, "events": []}

    hour_param = f"-{int(hours)} hours"
    seen_ids: set[int] = set()
    candidates: List[Dict[str, Any]] = []

    # 1. Inspect recent warnings/errors/criticals via 2-column (level, rowid) index seek
    for lvl in ("CRITICAL", "ALERT", "EMERGENCY", "ERROR", "WARN", "WARNING"):
        rows = conn.execute(
            f"""
            SELECT id, timestamp, received_at, host, app, level, message
            FROM logs INDEXED BY idx_logs_level
            WHERE level = ? AND id >= ? AND {RECEIPT_SQL} >= julianday('now', ?)
            ORDER BY id DESC
            LIMIT 400
            """,
            (lvl, min_id, hour_param),
        ).fetchall()
        for r in rows:
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                candidates.append(dict(r))

    # 2. Inspect recent kernel/systemd boot/reboot messages via 2-column (app, rowid) index seek
    for sys_app in ("systemd", "kernel", "systemd-logind", "systemd-shutdown"):
        rows = conn.execute(
            f"""
            SELECT id, timestamp, received_at, host, app, level, message
            FROM logs INDEXED BY idx_logs_app
            WHERE app = ? AND id >= ? AND {RECEIPT_SQL} >= julianday('now', ?)
            ORDER BY id DESC
            LIMIT 400
            """,
            (sys_app, min_id, hour_param),
        ).fetchall()
        for r in rows:
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                candidates.append(dict(r))

    candidates.sort(key=lambda item: item["id"], reverse=True)

    oom_count = 0
    reboot_count = 0
    crash_count = 0
    events: List[Dict[str, Any]] = []
    # Deduplicate burst lines per (host, kind) within short rowid/time spans
    dedup_keys: set[tuple] = set()

    for row in candidates:
        kind = classify_lifecycle_message(row["app"], row["level"], row["message"])
        if not kind:
            continue
        ts_str = row.get("received_at") or row.get("timestamp") or ""
        # Group same host + kind within the same 5-minute prefix (YYYY-MM-DDTHH:Mx)
        minute_bucket = ts_str[:15] if len(ts_str) >= 15 else ts_str
        dedup_sig = (row["host"], kind, row["app"] if kind == "crash" else "", minute_bucket)
        if dedup_sig in dedup_keys:
            continue
        dedup_keys.add(dedup_sig)

        if kind == "oom":
            oom_count += 1
        elif kind == "reboot":
            reboot_count += 1
        elif kind == "crash":
            crash_count += 1

        if len(events) < limit:
            events.append({
                "id": row["id"],
                "kind": kind,
                "host": row["host"],
                "display_host": aliases.get(row["host"], row["host"]),
                "app": row["app"],
                "level": row["level"],
                "message": row["message"][:220],
                "timestamp": row["timestamp"],
            })

    return {
        "oom_count": oom_count,
        "reboot_count": reboot_count,
        "crash_count": crash_count,
        "events": events,
    }
