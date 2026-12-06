"""Explicit per-IP removal; never executes commands on a remote client."""
import asyncio
import json
import re
import shlex
from ipaddress import ip_address
from fastapi import APIRouter, HTTPException, Request, Query
from pydantic import BaseModel, Field
import database
from config import config
from network_utils import get_local_ip_addresses

router = APIRouter(prefix='/api/hosts')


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
    confirm_host: str = Field(...,max_length=255)


def remove_host(host):
    conn = database.get_db_connection()
    with conn:
        count = conn.execute('DELETE FROM logs WHERE host=?',(host,)).rowcount
        for table in ('monitored_hosts','host_aliases','incidents','rule_notifications'):
            conn.execute(f'DELETE FROM {table} WHERE host=?',(host,))
        conn.execute('DELETE FROM source_dns WHERE ip=?',(host,))
        conn.execute('DELETE FROM resource_samples WHERE host=?',(host,))
        conn.execute('DELETE FROM host_approvals WHERE host=?',(host,))
        # A stored analysis may cover several hosts; this reset is explicit in the dialog.
        conn.execute('DELETE FROM analysis_cache')
        rules_row = conn.execute("SELECT value FROM settings WHERE key='alert_rules'").fetchone()
        if rules_row:
            rules = json.loads(rules_row['value'])
            rules = [rule for rule in rules if rule.get('host') != host]
            conn.execute("UPDATE settings SET value=? WHERE key='alert_rules'",(json.dumps(rules,ensure_ascii=False),))
        names_row = conn.execute("SELECT value FROM settings WHERE key='syslog_source_names'").fetchone()
        if names_row:
            try:
                names = json.loads(names_row['value'])
                if isinstance(names,dict) and host in names:
                    names.pop(host)
                    conn.execute("UPDATE settings SET value=? WHERE key='syslog_source_names'",(json.dumps(names),))
            except (ValueError,TypeError):
                pass
    database.invalidate_settings_cache()
    database.invalidate_approval_cache()
    return count


@router.post('/remove')
async def remove(body: Removal, request: Request):
    origin = request.headers.get('origin')
    if ((origin and origin.rstrip('/') != str(request.base_url).rstrip('/'))
            or request.headers.get('sec-fetch-site') == 'cross-site'
            or request.headers.get('x-rsyslog-action') != 'remove-host'):
        raise HTTPException(403,'Geräte bitte über den Entfernen-Dialog der App löschen.')
    host = address(body.host)
    if body.confirm_host != host:
        raise HTTPException(422,'Zur Bestätigung die vollständige Quell-IP eingeben.')
    from ai_analysis import _busy, _snapshots
    if _busy.locked():
        raise HTTPException(409,'Eine KI-Analyse läuft noch. Bitte danach erneut entfernen.')
    async with _busy:
        count = await asyncio.to_thread(remove_host,host)
        _snapshots.clear()
    from metrics_cache import invalidate
    invalidate()
    from notification_gate import forget_host
    forget_host(host)
    from alerter import forget_host as forget_alert_history
    forget_alert_history(host)
    from host_resolution import forget_source
    forget_source(host)
    return {'success':True,'host':host,'deleted_logs':count}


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
            removed.append(h)
    return removed


@router.post('/prune-stale')
async def api_prune_stale_hosts(body: PruneStalePayload, request: Request):
    origin = request.headers.get('origin')
    if ((origin and origin.rstrip('/') != str(request.base_url).rstrip('/'))
            or request.headers.get('sec-fetch-site') == 'cross-site'
            or request.headers.get('x-rsyslog-action') != 'prune-stale'):
        raise HTTPException(403, 'Bereinigung bitte aus derselben App starten.')
    removed = await asyncio.to_thread(prune_stale_hosts, body.days)
    from metrics_cache import invalidate
    invalidate()
    return {'success': True, 'removed_count': len(removed), 'hosts': removed}


def _same_origin_check(request: Request) -> None:
    origin = request.headers.get('origin')
    if request.headers.get('sec-fetch-site') == 'cross-site' or (
        origin and origin.rstrip('/') != str(request.base_url).rstrip('/')
    ):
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

    with conn:
        inherited_name = ''
        if old_host:
            alias_row = conn.execute('SELECT name FROM host_aliases WHERE host=?', (old_host,)).fetchone()
            if alias_row and alias_row['name']:
                inherited_name = alias_row['name']
            # Move historical logs (triggers keep log_counters exact)
            conn.execute('UPDATE logs SET host=? WHERE host=?', (host, old_host))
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
            for tbl in ('monitored_hosts', 'host_aliases', 'resource_samples', 'rule_notifications', 'host_approvals'):
                conn.execute(f'DELETE FROM {tbl} WHERE host=?', (old_host,))
            conn.execute('DELETE FROM source_dns WHERE ip=?', (old_host,))

        conn.execute(
            """
            INSERT INTO host_approvals(host, status, first_seen, last_seen, seen_count)
            VALUES (?, 'approved', ?, ?, 1)
            ON CONFLICT(host) DO UPDATE SET status='approved', last_seen=excluded.last_seen
            """,
            (host, now_ts, now_ts),
        )
        final_name = clean_name or inherited_name
        if final_name:
            conn.execute(
                'INSERT INTO host_aliases(host,name) VALUES(?,?) ON CONFLICT(host) DO UPDATE SET name=excluded.name',
                (host, final_name),
            )

    database.invalidate_settings_cache()
    database.invalidate_approval_cache()
    if old_host:
        from notification_gate import forget_host
        forget_host(old_host)
        from alerter import forget_host as forget_alert_history
        forget_alert_history(old_host)
        from host_resolution import forget_source
        forget_source(old_host)
    from metrics_cache import invalidate
    invalidate()
    return {'success': True, 'host': host, 'replaced_host': old_host or None, 'display_host': final_name or host}


def set_host_approval_status_sync(host: str, status: str) -> dict:
    import time
    now_ts = time.time()
    conn = database.get_db_connection()
    with conn:
        if status == 'unblock':
            conn.execute("DELETE FROM host_approvals WHERE host=? AND status='rejected'", (host,))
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


@router.post('/unblock')
async def api_unblock_host(body: HostDecisionPayload, request: Request):
    _same_origin_check(request)
    host = address(body.host.strip())
    return await asyncio.to_thread(set_host_approval_status_sync, host, 'unblock')
