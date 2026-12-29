"""
Main FastAPI application for RSyslog Web.
Integrates Web UI, REST API, WebSockets, and asynchronous Syslog listeners.
"""

import asyncio
import csv
import io
import json
import logging
import re
import time
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Literal

from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from alerter import (
    alert_dispatcher,
    process_alert,
    send_test_alert,
    test_ntfy_config,
    test_telegram_config,
)
from config import config
from database import (
    clear_all_logs,
    delete_logs_older_than,
    get_all_settings,
    get_db_connection,
    get_filter_options,
    get_log_histogram,
    get_logs,
    get_stats,
    init_db,
    insert_log,
    save_all_settings,
)
from syslog_parser import parse_syslog_message
from syslog_server import (
    broadcast_log,
    register_log_subscriber,
    server_manager,
    unregister_log_subscriber,
)
from log_writer import writer as log_writer
from metrics_cache import snapshot, invalidate as invalidate_metrics
from version import get_version_info
from network_utils import get_network_connection_info, is_same_origin_request
from system_metrics import collect_system_metrics

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("rsyslog.main")
# HTTP access messages forwarded back through local syslog can trigger a live-feed loop.
# Keep application/error logging, but suppress per-request access logs for all launch modes.
logging.getLogger("uvicorn.access").disabled = True

# Each browser has its own bounded queue and sender.
_active_websockets = {}


async def websocket_broadcaster(log_entry):
    payload = json.dumps(log_entry)
    for ws, queue in list(_active_websockets.items()):
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            _active_websockets.pop(ws, None)
            # The sender closes this client once its pending send completes/times out.


async def websocket_sender(ws, queue):
    try:
        while ws in _active_websockets:
            payload = await queue.get()
            await asyncio.wait_for(ws.send_text(payload), 3)
    finally:
        _active_websockets.pop(ws, None)
        try:
            await asyncio.wait_for(ws.close(code=1013), 2)
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifecycle: initializes DB, Syslog server, and listeners."""
    logger.info("Initializing RSyslog Web database...")
    init_db()

    # Retention is handled by maintenance after startup. A full-history DELETE
    # here delays HTTP readiness and repeats the maintenance task's first pass.

    # Register broadcaster for real-time live logs
    register_log_subscriber(websocket_broadcaster)

    # Start UDP & TCP Syslog servers
    logger.info("Starting Syslog background listeners...")
    await log_writer.start()
    await alert_dispatcher.start()
    await server_manager.start()

    logger.info(
        f"RSyslog Web started successfully! Open http://{config.WEB_HOST}:{config.WEB_PORT} in your browser."
    )
    from monitoring import maintenance
    maintenance_task = asyncio.create_task(maintenance())
    try:
        yield
    finally:
        maintenance_task.cancel()
        await asyncio.gather(maintenance_task, return_exceptions=True)
        logger.info("Shutting down Syslog listeners...")
        try:
            await server_manager.stop()
        finally:
            await alert_dispatcher.stop()
            await log_writer.stop()
            unregister_log_subscriber(websocket_broadcaster)
        logger.info("RSyslog Web stopped.")



app = FastAPI(
    title="RSyslog Web",
    description="Zentraler Syslog-Empfänger mit strukturierter Tabellenansicht und Alarmierung.",
    version=get_version_info()["version"],
    lifespan=lifespan,
)


app.mount('/assets', StaticFiles(directory=Path(__file__).parent / 'static'), name='assets')


@app.get('/api/updates')
async def api_updates():
    from updates import check_updates
    return await check_updates()


@app.get('/api/updates/status')
async def api_update_status():
    from updates import job_status
    return job_status()


@app.post('/api/updates/start', status_code=202)
async def api_start_update(request: Request):
    from urllib.parse import urlsplit
    from updates import request_update
    origin = request.headers.get('origin')
    if origin:
        parsed_origin = (urlsplit(origin).scheme, urlsplit(origin).netloc)
        direct_target = (request.url.scheme, request.headers.get('host'))
        fwd_proto = (request.headers.get('x-forwarded-proto') or request.url.scheme).split(',')[0].strip()
        fwd_host = (request.headers.get('x-forwarded-host') or request.headers.get('host') or '').split(',')[0].strip()
        if parsed_origin not in (direct_target, (fwd_proto, fwd_host)):
            raise HTTPException(403, 'Updates müssen von derselben Oberfläche gestartet werden')
    if request.headers.get('sec-fetch-site') == 'cross-site' or request.headers.get('x-rsyslog-update') != '1':
        raise HTTPException(403, 'Updates bitte über den Update-Dialog der App starten')
    return await request_update()


class WebhookLogPayload(BaseModel):
    """Schema for direct HTTP Webhook JSON ingestion."""
    level: Optional[str] = Field("INFO", description="DEBUG, INFO, WARN, ERROR, CRITICAL")
    host: Optional[str] = Field(None, description="Sender host/ip")
    app: Optional[str] = Field(None, description="Application or service name")
    facility: Optional[str] = Field("user", description="Syslog facility")
    message: str = Field(..., description="Log message text")
    timestamp: Optional[str] = Field(None, description="ISO timestamp override")


def render_template(template_path):
    """New revisions get fresh local assets even when the browser cached old scripts."""
    revision = get_version_info()['revision']
    content = re.sub(r'((?:src|href)="/assets/[^"?]+)(?:\?[^" ]*)?"',
                     lambda match: f'{match.group(1)}?v={revision}"',
                     template_path.read_text(encoding='utf-8'))
    return HTMLResponse(content=content, headers={'Cache-Control': 'no-store'})


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    """Serves the single-page dashboard HTML."""
    from pathlib import Path

    template_path = Path(__file__).parent / "templates" / "index.html"
    if not template_path.exists():
        raise HTTPException(status_code=404, detail="Dashboard template not found")
    return render_template(template_path)


@app.get("/settings", response_class=HTMLResponse)
async def serve_settings():
    """Serves the dedicated Settings HTML page."""
    from pathlib import Path

    template_path = Path(__file__).parent / "templates" / "settings.html"
    if not template_path.exists():
        raise HTTPException(status_code=404, detail="Settings template not found")
    return render_template(template_path)


@app.get("/guide", response_class=HTMLResponse)
@app.get("/setup", response_class=HTMLResponse)
@app.get("/connect", response_class=HTMLResponse)
async def serve_guide():
    """Serves the remote setup guide with pre-configured IP and connection parameters."""
    from pathlib import Path

    template_path = Path(__file__).parent / "templates" / "guide.html"
    if not template_path.exists():
        raise HTTPException(status_code=404, detail="Guide template not found")
    return render_template(template_path)


@app.get("/api/network-info")
async def api_network_info(request: Request):
    """Returns detected LAN IP addresses and connection ports."""
    req_host = request.headers.get("host", "")
    return get_network_connection_info(req_host)


SECRET_MASK = "********"


def require_same_origin(request: Request, message: str = "Aktion bitte aus derselben App starten.") -> None:
    if not is_same_origin_request(request):
        raise HTTPException(403, message)


def public_settings_payload(settings: Dict[str, Any]) -> Dict[str, Any]:
    masked = dict(settings)
    has_tg = bool(masked.get("telegram_bot_token"))
    has_ntfy = bool(masked.get("ntfy_topic"))
    masked["telegram_bot_token_configured"] = has_tg
    masked["telegram_bot_token"] = SECRET_MASK if has_tg else ""
    masked["ntfy_topic_configured"] = has_ntfy
    masked["ntfy_topic"] = SECRET_MASK if has_ntfy else ""
    return masked


@app.get("/api/logs")
async def api_get_logs(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=500),
    level: Optional[str] = Query(None),
    host: Optional[str] = Query(None),
    app: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    hours: Optional[int] = Query(None, ge=1, le=8760),
    since: Optional[str] = Query(None, max_length=64),
    until: Optional[str] = Query(None, max_length=64),
    sort_by: Literal['received', 'timestamp', 'level', 'host', 'app', 'message'] = Query('received'),
    sort_order: Literal['asc', 'desc'] = Query('desc'),
    exclude_host: Optional[List[str]] = Query(None, max_length=200),
    exclude_level: Optional[List[str]] = Query(None, max_length=20),
):
    """Retrieves paginated and filtered logs."""
    logs, total = await asyncio.to_thread(get_logs,
        page=page,
        per_page=per_page,
        level=level,
        host=host,
        app=app,
        search=search,
        hours=hours,
        since=since,
        until=until,
        sort_by=sort_by,
        sort_order=sort_order,
        exclude_hosts=exclude_host,
        exclude_levels=exclude_level,
    )
    return {
        "logs": logs,
        "total": total,
        "total_capped": total > 10000,
        "page": page,
        "per_page": per_page,
    }


@app.get("/api/logs/histogram")
async def api_get_logs_histogram(
    level: Optional[str] = Query(None),
    host: Optional[str] = Query(None),
    app: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    exclude_host: Optional[List[str]] = Query(None, max_length=200),
    exclude_level: Optional[List[str]] = Query(None, max_length=20),
):
    """Returns 24-hour hourly log counts grouped by severity."""
    cache_key = f"hist:{level}:{host}:{app}:{search}:{tuple(exclude_host or ())}:{tuple(exclude_level or ())}"
    buckets = await asyncio.to_thread(
        snapshot,
        cache_key,
        30,
        lambda: get_log_histogram(
            level=level,
            host=host,
            app=app,
            search=search,
            exclude_hosts=exclude_host,
            exclude_levels=exclude_level,
        ),
    )
    return {"buckets": buckets}


class HostNamePayload(BaseModel):
    host: str = Field(..., min_length=1, max_length=255)
    name: str = Field('', max_length=80)


@app.put('/api/hosts/name')
async def api_set_host_name(payload: HostNamePayload, request: Request):
    require_same_origin(request)
    from database import set_host_alias
    if not payload.host.strip() or any(ord(char) < 32 for char in payload.name):
        raise HTTPException(422, 'Bitte einen gültigen Host und einen einzeiligen Anzeigenamen verwenden')
    result = set_host_alias(payload.host, payload.name)
    invalidate_metrics()
    return result


@app.get("/api/hosts")
async def api_hosts():
    from database import get_monitored_hosts
    return {"hosts": get_monitored_hosts(), "udp_dropped": server_manager.dropped}


@app.get("/api/dashboard/recent")
def dashboard_recent():
    """Bound the first paint to the newest rows even during a cold summary refresh."""
    from database import get_db_connection
    conn = get_db_connection()
    rows = conn.execute("""SELECT id, timestamp, received_at, host, app, level, facility,
        message, COALESCE(raw,message) AS raw, metadata FROM logs ORDER BY id DESC LIMIT 100""")
    latest, attention = [], []
    for row in rows:
        if row['app'] == 'resource-monitor' and row['message'] == 'HEARTBEAT':
            continue
        item = dict(row)
        try:
            item['metadata'] = json.loads(item['metadata'] or '{}')
        except ValueError:
            item['metadata'] = {}
        if len(latest) < 6:
            latest.append(item)
        if item['level'] in ('WARN','WARNING','ERROR','CRITICAL','ALERT','EMERGENCY'):
            attention.append(item)
        if len(attention) >= 6:
            break
    return {'latest': latest, 'attention': attention}


@app.get("/api/dashboard")
async def api_dashboard():
    from monitoring import collect_dashboard_payload
    summary = await asyncio.to_thread(snapshot, 'dashboard', 10, collect_dashboard_payload, 180)
    summary['udp_dropped'] = server_manager.dropped
    return summary


@app.get('/api/system')
async def api_system_metrics():
    result = await asyncio.to_thread(snapshot, 'system', 10, collect_system_metrics)
    result['receiver'] = {
        'udp_dropped': server_manager.dropped,
        'queue_size': server_manager.queue.qsize(),
        'queue_capacity': server_manager.queue.maxsize,
        'tcp_connections': server_manager.active_tcp_clients,
        'udp_listening': server_manager.udp_transport is not None,
        'tcp_listening': server_manager.tcp_server is not None,
        'udp_port': config.SYSLOG_UDP_PORT, 'tcp_port': config.SYSLOG_TCP_PORT,
    }
    result['websocket_clients'] = len(_active_websockets)
    return result


@app.get("/api/stats")
async def api_get_stats():
    """Returns dashboard statistics (totals, counts by level, active hosts)."""
    return await asyncio.to_thread(snapshot, 'stats', 10, get_stats)


@app.get("/api/filters")
async def api_get_filters():
    """Returns distinct hosts and applications for UI dropdown filters."""
    return await asyncio.to_thread(snapshot, 'filters', 120, get_filter_options)


@app.post("/api/logs", status_code=201)
async def api_post_log(request: Request):
    """
    HTTP Webhook endpoint for direct log ingestion.
    Supports both JSON payloads and raw text strings.
    """
    content_type = request.headers.get("content-type", "")
    client_ip = request.client.host if request.client else "webhook"

    if "application/json" in content_type:
        try:
            body = await request.json()
            # If payload is structured JSON
            if isinstance(body, dict) and "message" in body:
                saved = await log_writer.submit(
                    apply_ingestion_rules=True,
                    host=client_ip,
                    metadata={"source_ip": client_ip, "reported_host": body.get("host")},
                    app=body.get("app") or "webhook",
                    level=body.get("level") or "INFO",
                    facility=body.get("facility") or "user",
                    message=body.get("message") or "",
                    raw=json.dumps(body),
                    timestamp=body.get("timestamp"),
                )
            else:
                # Raw JSON object fallback
                saved = await log_writer.submit(
                    apply_ingestion_rules=True,
                    host=client_ip,
                    metadata={"source_ip": client_ip},
                    app="webhook",
                    level="INFO",
                    facility="user",
                    message=json.dumps(body),
                    raw=json.dumps(body),
                )
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}")
    else:
        # Plain text payload
        raw_body = (await request.body()).decode("utf-8", errors="replace")
        from host_resolution import identify_source
        parsed = await asyncio.to_thread(identify_source, parse_syslog_message(raw_body, client_ip=client_ip), client_ip)
        saved = await log_writer.submit(
            apply_ingestion_rules=True,
            host=parsed["host"],
            app=parsed["app"],
            level=parsed["level"],
            facility=parsed["facility"],
            message=parsed["message"],
            raw=parsed["raw"],
            timestamp=parsed["timestamp"],
            metadata=parsed.get("metadata"),
        )

    if saved is None:
        return JSONResponse(status_code=202, content={"success": True, "discarded": True, "reason": "Meldung durch Aufnahmefilter oder Speichergrenze verworfen"})

    # Trigger realtime broadcast and non-blocking alert dispatch
    from monitoring import observe_log
    await observe_log(saved)
    await broadcast_log(saved)
    await alert_dispatcher.submit(saved, process_alert)

    return {"success": True, "log": saved}


@app.post("/api/logs/clear")
async def api_clear_logs(request: Request):
    """Clears all stored logs from the database."""
    require_same_origin(request, "Löschen bitte aus derselben App starten.")
    deleted_count = clear_all_logs()
    invalidate_metrics()
    return {"success": True, "deleted": deleted_count}


@app.get("/api/logs/export")
async def api_export_logs(
    format: str = Query("csv", pattern="^(csv|json)$"),
    level: Optional[str] = Query(None),
    host: Optional[str] = Query(None),
    app: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    hours: Optional[int] = Query(None, ge=1, le=8760),
    since: Optional[str] = Query(None, max_length=64),
    until: Optional[str] = Query(None, max_length=64),
    sort_by: Literal['received', 'timestamp', 'level', 'host', 'app', 'message'] = Query('received'),
    sort_order: Literal['asc', 'desc'] = Query('desc'),
    exclude_host: Optional[List[str]] = Query(None, max_length=200),
    exclude_level: Optional[List[str]] = Query(None, max_length=20),
):
    """Exports matching logs as a downloadable CSV or JSON file."""
    # Retrieve all matching rows (up to 10,000 for export)
    logs, _ = await asyncio.to_thread(get_logs,
        page=1,
        per_page=10000,
        level=level,
        host=host,
        app=app,
        search=search,
        hours=hours,
        since=since,
        until=until,
        sort_by=sort_by,
        sort_order=sort_order,
        exclude_hosts=exclude_host,
        exclude_levels=exclude_level,
    )

    if format == "json":
        content = json.dumps(logs, indent=2, ensure_ascii=False)
        return Response(
            content=content,
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename=syslog-export.json"},
        )
    else:
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID", "Timestamp", "Level", "Host", "Anzeigename", "App", "Facility", "Message"])
        for row in logs:
            writer.writerow([
                row.get("id"),
                row.get("timestamp"),
                row.get("level"),
                row.get("host"),
                row.get("display_host", row.get("host")),
                row.get("app"),
                row.get("facility"),
                row.get("message"),
            ])
        output.seek(0)
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=syslog-export.csv"},
        )


@app.get("/api/version")
async def api_version():
    """Returns application version, revision, and metadata."""
    info = get_version_info()
    info["github_url"] = config.GITHUB_URL
    info["author"] = config.AUTHOR_NAME
    return info


@app.post("/api/test-alert")
async def api_trigger_test_alert(request: Request):
    """Sends a test alert to configured channels (Telegram / Ntfy)."""
    require_same_origin(request)
    results = await send_test_alert()
    return {"success": True, "results": results}


@app.get("/api/settings")
async def api_get_settings():
    """Returns current notification and threshold settings with secrets masked."""
    return JSONResponse(public_settings_payload(get_all_settings()), headers={"Cache-Control": "no-store"})


@app.post("/api/settings")
async def api_save_settings(request: Request):
    """Saves updated notification and threshold settings."""
    require_same_origin(request, "Einstellungen bitte aus derselben App speichern.")
    try:
        body = await request.json()
        if any(str(key).startswith("ai_") for key in body):
            raise ValueError("KI-Einstellungen bitte über /api/ai/settings speichern.")
        if body.get("telegram_bot_token") == SECRET_MASK:
            body.pop("telegram_bot_token", None)
        if body.get("ntfy_topic") == SECRET_MASK:
            body.pop("ntfy_topic", None)
        save_all_settings(body)
        invalidate_metrics()
        settings = get_all_settings()
        if settings.get('retention_days', 0) > 0:
            await asyncio.to_thread(delete_logs_older_than, settings['retention_days'])
        if settings.get('max_database_mb', 0) > 0:
            from storage_policy import trim_database
            await asyncio.to_thread(trim_database)
        invalidate_metrics()
        return {"success": True, "settings": public_settings_payload(settings)}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/settings/test-telegram")
async def api_test_telegram(request: Request):
    """Tests Telegram bot credentials provided in payload (or saved secret if masked)."""
    require_same_origin(request)
    body = await request.json()
    token = body.get("token", "").strip()
    if token == SECRET_MASK:
        token = get_all_settings().get("telegram_bot_token", "").strip()
    chat_id = body.get("chat_id", "").strip()
    res = await test_telegram_config(token, chat_id)
    return res


@app.post("/api/settings/test-ntfy")
async def api_test_ntfy(request: Request):
    """Tests Ntfy configuration provided in payload (or saved topic if masked)."""
    require_same_origin(request)
    body = await request.json()
    topic = body.get("topic", "").strip()
    if topic == SECRET_MASK:
        topic = get_all_settings().get("ntfy_topic", "").strip()
    server = body.get("server", "https://ntfy.sh").strip()
    res = await test_ntfy_config(topic, server)
    return res


class CleanupPayload(BaseModel):
    days: int = Field(0, ge=0, le=3650)
    mode: Literal['retention', 'size'] = 'retention'


@app.post("/api/database/cleanup")
async def api_database_cleanup(body: CleanupPayload, request: Request):
    require_same_origin(request, 'Bereinigung bitte aus derselben App starten.')
    def clean():
        from storage_policy import trim_database, status
        from database import delete_logs_older_than, count_logs_older_than
        # In retention mode, delete in batches of up to 25,000 to keep the HTTP request fast and responsive
        deleted = trim_database() if body.mode == 'size' else delete_logs_older_than(body.days, max_records=25000)
        invalidate_metrics()
        storage = status()
        more_pending = False
        if body.mode == 'size':
            more_pending = bool(storage['limit_bytes'] and storage['used_bytes'] > storage['limit_bytes'] * .9)
        elif body.mode == 'retention' and body.days > 0:
            more_pending = count_logs_older_than(body.days) > 0
        return {'success': True, 'deleted': deleted, 'mode': body.mode, 'storage': storage,
                'more_pending': more_pending}
    return await asyncio.to_thread(clean)


@app.post("/api/database/vacuum")
async def api_database_vacuum(request: Request):
    """Compacts the SQLite database and releases unallocated pages back to the filesystem."""
    require_same_origin(request, 'Operation bitte aus derselben App starten.')
    def do_vacuum():
        from database import get_db_connection, close_db_connection
        import shutil
        import tempfile
        import os
        from pathlib import Path
        db_path = Path(config.DATABASE_PATH).resolve()
        conn = get_db_connection()
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        try:
            conn.execute('PRAGMA auto_vacuum = INCREMENTAL')
        except Exception:
            pass

        use_tmp_vacuum = False
        try:
            db_size = db_path.stat().st_size if db_path.exists() else 0
            disk = shutil.disk_usage(db_path.parent)
            tmp_disk = shutil.disk_usage(tempfile.gettempdir())
            if disk.free < db_size * 1.2 and tmp_disk.free > db_size * 1.2:
                use_tmp_vacuum = True
        except Exception:
            pass

        if use_tmp_vacuum:
            tmp_fd, tmp_path_str = tempfile.mkstemp(prefix="syslog_vac_", suffix=".db")
            os.close(tmp_fd)
            tmp_target = Path(tmp_path_str)
            try:
                if tmp_target.exists():
                    tmp_target.unlink()
                conn.execute(f"VACUUM INTO '{tmp_target.as_posix()}'")
                close_db_connection()
                mode = db_path.stat().st_mode if db_path.exists() else 0o644
                shutil.copyfile(tmp_target, db_path)
                try:
                    os.chmod(db_path, mode)
                except OSError:
                    pass
            finally:
                if tmp_target.exists():
                    try:
                        tmp_target.unlink()
                    except OSError:
                        pass
        else:
            conn.execute('VACUUM')

        invalidate_metrics()
        from storage_policy import status
        return {'success': True, 'storage': status()}
    return await asyncio.to_thread(do_vacuum)


@app.websocket("/ws/logs")
async def websocket_endpoint(websocket: WebSocket):
    """Real-time log streaming WebSocket."""
    await websocket.accept()
    queue = asyncio.Queue(maxsize=100)
    _active_websockets[websocket] = queue
    sender = asyncio.create_task(websocket_sender(websocket, queue))
    try:
        while True:
            # Keep connection open; receive ping or client queries
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _active_websockets.pop(websocket, None)
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)


from ai_analysis import router as ai_router
from log_review import router as review_router
app.include_router(review_router)
app.include_router(ai_router)
from incidents import router as incident_router
app.include_router(incident_router)

from host_management import router as host_management_router
app.include_router(host_management_router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=config.WEB_HOST,
        port=config.WEB_PORT,
        reload=False,
        access_log=False,
    )
