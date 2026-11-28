"""Persistent groups of repeated warnings/errors with explicit resolution state."""
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

LEVELS = ('WARN','WARNING','ERROR','CRITICAL','ALERT','EMERGENCY')
router = APIRouter(prefix='/api/incidents')


def compute_fingerprint(host: str, app: str, level: str, message: str) -> str:
    normalized = re.sub(r'\s+', ' ', str(message or '')).strip()
    return hashlib.sha256(json.dumps([host, app, level, normalized], ensure_ascii=False).encode()).hexdigest()


def is_incident_muted(host: str, app: str, level: str, message: str) -> bool:
    """Returns True if the matching incident is explicitly ignored or actively muted."""
    lvl = str(level or '').upper().strip()
    if lvl not in LEVELS:
        return False
    try:
        from database import get_db_connection
        conn = get_db_connection()
        fp = compute_fingerprint(host, app, lvl, message)
        row = conn.execute('SELECT status, muted_until FROM incidents WHERE fingerprint=?', (fp,)).fetchone()
        if not row:
            return False
        if row['status'] == 'ignored':
            if row['muted_until'] is None or row['muted_until'] > time.time():
                return True
        if row['muted_until'] is not None and row['muted_until'] > time.time():
            return True
    except Exception:
        return False
    return False


def record(conn, entry):
    if entry['level'] not in LEVELS:
        return
    fingerprint = compute_fingerprint(entry['host'], entry['app'], entry['level'], entry['message'])
    seen = entry.get('received_at') or entry['timestamp']
    now_ts = time.time()
    conn.execute('''INSERT INTO incidents(fingerprint,host,app,level,message,first_seen,last_seen,occurrences,status,muted_until)
        VALUES(?,?,?,?,?,?,?,?, 'open', NULL) ON CONFLICT(fingerprint) DO UPDATE SET
        first_seen=MIN(first_seen,excluded.first_seen), last_seen=MAX(last_seen,excluded.last_seen),
        occurrences=occurrences+excluded.occurrences,
        status=CASE
            WHEN incidents.status='ignored' AND (incidents.muted_until IS NULL OR incidents.muted_until > ?) THEN 'ignored'
            WHEN incidents.muted_until IS NOT NULL AND incidents.muted_until > ? THEN incidents.status
            ELSE 'open'
        END,
        resolved_at=CASE
            WHEN (incidents.status='ignored' AND (incidents.muted_until IS NULL OR incidents.muted_until > ?))
                 OR (incidents.muted_until IS NOT NULL AND incidents.muted_until > ?) THEN incidents.resolved_at
            ELSE NULL
        END,
        muted_until=CASE
            WHEN incidents.muted_until IS NOT NULL AND incidents.muted_until <= ? THEN NULL
            ELSE incidents.muted_until
        END''',
        (fingerprint,entry['host'],entry['app'],entry['level'],entry['message'][:4000],seen,seen,entry.get('occurrences',1),
         now_ts, now_ts, now_ts, now_ts, now_ts))


def initialize(conn):
    with conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS incidents(
            fingerprint TEXT PRIMARY KEY,host TEXT NOT NULL,app TEXT NOT NULL,level TEXT NOT NULL,
            message TEXT NOT NULL,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,
            occurrences INTEGER NOT NULL,status TEXT NOT NULL,resolved_at TEXT,muted_until REAL)''')
        cols = {row['name'] for row in conn.execute('PRAGMA table_info(incidents)')}
        if 'muted_until' not in cols:
            conn.execute('ALTER TABLE incidents ADD COLUMN muted_until REAL')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status,last_seen)')
    if conn.execute("SELECT 1 FROM settings WHERE key='migration_incidents_v1'").fetchone():
        return
    progress = conn.execute("SELECT value FROM settings WHERE key='migration_incidents_cursor'").fetchone()
    last_id = int(progress[0]) if progress else 0
    while True:
        rows = conn.execute("SELECT id,host,app,level,message,timestamp,received_at FROM logs WHERE id>? AND level IN ('WARN','WARNING','ERROR','CRITICAL','ALERT','EMERGENCY') ORDER BY id LIMIT 1000",(last_id,)).fetchall()
        if not rows: break
        with conn:
            for row in rows:
                record(conn,dict(row)); last_id=row['id']
            conn.execute("INSERT INTO settings(key,value) VALUES('migration_incidents_cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(last_id),))
    with conn:
        conn.execute("INSERT INTO settings(key,value) VALUES('migration_incidents_v1','done')")
        conn.execute("DELETE FROM settings WHERE key='migration_incidents_cursor'")


def open_count():
    from database import get_db_connection
    return get_db_connection().execute("SELECT COUNT(*) FROM incidents WHERE status='open'").fetchone()[0]


def ignored_count():
    from database import get_db_connection
    now_ts = time.time()
    return get_db_connection().execute(
        "SELECT COUNT(*) FROM incidents WHERE status='ignored' AND (muted_until IS NULL OR muted_until > ?)",
        (now_ts,)
    ).fetchone()[0]


@router.get('')
async def listing(state:Literal['open','resolved','ignored','all']='open', search:str=Query('',max_length=1000), page:int=Query(1,ge=1), per_page:int=Query(50,ge=1,le=200)):
    from database import get_db_connection, get_host_aliases
    conn=get_db_connection(); clauses=[]; params=[]
    now_ts = time.time()
    # Clean up expired temporary mutes lazily so status filters stay accurate
    with conn:
        conn.execute("UPDATE incidents SET status='resolved', muted_until=NULL WHERE status='ignored' AND muted_until IS NOT NULL AND muted_until <= ?", (now_ts,))
    if state!='all': clauses.append('status=?'); params.append(state)
    if search.strip():
        clauses.append('(host LIKE ? OR app LIKE ? OR message LIKE ? OR EXISTS(SELECT 1 FROM host_aliases WHERE host_aliases.host=incidents.host AND name LIKE ?))')
        params.extend(['%'+search.strip()+'%']*4)
    where=' WHERE '+' AND '.join(clauses) if clauses else ''
    total=conn.execute('SELECT COUNT(*) FROM incidents'+where,params).fetchone()[0]
    rows=[dict(row) for row in conn.execute('SELECT * FROM incidents'+where+' ORDER BY last_seen DESC LIMIT ? OFFSET ?',params+[per_page,(page-1)*per_page])]
    aliases=get_host_aliases()
    for row in rows: row['display_host']=aliases.get(row['host'],row['host'])
    return {'incidents':rows,'total':total,'page':page,'per_page':per_page,'open_count':open_count(),'ignored_count':ignored_count()}


class State(BaseModel):
    status:Literal['open','resolved','ignored']
    mute_hours:Optional[int]=Field(None,ge=1,le=8760)


@router.post('/{fingerprint}')
async def change(fingerprint:str, body:State, request:Request):
    from database import get_db_connection
    from metrics_cache import invalidate
    origin=request.headers.get('origin')
    if request.headers.get('sec-fetch-site')=='cross-site' or (origin and origin.rstrip('/')!=str(request.base_url).rstrip('/')):
        raise HTTPException(403,'Vorfälle bitte aus derselben App bearbeiten.')
    conn=get_db_connection()
    now_iso=datetime.now(timezone.utc).isoformat()
    muted_until=(time.time() + body.mute_hours * 3600) if (body.status=='ignored' and body.mute_hours) else None
    resolved_at=now_iso if body.status in ('resolved','ignored') else None
    with conn:
        result=conn.execute('UPDATE incidents SET status=?,resolved_at=?,muted_until=? WHERE fingerprint=?',
            (body.status,resolved_at,muted_until,fingerprint))
    if not result.rowcount: raise HTTPException(404,'Vorfall nicht gefunden.')
    invalidate()
    return {'success':True,'status':body.status,'muted_until':muted_until}
