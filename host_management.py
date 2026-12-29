"""Explicit per-IP removal; never executes commands on a remote client."""
import asyncio
import json
import logging
import re
import shlex
import threading
from ipaddress import ip_address
from typing import Dict, List, Optional
from fastapi import APIRouter, HTTPException, Request, Query
from pydantic import BaseModel, Field
import database
from config import config
from network_utils import get_local_ip_addresses, is_same_origin_request

router = APIRouter(prefix='/api/hosts')
logger = logging.getLogger('rsyslog.hosts')
_migration_lock = threading.Lock()
_active_migrations: Dict[str, dict] = {}


def get_active_migrations() -> List[dict]:
    with _migration_lock:
        return [dict(item) for item in _active_migrations.values()]


def _run_background_log_migration(db_path_str: str, old_host: str, new_host: str, total_estimate: int) -> None:
    import time
    key = f"{old_host}->{new_host}"
    try:
        if str(config.DATABASE_PATH) != db_path_str:
            return
        conn = database.get_db_connection()
        moved_total = 0
        chunks = 0
        while True:
            if str(config.DATABASE_PATH) != db_path_str:
                break
            with conn:
                moved = conn.execute(
                    'UPDATE logs SET host=? WHERE id IN (SELECT id FROM logs WHERE host=? ORDER BY id DESC LIMIT 5000)',
                    (new_host, old_host),
                ).rowcount
            moved_total += moved
            chunks += 1
            with _migration_lock:
                if key in _active_migrations:
                    _active_migrations[key]['moved'] = moved_total
                    if moved_total > _active_migrations[key]['total']:
                        _active_migrations[key]['total'] = moved_total
            if chunks % 5 == 0:
                from metrics_cache import invalidate
                invalidate()
            if moved < 5000:
                break
            time.sleep(0.03)
    except Exception:
        logger.exception("Background log migration %s -> %s failed", old_host, new_host)
    finally:
        with _migration_lock:
            _active_migrations.pop(key, None)
        try:
            from metrics_cache import invalidate
            invalidate()
        except Exception:
            pass
        database.close_db_connection()


def address(value):
    try:
        return str(ip_address(value))
    except ValueError:
        raise HTTPException(422, 'Bitte eine gültige Quell-IP verwenden.') from None


def uninstall_command(server):
    servers = list(dict.fromkeys([server, *get_local_ip_addresses()]))
    servers = [value for value in servers if value and re.fullmatch(r'[A-Za-z0-9_.:-]+',value) and value not in ('localhost','127.0.0.1','0.0.0.0','::1')]
    if not servers:
        return ''
    options = ' '.join('--server ' + shlex.quote(value) for value in servers)
    ports = list(dict.fromkeys(port for port in (config.SYSLOG_UDP_PORT,config.SYSLOG_TCP_PORT) if port)) or [5514]
    options += ' ' + ' '.join(f'--port {port}' for port in ports)
    return ('RSYSLOG_SUDO=; [ "$(id -u)" -eq 0 ] || RSYSLOG_SUDO=sudo; '
            'curl -fsSL https://raw.githubusercontent.com/Schello805/rsyslog/main/scripts/uninstall-client.sh '
            '| $RSYSLOG_SUDO bash -s -- ' + options)


def removal_info(host, server):
    conn = database.get_db_connection()
    rules = database.get_all_settings().get('alert_rules',[])
    return {'host':host,'display_host':database.get_host_aliases().get(host,host),
            'logs':conn.execute('SELECT COUNT(*) FROM logs WHERE host=?',(host,)).fetchone()[0],
            'incidents':conn.execute('SELECT COUNT(*) FROM incidents WHERE host=?',(host,)).fetchone()[0],
            'host_rules':sum(rule.get('host')==host for rule in rules),
            'ai_cache':conn.execute('SELECT COUNT(*) FROM analysis_cache').fetchone()[0],
            'uninstall_command':uninstall_command(server)}


@router.get('/removal')
async def preview(request: Request, host: str = Query(...,max_length=255)):
    host = address(host)
    return await asyncio.to_thread(removal_info,host,request.url.hostname or '')


class Removal(BaseModel):
    host: str = Field(...,max_length=255)
    confirm_host: Optional[str] = Field(None,max_length=255)


class BatchRemoval(BaseModel):
    hosts: List[str] = Field(..., min_length=1, max_length=500)


def remove_hosts(host_list: List[str]) -> int:
    if not host_list:
        return 0
    unique_hosts = list(dict.fromkeys(host_list))
    placeholders = ','.join('?' for _ in unique_hosts)
    conn = database.get_db_connection()
    # Validate settings JSON upfront so corrupt alert_rules fails atomically before any deletion
    rules_row = conn.execute("SELECT value FROM settings WHERE key='alert_rules'").fetchone()
    parsed_rules = json.loads(rules_row['value']) if rules_row else None

    total_to_delete = conn.execute(f'SELECT COUNT(*) FROM logs WHERE host IN ({placeholders})', unique_hosts).fetchone()[0]
    deleted_logs = 0
    host_set = set(unique_hosts)

    if total_to_delete > 25000:
        while True:
            with conn:
                chunk = conn.execute(
                    f'DELETE FROM logs WHERE id IN (SELECT id FROM logs WHERE host IN ({placeholders}) LIMIT 10000)',
                    unique_hosts,
                ).rowcount
            deleted_logs += chunk
            if chunk < 10000:
                break

    with conn:
        deleted_logs += conn.execute(f'DELETE FROM logs WHERE host IN ({placeholders})', unique_hosts).rowcount
        for table in ('monitored_hosts', 'host_aliases', 'incidents', 'rule_notifications', 'resource_samples', 'resource_history', 'host_approvals'):
            conn.execute(f'DELETE FROM {table} WHERE host IN ({placeholders})', unique_hosts)
        conn.execute(f'DELETE FROM log_quiet WHERE host IN ({placeholders})', unique_hosts)
        conn.execute(f'DELETE FROM source_dns WHERE ip IN ({placeholders})', unique_hosts)
        conn.execute('DELETE FROM analysis_cache')
        if parsed_rules is not None:
            filtered_rules = [rule for rule in parsed_rules if rule.get('host') not in host_set]
            conn.execute("UPDATE settings SET value=? WHERE key='alert_rules'", (json.dumps(filtered_rules, ensure_ascii=False),))
        names_row = conn.execute("SELECT value FROM settings WHERE key='syslog_source_names'").fetchone()
        if names_row:
            try:
                names = json.loads(names_row['value'])
                if isinstance(names, dict) and (host_set & names.keys()):
                    for h in unique_hosts:
                        names.pop(h, None)
                    conn.execute("UPDATE settings SET value=? WHERE key='syslog_source_names'", (json.dumps(names),))
            except (ValueError, TypeError):
                pass
    database.invalidate_settings_cache()
    database.invalidate_approval_cache()
    return deleted_logs


def remove_host(host):
    return remove_hosts([host])


def _forget_removed_hosts(host_list: List[str]) -> None:
    from metrics_cache import invalidate
    invalidate()
    from notification_gate import forget_host
    from alerter import forget_host as forget_alert_history
    from host_resolution import forget_source
    for h in host_list:
        forget_host(h)
        forget_alert_history(h)
        forget_source(h)


@router.post('/remove')
async def remove(body: Removal, request: Request):
    if not is_same_origin_request(request) or request.headers.get('x-rsyslog-action') != 'remove-host':
        raise HTTPException(403,'Geräte bitte über die App löschen.')
    host = address(body.host)
    if body.confirm_host is not None and body.confirm_host != host:
        raise HTTPException(422,'Abweichende Bestätigungs-IP übergeben.')
    from ai_analysis import _busy, _snapshots
    if _busy.locked():
        raise HTTPException(409,'Eine KI-Analyse läuft noch. Bitte danach erneut entfernen.')
    async with _busy:
        count = await asyncio.to_thread(remove_host,host)
        _snapshots.clear()
    _forget_removed_hosts([host])
    return {'success':True,'host':host,'deleted_logs':count}


@router.post('/remove-batch')
async def remove_batch(body: BatchRemoval, request: Request):
    if not is_same_origin_request(request) or request.headers.get('x-rsyslog-action') != 'remove-host':
        raise HTTPException(403, 'Geräte bitte über die App löschen.')
    cleaned_hosts = list(dict.fromkeys(address(h.strip()) for h in body.hosts if h and h.strip()))
    if not cleaned_hosts:
        raise HTTPException(422, 'Mindestens eine gültige Quell-IP auswählen.')
    from ai_analysis import _busy, _snapshots
    if _busy.locked():
        raise HTTPException(409, 'Eine KI-Analyse läuft noch. Bitte danach erneut entfernen.')
    async with _busy:
        deleted_logs = await asyncio.to_thread(remove_hosts, cleaned_hosts)
        _snapshots.clear()
    _forget_removed_hosts(cleaned_hosts)
    return {
        'success': True,
        'removed_count': len(cleaned_hosts),
        'hosts': cleaned_hosts,
        'deleted_logs': deleted_logs,
    }


@router.post('/remove-unassigned')
async def remove_unassigned_batch(body: BatchRemoval, request: Request):
    if not is_same_origin_request(request) or request.headers.get('x-rsyslog-action') != 'remove-host':
        raise HTTPException(403, 'Alte Einträge bitte über die App löschen.')
    cleaned = []
    for raw in body.hosts:
        val = (raw or '').strip()
        if not val:
            continue
        if len(val) > 255 or any(ord(c) < 32 for c in val) or database.is_source_ip(val):
            raise HTTPException(422, 'Nur alte Einträge ohne Quell-IP können hierüber bereinigt werden.')
        if val not in cleaned:
            cleaned.append(val)
    if not cleaned:
        raise HTTPException(422, 'Mindestens einen alten Eintrag auswählen.')
    from ai_analysis import _busy, _snapshots
    if _busy.locked():
        raise HTTPException(409, 'Eine KI-Analyse läuft noch. Bitte danach erneut löschen.')
    async with _busy:
        deleted_logs = await asyncio.to_thread(remove_hosts, cleaned)
        _snapshots.clear()
    _forget_removed_hosts(cleaned)
    return {
        'success': True,
        'removed_count': len(cleaned),
        'hosts': cleaned,
        'deleted_logs': deleted_logs,
    }


class PruneStalePayload(BaseModel):
    days: int = Field(7, ge=1, le=3650)


def prune_stale_hosts(days: int = 7):
    """Removes dead heartbeat/resource entries that have 0 stored logs and no activity for `days`."""
    import time
    cutoff = time.time() - (days * 86400)
    conn = database.get_db_connection()
    candidates = set()
    for row in conn.execute("SELECT host FROM monitored_hosts WHERE last_seen < ?", (cutoff,)):
        candidates.add(row['host'])
    for row in conn.execute("SELECT host FROM resource_samples WHERE sampled_at < ?", (cutoff,)):
        candidates.add(row['host'])

    removed = []
    with conn:
        for h in sorted(candidates):
            has_logs = conn.execute("SELECT 1 FROM logs WHERE host=? LIMIT 1", (h,)).fetchone()
            if has_logs:
                continue
            recent_hb = conn.execute("SELECT 1 FROM monitored_hosts WHERE host=? AND last_seen >= ?", (h, cutoff)).fetchone()
            recent_res = conn.execute("SELECT 1 FROM resource_samples WHERE host=? AND sampled_at >= ?", (h, cutoff)).fetchone()
            if recent_hb or recent_res:
                continue
            conn.execute("DELETE FROM monitored_hosts WHERE host=?", (h,))
            conn.execute("DELETE FROM resource_samples WHERE host=?", (h,))
            conn.execute("DELETE FROM host_approvals WHERE host=?", (h,))
            removed.append(h)
    database.invalidate_approval_cache()
    return removed


@router.post('/prune-stale')
async def api_prune_stale_hosts(body: PruneStalePayload, request: Request):
    if not is_same_origin_request(request) or request.headers.get('x-rsyslog-action') != 'prune-stale':
        raise HTTPException(403, 'Bereinigung bitte aus derselben App starten.')
    removed = await asyncio.to_thread(prune_stale_hosts, body.days)
    from metrics_cache import invalidate
    invalidate()
    return {'success': True, 'removed_count': len(removed), 'hosts': removed}


def _same_origin_check(request: Request) -> None:
    if not is_same_origin_request(request):
        raise HTTPException(403, 'Aktion bitte aus derselben App starten.')


class HostApprovalPayload(BaseModel):
    host: str = Field(..., min_length=1, max_length=255)
    name: str = Field('', max_length=80)
    replace_host: str = Field('', max_length=255)


class HostDecisionPayload(BaseModel):
    host: str = Field(..., min_length=1, max_length=255)


def approve_host_sync(host: str, name: str = '', replace_host: str = '') -> dict:
    import time
    from incidents import compute_fingerprint
    now_ts = time.time()
    conn = database.get_db_connection()
    clean_name = name.strip()
    old_host = replace_host.strip()
    if old_host and old_host == host:
        old_host = ''
    if old_host:
        old_host = address(old_host)

    pending_row = conn.execute(
        'SELECT reported_host, sample_app, sample_message, last_seen FROM host_approvals WHERE host=?',
        (host,),
    ).fetchone()
    pending_reported = (pending_row['reported_host'] or '').strip() if pending_row else ''
    pending_app = (pending_row['sample_app'] or '').strip() if pending_row else ''

    # 1. Approve immediately and migrate lightweight metadata in a sub-millisecond transaction
    with conn:
        inherited_name = ''
        old_monitored = None
        old_resource_sample = None
        if old_host:
            alias_row = conn.execute('SELECT name FROM host_aliases WHERE host=?', (old_host,)).fetchone()
            if alias_row and alias_row['name']:
                inherited_name = alias_row['name']
            old_monitored = conn.execute('SELECT last_seen, offline FROM monitored_hosts WHERE host=?', (old_host,)).fetchone()
            old_resource_sample = conn.execute('SELECT sampled_at, payload FROM resource_samples WHERE host=?', (old_host,)).fetchone()
            # Merge or move incidents
            old_incidents = conn.execute('SELECT * FROM incidents WHERE host=?', (old_host,)).fetchall()
            for inc in old_incidents:
                new_fp = compute_fingerprint(host, inc['app'], inc['level'], inc['message'])
                conn.execute(
                    '''INSERT INTO incidents(fingerprint,host,app,level,message,first_seen,last_seen,occurrences,status,resolved_at,muted_until)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(fingerprint) DO UPDATE SET
                           first_seen=MIN(first_seen,excluded.first_seen),
                           last_seen=MAX(last_seen,excluded.last_seen),
                           occurrences=occurrences+excluded.occurrences''',
                    (new_fp, host, inc['app'], inc['level'], inc['message'], inc['first_seen'], inc['last_seen'],
                     inc['occurrences'], inc['status'], inc['resolved_at'], inc['muted_until']),
                )
            conn.execute('DELETE FROM incidents WHERE host=?', (old_host,))
            # Update host-scoped alert rules
            rules_row = conn.execute("SELECT value FROM settings WHERE key='alert_rules'").fetchone()
            if rules_row:
                try:
                    rules = json.loads(rules_row['value'])
                    changed_rules = False
                    for r in rules:
                        if r.get('host') == old_host:
                            r['host'] = host
                            changed_rules = True
                    if changed_rules:
                        conn.execute("UPDATE settings SET value=? WHERE key='alert_rules'", (json.dumps(rules, ensure_ascii=False),))
                except (ValueError, TypeError):
                    pass
            names_row = conn.execute("SELECT value FROM settings WHERE key='syslog_source_names'").fetchone()
            if names_row:
                try:
                    names = json.loads(names_row['value'])
                    if isinstance(names, dict) and old_host in names:
                        old_cfg_name = names.pop(old_host)
                        if not inherited_name and isinstance(old_cfg_name, str) and old_cfg_name.strip():
                            inherited_name = old_cfg_name.strip()
                        conn.execute("UPDATE settings SET value=? WHERE key='syslog_source_names'", (json.dumps(names, ensure_ascii=False),))
                except (ValueError, TypeError):
                    pass
            conn.execute('DELETE FROM analysis_cache')
            from resource_metrics import init_history_table
            init_history_table(conn)
            conn.execute(
                """
                INSERT INTO resource_history(host, bucket_hour, cpu_sum, cpu_max, ram_sum, ram_max, disk_max, samples)
                SELECT ?, bucket_hour, cpu_sum, cpu_max, ram_sum, ram_max, disk_max, samples
                FROM resource_history WHERE host=?
                ON CONFLICT(host, bucket_hour) DO UPDATE SET
                    cpu_sum = resource_history.cpu_sum + excluded.cpu_sum,
                    cpu_max = MAX(resource_history.cpu_max, excluded.cpu_max),
                    ram_sum = resource_history.ram_sum + excluded.ram_sum,
                    ram_max = MAX(resource_history.ram_max, excluded.ram_max),
                    disk_max = MAX(resource_history.disk_max, excluded.disk_max),
                    samples = resource_history.samples + excluded.samples
                """,
                (host, old_host),
            )
            if old_resource_sample:
                conn.execute(
                    "INSERT INTO resource_samples(host, sampled_at, payload) VALUES(?,?,?) "
                    "ON CONFLICT(host) DO NOTHING",
                    (host, old_resource_sample['sampled_at'], old_resource_sample['payload']),
                )
            for tbl in ('monitored_hosts', 'host_aliases', 'resource_samples', 'resource_history', 'rule_notifications', 'host_approvals'):
                conn.execute(f'DELETE FROM {tbl} WHERE host=?', (old_host,))
            conn.execute('DELETE FROM log_quiet WHERE host=?',(old_host,))
            conn.execute('DELETE FROM source_dns WHERE ip=?', (old_host,))

        conn.execute(
            """
            INSERT INTO host_approvals(host, status, reported_host, first_seen, last_seen, seen_count)
            VALUES (?, 'approved', ?, ?, ?, 1)
            ON CONFLICT(host) DO UPDATE SET status='approved', last_seen=excluded.last_seen
            """,
            (host, pending_reported, now_ts, now_ts),
        )
        # If the pending sender already transmitted a resource-monitor heartbeat/metric (or replaced a monitored host),
        # mark it immediately in monitored_hosts so it shows up Online right away.
        if pending_app == 'resource-monitor' or old_monitored is not None:
            conn.execute(
                "INSERT INTO monitored_hosts(host, last_seen, offline) VALUES(?, ?, 0) "
                "ON CONFLICT(host) DO UPDATE SET last_seen=excluded.last_seen, offline=0",
                (host, now_ts),
            )
        final_name = clean_name or inherited_name
        if final_name:
            conn.execute(
                'INSERT INTO host_aliases(host,name) VALUES(?,?) ON CONFLICT(host) DO UPDATE SET name=excluded.name',
                (host, final_name),
            )

    database.invalidate_settings_cache()
    database.invalidate_approval_cache()

    # 2. Migrate historical logs: inline when <= 5,000 rows (< 10 ms), background worker with live progress when larger
    migration_pending_logs = 0
    if old_host:
        if database.get_setting('migration_log_counters_v1') == 'done':
            cnt_row = conn.execute('SELECT COALESCE(SUM(cnt), 0) FROM log_counters WHERE host=?', (old_host,)).fetchone()
            old_logs_est = int(cnt_row[0] or 0) if cnt_row else 0
        else:
            old_logs_est = conn.execute('SELECT COUNT(*) FROM (SELECT 1 FROM logs WHERE host=? LIMIT 5001)', (old_host,)).fetchone()[0]

        from notification_gate import forget_host
        forget_host(old_host)
        from alerter import forget_host as forget_alert_history
        forget_alert_history(old_host)
        from host_resolution import forget_source
        forget_source(old_host)

        if old_logs_est <= 5000:
            with conn:
                conn.execute('UPDATE logs SET host=? WHERE host=?', (host, old_host))
        else:
            migration_pending_logs = old_logs_est
            mig_key = f"{old_host}->{host}"
            with _migration_lock:
                _active_migrations[mig_key] = {
                    'old_host': old_host,
                    'new_host': host,
                    'display_host': final_name or pending_reported or host,
                    'moved': 0,
                    'total': old_logs_est,
                }
            threading.Thread(
                target=_run_background_log_migration,
                args=(str(config.DATABASE_PATH), old_host, host, old_logs_est),
                name=f"log-migrate-{old_host}",
                daemon=True,
            ).start()

    from metrics_cache import invalidate
    invalidate()
    return {
        'success': True,
        'host': host,
        'replaced_host': old_host or None,
        'display_host': final_name or pending_reported or host,
        'migration_pending_logs': migration_pending_logs,
    }


def set_host_approval_status_sync(host: str, status: str) -> dict:
    import time
    now_ts = time.time()
    conn = database.get_db_connection()
    with conn:
        if status == 'unblock':
            conn.execute("DELETE FROM host_approvals WHERE host=? AND status='rejected'", (host,))
        elif status == 'dismiss':
            conn.execute("DELETE FROM host_approvals WHERE host=? AND status='pending'", (host,))
        else:
            conn.execute(
                """
                INSERT INTO host_approvals(host, status, first_seen, last_seen, seen_count)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(host) DO UPDATE SET status=excluded.status, last_seen=excluded.last_seen
                """,
                (host, status, now_ts, now_ts),
            )
    database.invalidate_approval_cache()
    from metrics_cache import invalidate
    invalidate()
    return {'success': True, 'host': host, 'status': status}


@router.post('/approve')
async def api_approve_host(body: HostApprovalPayload, request: Request):
    _same_origin_check(request)
    host = address(body.host.strip())
    if any(ord(c) < 32 for c in body.name):
        raise HTTPException(422, 'Bitte einen gültigen einzeiligen Anzeigenamen verwenden.')
    return await asyncio.to_thread(approve_host_sync, host, body.name, body.replace_host)


@router.post('/reject')
async def api_reject_host(body: HostDecisionPayload, request: Request):
    _same_origin_check(request)
    host = address(body.host.strip())
    return await asyncio.to_thread(set_host_approval_status_sync, host, 'rejected')


@router.post('/dismiss')
async def api_dismiss_host(body: HostDecisionPayload, request: Request):
    _same_origin_check(request)
    host = address(body.host.strip())
    return await asyncio.to_thread(set_host_approval_status_sync, host, 'dismiss')


@router.post('/unblock')
async def api_unblock_host(body: HostDecisionPayload, request: Request):
    _same_origin_check(request)
    host = address(body.host.strip())
    return await asyncio.to_thread(set_host_approval_status_sync, host, 'unblock')


@router.get('/history')
async def api_host_history(host: str = Query(..., max_length=255), days: int = Query(14, ge=1, le=30)):
    host = address(host.strip())
    def _load():
        from resource_metrics import get_host_history
        return get_host_history(database.get_db_connection(), host, days)
    points = await asyncio.to_thread(_load)
    return {'host': host, 'days': days, 'points': points}
