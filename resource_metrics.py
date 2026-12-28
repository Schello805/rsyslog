"""Latest resource sample + compact 14-day hourly history, forecasts, and Proxmox sizing per host."""
import json
import math
import time
from ipaddress import ip_address
from typing import Any, Dict, List

_last_history_prune_hour = 0


def init_history_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS resource_history (
            host TEXT NOT NULL,
            bucket_hour INTEGER NOT NULL,
            cpu_sum REAL NOT NULL,
            cpu_max REAL NOT NULL,
            ram_sum REAL NOT NULL,
            ram_max REAL NOT NULL,
            disk_max REAL NOT NULL,
            samples INTEGER NOT NULL,
            PRIMARY KEY (host, bucket_hour)
        )
        """
    )


def _percent(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
        raise ValueError("Invalid percentage")
    return round(float(value), 1)


def _clean_str(val: Any, max_len: int = 80) -> str:
    if not isinstance(val, str):
        return ""
    cleaned = "".join(ch for ch in val.strip() if ord(ch) >= 32)
    return cleaned[:max_len]


def _clean_nonneg_int(val: Any, cap: int = 10_000_000) -> int | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return None
    iv = int(val)
    if iv < 0:
        return None
    return min(iv, cap)


def store(conn, host: str, message: str) -> bool:
    global _last_history_prune_hour
    try:
        host = str(ip_address(host))
        if len(message) > 24000:
            return False
        data = json.loads(message[len("METRICS "):])
        disks = data["disks"]
        if not isinstance(disks, dict) or not 1 <= len(disks) <= 32:
            return False
        cpu_val = _percent(data["cpu"])
        ram_val = _percent(data["ram"])
        sample: Dict[str, Any] = dict(cpu=cpu_val, ram=ram_val, disks={})
        for path, value in disks.items():
            if not isinstance(path, str) or not path.startswith("/") or len(path) > 512:
                return False
            sample["disks"][path] = _percent(value)

        # Optional extended fleet telemetry (backward-compatible with older monitors)
        uptime_s = _clean_nonneg_int(data.get("uptime_seconds"), cap=315_360_000)
        if uptime_s is not None:
            sample["uptime_seconds"] = uptime_s
        os_name = _clean_str(data.get("os"), 80)
        if os_name:
            sample["os"] = os_name
        kernel_ver = _clean_str(data.get("kernel"), 80)
        if kernel_ver:
            sample["kernel"] = kernel_ver
        if isinstance(data.get("reboot_required"), bool):
            sample["reboot_required"] = data["reboot_required"]
        upd = _clean_nonneg_int(data.get("updates"), cap=50000)
        if upd is not None:
            sample["updates"] = upd
        sec_upd = _clean_nonneg_int(data.get("security_updates"), cap=50000)
        if sec_upd is not None:
            sample["security_updates"] = sec_upd

        failed_raw = data.get("failed_units")
        if isinstance(failed_raw, dict):
            f_cnt = _clean_nonneg_int(failed_raw.get("count"), cap=1000)
            f_units = [
                _clean_str(u, 80)
                for u in (failed_raw.get("units") or [])[:5]
                if isinstance(u, str) and _clean_str(u, 80)
            ]
            if f_cnt is not None:
                sample["failed_units"] = {"count": f_cnt, "units": f_units}

        docker_raw = data.get("docker")
        if isinstance(docker_raw, dict):
            d_run = _clean_nonneg_int(docker_raw.get("running"), cap=5000)
            d_prob = _clean_nonneg_int(docker_raw.get("problem_count"), cap=5000)
            d_names = [
                _clean_str(u, 80)
                for u in (docker_raw.get("problems") or [])[:5]
                if isinstance(u, str) and _clean_str(u, 80)
            ]
            if d_run is not None and d_prob is not None:
                sample["docker"] = {"running": d_run, "problem_count": d_prob, "problems": d_names}

        now = time.time()
        conn.execute(
            "INSERT INTO resource_samples(host,sampled_at,payload) VALUES(?,?,?) "
            "ON CONFLICT(host) DO UPDATE SET sampled_at=excluded.sampled_at,payload=excluded.payload",
            (host, now, json.dumps(sample)),
        )

        # Update compact 14-day hourly history ring buffer
        init_history_table(conn)
        bucket_hour = int(now // 3600)
        disk_max = max(sample["disks"].values()) if sample["disks"] else 0.0
        conn.execute(
            """
            INSERT INTO resource_history(host, bucket_hour, cpu_sum, cpu_max, ram_sum, ram_max, disk_max, samples)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(host, bucket_hour) DO UPDATE SET
                cpu_sum = resource_history.cpu_sum + excluded.cpu_sum,
                cpu_max = MAX(resource_history.cpu_max, excluded.cpu_max),
                ram_sum = resource_history.ram_sum + excluded.ram_sum,
                ram_max = MAX(resource_history.ram_max, excluded.ram_max),
                disk_max = MAX(resource_history.disk_max, excluded.disk_max),
                samples = resource_history.samples + 1
            """,
            (host, bucket_hour, cpu_val, cpu_val, ram_val, ram_val, disk_max),
        )
        if bucket_hour > _last_history_prune_hour:
            _last_history_prune_hour = bucket_hour
            conn.execute("DELETE FROM resource_history WHERE bucket_hour < ?", (bucket_hour - 336,))
        return True
    except (ValueError, TypeError, KeyError):
        return False


def _estimate_days_to_95(points: List[tuple[int, float]], current_disk: float) -> float | None:
    """Linear least-squares trend over hourly (bucket_hour, disk_max) points."""
    if len(points) < 6 or current_disk < 40.0:
        return None
    if current_disk >= 95.0:
        return 0.0
    n = len(points)
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    num = sum((p[0] - mean_x) * (p[1] - mean_y) for p in points)
    den = sum((p[0] - mean_x) ** 2 for p in points)
    if den <= 0:
        return None
    slope_per_hour = num / den
    slope_per_day = slope_per_hour * 24.0
    if slope_per_day < 0.4:
        return None
    days_left = (95.0 - current_disk) / slope_per_day
    if 0 < days_left <= 30:
        return round(days_left, 1)
    return None


def latest(conn) -> Dict[str, Dict[str, Any]]:
    now = time.time()
    result: Dict[str, Dict[str, Any]] = {}
    for row in conn.execute("SELECT host,sampled_at,payload FROM resource_samples"):
        sample = json.loads(row["payload"])
        sample.update(sampled_at=row["sampled_at"], stale=now - row["sampled_at"] > 180)
        result[row["host"]] = sample

    if not result:
        return result

    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_history'").fetchone():
        return result
    now_hour = int(now // 3600)
    cutoff_7d = now_hour - 168
    cutoff_24h = now_hour - 24

    by_host: Dict[str, List[Dict[str, Any]]] = {}
    for hrow in conn.execute(
        "SELECT host, bucket_hour, cpu_sum, cpu_max, ram_sum, ram_max, disk_max, samples "
        "FROM resource_history WHERE bucket_hour >= ? ORDER BY bucket_hour ASC",
        (cutoff_7d,),
    ):
        cnt = max(1, int(hrow["samples"]))
        by_host.setdefault(hrow["host"], []).append({
            "hour": int(hrow["bucket_hour"]),
            "cpu_avg": round(float(hrow["cpu_sum"]) / cnt, 1),
            "cpu_max": round(float(hrow["cpu_max"]), 1),
            "ram_avg": round(float(hrow["ram_sum"]) / cnt, 1),
            "ram_max": round(float(hrow["ram_max"]), 1),
            "disk_max": round(float(hrow["disk_max"]), 1),
        })

    for host, sample in result.items():
        series = by_host.get(host, [])
        if not series:
            continue
        recent_24 = [pt for pt in series if pt["hour"] >= cutoff_24h]
        sample["sparkline"] = [
            {"t": pt["hour"] * 3600, "cpu": pt["cpu_avg"], "ram": pt["ram_avg"], "disk": pt["disk_max"]}
            for pt in recent_24[-24:]
        ]
        current_disk = max(sample.get("disks", {}).values()) if sample.get("disks") else 0.0
        forecast_days = _estimate_days_to_95([(pt["hour"], pt["disk_max"]) for pt in series], current_disk)
        if forecast_days is not None:
            sample["disk_forecast_days"] = forecast_days

        if len(series) >= 6:
            avg_cpu = round(sum(pt["cpu_avg"] for pt in series) / len(series), 1)
            max_cpu = max(pt["cpu_max"] for pt in series)
            avg_ram = round(sum(pt["ram_avg"] for pt in series) / len(series), 1)
            max_ram = max(pt["ram_max"] for pt in series)
            sample["stats_7d"] = {
                "hours": len(series),
                "cpu_avg": avg_cpu,
                "cpu_max": max_cpu,
                "ram_avg": avg_ram,
                "ram_max": max_ram,
            }
            if avg_ram >= 85.0 or avg_cpu >= 80.0:
                sample["sizing"] = {
                    "kind": "underprovisioned",
                    "summary": f"Engpass (7T): Ø RAM {avg_ram} % · Ø CPU {avg_cpu} % – mehr Ressourcen in Proxmox empfohlen",
                }
            elif max_ram <= 22.0 and max_cpu <= 15.0:
                sample["sizing"] = {
                    "kind": "overprovisioned",
                    "summary": f"Großzügig (7T): Max RAM {max_ram} % · Max CPU {max_cpu} % – RAM/Kerne in Proxmox reduzierbar",
                }

    return result


def get_host_history(conn, host: str, days: int = 14) -> List[Dict[str, Any]]:
    init_history_table(conn)
    cutoff = int(time.time() // 3600) - max(1, min(days, 30)) * 24
    rows = conn.execute(
        "SELECT bucket_hour, cpu_sum, cpu_max, ram_sum, ram_max, disk_max, samples "
        "FROM resource_history WHERE host = ? AND bucket_hour >= ? ORDER BY bucket_hour ASC",
        (host, cutoff),
    ).fetchall()
    out = []
    for r in rows:
        cnt = max(1, int(r["samples"]))
        out.append({
            "timestamp": int(r["bucket_hour"]) * 3600,
            "cpu_avg": round(float(r["cpu_sum"]) / cnt, 1),
            "cpu_max": round(float(r["cpu_max"]), 1),
            "ram_avg": round(float(r["ram_sum"]) / cnt, 1),
            "ram_max": round(float(r["ram_max"]), 1),
            "disk_max": round(float(r["disk_max"]), 1),
        })
    return out
