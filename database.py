"""
SQLite Database Layer for RSyslog Web.
Provides thread-safe connections, WAL mode for high performance,
indices for filtering/search, and log query aggregation.
"""

import json
import re
import sqlite3
import threading
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from config import config

_local = threading.local()
# Keep the expression identical in queries and index, including legacy rows.
RECEIPT_SQL = "julianday(COALESCE(NULLIF(received_at,''),timestamp))"


def get_db_connection() -> sqlite3.Connection:
    """Returns a thread-local SQLite connection with dictionary row access."""
    if not hasattr(_local, "connection") or _local.connection is None:
        conn = sqlite3.connect(
            config.DATABASE_PATH,
            check_same_thread=False,
            timeout=30.0,
        )
        conn.row_factory = sqlite3.Row
        # Enable WAL (Write-Ahead Logging) mode and fast synchronous settings
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA cache_size=-32768;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA foreign_keys=ON;")
        _local.connection = conn
    return _local.connection


def close_db_connection() -> None:
    """Closes and clears the thread-local SQLite connection if active."""
    if hasattr(_local, "connection") and _local.connection is not None:
        try:
            _local.connection.close()
        except Exception:
            pass
        _local.connection = None


_settings_lock = threading.RLock()
_settings_cache: Dict[str, Dict[str, str]] = {}
_parsed_rules_cache: Dict[str, List[Dict[str, Any]]] = {}
_approval_cache: Dict[str, Dict[str, str]] = {}
_pending_touch_ts: Dict[Tuple[str, str], float] = {}
_host_latest_cache: Dict[Tuple[str, str], Tuple[int, int, str, Optional[float]]] = {}
_reported_name_cache: Dict[Tuple[str, str], Tuple[int, Optional[str]]] = {}


def invalidate_settings_cache() -> None:
    """Clears cached settings for the active database."""
    with _settings_lock:
        _settings_cache.pop(str(config.DATABASE_PATH), None)


def approve_all_existing_hosts(conn: Optional[sqlite3.Connection] = None) -> int:
    """Marks all currently stored device source IPs as approved so enabling approval never locks out active hosts."""
    import time as _time
    if conn is None:
        conn = get_db_connection()
    now_ts = _time.time()
    known_ips = set()
    for h in get_distinct_hosts(conn):
        if is_source_ip(h):
            known_ips.add(h)
    for tbl in ('monitored_hosts', 'resource_samples', 'host_aliases'):
        for row in conn.execute(f"SELECT host FROM {tbl}"):
            if is_source_ip(row['host']):
                known_ips.add(row['host'])
    if known_ips:
        conn.executemany(
            "INSERT INTO host_approvals(host, status, first_seen, last_seen, seen_count) "
            "VALUES(?, 'approved', ?, ?, 1) ON CONFLICT(host) DO UPDATE SET "
            "status = CASE WHEN host_approvals.status = 'rejected' THEN 'rejected' ELSE 'approved' END",
            [(ip, now_ts, now_ts) for ip in sorted(known_ips)],
        )
    return len(known_ips)


def invalidate_approval_cache() -> None:
    """Clears cached host approval states for the active database."""
    with _settings_lock:
        _approval_cache.pop(str(config.DATABASE_PATH), None)
        _pending_touch_ts.clear()


PENDING_APPROVAL_TTL_DAYS = 7


def expire_stale_pending_hosts(days: int = PENDING_APPROVAL_TTL_DAYS) -> int:
    """Deletes unapproved pending suggestions that have not sent any traffic for `days` days."""
    import time as _time
    cutoff = _time.time() - max(1, int(days)) * 86400
    conn = get_db_connection()
    has_expired = conn.execute(
        "SELECT 1 FROM host_approvals WHERE status='pending' AND last_seen < ? LIMIT 1",
        (cutoff,),
    ).fetchone()
    if not has_expired:
        return 0
    with conn:
        removed = conn.execute(
            "DELETE FROM host_approvals WHERE status='pending' AND last_seen < ?",
            (cutoff,),
        ).rowcount
    if removed:
        invalidate_approval_cache()
    return removed


def _approval_map() -> Dict[str, str]:
    db_key = str(config.DATABASE_PATH)
    with _settings_lock:
        cached = _approval_cache.get(db_key)
        if cached is not None:
            return dict(cached)
    conn = get_db_connection()
    rows = conn.execute("SELECT host, status FROM host_approvals").fetchall()
    mapping = {row["host"]: row["status"] for row in rows}
    with _settings_lock:
        _approval_cache[db_key] = dict(mapping)
    return mapping


def _raw_settings_map() -> Dict[str, str]:
    db_key = str(config.DATABASE_PATH)
    with _settings_lock:
        cached = _settings_cache.get(db_key)
        if cached is not None:
            return dict(cached)
    conn = get_db_connection()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    mapping = {row["key"]: row["value"] for row in rows}
    with _settings_lock:
        _settings_cache[db_key] = dict(mapping)
    return mapping


def _install_log_counter_triggers(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS log_counters (
            host TEXT NOT NULL,
            is_monitor INTEGER NOT NULL,
            cnt INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (host, is_monitor)
        )
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_logs_cnt_ins AFTER INSERT ON logs
        BEGIN
            INSERT INTO log_counters(host, is_monitor, cnt)
            VALUES (NEW.host, CASE WHEN NEW.app = 'host-monitor' THEN 1 ELSE 0 END, 1)
            ON CONFLICT(host, is_monitor) DO UPDATE SET cnt = cnt + 1;
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_logs_cnt_del AFTER DELETE ON logs
        BEGIN
            UPDATE log_counters
            SET cnt = MAX(0, cnt - 1)
            WHERE host = OLD.host AND is_monitor = (CASE WHEN OLD.app = 'host-monitor' THEN 1 ELSE 0 END);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_logs_cnt_upd AFTER UPDATE OF host, app ON logs
        BEGIN
            UPDATE log_counters
            SET cnt = MAX(0, cnt - 1)
            WHERE host = OLD.host AND is_monitor = (CASE WHEN OLD.app = 'host-monitor' THEN 1 ELSE 0 END);
            INSERT INTO log_counters(host, is_monitor, cnt)
            VALUES (NEW.host, CASE WHEN NEW.app = 'host-monitor' THEN 1 ELSE 0 END, 1)
            ON CONFLICT(host, is_monitor) DO UPDATE SET cnt = cnt + 1;
        END
        """
    )


def rebuild_log_counters(conn: Optional[sqlite3.Connection] = None) -> None:
    """Populates log_counters using non-blocking covering index reads and a sub-ms write."""
    if conn is None:
        conn = get_db_connection()
    # Read-only covering index scans outside write transaction so writers/heartbeats never block
    all_counts = {row[0]: int(row[1]) for row in conn.execute("SELECT host, COUNT(*) FROM logs GROUP BY host") if row[0]}
    mon_counts = {
        row[0]: int(row[1])
        for row in conn.execute("SELECT host, COUNT(*) FROM logs WHERE app = 'host-monitor' GROUP BY host")
        if row[0]
    }
    rows_to_insert = []
    for host, total in all_counts.items():
        m_cnt = mon_counts.get(host, 0)
        non_m = max(0, total - m_cnt)
        if non_m > 0:
            rows_to_insert.append((host, 0, non_m))
        if m_cnt > 0:
            rows_to_insert.append((host, 1, m_cnt))
    with conn:
        _install_log_counter_triggers(conn)
        conn.execute("DELETE FROM log_counters")
        if rows_to_insert:
            conn.executemany("INSERT INTO log_counters(host, is_monitor, cnt) VALUES(?, ?, ?)", rows_to_insert)
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('migration_log_counters_v1', 'done') "
            "ON CONFLICT(key) DO UPDATE SET value = 'done'"
        )
    invalidate_settings_cache()


def ensure_log_counters() -> None:
    """Background-safe one-time backfill for large existing databases."""
    if get_setting("migration_log_counters_v1") == "done":
        return
    rebuild_log_counters()


def init_db() -> None:
    """Creates tables and indices if they do not exist."""
    invalidate_settings_cache()
    invalidate_approval_cache()
    conn = get_db_connection()
    try:
        if conn.execute("PRAGMA page_count").fetchone()[0] == 0:
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")
    except Exception:
        pass
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                host TEXT NOT NULL,
                app TEXT NOT NULL,
                level TEXT NOT NULL,
                facility TEXT,
                message TEXT NOT NULL,
                raw TEXT
            )
            """
        )
        columns = {row['name'] for row in conn.execute('PRAGMA table_info(logs)')}
        if 'metadata' not in columns:
            conn.execute("ALTER TABLE logs ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'")
        if 'received_at' not in columns:
            conn.execute("ALTER TABLE logs ADD COLUMN received_at TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_received ON logs(received_at)")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_logs_receipt_time ON logs({RECEIPT_SQL})")
        # Performance indexes for dashboard filtering and sorting
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_timestamp ON logs(timestamp DESC)")
        # Do not build additional full-history sorting indexes during startup:
        # this blocks service readiness on large existing databases.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_level ON logs(level)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_host ON logs(host)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_app ON logs(app)")

        conn.execute("CREATE TABLE IF NOT EXISTS resource_samples(host TEXT PRIMARY KEY, sampled_at REAL NOT NULL, payload TEXT NOT NULL)")
        from resource_metrics import init_history_table
        init_history_table(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS monitored_hosts (host TEXT PRIMARY KEY, last_seen REAL NOT NULL, offline INTEGER NOT NULL DEFAULT 0)")

        conn.execute("CREATE TABLE IF NOT EXISTS host_aliases (host TEXT PRIMARY KEY, name TEXT NOT NULL)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS host_approvals (
                host TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                reported_host TEXT NOT NULL DEFAULT '',
                sample_app TEXT NOT NULL DEFAULT '',
                sample_message TEXT NOT NULL DEFAULT '',
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                seen_count INTEGER NOT NULL DEFAULT 1
            )
            """
        )

        conn.execute("CREATE TABLE IF NOT EXISTS rule_notifications (rule_id TEXT, host TEXT, app TEXT, channel TEXT, last_sent REAL NOT NULL, PRIMARY KEY(rule_id,host,app,channel))")

        # Settings Key-Value Table
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

    with conn:
        conn.execute('CREATE TABLE IF NOT EXISTS source_dns (ip TEXT PRIMARY KEY, name TEXT NOT NULL)')
        _install_log_counter_triggers(conn)
    normalize_recorded_sources()
    if get_setting('migration_log_counters_v1') != 'done':
        span = conn.execute('SELECT COALESCE(MAX(id) - MIN(id) + 1, 0) FROM logs').fetchone()[0]
        if span <= 250000:
            rebuild_log_counters(conn)
    import log_review
    log_review.initialize(conn)
    from incidents import initialize
    initialize(conn)
    if not conn.execute("SELECT 1 FROM settings WHERE key='migration_quiet_availability_v1'").fetchone():
        with conn:
            messages = ('ALARM: Seit 5 Minuten kein Heartbeat', 'ENTWARNUNG: Heartbeat wieder empfangen')
            conn.execute("UPDATE logs SET level='INFO' WHERE app='host-monitor' AND message IN (?,?) AND level!='INFO'", messages)
            conn.execute("DELETE FROM incidents WHERE app='host-monitor' AND message IN (?,?)", messages)
            conn.execute("INSERT INTO settings(key,value) VALUES('migration_quiet_availability_v1','done')")
    from analysis_cache import initialize as initialize_cache
    initialize_cache(conn)
    if not conn.execute("SELECT 1 FROM settings WHERE key='migration_host_approvals_v1'").fetchone():
        with conn:
            approved_existing = approve_all_existing_hosts(conn)
            if approved_existing > 0:
                # Automatically enable approval protection on existing installations with active devices
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES('require_host_approval', 'true') "
                    "ON CONFLICT(key) DO NOTHING"
                )
            conn.execute("INSERT INTO settings(key, value) VALUES('migration_host_approvals_v1', 'done')")
        invalidate_settings_cache()
        invalidate_approval_cache()


def remember_source_dns(ip, name):
    conn = get_db_connection()
    row = conn.execute('SELECT name FROM source_dns WHERE ip=?', (ip,)).fetchone()
    if not row or row['name'] != name:
        with conn:
            conn.execute('INSERT INTO source_dns VALUES(?,?) ON CONFLICT(ip) DO UPDATE SET name=excluded.name', (ip, name))
        return True
    return False


def normalize_recorded_sources():
    """Only recorded source IPs may change historical identity, never names/PTR."""
    from ipaddress import ip_address
    conn = get_db_connection()
    marker = 'migration_transport_source_v2'
    if get_setting(marker):
        return
    last_id = 0
    while True:
        rows = conn.execute('SELECT id,host,metadata FROM logs WHERE id>? ORDER BY id LIMIT 500', (last_id,)).fetchall()
        if not rows:
            break
        with conn:
            for row in rows:
                last_id = row['id']
                try:
                    metadata = json.loads(row['metadata'] or '{}')
                    address = str(ip_address(metadata['source_ip']))
                except (ValueError, TypeError, KeyError):
                    continue
                if row['host'] != address:
                    metadata.setdefault('reported_host', row['host'])
                    conn.execute('UPDATE logs SET host=?,metadata=? WHERE id=?', (address,json.dumps(metadata),row['id']))
    set_setting(marker, 'done')


def get_setting(key: str, default: Any = None) -> Any:
    """Retrieves a single setting from the in-memory cache (backed by SQLite) or returns default."""
    return _raw_settings_map().get(key, default)


def set_setting(key: str, value: Any) -> None:
    """Saves a setting value in the database and refreshes the cache."""
    conn = get_db_connection()
    with conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
    invalidate_settings_cache()


def get_all_settings() -> Dict[str, Any]:
    """Retrieves all settings from cache/SQLite, falling back to .env / config defaults."""
    db_settings = _raw_settings_map()

    # Helper for boolean conversion
    def as_bool(val, default_val):
        if val is None:
            return default_val
        return str(val).lower() in ("true", "1", "yes", "on")

    # Helper for int conversion
    def as_int(val, default_val):
        try:
            return int(val)
        except (ValueError, TypeError):
            return default_val

    telegram_token = db_settings.get("telegram_bot_token", config.TELEGRAM_BOT_TOKEN)
    telegram_chat = db_settings.get("telegram_chat_id", config.TELEGRAM_CHAT_ID)
    ntfy_topic = db_settings.get("ntfy_topic", config.NTFY_TOPIC)
    ntfy_server = db_settings.get("ntfy_server", config.NTFY_SERVER or "https://ntfy.sh")

    raw_rules = db_settings.get('alert_rules', '[]')
    with _settings_lock:
        cached_rules = _parsed_rules_cache.get(raw_rules)
    if cached_rules is not None:
        rules = [dict(r) for r in cached_rules]
    else:
        try:
            parsed_rules = json.loads(raw_rules)
            from custom_alerts import validate_rules
            rules = validate_rules(parsed_rules)
            with _settings_lock:
                if len(_parsed_rules_cache) > 32:
                    _parsed_rules_cache.clear()
                _parsed_rules_cache[raw_rules] = [dict(r) for r in rules]
        except (ValueError, TypeError):
            rules = []

    return {
        'alert_rules': rules,
        # Telegram
        "telegram_enabled": as_bool(db_settings.get("telegram_enabled"), bool(telegram_token and telegram_chat)),
        "telegram_bot_token": telegram_token or "",
        "telegram_chat_id": telegram_chat or "",
        # Ntfy
        "ntfy_enabled": as_bool(db_settings.get("ntfy_enabled"), bool(ntfy_topic)),
        "ntfy_topic": ntfy_topic or "",
        "ntfy_server": ntfy_server or "https://ntfy.sh",
        # Thresholds & Rules
        "alert_min_level": db_settings.get("alert_min_level", config.ALERT_MIN_LEVEL or "ERROR").upper(),
        "alert_threshold_count": as_int(db_settings.get("alert_threshold_count"), 1),
        "alert_threshold_window_minutes": as_int(db_settings.get("alert_threshold_window_minutes"), 5),
        "alert_throttle_seconds": as_int(db_settings.get("alert_throttle_seconds"), config.ALERT_THROTTLE_SECONDS or 30),
        "alert_ignore_hosts": db_settings.get("alert_ignore_hosts", ""),
        "dns_servers": db_settings.get("dns_servers", ""),
        "dns_search_domain": db_settings.get("dns_search_domain", ""),
        # Retention & Host Gatekeeper
        "retention_days": as_int(db_settings.get("retention_days"), 0),
        "discard_debug": as_bool(db_settings.get("discard_debug"), True),
        "require_host_approval": as_bool(db_settings.get("require_host_approval"), False),
        "max_database_mb": max(0, as_int(db_settings.get("max_database_mb"), 0)),
    }


def save_all_settings(settings: Dict[str, Any]) -> None:
    """Persists a dictionary of settings into the SQLite database."""
    if 'max_database_mb' in settings:
        value = settings['max_database_mb']
        if isinstance(value, bool) or not str(value).isdigit() or (int(value) != 0 and not 16 <= int(value) <= 1048576):
            raise ValueError('Datenbankgrenze: 0 (unbegrenzt) oder 16 bis 1048576 MB.')
    if 'dns_servers' in settings:
        from ipaddress import ip_address
        servers = [value.strip() for value in str(settings['dns_servers']).split(',') if value.strip()]
        if len(servers) > 3:
            raise ValueError('Höchstens drei DNS-Server als IP-Adressen eingeben.')
        try:
            settings['dns_servers'] = ', '.join(str(ip_address(value)) for value in servers)
        except ValueError:
            raise ValueError('DNS-Server müssen gültige IP-Adressen sein.') from None
    if 'dns_search_domain' in settings:
        from host_resolution import clean_hostname
        domain = str(settings['dns_search_domain']).strip().rstrip('.')
        if domain and not clean_hostname(domain):
            raise ValueError('Bitte eine gültige lokale DNS-Domain eingeben.')
        settings['dns_search_domain'] = domain
    conn = get_db_connection()
    with conn:
        for k, v in settings.items():
            if k == 'alert_rules':
                from custom_alerts import validate_rules
                rules = validate_rules(v)
                v = json.dumps(rules, ensure_ascii=False)
                if rules:
                    conn.execute('DELETE FROM rule_notifications WHERE rule_id NOT IN (' + ','.join('?' for _ in rules) + ')', [rule['id'] for rule in rules])
                else:
                    conn.execute('DELETE FROM rule_notifications')
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(k), str(v)),
            )
        if 'require_host_approval' in settings and str(settings['require_host_approval']).lower() in ('true', '1', 'yes', 'on'):
            approve_all_existing_hosts(conn)
    invalidate_settings_cache()
    if 'require_host_approval' in settings:
        invalidate_approval_cache()

    if {'dns_servers','dns_search_domain'} & settings.keys():
        from host_resolution import reset_dns_cache
        reset_dns_cache()


def count_logs_older_than(days: int) -> int:
    """Checks whether any logs older than the given number of days exist."""
    if days <= 0:
        return 0
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = get_db_connection()
    row = conn.execute(f"SELECT MIN(id) FROM logs WHERE {RECEIPT_SQL} >= julianday(?)", (cutoff,)).fetchone()
    cutoff_id = row[0] if row and row[0] is not None else None
    if cutoff_id is not None:
        return 1 if conn.execute(f"SELECT 1 FROM logs WHERE id < ? OR {RECEIPT_SQL} < julianday(?) LIMIT 1", (cutoff_id, cutoff)).fetchone() else 0
    return 1 if conn.execute("SELECT 1 FROM logs LIMIT 1").fetchone() else 0


def delete_logs_older_than(days: int, max_records: Optional[int] = None) -> int:
    """Deletes logs older than a given number of days. If days <= 0, does nothing."""
    if days <= 0:
        return 0
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    conn = get_db_connection()
    count = 0
    # Determine the earliest log ID within the retention window.
    # Any log with an earlier ID was inserted before the cutoff and is eligible for deletion,
    # which also cleanly removes legacy rows with unparseable timestamps.
    row = conn.execute(f"SELECT MIN(id) FROM logs WHERE {RECEIPT_SQL} >= julianday(?)", (cutoff,)).fetchone()
    cutoff_id = row[0] if row and row[0] is not None else None

    batch_size = 5000
    while True:
        limit = batch_size
        if max_records is not None:
            remaining = max_records - count
            if remaining <= 0:
                break
            limit = min(limit, remaining)

        with conn:
            if cutoff_id is not None:
                subquery = f"SELECT id FROM logs WHERE id < ? OR {RECEIPT_SQL} < julianday(?) LIMIT {limit}"
                deleted = conn.execute(f"DELETE FROM logs WHERE id IN ({subquery})", (cutoff_id, cutoff)).rowcount
            else:
                subquery = f"SELECT id FROM logs LIMIT {limit}"
                deleted = conn.execute(f"DELETE FROM logs WHERE id IN ({subquery})").rowcount

        count += deleted
        if deleted < limit:
            break

    with conn:
        conn.execute("DELETE FROM incidents WHERE julianday(last_seen) < julianday(?)", (cutoff,))
    if count:
        from metrics_cache import invalidate
        invalidate()
        try:
            conn.execute('PRAGMA incremental_vacuum(500)')
        except Exception:
            pass
        conn.execute('PRAGMA wal_checkpoint(PASSIVE)')
    return count


def insert_log(
    host: str,
    app: str,
    level: str,
    message: str,
    facility: Optional[str] = "user",
    raw: Optional[str] = None,
    timestamp: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    apply_ingestion_rules: bool = False,
    _batch: bool = False,
) -> Optional[Dict[str, Any]]:
    """Inserts a new log entry and returns the inserted record as a dict."""
    if not timestamp:
        timestamp = datetime.now(timezone.utc).isoformat()

    # Structured HTTP clients may place a complete CEF packet in message as well.
    if isinstance(message, str) and message.lstrip('\ufeff').startswith(('CEF:0|', 'CEF:1|')):
        from syslog_parser import parse_syslog_message
        parsed = parse_syslog_message(message, client_ip=host)
        if parsed.get('metadata'):
            raw = raw or parsed['raw']
            host, app, level, message = parsed['host'], parsed['app'], parsed['level'], parsed['message']
            metadata = dict(parsed['metadata'], **(metadata or {}))
    if metadata and metadata.get('source_ip'):
        from ipaddress import ip_address
        try:
            host = str(ip_address(metadata['source_ip']))
        except ValueError:
            pass
    if apply_ingestion_rules:
        from availability_policy import is_availability_notice
        if is_availability_notice(app, message, metadata):
            return None
        # Check host approval / blocklist gatekeeper for external IP senders
        if host not in ("127.0.0.1", "::1") and is_source_ip(host):
            approvals = _approval_map()
            host_state = approvals.get(host)
            if host_state == "rejected":
                return None
            require_approval = str(get_setting("require_host_approval", "false")).lower() in ("true", "1", "yes", "on")
            if require_approval and host_state != "approved":
                import time as _time
                now_ts = _time.time()
                touch_key = (str(config.DATABASE_PATH), host)
                last_touch = _pending_touch_ts.get(touch_key, 0.0)
                if host_state != "pending" or (now_ts - last_touch >= 15.0):
                    _pending_touch_ts[touch_key] = now_ts
                    if len(_pending_touch_ts) > 1024:
                        _pending_touch_ts.clear()
                    rep_host = str((metadata or {}).get("reported_host") or (metadata or {}).get("reporting_host") or "").strip()[:255]
                    sample_app = str(app or "syslog").strip()[:128]
                    sample_msg = "" if (app == "resource-monitor" and str(message).startswith(("HEARTBEAT", "METRICS "))) else str(message or "").strip()[:240]
                    conn = get_db_connection()
                    with (nullcontext() if _batch else conn):
                        conn.execute(
                            """
                            INSERT INTO host_approvals(host, status, reported_host, sample_app, sample_message, first_seen, last_seen, seen_count)
                            VALUES (?, 'pending', ?, ?, ?, ?, ?, 1)
                            ON CONFLICT(host) DO UPDATE SET
                                reported_host = CASE WHEN excluded.reported_host <> '' THEN excluded.reported_host ELSE host_approvals.reported_host END,
                                sample_app = CASE WHEN excluded.sample_message <> '' THEN excluded.sample_app ELSE host_approvals.sample_app END,
                                sample_message = CASE WHEN excluded.sample_message <> '' THEN excluded.sample_message ELSE host_approvals.sample_message END,
                                last_seen = excluded.last_seen,
                                seen_count = host_approvals.seen_count + 1
                            """,
                            (host, rep_host, sample_app, sample_msg, now_ts, now_ts),
                        )
                    if host_state != "pending":
                        invalidate_approval_cache()
                        from metrics_cache import invalidate as _inv_metrics
                        _inv_metrics()
                return None
    if apply_ingestion_rules and app == 'resource-monitor' and str(message).startswith('METRICS '):
        from resource_metrics import store
        conn = get_db_connection()
        with (nullcontext() if _batch else conn):
            store(conn, host, message)
        return None  # Samples are state, not log events or alert candidates.
    normalized_level = level.upper().strip()
    if apply_ingestion_rules:
        from message_severity import effective_level
        corrected_level = effective_level(normalized_level, message, metadata)
        if corrected_level != normalized_level:
            metadata = dict(metadata or {})
            metadata['transport_level'] = normalized_level
            metadata['severity_source'] = 'application_prefix'
            normalized_level = corrected_level
    if (apply_ingestion_rules and normalized_level == 'DEBUG'
            and str(get_setting('discard_debug', 'true')).lower() in ('true', '1', 'yes', 'on')):
        from ingestion_counters import discarded
        discarded('debug')
        return None
    clean_host = (host or "unknown").strip()
    clean_app = (app or "syslog").strip()
    clean_msg = (message or "").strip()

    conn = get_db_connection()
    if apply_ingestion_rules and clean_app != 'resource-monitor' and conn.execute(
            "SELECT 1 FROM log_quiet WHERE host=? AND app=? AND message=? AND action='discard'",
            (clean_host,clean_app,clean_msg)).fetchone():
        return None
    is_heartbeat = (clean_app == 'resource-monitor' and clean_msg == 'HEARTBEAT')
    if apply_ingestion_rules:
        from storage_policy import can_accept
        if not can_accept(conn, len((raw or clean_msg).encode('utf-8')) + len(clean_msg.encode('utf-8'))):
            if is_heartbeat:
                try:
                    import time as _time
                    with (nullcontext() if _batch else conn):
                        conn.execute(
                            "INSERT INTO monitored_hosts(host,last_seen,offline) VALUES(?,?,0) "
                            "ON CONFLICT(host) DO UPDATE SET last_seen=excluded.last_seen,offline=0",
                            (clean_host, _time.time()),
                        )
                except Exception:
                    pass
            from ingestion_counters import discarded
            discarded('storage')
            return None
    try:
        stored_raw = None if (not raw or raw == clean_msg) else raw
        received_iso = datetime.now(timezone.utc).isoformat()
        with (nullcontext() if _batch else conn):
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO logs (timestamp, host, app, level, facility, message, raw, metadata, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    clean_host,
                    clean_app,
                    normalized_level,
                    facility or "user",
                    clean_msg,
                    stored_raw,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    received_iso,
                ),
            )
            log_id = cursor.lastrowid
            from incidents import record
            record(conn, dict(host=clean_host,app=clean_app,level=normalized_level,message=clean_msg,
                              timestamp=timestamp,received_at=received_iso))
    except sqlite3.OperationalError as exc:
        if not _batch and apply_ingestion_rules and getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_FULL:
            from ingestion_counters import discarded
            discarded('storage')
            return None
        raise

    return {
        "id": log_id,
        "timestamp": timestamp,
        "host": clean_host,
        "display_host": clean_host if _batch else get_host_display_name(clean_host),
        "app": clean_app,
        "level": normalized_level,
        "facility": facility or "user",
        "message": clean_msg,
        "raw": raw or clean_msg,
        "metadata": metadata or {},
    }


def insert_logs(entries):
    """Commit a bounded batch before returning any successful records."""
    conn = get_db_connection()
    results = []
    try:
        with conn:
            for entry in entries:
                results.append(insert_log(**entry, _batch=True))
    except Exception:
        # The enclosing transaction rolled back. Retry independently so one bad
        # packet/full disk cannot lose other accepted entries or leak phantom IDs.
        retry = []
        for index, entry in enumerate(entries):
            if index < len(results) and results[index] is None:
                retry.append(None)  # Already rejected by ingestion policy.
                continue
            try:
                retry.append(insert_log(**entry))
            except Exception as exc:
                retry.append(exc)
        return retry
    # UI name lookups may wait on the metrics cache. Never do that while the
    # outer batch still owns SQLite's single writer lock, and never retry an
    # already committed batch if enrichment fails.
    try:
        aliases = get_host_aliases() if any(result is not None for result in results) else {}
        for result in results:
            if result is not None:
                result['display_host'] = aliases.get(result['host'], result['host'])
    except Exception:
        pass  # Stored records already have a safe source-IP display fallback.
    return results


def get_distinct_hosts(conn=None) -> List[str]:
    """Fast O(1) lookup via log_counters or Index Skip Scan fallback."""
    if conn is None:
        conn = get_db_connection()
    if get_setting("migration_log_counters_v1") == "done":
        rows = conn.execute("SELECT DISTINCT host FROM log_counters WHERE cnt > 0 ORDER BY host ASC").fetchall()
        return [r[0] for r in rows if r[0]]
    query = """
    WITH RECURSIVE distinct_hosts(host) AS (
        SELECT MIN(host) FROM logs WHERE host IS NOT NULL
        UNION ALL
        SELECT (SELECT MIN(host) FROM logs WHERE host > distinct_hosts.host AND host IS NOT NULL)
        FROM distinct_hosts WHERE distinct_hosts.host IS NOT NULL
    )
    SELECT host FROM distinct_hosts WHERE host IS NOT NULL ORDER BY host ASC
    """
    try:
        return [r[0] for r in conn.execute(query).fetchall() if r[0]]
    except Exception:
        return [r[0] for r in conn.execute("SELECT DISTINCT host FROM logs ORDER BY host ASC").fetchall() if r[0]]


def get_distinct_apps(conn=None) -> List[str]:
    """Fast Index Skip Scan using recursive CTE on idx_logs_app."""
    if conn is None:
        conn = get_db_connection()
    query = """
    WITH RECURSIVE distinct_apps(app) AS (
        SELECT MIN(app) FROM logs WHERE app IS NOT NULL
        UNION ALL
        SELECT (SELECT MIN(app) FROM logs WHERE app > distinct_apps.app AND app IS NOT NULL)
        FROM distinct_apps WHERE distinct_apps.app IS NOT NULL
    )
    SELECT app FROM distinct_apps WHERE app IS NOT NULL ORDER BY app ASC
    """
    try:
        return [r[0] for r in conn.execute(query).fetchall() if r[0]]
    except Exception:
        return [r[0] for r in conn.execute("SELECT DISTINCT app FROM logs ORDER BY app ASC").fetchall() if r[0]]


def get_distinct_levels(conn=None) -> List[str]:
    """Fast O(K log N) Index Skip Scan on idx_logs_level unioned with standard RFC severities."""
    standard = {'ALERT', 'CRITICAL', 'DEBUG', 'EMERGENCY', 'ERROR', 'INFO', 'NOTICE', 'WARN', 'WARNING'}
    def _collect() -> List[str]:
        c = get_db_connection()
        query = """
        WITH RECURSIVE distinct_levels(lvl) AS (
            SELECT MIN(level) FROM logs WHERE level IS NOT NULL
            UNION ALL
            SELECT (SELECT MIN(level) FROM logs WHERE level > distinct_levels.lvl AND level IS NOT NULL)
            FROM distinct_levels WHERE distinct_levels.lvl IS NOT NULL
        )
        SELECT lvl FROM distinct_levels WHERE lvl IS NOT NULL ORDER BY lvl ASC
        """
        try:
            found = {r[0] for r in c.execute(query).fetchall() if r[0]}
            return sorted(standard | found)
        except Exception:
            return sorted(standard)
    from metrics_cache import snapshot
    return sorted(standard | set(snapshot('distinct_levels', 60, _collect)))


def get_total_logs_count_fast(conn=None) -> int:
    """Instant O(1) row count from log_counters (avoiding 10M-row index scans)."""
    if conn is None:
        conn = get_db_connection()
    if get_setting("migration_log_counters_v1") == "done":
        row = conn.execute("SELECT COALESCE(SUM(cnt), 0) FROM log_counters").fetchone()
        return int(row[0] or 0) if row else 0
    from metrics_cache import snapshot
    def _compute():
        row = conn.execute("SELECT COUNT(*) FROM logs").fetchone()
        return row[0] if row else 0
    return snapshot('total_logs_count', 60, _compute)


def _build_log_filter_conditions(
    level: Optional[str] = None,
    host: Optional[str] = None,
    app: Optional[str] = None,
    search: Optional[str] = None,
    hours: Optional[int] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    exclude_hosts: Optional[List[str]] = None,
    warning_only: bool = False,
    exclude_levels: Optional[List[str]] = None,
) -> Tuple[List[str], List[Any]]:
    conditions: List[str] = []
    params: List[Any] = []

    if warning_only:
        conditions.append("level IN ('WARN', 'WARNING', 'ERROR', 'CRITICAL', 'ALERT', 'EMERGENCY')")

    if level and level.strip() and level.upper() != "ALL":
        lvl = level.strip().upper()
        if lvl == "ERROR_CRITICAL":
            conditions.append("level IN ('ERROR', 'CRITICAL', 'EMERGENCY', 'ALERT')")
        elif lvl == "CRITICAL_ALL":
            conditions.append("level IN ('CRITICAL', 'EMERGENCY', 'ALERT')")
        elif lvl in ("WARN", "WARNING"):
            conditions.append("level IN ('WARN', 'WARNING')")
        else:
            conditions.append("level = ?")
            params.append(lvl)

    if host and host.strip() and host.upper() != "ALL":
        conditions.append("host = ?")
        params.append(host.strip())

    excluded = list(dict.fromkeys(item.strip() for item in (exclude_hosts or []) if item.strip()))
    if excluded:
        conditions.append('host NOT IN (' + ','.join('?' for _ in excluded) + ')')
        params.extend(excluded)

    if exclude_levels:
        raw_excluded = [item.strip().upper() for item in exclude_levels if item and item.strip()]
        expanded_levels = set()
        for elvl in raw_excluded:
            if elvl in ('WARN', 'WARNING'):
                expanded_levels.update(['WARN', 'WARNING'])
            elif elvl in ('CRITICAL', 'CRITICAL_ALL'):
                expanded_levels.update(['CRITICAL', 'ALERT', 'EMERGENCY'])
            elif elvl == 'ERROR_CRITICAL':
                expanded_levels.update(['ERROR', 'CRITICAL', 'ALERT', 'EMERGENCY'])
            elif elvl in ('ALERT', 'EMERGENCY'):
                expanded_levels.add(elvl)
            else:
                expanded_levels.add(elvl)
        if expanded_levels:
            sorted_excluded_lvls = sorted(expanded_levels)
            conditions.append('level NOT IN (' + ','.join('?' for _ in sorted_excluded_lvls) + ')')
            params.extend(sorted_excluded_lvls)

    if app and app.strip() and app.upper() != "ALL":
        conditions.append("app = ?")
        params.append(app.strip())

    if search and search.strip():
        raw_search = search.strip()
        search_term = f"%{raw_search}%"
        matching_alias_hosts = [h for h, alias in get_host_aliases().items() if raw_search.casefold() in str(alias).casefold()]
        if matching_alias_hosts:
            placeholders = ','.join('?' for _ in matching_alias_hosts)
            conditions.append(f"(message LIKE ? OR host LIKE ? OR app LIKE ? OR host IN ({placeholders}))")
            params.extend([search_term, search_term, search_term, *matching_alias_hosts])
        else:
            conditions.append("(message LIKE ? OR host LIKE ? OR app LIKE ?)")
            params.extend([search_term, search_term, search_term])

    if since and since.strip():
        conditions.append(f"{RECEIPT_SQL} >= julianday(?)")
        params.append(since.strip())
    if until and until.strip():
        conditions.append(f"{RECEIPT_SQL} <= julianday(?)")
        params.append(until.strip())
    if hours is not None and not (since and since.strip()) and not (until and until.strip()):
        conditions.append(f"{RECEIPT_SQL} >= julianday('now', ?)")
        params.append(f'-{int(hours)} hours')

    return conditions, params


def _resolve_receipt_id_bounds(
    conn: sqlite3.Connection,
    since: Optional[str] = None,
    until: Optional[str] = None,
    hours: Optional[int] = None,
) -> Tuple[Optional[int], Optional[int], bool]:
    """Resolves exact [min_id, max_id] bounds from covering index idx_logs_receipt_time without heap reads."""
    time_conds: List[str] = []
    time_params: List[Any] = []
    if since and since.strip():
        time_conds.append(f"{RECEIPT_SQL} >= julianday(?)")
        time_params.append(since.strip())
    if until and until.strip():
        time_conds.append(f"{RECEIPT_SQL} <= julianday(?)")
        time_params.append(until.strip())
    if hours is not None and not (since and since.strip()) and not (until and until.strip()):
        time_conds.append(f"{RECEIPT_SQL} >= julianday('now', ?)")
        time_params.append(f"-{int(hours)} hours")
    if not time_conds:
        return None, None, False
    row = conn.execute(
        f"SELECT MIN(id), MAX(id) FROM logs WHERE {' AND '.join(time_conds)}",
        time_params,
    ).fetchone()
    if not row or row[0] is None or row[1] is None:
        return None, None, True
    return int(row[0]), int(row[1]), False


def _expand_level_filter(level: Optional[str], warning_only: bool) -> Optional[List[str]]:
    levels: Optional[set] = None
    if warning_only:
        levels = {'WARN', 'WARNING', 'ERROR', 'CRITICAL', 'ALERT', 'EMERGENCY'}
    if level and level.strip() and level.upper() != "ALL":
        lvl = level.strip().upper()
        if lvl == "ERROR_CRITICAL":
            picked = {'ERROR', 'CRITICAL', 'EMERGENCY', 'ALERT'}
        elif lvl == "CRITICAL_ALL":
            picked = {'CRITICAL', 'EMERGENCY', 'ALERT'}
        elif lvl in ("WARN", "WARNING"):
            picked = {'WARN', 'WARNING'}
        else:
            picked = {lvl}
        levels = picked if levels is None else (levels & picked)
    return sorted(levels) if levels is not None else None


def _expand_excluded_levels(exclude_levels: Optional[List[str]]) -> set:
    expanded: set = set()
    if not exclude_levels:
        return expanded
    for raw in exclude_levels:
        if not raw or not raw.strip():
            continue
        elvl = raw.strip().upper()
        if elvl in ('WARN', 'WARNING'):
            expanded.update(['WARN', 'WARNING'])
        elif elvl in ('CRITICAL', 'CRITICAL_ALL'):
            expanded.update(['CRITICAL', 'ALERT', 'EMERGENCY'])
        elif elvl == 'ERROR_CRITICAL':
            expanded.update(['ERROR', 'CRITICAL', 'ALERT', 'EMERGENCY'])
        else:
            expanded.add(elvl)
    return expanded


def _covering_log_query(
    conn: sqlite3.Connection,
    *,
    effective_levels: Optional[List[str]],
    single_host: Optional[str],
    single_app: Optional[str],
    excluded_hosts: List[str],
    min_id: Optional[int],
    max_id: Optional[int],
    time_conds: List[str],
    time_params: List[Any],
    direction: str,
    offset: int,
    per_page: int,
    count_cap: int,
) -> Optional[Tuple[List[sqlite3.Row], int]]:
    """
    Two-phase 100% covering-index filter & count resolver.
    Scans only compact (level, id), (host, id), (app, id) B-trees with ZERO heap reads,
    then fetches only the <= per_page winning rows by primary key.
    """
    if effective_levels is not None and not effective_levels:
        return [], 0
    if single_host and single_host in excluded_hosts:
        return [], 0

    bound_sql_parts: List[str] = []
    bound_params: List[Any] = []
    if min_id is not None:
        bound_sql_parts.append("base.id >= ?")
        bound_params.append(min_id)
    if max_id is not None:
        bound_sql_parts.append("base.id <= ?")
        bound_params.append(max_id)
    bound_clause = (" AND " + " AND ".join(bound_sql_parts)) if bound_sql_parts else ""

    # Probe active equality indexes (up to 1,001 index entries, 0 heap reads) to pick the narrowest driver
    candidates: Dict[str, int] = {}
    probe_limit = 1001
    if single_host:
        c = conn.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM logs AS base INDEXED BY idx_logs_host WHERE base.host = ?{bound_clause} LIMIT {probe_limit})",
            [single_host, *bound_params],
        ).fetchone()[0]
        if c == 0:
            return [], 0
        candidates['host'] = int(c)
    if single_app:
        c = conn.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM logs AS base INDEXED BY idx_logs_app WHERE base.app = ?{bound_clause} LIMIT {probe_limit})",
            [single_app, *bound_params],
        ).fetchone()[0]
        if c == 0:
            return [], 0
        candidates['app'] = int(c)
    if effective_levels is not None:
        lvl_sum = 0
        for lv in effective_levels:
            rem = probe_limit - lvl_sum
            if rem <= 0:
                break
            c = conn.execute(
                f"SELECT COUNT(*) FROM (SELECT 1 FROM logs AS base INDEXED BY idx_logs_level WHERE base.level = ?{bound_clause} LIMIT {rem})",
                [lv, *bound_params],
            ).fetchone()[0]
            lvl_sum += int(c)
        if lvl_sum == 0:
            return [], 0
        candidates['level'] = lvl_sum

    driver = min(candidates, key=candidates.get) if candidates else 'pk'

    def _extra_covering_filters(skip_driver: str) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        p: List[Any] = []
        if skip_driver != 'host':
            if single_host:
                clauses.append("EXISTS (SELECT 1 FROM logs AS fh INDEXED BY idx_logs_host WHERE fh.host = ? AND fh.id = base.id)")
                p.append(single_host)
            elif excluded_hosts:
                ph = ",".join("?" for _ in excluded_hosts)
                clauses.append(f"NOT EXISTS (SELECT 1 FROM logs AS xh INDEXED BY idx_logs_host WHERE xh.host IN ({ph}) AND xh.id = base.id)")
                p.extend(excluded_hosts)
        if skip_driver != 'app' and single_app:
            clauses.append("EXISTS (SELECT 1 FROM logs AS fa INDEXED BY idx_logs_app WHERE fa.app = ? AND fa.id = base.id)")
            p.append(single_app)
        if skip_driver != 'level' and effective_levels is not None:
            ph = ",".join("?" for _ in effective_levels)
            clauses.append(f"EXISTS (SELECT 1 FROM logs AS fl INDEXED BY idx_logs_level WHERE fl.level IN ({ph}) AND fl.id = base.id)")
            p.extend(effective_levels)
        return ((" AND " + " AND ".join(clauses)) if clauses else ""), p

    extra_sql, extra_params = _extra_covering_filters(driver)
    # Over-fetch by a small margin so exact receipt-time checks (if out-of-order rows exist) and quick exact counts succeed in 1 pass
    slack = 32 if time_conds else 1
    fetch_limit = offset + per_page + slack

    if driver == 'host':
        id_sql = f"SELECT base.id FROM logs AS base INDEXED BY idx_logs_host WHERE base.host = ?{bound_clause}{extra_sql} ORDER BY base.id {direction} LIMIT ?"
        phase1_ids = [r[0] for r in conn.execute(id_sql, [single_host, *bound_params, *extra_params, fetch_limit]).fetchall()]
    elif driver == 'app':
        id_sql = f"SELECT base.id FROM logs AS base INDEXED BY idx_logs_app WHERE base.app = ?{bound_clause}{extra_sql} ORDER BY base.id {direction} LIMIT ?"
        phase1_ids = [r[0] for r in conn.execute(id_sql, [single_app, *bound_params, *extra_params, fetch_limit]).fetchall()]
    elif driver == 'level':
        assert effective_levels is not None
        if len(effective_levels) == 1:
            id_sql = f"SELECT base.id FROM logs AS base INDEXED BY idx_logs_level WHERE base.level = ?{bound_clause}{extra_sql} ORDER BY base.id {direction} LIMIT ?"
            phase1_ids = [r[0] for r in conn.execute(id_sql, [effective_levels[0], *bound_params, *extra_params, fetch_limit]).fetchall()]
        else:
            merged_ids: List[int] = []
            id_sql = f"SELECT base.id FROM logs AS base INDEXED BY idx_logs_level WHERE base.level = ?{bound_clause}{extra_sql} ORDER BY base.id {direction} LIMIT ?"
            for lv in effective_levels:
                merged_ids.extend(r[0] for r in conn.execute(id_sql, [lv, *bound_params, *extra_params, fetch_limit]).fetchall())
            merged_ids.sort(reverse=(direction == 'DESC'))
            phase1_ids = merged_ids[:fetch_limit]
    else:
        # Only exclude_hosts (+ optional id bounds)
        where_pk = "1=1" + bound_clause + extra_sql
        id_sql = f"SELECT base.id FROM logs AS base WHERE {where_pk} ORDER BY base.id {direction} LIMIT ?"
        phase1_ids = [r[0] for r in conn.execute(id_sql, [*bound_params, *extra_params, fetch_limit]).fetchall()]

    exhausted_all_matches = len(phase1_ids) < fetch_limit
    if not phase1_ids:
        return [], 0

    # Phase 2: Fetch full payload ONLY for the candidate IDs (at most offset + per_page + slack rows)
    candidate_slice = phase1_ids if time_conds else phase1_ids[offset:offset + per_page]
    if not candidate_slice:
        rows = []
    else:
        id_ph = ",".join("?" for _ in candidate_slice)
        time_extra = (" AND " + " AND ".join(time_conds)) if time_conds else ""
        heap_sql = f"""
            SELECT id, timestamp, host, app, level, facility, message, COALESCE(raw, message) AS raw, metadata
            FROM logs
            WHERE id IN ({id_ph}){time_extra}
            ORDER BY id {direction}
        """
        fetched_rows = conn.execute(heap_sql, [*candidate_slice, *time_params]).fetchall()
        if time_conds and not exhausted_all_matches and len(fetched_rows) < offset + per_page:
            # Extremely rare out-of-order received_at edge case: fall back to standard full query
            return None
        rows = fetched_rows[offset:offset + per_page] if time_conds else fetched_rows

    if exhausted_all_matches:
        if time_conds:
            exact_total = len(fetched_rows) if candidate_slice else 0
        else:
            exact_total = len(phase1_ids)
        return rows, exact_total

    # Phase 3: 100% covering-index bounded total count (0 heap reads, cached 30s)
    has_non_host_filters = bool(effective_levels is not None or single_app or min_id is not None or max_id is not None or time_conds)
    if not has_non_host_filters and get_setting("migration_log_counters_v1") == "done":
        if single_host:
            r = conn.execute("SELECT COALESCE(SUM(cnt), 0) FROM log_counters WHERE host = ?", (single_host,)).fetchone()
            return rows, int(r[0] or 0) if r else 0
        if excluded_hosts:
            ph = ",".join("?" for _ in excluded_hosts)
            r = conn.execute(f"SELECT COALESCE(SUM(cnt), 0) FROM log_counters WHERE host NOT IN ({ph})", excluded_hosts).fetchone()
            return rows, int(r[0] or 0) if r else 0

    cache_key = f"cov_cnt:{driver}:{effective_levels}:{single_host}:{single_app}:{tuple(excluded_hosts)}:{min_id}:{max_id}"
    from metrics_cache import snapshot

    def _covering_count() -> int:
        steps = 0
        def _guard():
            nonlocal steps
            steps += 1
            return 1 if steps > 4 else 0
        conn.set_progress_handler(_guard, 20000)
        try:
            cap_plus = count_cap + 1
            if driver == 'host':
                q = f"SELECT COUNT(*) FROM (SELECT 1 FROM logs AS base INDEXED BY idx_logs_host WHERE base.host = ?{bound_clause}{extra_sql} LIMIT ?)"
                return int(conn.execute(q, [single_host, *bound_params, *extra_params, cap_plus]).fetchone()[0])
            if driver == 'app':
                q = f"SELECT COUNT(*) FROM (SELECT 1 FROM logs AS base INDEXED BY idx_logs_app WHERE base.app = ?{bound_clause}{extra_sql} LIMIT ?)"
                return int(conn.execute(q, [single_app, *bound_params, *extra_params, cap_plus]).fetchone()[0])
            if driver == 'level':
                assert effective_levels is not None
                running = 0
                q = f"SELECT COUNT(*) FROM (SELECT 1 FROM logs AS base INDEXED BY idx_logs_level WHERE base.level = ?{bound_clause}{extra_sql} LIMIT ?)"
                for lv in effective_levels:
                    rem = cap_plus - running
                    if rem <= 0:
                        break
                    running += int(conn.execute(q, [lv, *bound_params, *extra_params, rem]).fetchone()[0])
                return running
            q = f"SELECT COUNT(*) FROM (SELECT 1 FROM logs AS base WHERE 1=1{bound_clause}{extra_sql} LIMIT ?)"
            return int(conn.execute(q, [*bound_params, *extra_params, cap_plus]).fetchone()[0])
        except sqlite3.OperationalError:
            return count_cap + 1
        finally:
            conn.set_progress_handler(None, 0)

    return rows, snapshot(cache_key, 30, _covering_count)


def get_logs(
    page: int = 1,
    per_page: int = 50,
    level: Optional[str] = None,
    host: Optional[str] = None,
    app: Optional[str] = None,
    search: Optional[str] = None,
    hours: Optional[int] = None,
    sort_by: str = "timestamp",
    sort_order: str = "desc",
    exclude_hosts: Optional[List[str]] = None,
    warning_only: bool = False,
    exclude_levels: Optional[List[str]] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Retrieves filtered logs with pagination.
    Returns (records, total_matching_records).
    """
    conn = get_db_connection()
    sort_columns = {
        'received': 'id',  # Indexed insertion order, independent of device clocks.
        'timestamp': 'COALESCE(julianday(timestamp), julianday(received_at))',
        'level': "CASE level WHEN 'DEBUG' THEN 0 WHEN 'INFO' THEN 1 WHEN 'NOTICE' THEN 2 WHEN 'WARN' THEN 3 WHEN 'WARNING' THEN 3 WHEN 'ERROR' THEN 4 WHEN 'CRITICAL' THEN 5 WHEN 'ALERT' THEN 6 WHEN 'EMERGENCY' THEN 7 ELSE -1 END",
        'host': 'COALESCE((SELECT name FROM host_aliases WHERE host_aliases.host=logs.host),host) COLLATE NOCASE',
        'app': 'app COLLATE NOCASE',
        'message': 'message COLLATE NOCASE',
    }
    if sort_by not in sort_columns or sort_order not in ('asc', 'desc'):
        raise ValueError('Unsupported log sorting')

    min_id, max_id, window_empty = _resolve_receipt_id_bounds(conn, since=since, until=until, hours=hours)
    if window_empty:
        return [], 0

    direction = sort_order.upper()
    offset = max(0, (page - 1) * per_page)
    count_cap = 10000
    has_search = bool(search and search.strip())
    single_host = host.strip() if (host and host.strip() and host.upper() != "ALL") else None
    single_app = app.strip() if (app and app.strip() and app.upper() != "ALL") else None
    excluded_clean = list(dict.fromkeys(item.strip() for item in (exclude_hosts or []) if item and item.strip()))
    excluded_lvl_set = _expand_excluded_levels(exclude_levels)
    target_levels = _expand_level_filter(level, warning_only)

    effective_levels: Optional[List[str]]
    if target_levels is not None:
        effective_levels = [lv for lv in target_levels if lv not in excluded_lvl_set]
    elif excluded_lvl_set:
        effective_levels = [lv for lv in get_distinct_levels(conn) if lv not in excluded_lvl_set]
    else:
        effective_levels = None

    has_any_structured = bool(
        effective_levels is not None or single_host or single_app or excluded_clean or min_id is not None or max_id is not None
    )

    # Fast 100% covering-index path for all structured filter combinations in receipt order
    if sort_by == 'received' and not has_search and has_any_structured and offset + per_page <= 10000:
        time_conds, time_params = _build_log_filter_conditions(hours=hours, since=since, until=until)
        fast_res = _covering_log_query(
            conn,
            effective_levels=effective_levels,
            single_host=single_host,
            single_app=single_app,
            excluded_hosts=excluded_clean,
            min_id=min_id,
            max_id=max_id,
            time_conds=time_conds,
            time_params=time_params,
            direction=direction,
            offset=offset,
            per_page=per_page,
            count_cap=count_cap,
        )
        if fast_res is not None:
            fast_rows, fast_total = fast_res
            logs = [dict(row) for row in fast_rows]
            aliases = get_host_aliases()
            for log in logs:
                log["display_host"] = aliases.get(log["host"], log["host"])
                try:
                    log['metadata'] = json.loads(log['metadata'])
                except (ValueError, TypeError):
                    log['metadata'] = {}
            return logs, fast_total

    conditions, params = _build_log_filter_conditions(
        level=level,
        host=host,
        app=app,
        search=search,
        hours=hours,
        since=since,
        until=until,
        exclude_hosts=exclude_hosts,
        warning_only=warning_only,
        exclude_levels=exclude_levels,
    )
    if min_id is not None:
        conditions.insert(0, "id >= ?")
        params.insert(0, min_id)
    if max_id is not None:
        conditions.insert(1 if min_id is not None else 0, "id <= ?")
        params.insert(1 if min_id is not None else 0, max_id)

    where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    order_expression = sort_columns[sort_by]

    # Progressive hot-tail windowing for fulltext search across "Gesamter Zeitraum" on large databases:
    # avoids scanning 15 GB of cold history when the newest 250k rows already contain >= offset + per_page matches.
    rows = None
    if has_search and sort_by == 'received' and direction == 'DESC' and min_id is None and offset + per_page <= 500:
        max_row = conn.execute("SELECT MAX(id) FROM logs").fetchone()
        table_max_id = int(max_row[0]) if max_row and max_row[0] is not None else 0
        if table_max_id > 300_000:
            hot_floor = table_max_id - 250_000
            hot_where = f"WHERE id >= ? AND " + " AND ".join(conditions) if conditions else "WHERE id >= ?"
            hot_sql = f"""
                SELECT id, timestamp, host, app, level, facility, message, COALESCE(raw, message) AS raw, metadata
                FROM logs
                {hot_where}
                ORDER BY id DESC
                LIMIT ?
            """
            hot_rows = conn.execute(hot_sql, [hot_floor, *params, offset + per_page]).fetchall()
            if len(hot_rows) >= offset + per_page:
                rows = hot_rows[offset:offset + per_page]

    if rows is None:
        data_sql = f"""
            SELECT id, timestamp, host, app, level, facility, message, COALESCE(raw, message) AS raw, metadata
            FROM logs
            {where_clause}
            ORDER BY {order_expression} {direction}, id {direction}
            LIMIT ? OFFSET ?
        """
        cursor = conn.cursor()
        cursor.execute(data_sql, params + [per_page, offset])
        rows = cursor.fetchall()

    logs = [dict(row) for row in rows]
    aliases = get_host_aliases()
    for log in logs:
        log["display_host"] = aliases.get(log["host"], log["host"])
        try:
            log['metadata'] = json.loads(log['metadata'])
        except (ValueError, TypeError):
            log['metadata'] = {}

    # 2. Fast bounded total count determination (never builds a multi-million-row TEMP B-TREE)
    has_other_filters = bool(
        warning_only
        or (level and level.strip() and level.upper() != "ALL")
        or single_app
        or has_search
        or excluded_lvl_set
        or min_id is not None
        or max_id is not None
    )
    if not where_clause:
        total_count = get_total_logs_count_fast(conn)
    elif page == 1 and len(logs) < per_page:
        total_count = len(logs)
    elif not has_other_filters and get_setting("migration_log_counters_v1") == "done":
        if single_host and single_host not in excluded_clean:
            row = conn.execute("SELECT COALESCE(SUM(cnt), 0) FROM log_counters WHERE host = ?", (single_host,)).fetchone()
            total_count = int(row[0] or 0) if row else 0
        elif single_host:
            total_count = 0
        elif excluded_clean:
            ph = ",".join("?" for _ in excluded_clean)
            row = conn.execute(f"SELECT COALESCE(SUM(cnt), 0) FROM log_counters WHERE host NOT IN ({ph})", excluded_clean).fetchone()
            total_count = int(row[0] or 0) if row else 0
        else:
            total_count = get_total_logs_count_fast(conn)
    else:
        cache_key = f"count:{where_clause}:{tuple(params)}"
        from metrics_cache import snapshot

        def _bounded_count() -> int:
            # Never add ORDER BY inside COUNT(*) subquery: with IN (...) it forces a full-table TEMP B-TREE sort!
            count_sql = f"SELECT COUNT(*) FROM (SELECT 1 FROM logs {where_clause} LIMIT {count_cap + 1})"
            steps = 0
            def _guard():
                nonlocal steps
                steps += 1
                return 1 if steps > 3 else 0
            conn.set_progress_handler(_guard, 20000)
            try:
                return conn.execute(count_sql, params).fetchone()[0]
            except sqlite3.OperationalError:
                return count_cap + 1
            finally:
                conn.set_progress_handler(None, 0)

        total_count = snapshot(cache_key, 30, _bounded_count)

    return logs, total_count


def get_log_histogram(
    level: Optional[str] = None,
    host: Optional[str] = None,
    app: Optional[str] = None,
    search: Optional[str] = None,
    exclude_hosts: Optional[List[str]] = None,
    exclude_levels: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Returns 24 hourly log volume buckets by severity over the last 24 hours."""
    from datetime import datetime, timezone, timedelta
    conn = get_db_connection()
    now_dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    start_dt = now_dt - timedelta(hours=24)

    buckets = []
    bucket_map = {}
    for idx in range(24):
        b_start = start_dt + timedelta(hours=idx)
        b_end = b_start + timedelta(hours=1)
        entry = {
            "bucket": idx,
            "start": b_start.isoformat(),
            "end": b_end.isoformat(),
            "info": 0,
            "warn": 0,
            "error": 0,
            "critical": 0,
            "total": 0,
        }
        buckets.append(entry)
        bucket_map[idx] = entry

    min_24h_id, max_24h_id, empty_24h = _resolve_receipt_id_bounds(conn, since=start_dt.isoformat())
    if empty_24h or min_24h_id is None:
        return buckets

    single_host = host.strip() if (host and host.strip() and host.upper() != "ALL") else None
    single_app = app.strip() if (app and app.strip() and app.upper() != "ALL") else None
    has_search = bool(search and search.strip())
    ex_hosts_clean = list(dict.fromkeys(h.strip() for h in (exclude_hosts or []) if h and h.strip()))

    from metrics_cache import snapshot as _hist_snapshot
    hist_cache_key = (
        f"hist:{start_dt.isoformat()}:{min_24h_id}:{max_24h_id}:"
        f"{(level or 'ALL').strip().upper()}:{single_host}:{single_app}:"
        f"{(search or '').strip()}:{tuple(ex_hosts_clean)}:{tuple(sorted(_expand_excluded_levels(exclude_levels)))}"
    )

    def _compute_histogram() -> List[Dict[str, Any]]:
        return _compute_histogram_uncached(
            conn=conn,
            start_dt=start_dt,
            buckets=buckets,
            bucket_map=bucket_map,
            min_24h_id=min_24h_id,
            max_24h_id=max_24h_id,
            level=level,
            single_host=single_host,
            single_app=single_app,
            has_search=has_search,
            search=search,
            ex_hosts_clean=ex_hosts_clean,
            exclude_hosts=exclude_hosts,
            exclude_levels=exclude_levels,
        )

    return _hist_snapshot(hist_cache_key, 20, _compute_histogram)


def _compute_histogram_uncached(
    *,
    conn: sqlite3.Connection,
    start_dt: Any,
    buckets: List[Dict[str, Any]],
    bucket_map: Dict[int, Dict[str, Any]],
    min_24h_id: int,
    max_24h_id: Optional[int],
    level: Optional[str],
    single_host: Optional[str],
    single_app: Optional[str],
    has_search: bool,
    search: Optional[str],
    ex_hosts_clean: List[str],
    exclude_hosts: Optional[List[str]],
    exclude_levels: Optional[List[str]],
) -> List[Dict[str, Any]]:
    from datetime import timedelta
    # Ultra-fast zero-heap covering-index path for ALL structured combinations (including host, app, exclude_hosts, exclude_levels!)
    if not has_search:
        if single_host and single_host in ex_hosts_clean:
            return buckets
        allowed_levels = _expand_level_filter(level, False)
        excluded_set = _expand_excluded_levels(exclude_levels)

        # Resolve hourly rowid boundaries via 25 instant seeks on covering index idx_logs_receipt_time
        bounds: List[Optional[int]] = []
        for idx in range(25):
            t_iso = (start_dt + timedelta(hours=idx)).isoformat()
            r = conn.execute(f"SELECT MIN(id) FROM logs WHERE {RECEIPT_SQL} >= julianday(?)", (t_iso,)).fetchone()
            bounds.append(int(r[0]) if r and r[0] is not None else None)

        max_plus_one = int(max_24h_id) + 1
        nxt = max_plus_one
        resolved_bounds = [max_plus_one] * 25
        for idx in range(24, -1, -1):
            if bounds[idx] is not None and bounds[idx] < nxt:
                nxt = bounds[idx]
            resolved_bounds[idx] = nxt

        level_groups = {
            "critical": ["CRITICAL", "ALERT", "EMERGENCY"],
            "error": ["ERROR"],
            "warn": ["WARN", "WARNING"],
            "info": ["INFO", "NOTICE", "DEBUG"],
        }

        def _count_host_level_range(target_h: str, lv: str, lo_id: int, hi_id: int, app_filter: Optional[str] = None) -> int:
            if app_filter:
                q = """
                    SELECT COUNT(*) FROM logs AS h INDEXED BY idx_logs_host
                    WHERE h.host = ? AND h.id >= ? AND h.id < ?
                      AND EXISTS (SELECT 1 FROM logs AS l INDEXED BY idx_logs_level WHERE l.level = ? AND l.id = h.id)
                      AND EXISTS (SELECT 1 FROM logs AS a INDEXED BY idx_logs_app WHERE a.app = ? AND a.id = h.id)
                """
                return int(conn.execute(q, (target_h, lo_id, hi_id, lv, app_filter)).fetchone()[0])
            q = """
                SELECT COUNT(*) FROM logs AS h INDEXED BY idx_logs_host
                WHERE h.host = ? AND h.id >= ? AND h.id < ?
                  AND EXISTS (SELECT 1 FROM logs AS l INDEXED BY idx_logs_level WHERE l.level = ? AND l.id = h.id)
            """
            return int(conn.execute(q, (target_h, lo_id, hi_id, lv)).fetchone()[0])

        # Only consider excluded hosts that actually logged at least once in the last 24h (0.02 ms covering check per host)
        active_ex_hosts: List[str] = []
        if not single_host and ex_hosts_clean:
            lo_all, hi_all = resolved_bounds[0], resolved_bounds[24]
            if lo_all < hi_all:
                for eh in ex_hosts_clean:
                    hit = conn.execute(
                        "SELECT 1 FROM logs INDEXED BY idx_logs_host WHERE host = ? AND id >= ? AND id < ? LIMIT 1",
                        (eh, lo_all, hi_all),
                    ).fetchone()
                    if hit is not None:
                        active_ex_hosts.append(eh)

        count_heartbeats = "INFO" not in excluded_set and (allowed_levels is None or "INFO" in allowed_levels)
        for idx in range(24):
            lo, hi = resolved_bounds[idx], resolved_bounds[idx + 1]
            if lo >= hi:
                continue
            target = bucket_map[idx]

            # 100% covering-index heartbeat count (app='resource-monitor' at level='INFO' in logs are exclusively HEARTBEATs)
            hb_approx = 0
            if count_heartbeats and (not single_app or single_app == 'resource-monitor'):
                if single_host:
                    hb_approx = _count_host_level_range(single_host, 'INFO', lo, hi, 'resource-monitor')
                else:
                    hb_approx = int(conn.execute(
                        """
                        SELECT COUNT(*) FROM logs AS a INDEXED BY idx_logs_app
                        WHERE a.app = 'resource-monitor' AND a.id >= ? AND a.id < ?
                          AND EXISTS (SELECT 1 FROM logs AS l INDEXED BY idx_logs_level WHERE l.level = 'INFO' AND l.id = a.id)
                        """,
                        (lo, hi),
                    ).fetchone()[0])
                    for eh in active_ex_hosts:
                        hb_approx -= _count_host_level_range(eh, 'INFO', lo, hi, 'resource-monitor')
                    hb_approx = max(0, hb_approx)

            for grp_key, lvls in level_groups.items():
                grp_sum = 0
                for lv in lvls:
                    if lv in excluded_set:
                        continue
                    if allowed_levels is not None and lv not in allowed_levels:
                        continue
                    if single_host:
                        c_val = _count_host_level_range(single_host, lv, lo, hi, single_app)
                    elif single_app:
                        if active_ex_hosts:
                            ph = ",".join("?" for _ in active_ex_hosts)
                            c_val = int(conn.execute(
                                f"""
                                SELECT COUNT(*) FROM logs AS a INDEXED BY idx_logs_app
                                WHERE a.app = ? AND a.id >= ? AND a.id < ?
                                  AND EXISTS (SELECT 1 FROM logs AS l INDEXED BY idx_logs_level WHERE l.level = ? AND l.id = a.id)
                                  AND NOT EXISTS (SELECT 1 FROM logs AS xh INDEXED BY idx_logs_host WHERE xh.host IN ({ph}) AND xh.id = a.id)
                                """,
                                [single_app, lo, hi, lv, *active_ex_hosts],
                            ).fetchone()[0])
                        else:
                            c_val = int(conn.execute(
                                """
                                SELECT COUNT(*) FROM logs AS a INDEXED BY idx_logs_app
                                WHERE a.app = ? AND a.id >= ? AND a.id < ?
                                  AND EXISTS (SELECT 1 FROM logs AS l INDEXED BY idx_logs_level WHERE l.level = ? AND l.id = a.id)
                                """,
                                (single_app, lo, hi, lv),
                            ).fetchone()[0])
                    else:
                        c_val = int(conn.execute(
                            "SELECT COUNT(*) FROM logs INDEXED BY idx_logs_level WHERE level = ? AND id >= ? AND id < ?",
                            (lv, lo, hi),
                        ).fetchone()[0])
                        for eh in active_ex_hosts:
                            c_val -= _count_host_level_range(eh, lv, lo, hi)
                        c_val = max(0, c_val)
                    grp_sum += c_val
                if grp_key == "info":
                    grp_sum = max(0, grp_sum - hb_approx)
                target[grp_key] = grp_sum
                target["total"] += grp_sum
        return buckets

    conditions, params = _build_log_filter_conditions(
        level=level,
        host=host,
        app=app,
        search=search,
        exclude_hosts=exclude_hosts,
        exclude_levels=exclude_levels,
    )
    conditions.insert(0, "id >= ?")
    params.insert(0, min_24h_id)
    conditions.insert(1, f"{RECEIPT_SQL} >= julianday(?)")
    params.insert(1, start_dt.isoformat())
    conditions.insert(2, "NOT (app='resource-monitor' AND message='HEARTBEAT')")
    where_sql = "WHERE " + " AND ".join(conditions)

    sql = f"""
        SELECT
            CAST((({RECEIPT_SQL} - julianday(?)) * 24.0) AS INTEGER) AS b_idx,
            level,
            COUNT(*) AS cnt
        FROM logs
        {where_sql}
        GROUP BY b_idx, level
    """
    for row in conn.execute(sql, [start_dt.isoformat(), *params]).fetchall():
        b_idx = row["b_idx"]
        if b_idx is None:
            continue
        b_idx = max(0, min(23, int(b_idx)))
        target = bucket_map[b_idx]
        lvl = (row["level"] or "INFO").upper()
        cnt = int(row["cnt"] or 0)
        if lvl in ("CRITICAL", "ALERT", "EMERGENCY"):
            target["critical"] += cnt
        elif lvl == "ERROR":
            target["error"] += cnt
        elif lvl in ("WARN", "WARNING"):
            target["warn"] += cnt
        else:
            target["info"] += cnt
        target["total"] += cnt

    return buckets


def get_stats() -> Dict[str, Any]:
    """Computes real-time statistics for the dashboard cards."""
    conn = get_db_connection()
    cursor = conn.cursor()

    # Total count (instant/cached)
    total = get_total_logs_count_fast(conn)

    # Counts by level
    cursor.execute(
        """
        SELECT 
            SUM(CASE WHEN level IN ('CRITICAL', 'EMERGENCY', 'ALERT') THEN 1 ELSE 0 END) as critical_count,
            SUM(CASE WHEN level = 'ERROR' THEN 1 ELSE 0 END) as error_count,
            SUM(CASE WHEN level IN ('WARN', 'WARNING') THEN 1 ELSE 0 END) as warn_count,
            SUM(CASE WHEN level = 'INFO' THEN 1 ELSE 0 END) as info_count
        FROM logs
        """
    )
    row = cursor.fetchone()

    return {
        "total": total or 0,
        "critical": row["critical_count"] or 0,
        "error": row["error_count"] or 0,
        "warn": row["warn_count"] or 0,
        "info": row["info_count"] or 0,
        "active_hosts": sum(is_source_ip(h) for h in get_distinct_hosts(conn)),
    }


def is_source_ip(host):
    from ipaddress import ip_address
    try:
        ip_address(host)
        return True
    except (ValueError, TypeError):
        return False


def is_unassigned_syslog_host(host):
    """Old parser stored process TAGs as hosts; never guess their source device."""
    return bool(re.fullmatch(r'[A-Za-z_][\w.-]*(?:\[\d+\])?:', host))


def get_filter_options() -> Dict[str, Any]:
    """Returns distinct hosts and applications for UI dropdown filters using fast Index Skip Scan."""
    conn = get_db_connection()

    hosts_list = get_distinct_hosts(conn)
    seen_hosts = set(hosts_list)
    for row in conn.execute("SELECT host FROM host_approvals WHERE status='approved' ORDER BY host ASC"):
        if row['host'] and row['host'] not in seen_hosts:
            seen_hosts.add(row['host'])
            hosts_list.append(row['host'])
    hosts = hosts_list
    apps = get_distinct_apps(conn)

    labels = {host: f'Nicht zugeordnet · {host}' for host in hosts if is_unassigned_syslog_host(host)}
    labels.update(get_host_aliases())
    reported_names = get_reported_source_names()
    verified_names = {row['ip'] for row in conn.execute('SELECT ip FROM source_dns')}
    verified_names.update(row['host'] for row in conn.execute('SELECT host FROM host_aliases'))
    from host_resolution import source_names
    verified_names.update(source_names())
    from ipaddress import ip_address
    ip_hosts, legacy_hosts = [], []
    for host in hosts:
        try:
            address = ip_address(host)
        except ValueError:
            legacy_hosts.append({'value':host, 'label':f'{host} · Quell-IP nicht gespeichert'})
            continue
        name = labels.get(host)
        if host in reported_names and host not in verified_names:
            name = f'{name} · gemeldet'
        ip_hosts.append({'value':host, 'label':f'{host} ({name})' if name and name != host else f'{host} (DNS nicht aufgelöst)', 'sort_name':name if name and name != host else host})
    ip_hosts.sort(key=lambda option: (ip_address(option['value']).version, int(ip_address(option['value']))))
    return {
        "hosts": hosts,
        "host_labels": labels,
        "host_groups": [{"label":"Geräte nach Quell-IP", "kind":"source_ip", "options":ip_hosts},
                        {"label":"Altbestand / interne Meldungen ohne Quell-IP", "kind":"unassigned", "options":legacy_hosts}],
        "apps": apps,
    }


def clear_all_logs() -> int:
    """Deletes all log entries from the database and returns deleted count."""
    conn = get_db_connection()
    with conn:
        count = get_total_logs_count_fast(conn)
        for trg in ("trg_logs_cnt_ins", "trg_logs_cnt_del", "trg_logs_cnt_upd"):
            conn.execute(f"DROP TRIGGER IF EXISTS {trg}")
        conn.execute("DELETE FROM logs")
        conn.execute("DELETE FROM log_counters")
        conn.execute("DELETE FROM incidents")
        conn.execute("DELETE FROM analysis_cache")
        _install_log_counter_triggers(conn)
    _host_latest_cache.clear()
    _reported_name_cache.clear()
    from metrics_cache import invalidate
    invalidate()
    return count


def touch_monitored_host(host):
    import time
    conn = get_db_connection()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT offline FROM monitored_hosts WHERE host=?", (host,)).fetchone()
        conn.execute("INSERT INTO monitored_hosts(host,last_seen,offline) VALUES(?,?,0) ON CONFLICT(host) DO UPDATE SET last_seen=excluded.last_seen,offline=0", (host,time.time()))
    return bool(row and row['offline'])


def mark_offline_hosts(timeout=300):
    import time
    conn = get_db_connection()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT host FROM monitored_hosts WHERE offline=0 AND last_seen < ?", (time.time()-timeout,)).fetchall()
        rows = [row for row in rows if is_source_ip(row['host'])]
        conn.executemany('UPDATE monitored_hosts SET offline=1 WHERE host=?', [(row['host'],) for row in rows])
    return [row['host'] for row in rows]


def get_monitored_hosts(include_legacy=False):
    return [dict(row) for row in get_db_connection().execute("SELECT * FROM monitored_hosts ORDER BY host")
            if include_legacy or is_source_ip(row['host'])]


def get_dashboard_summary():
    """Activity is based on receipt time, not a device's possibly incorrect clock."""
    import time
    now = time.time()
    conn = get_db_connection()
    recent = f"{RECEIPT_SQL} >= julianday('now', '-1 day')"
    total_all_logs = get_total_logs_count_fast(conn)
    # In real deployments (>= 500 logs), receipt timestamps grow monotonically with id,
    # allowing 100% covering-index scans without touching multi-GB table heap pages.
    use_receipt_id_fastpath = total_all_logs >= 500

    # Single covering-index range scan over the last 24h yields both count and minimum rowid bound.
    min_id_row = conn.execute(f'SELECT MIN(id), COUNT(*) FROM logs WHERE {recent}').fetchone()
    min_recent_id = min_id_row[0] if min_id_row else None
    logs_24h = int(min_id_row[1] or 0) if min_id_row else 0
    totals = dict(logs_24h=logs_24h, errors_24h=0, error_only_24h=0, critical_24h=0, warnings_24h=0)

    hosts = {}
    if get_setting("migration_log_counters_v1") == "done":
        host_totals = {}
        for row in conn.execute("SELECT host, is_monitor, cnt FROM log_counters WHERE cnt > 0"):
            h = row["host"]
            if not row["is_monitor"]:
                host_totals[h] = host_totals.get(h, 0) + int(row["cnt"])
        host_items = list(host_totals.items())
    else:
        # Covering-index fallback before background counter migration finishes on huge DBs (0 heap reads)
        mon_ids = {
            r[0] for r in conn.execute(
                "SELECT id FROM logs INDEXED BY idx_logs_app WHERE app = 'host-monitor' ORDER BY id DESC LIMIT 100000"
            )
        }
        host_items = []
        for h in get_distinct_hosts(conn):
            if not mon_ids:
                c = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT 1 FROM logs INDEXED BY idx_logs_host WHERE host=? LIMIT 100001)",
                    (h,),
                ).fetchone()[0]
            else:
                c = sum(
                    1
                    for r in conn.execute(
                        "SELECT id FROM logs INDEXED BY idx_logs_host WHERE host=? LIMIT 100001",
                        (h,),
                    )
                    if r[0] not in mon_ids
                )
            if c > 0:
                host_items.append((h, c))

    errors_by_host = {}
    if min_recent_id is not None:
        if use_receipt_id_fastpath:
            # 100% covering-index counts on idx_logs_level (level, id) — zero table heap reads even at 500k+ warnings.
            for lv in ('WARN', 'WARNING'):
                totals['warnings_24h'] += int(
                    conn.execute(
                        "SELECT COUNT(*) FROM logs INDEXED BY idx_logs_level WHERE level = ? AND id >= ?",
                        (lv, min_recent_id),
                    ).fetchone()[0]
                )
            totals['error_only_24h'] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM logs INDEXED BY idx_logs_level WHERE level = 'ERROR' AND id >= ?",
                    (min_recent_id,),
                ).fetchone()[0]
            )
            for lv in ('CRITICAL', 'EMERGENCY', 'ALERT'):
                totals['critical_24h'] += int(
                    conn.execute(
                        "SELECT COUNT(*) FROM logs INDEXED BY idx_logs_level WHERE level = ? AND id >= ?",
                        (lv, min_recent_id),
                    ).fetchone()[0]
                )
            totals['errors_24h'] = totals['error_only_24h'] + totals['critical_24h']

            if totals['errors_24h'] > 0 and host_items:
                err_ids = set()
                for lv in ('ERROR', 'CRITICAL', 'EMERGENCY', 'ALERT'):
                    err_ids.update(
                        r[0]
                        for r in conn.execute(
                            "SELECT id FROM logs INDEXED BY idx_logs_level WHERE level = ? AND id >= ?",
                            (lv, min_recent_id),
                        )
                    )
                if err_ids:
                    err_ids.difference_update(
                        r[0]
                        for r in conn.execute(
                            "SELECT id FROM logs INDEXED BY idx_logs_app WHERE app = 'host-monitor' AND id >= ?",
                            (min_recent_id,),
                        )
                    )
                if err_ids:
                    if len(err_ids) <= 256:
                        placeholders = ','.join('?' for _ in err_ids)
                        for r in conn.execute(
                            f"SELECT host, COUNT(*) AS n FROM logs WHERE id IN ({placeholders}) GROUP BY host",
                            tuple(err_ids),
                        ):
                            errors_by_host[r['host']] = int(r['n'])
                    else:
                        min_err_id = min(err_ids)
                        max_err_id = max(err_ids)
                        for h, _ in host_items:
                            cnt = sum(
                                1
                                for r in conn.execute(
                                    "SELECT id FROM logs INDEXED BY idx_logs_host WHERE host = ? AND id BETWEEN ? AND ?",
                                    (h, min_err_id, max_err_id),
                                )
                                if r[0] in err_ids
                            )
                            if cnt > 0:
                                errors_by_host[h] = cnt
        else:
            for row in conn.execute(f"""SELECT host,level,COUNT(*) AS n,SUM(app <> 'host-monitor') AS device_n FROM logs INDEXED BY idx_logs_level
                    WHERE level IN ('WARN','WARNING','ERROR','CRITICAL','EMERGENCY','ALERT') AND id >= ? AND {recent}
                    GROUP BY host,level""", (min_recent_id,)):
                level, count = row['level'], row['n']
                if level in ('WARN','WARNING'):
                    totals['warnings_24h'] += count
                else:
                    totals['errors_24h'] += count
                    totals['error_only_24h' if level == 'ERROR' else 'critical_24h'] += count
                    errors_by_host[row['host']] = errors_by_host.get(row['host'], 0) + row['device_n']

    db_key = str(config.DATABASE_PATH)
    if len(_host_latest_cache) > 4096:
        _host_latest_cache.clear()
    for host, count in host_items:
        if count <= 0:
            continue
        cache_key = (db_key, host)
        max_id_row = conn.execute("SELECT MAX(id) FROM logs INDEXED BY idx_logs_host WHERE host=?", (host,)).fetchone()
        max_host_id = max_id_row[0] if max_id_row else None
        if max_host_id is None:
            continue
        cached = _host_latest_cache.get(cache_key)
        if cached and cached[0] == max_host_id and cached[1] == count:
            last_msg, last_act = cached[2], cached[3]
            is_recent = int(last_act is not None and (now - float(last_act)) <= 900)
            hosts[host] = dict(
                host=host, log_count=count, errors_24h=errors_by_host.get(host, 0),
                last_message=last_msg, last_activity=last_act, recent=is_recent,
            )
            continue
        top = conn.execute(
            "SELECT id, app, COALESCE(NULLIF(received_at,''),timestamp) AS last_message, "
            "CAST(strftime('%s',COALESCE(NULLIF(received_at,''),timestamp)) AS REAL) AS last_activity "
            "FROM logs WHERE id=?",
            (max_host_id,),
        ).fetchone()
        if top is None:
            continue
        if top['app'] != 'host-monitor':
            last_msg = top['last_message']
            last_act = top['last_activity']
            _host_latest_cache[cache_key] = (top['id'], count, last_msg, last_act)
        else:
            non_mon_id_row = conn.execute(
                """
                SELECT h.id FROM logs AS h INDEXED BY idx_logs_host
                WHERE h.host = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM logs AS ma INDEXED BY idx_logs_app
                      WHERE ma.app = 'host-monitor' AND ma.id = h.id
                  )
                ORDER BY h.id DESC LIMIT 1
                """,
                (host,),
            ).fetchone()
            if non_mon_id_row is None:
                continue
            non_mon = conn.execute(
                "SELECT COALESCE(NULLIF(received_at,''),timestamp) AS last_message, "
                "CAST(strftime('%s',COALESCE(NULLIF(received_at,''),timestamp)) AS REAL) AS last_activity "
                "FROM logs WHERE id=?",
                (non_mon_id_row[0],),
            ).fetchone()
            if non_mon is None:
                continue
            last_msg, last_act = non_mon['last_message'], non_mon['last_activity']
            _host_latest_cache[cache_key] = (top['id'], count, last_msg, last_act)
        is_recent = int(last_act is not None and (now - float(last_act)) <= 900)
        hosts[host] = dict(
            host=host,
            log_count=count,
            errors_24h=errors_by_host.get(host, 0),
            last_message=last_msg,
            last_activity=last_act,
            recent=is_recent,
        )
    from resource_metrics import latest as latest_resources
    resources = latest_resources(conn)
    for host, sample in resources.items():
        hosts.setdefault(host, dict(host=host, log_count=0, last_message=None, recent=0, errors_24h=0))
    for host in hosts.values():
        host['resources'] = resources.get(host['host'])
    for heartbeat in get_monitored_hosts(include_legacy=True):
        host = hosts.setdefault(heartbeat['host'], dict(host=heartbeat['host'], log_count=0, last_message=None, recent=0, errors_24h=0))
        host['heartbeat_last_seen'] = heartbeat['last_seen']
        host['status'] = 'offline' if now - heartbeat['last_seen'] > 300 else 'online'
    for approved in conn.execute("SELECT host, reported_host, last_seen FROM host_approvals WHERE status='approved'"):
        ahost = approved['host']
        if not is_source_ip(ahost):
            continue
        last_ts = float(approved['last_seen'] or 0)
        iso_last = datetime.fromtimestamp(last_ts, tz=timezone.utc).isoformat() if last_ts > 0 else None
        hosts.setdefault(
            ahost,
            dict(
                host=ahost,
                log_count=0,
                last_message=iso_last,
                last_activity=last_ts if last_ts > 0 else None,
                recent=int(last_ts > 0 and (now - last_ts) <= 900),
                errors_24h=0,
            ),
        )
    for host in hosts.values():
        host.setdefault('heartbeat_last_seen', None)
        host.setdefault('status', 'syslog')
    aliases = get_host_aliases()
    dns_names = {row['ip']: row['name'] for row in conn.execute('SELECT ip,name FROM source_dns')}
    reported_names = dict(get_reported_source_names())
    for approved in conn.execute("SELECT host, reported_host FROM host_approvals WHERE status='approved' AND reported_host <> ''"):
        reported_names.setdefault(approved['host'], approved['reported_host'])
    explicit_names = {row['host'] for row in conn.execute('SELECT host FROM host_aliases')}
    from host_resolution import source_names
    explicit_names.update(source_names())
    from ipaddress import ip_address
    for host in hosts.values():
        try:
            host['source_ip'] = str(ip_address(host['host']))
        except ValueError:
            host['source_ip'] = None
        host['dns_name'] = dns_names.get(host['host'])
        host['name_source'] = 'manual' if host['host'] in explicit_names else 'dns' if host['host'] in dns_names else 'reported' if host['host'] in reported_names else 'ip'
        host["display_host"] = aliases.get(host["host"], host["host"])
    unassigned = [host for host in hosts.values() if host['source_ip'] is None]
    def _device_sort_key(h):
        stale_ghost = (h['status'] == 'offline' and not h.get('log_count') and (now - (h.get('heartbeat_last_seen') or 0) > 7 * 86400))
        rank = 2 if stale_ghost else (0 if h['status'] == 'offline' else 1)
        return (rank, -max(h['heartbeat_last_seen'] or 0, h.get('last_activity') or 0), h['host'].lower())
    devices = sorted((host for host in hosts.values() if host['source_ip'] is not None), key=_device_sort_key)
    def entries(extra='', prioritize=False, min_id=None):
        if prioritize and min_id is None:
            return []
        id_clause = ' AND id >= ?' if min_id is not None else ''
        id_params = (min_id,) if min_id is not None else ()
        cols = "id,timestamp,COALESCE(NULLIF(received_at,''),timestamp) AS received_at,host,app,level,facility,message,COALESCE(raw, message) AS raw,metadata"
        if prioritize:
            # Explicit 2-column (level, rowid) backwards range seek stopping at min_recent_id.
            raw_rows = []
            ranks = {'EMERGENCY': 0, 'ALERT': 1, 'CRITICAL': 2, 'ERROR': 3, 'WARN': 4, 'WARNING': 4}
            time_filter = '' if use_receipt_id_fastpath else f' {extra}'
            prio_sql = (
                f"SELECT {cols} FROM logs INDEXED BY idx_logs_level "
                f"WHERE level=?{id_clause}{time_filter} AND NOT (app='resource-monitor' AND message='HEARTBEAT') "
                f"ORDER BY id DESC LIMIT 25"
            )
            for level in ranks:
                raw_rows.extend(conn.execute(prio_sql, (level, *id_params)).fetchall())
            raw_rows.sort(key=lambda row: (ranks[row['level']], -row['id']))
            grouped: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
            ordered: List[Dict[str, Any]] = []
            for row in raw_rows:
                sig = (row['host'], row['app'], row['level'], row['message'])
                existing = grouped.get(sig)
                if existing is not None:
                    existing['repeat_count'] += 1
                else:
                    item = dict(row)
                    item['repeat_count'] = 1
                    grouped[sig] = item
                    ordered.append(item)
            result = ordered[:6]
        else:
            rows = conn.execute(
                f"SELECT {cols} FROM logs WHERE NOT (app='resource-monitor' AND message='HEARTBEAT'){id_clause} {extra} ORDER BY id DESC LIMIT 6",
                id_params,
            ).fetchall()
            result = [dict(row) for row in rows]
        for entry in result:
            entry['display_host'] = aliases.get(entry['host'], entry['host'])
            entry['metadata'] = json.loads(entry['metadata'] or '{}')
        return result
    from incidents import open_count
    expire_stale_pending_hosts()
    pending_rows = conn.execute(
        "SELECT host, reported_host, sample_app, sample_message, first_seen, last_seen, seen_count "
        "FROM host_approvals WHERE status='pending' ORDER BY last_seen DESC"
    ).fetchall()
    pending_hosts = []
    for prow in pending_rows:
        pdict = dict(prow)
        pdict['dns_name'] = dns_names.get(pdict['host'])
        pending_hosts.append(pdict)
    rejected_hosts = [
        dict(r) for r in conn.execute(
            "SELECT host, reported_host, last_seen, seen_count FROM host_approvals WHERE status='rejected' ORDER BY last_seen DESC"
        ).fetchall()
    ]
    req_approval = str(get_setting("require_host_approval", "false")).lower() in ("true", "1", "yes", "on")
    from fleet_insights import get_lifecycle_summary
    from host_management import get_active_migrations
    from metrics_cache import snapshot as _snap
    lifecycle = (
        {"oom_count": 0, "reboot_count": 0, "crash_count": 0, "events": []}
        if min_recent_id is None
        else _snap("lifecycle_events", 30, lambda: get_lifecycle_summary(conn, aliases, hours=24, limit=12, min_id=min_recent_id), 300)
    )
    return dict(**totals, open_incidents=open_count(), hosts=devices, unassigned_hosts=unassigned, known_hosts=len(devices),
        recent_hosts=sum(bool(host['recent']) for host in devices),
        heartbeat_hosts=sum(host['heartbeat_last_seen'] is not None for host in devices),
        offline_hosts=sum(host['status']=='offline' for host in devices),
        pending_hosts=pending_hosts, rejected_hosts=rejected_hosts, require_host_approval=req_approval,
        host_migrations=get_active_migrations(),
        lifecycle=lifecycle,
        latest=entries(), attention=entries(f"AND {recent}", prioritize=True, min_id=min_recent_id))


def get_ingestion_metrics():
    """Rolling receipt-time counts; five-minute rate is an average, not a counter."""
    conn = get_db_connection()
    receipt = RECEIPT_SQL
    total_logs = get_total_logs_count_fast(conn)
    if total_logs >= 500:
        # 100% covering-index scans on idx_logs_receipt_time; only inspect hot 1m resource-monitor rows for heartbeats.
        logs_last_5m = int(
            conn.execute(f"SELECT COUNT(*) FROM logs WHERE {receipt} >= julianday('now','-5 minutes')").fetchone()[0]
        )
        m1_row = conn.execute(
            f"SELECT MIN(id), COUNT(*) FROM logs WHERE {receipt} >= julianday('now','-1 minute')"
        ).fetchone()
        min_1m_id = m1_row[0] if m1_row else None
        logs_last_1m = int(m1_row[1] or 0) if m1_row else 0
        if min_1m_id is not None:
            hb_1m = int(
                conn.execute(
                    "SELECT COUNT(*) FROM logs INDEXED BY idx_logs_app "
                    "WHERE app='resource-monitor' AND id >= ? AND message='HEARTBEAT'",
                    (min_1m_id,),
                ).fetchone()[0]
            )
        else:
            hb_1m = 0
        counts = {
            'logs_last_minute': logs_last_1m,
            'heartbeats_last_minute': hb_1m,
            'total_logs': total_logs,
            'logs_per_minute_5m': round(logs_last_5m / 5, 1),
            'events_last_minute': max(0, logs_last_1m - hb_1m),
        }
        return counts
    counts = dict(conn.execute(f"""SELECT
        COALESCE(SUM({receipt} >= julianday('now','-1 minute')),0) AS logs_last_minute,
        COALESCE(SUM({receipt} >= julianday('now','-5 minutes')),0) AS logs_last_5_minutes,
        COALESCE(SUM({receipt} >= julianday('now','-1 minute') AND app='resource-monitor' AND message='HEARTBEAT'),0) AS heartbeats_last_minute
        FROM logs WHERE {receipt} >= julianday('now','-5 minutes')""").fetchone())
    counts['total_logs'] = total_logs
    counts['logs_per_minute_5m'] = round(counts.pop('logs_last_5_minutes') / 5, 1)
    counts['events_last_minute'] = counts['logs_last_minute'] - counts['heartbeats_last_minute']
    return counts


def get_reported_source_names():
    from metrics_cache import snapshot
    def collect():
        from host_resolution import reported_hostname
        from ipaddress import ip_address
        conn = get_db_connection()
        db_key = str(config.DATABASE_PATH)
        if len(_reported_name_cache) > 4096:
            _reported_name_cache.clear()
        result = {}
        for host in get_distinct_hosts(conn):
            if not is_source_ip(host):
                continue
            max_row = conn.execute('SELECT MAX(id) FROM logs WHERE host=?', (host,)).fetchone()
            max_id = max_row[0] if max_row else None
            if max_id is None:
                continue
            ck = (db_key, host)
            cached = _reported_name_cache.get(ck)
            if cached and cached[0] == max_id:
                if cached[1]:
                    result[host] = cached[1]
                continue
            names = {}
            for log in conn.execute('SELECT metadata FROM logs WHERE host=? ORDER BY id DESC LIMIT 5', (host,)):
                try:
                    metadata = json.loads(log['metadata'] or '{}')
                    if not isinstance(metadata,dict) or str(ip_address(metadata.get('source_ip'))) != host:
                        continue
                    name = reported_hostname(metadata)
                    if name:
                        names.setdefault(name.casefold(),name)
                except (ValueError,TypeError):
                    continue
            resolved = next(iter(names.values())) if len(names) == 1 else None
            _reported_name_cache[ck] = (max_id, resolved)
            if resolved:
                result[host] = resolved
        return result
    return snapshot('reported_source_names', 600, collect, 3600)


def get_host_aliases():
    conn = get_db_connection()
    names = {
        row['host']: row['reported_host']
        for row in conn.execute("SELECT host, reported_host FROM host_approvals WHERE status='approved' AND reported_host <> ''")
    }
    names.update(get_reported_source_names())
    names.update({row['ip']: row['name'] for row in conn.execute('SELECT ip,name FROM source_dns')})
    try:
        configured = json.loads(get_setting('syslog_source_names', '{}'))
        if isinstance(configured, dict):
            names.update({ip:name for ip,name in configured.items() if isinstance(name,str) and name.strip()})
    except (ValueError, TypeError):
        pass
    names.update({row['host']: row['name'] for row in conn.execute('SELECT host,name FROM host_aliases')})
    return names


def set_host_alias(host, name):
    host, name = host.strip(), name.strip()
    conn = get_db_connection()
    with conn:
        if name:
            conn.execute('INSERT INTO host_aliases(host,name) VALUES(?,?) ON CONFLICT(host) DO UPDATE SET name=excluded.name', (host,name))
        else:
            conn.execute('DELETE FROM host_aliases WHERE host=?', (host,))
    return {'host':host, 'display_host':name or host}


def get_host_display_name(host):
    row = get_db_connection().execute('SELECT name FROM host_aliases WHERE host=?', (host,)).fetchone()
    return row['name'] if row else host


def claim_rule_notification(key, cooldown, now):
    conn = get_db_connection()
    with conn:
        cursor = conn.execute("""INSERT INTO rule_notifications(rule_id,host,app,channel,last_sent) VALUES(?,?,?,?,?)
            ON CONFLICT(rule_id,host,app,channel) DO UPDATE SET last_sent=excluded.last_sent
            WHERE rule_notifications.last_sent <= ?""", (*key, now, now-cooldown))
    return cursor.rowcount == 1


def release_rule_notification(key, now):
    conn = get_db_connection()
    with conn:
        conn.execute('DELETE FROM rule_notifications WHERE rule_id=? AND host=? AND app=? AND channel=? AND last_sent=?', (*key,now))
