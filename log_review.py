"""Shared annotations and cancellable log browsing."""
import asyncio
import json
import logging
import sqlite3
import threading
import time
from typing import Literal
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
import database as db

router = APIRouter(prefix='/api/review')
State = Literal['new','working','done','ignored']


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS log_review(
        log_id INTEGER PRIMARY KEY REFERENCES logs(id) ON DELETE CASCADE,
        state TEXT DEFAULT 'new', starred INTEGER DEFAULT 0, note TEXT DEFAULT '')""")
    conn.execute("""CREATE TABLE IF NOT EXISTS log_quiet(
        id INTEGER PRIMARY KEY, host TEXT, app TEXT, message TEXT, action TEXT,
        UNIQUE(host,app,message))""")


class Edit(BaseModel):
    ids: list[int] = Field(min_length=1,max_length=500)
    state: State | None = None
    starred: bool | None = None
    note: str | None = Field(None,max_length=2000)


@router.post('/edit')
def edit(body: Edit):
    conn = db.get_db_connection()
    with conn:
        for i in set(body.ids):
            conn.execute('INSERT OR IGNORE INTO log_review(log_id) SELECT id FROM logs WHERE id=?',(i,))
            conn.execute('UPDATE log_review SET state=COALESCE(?,state),starred=COALESCE(?,starred),note=COALESCE(?,note) WHERE log_id=?',
                         (body.state,body.starred,body.note,i))
    return {'ok':True}


class Rule(BaseModel):
    id: int
    action: Literal['hide','discard','remove']


@router.get('/rules')
def rules():
    return [dict(r) for r in db.get_db_connection().execute('SELECT * FROM log_quiet ORDER BY id DESC')]


@router.post('/rules')
def change(body: Rule, request: Request):
    if request.headers.get('x-rsyslog-action') != 'review' or request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(403)
    conn = db.get_db_connection()
    with conn:
        if body.action == 'remove':
            conn.execute('DELETE FROM log_quiet WHERE id=?',(body.id,))
        else:
            row = conn.execute('SELECT host,app,message FROM logs WHERE id=?',(body.id,)).fetchone()
            if not row or row['app']=='resource-monitor':
                raise HTTPException(400,'Monitor-Meldungen sind geschützt oder der Eintrag fehlt.')
            conn.execute('INSERT OR REPLACE INTO log_quiet(host,app,message,action) VALUES(?,?,?,?)',(*row,body.action))
    return rules()


class Query(BaseModel):
    level:str='ALL'
    host:str='ALL'
    app:str='ALL'
    search:str=''
    since:str|None=None
    until:str|None=None
    hours:int|None=None
    exclude_host:list[str]=Field(default_factory=list,max_length=200)
    exclude_level:list[str]=Field(default_factory=list,max_length=30)
    hosts:list[str]=Field(default_factory=list,max_length=200)
    apps:list[str]=Field(default_factory=list,max_length=200)
    levels:list[str]=Field(default_factory=list,max_length=20)
    omit:str=''
    state: State | Literal['starred','all']='all'
    quiet:bool=True
    cursor:int|None=None
    page:int=Field(1,ge=1)
    per_page:int=Field(50,ge=1,le=500)
    sort_by:Literal['received','timestamp','host','level','app','message']='received'
    sort_order:Literal['asc','desc']='desc'


def query(q, count, stop):
    conn=db.get_db_connection()
    started=time.monotonic()
    steps = 0
    def _progress():
        nonlocal steps
        if stop.is_set():
            return 1
        steps += 1
        # Bound count=True to ~40ms of SQLite VM work; large result sets display as "10.000+" without locking worker threads.
        if count and steps > 35:
            return 1
        return 0

    conn.set_progress_handler(_progress,3000)
    try:
        min_id, max_id, window_empty = db._resolve_receipt_id_bounds(conn, since=q.since, until=q.until, hours=q.hours)
        if window_empty:
            return {'total': 0} if count else {'logs': [], 'more': False}
        use_id_bounds = (min_id is not None or max_id is not None) and db.get_total_logs_count_fast(conn) >= 500
        clauses,args=db._build_log_filter_conditions(
            level=q.level,host=q.host,app=q.app,search=q.search,
            hours=None if use_id_bounds else q.hours,
            since=None if use_id_bounds else q.since,
            until=None if use_id_bounds else q.until,
            exclude_hosts=q.exclude_host,exclude_levels=q.exclude_level,
        )
        if min_id is not None:
            clauses.insert(0, 'id >= ?')
            args.insert(0, min_id)
        if max_id is not None:
            clauses.insert(1 if min_id is not None else 0, 'id <= ?')
            args.insert(1 if min_id is not None else 0, max_id)
        for col,items in [('host',q.hosts),('app',q.apps),('level',q.levels)]:
            if items:
                clauses.append(col+' IN ('+','.join('?'*len(items))+')')
                args.extend(items)
        if q.omit:
            clauses.append('instr(lower(message),lower(?))=0')
            args.append(q.omit)
        if q.quiet:
            clauses.append("""NOT (app='resource-monitor' AND message='HEARTBEAT')
                AND NOT (app='systemd' AND (message LIKE 'Starting rsyslog-resource-monitor.service%'
                OR message LIKE 'Finished rsyslog-resource-monitor.service%' OR message='rsyslog-resource-monitor.service: Deactivated successfully.'))""")
            if conn.execute('SELECT 1 FROM log_quiet LIMIT 1').fetchone():
                clauses.append('NOT EXISTS(SELECT 1 FROM log_quiet x WHERE x.host=logs.host AND x.app=logs.app AND x.message=logs.message)')
        if q.state=='starred':
            clauses.append('id IN (SELECT log_id FROM log_review WHERE starred=1)')
        elif q.state!='all':
            if q.state=='new':
                clauses.append("id NOT IN (SELECT log_id FROM log_review WHERE state!='new')")
            else:
                clauses.append('id IN (SELECT log_id FROM log_review WHERE state=?)')
                args.append(q.state)
        direction=q.sort_order.upper()
        if not count and q.cursor is not None and q.sort_by=='received':
            clauses.append('id < ?' if direction=='DESC' else 'id > ?')
            args.append(q.cursor)
        where=' WHERE '+' AND '.join(clauses) if clauses else ''
        if count:
            try:
                total_val = conn.execute(
                    'SELECT COUNT(*) FROM (SELECT 1 FROM logs' + where + ' ORDER BY id DESC LIMIT 10001)',
                    args,
                ).fetchone()[0]
                return {'total': total_val}
            except sqlite3.OperationalError:
                if stop.is_set():
                    raise
                return {'total': 10001}
        order={'received':'id','timestamp':'COALESCE(julianday(timestamp),julianday(received_at))','host':'host COLLATE NOCASE',
               'app':'app COLLATE NOCASE','message':'message COLLATE NOCASE','level':"CASE level WHEN 'DEBUG' THEN 0 WHEN 'INFO' THEN 1 WHEN 'NOTICE' THEN 2 WHEN 'WARN' THEN 3 WHEN 'WARNING' THEN 3 WHEN 'ERROR' THEN 4 WHEN 'CRITICAL' THEN 5 WHEN 'ALERT' THEN 6 ELSE 7 END"}[q.sort_by]
        offset=0 if q.cursor is not None else (q.page-1)*q.per_page
        rows=conn.execute('SELECT * FROM logs'+where+f' ORDER BY {order} {direction},id {direction} LIMIT ? OFFSET ?', [*args,q.per_page+1,offset]).fetchall()
        page_rows = rows[:q.per_page]
        if not page_rows:
            return {'logs': [], 'more': False}
        names=db.get_host_aliases()
        row_ids = [r['id'] for r in page_rows]
        ph = ','.join('?' for _ in row_ids)
        annotations = {
            ar['log_id']: {'state': ar['state'], 'starred': ar['starred'], 'note': ar['note']}
            for ar in conn.execute(f'SELECT log_id,state,starred,note FROM log_review WHERE log_id IN ({ph})', row_ids)
        }
        logs=[]
        for r in page_rows:
            item=dict(r)
            try: item['metadata']=json.loads(item.get('metadata') or '{}')
            except ValueError: item['metadata']={}
            item['display_host']=names.get(r['host'],r['host'])
            if r['id'] in annotations:
                item.update(annotations[r['id']])
            logs.append(item)
        return {'logs':logs,'more':len(rows)>q.per_page}
    finally:
        conn.set_progress_handler(None,0)
        if time.monotonic()-started>2:
            logging.warning('Slow log review query %.2fs count=%s',time.monotonic()-started,count)


@router.post('/list')
async def listing(body: Query, request: Request, count:bool=False):
    stop=threading.Event()
    task=asyncio.create_task(asyncio.to_thread(query,body,count,stop))
    try:
        while not task.done():
            await asyncio.wait([task],timeout=.2)
            if await request.is_disconnected():
                stop.set()
        return await task
    except sqlite3.OperationalError:
        if stop.is_set(): raise HTTPException(499)
        raise
    finally:
        stop.set()
