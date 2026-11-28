"""
Alerting system for RSyslog Web.
Dispatches critical notifications to Telegram and/or Ntfy with threshold-based
triggers (e.g., immediate, after 2+ occurrences), host-filtering, and spam cooldowns.
"""

import asyncio
import html
import logging
import time
from typing import Any, Callable, Dict, List, Optional
import httpx
from config import config
import database

logger = logging.getLogger("rsyslog.alerter")

# In-memory history of recent incident timestamps for thresholds: fingerprint -> [ts1, ts2, ...]
_incident_timestamps: Dict[str, List[float]] = {}

# In-memory history of last sent alerts for throttling cooldown: fingerprint -> last_sent_ts
_last_sent_timestamps: Dict[str, float] = {}
_incident_hosts: Dict[str, str] = {}

_http_client: Optional[httpx.AsyncClient] = None
_http_client_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_http_client() -> httpx.AsyncClient:
    """Returns a loop-bound pooled AsyncClient for outbound alert webhooks."""
    global _http_client, _http_client_loop
    loop = asyncio.get_running_loop()
    if _http_client is None or _http_client.is_closed or _http_client_loop is not loop:
        _http_client = httpx.AsyncClient(
            timeout=8.0,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
        _http_client_loop = loop
    return _http_client


async def close_http_client() -> None:
    global _http_client, _http_client_loop
    if _http_client is not None and not _http_client.is_closed:
        try:
            await _http_client.aclose()
        except Exception:
            pass
    _http_client = None
    _http_client_loop = None


class AlertDispatcher:
    """Bounded async background queue decoupling alert HTTP calls from Syslog ingestion."""

    def __init__(self) -> None:
        self.queue: Optional[asyncio.Queue] = None
        self.task: Optional[asyncio.Task] = None
        self.running: bool = False

    async def start(self) -> None:
        if self.task is not None:
            return
        self.queue = asyncio.Queue(maxsize=500)
        self.running = True
        self.task = asyncio.create_task(self._worker())

    async def submit(self, log: Dict[str, Any], handler: Optional[Callable[[Dict[str, Any]], Any]] = None) -> None:
        fn = handler or process_alert
        if not self.running or self.queue is None:
            await fn(log)
            return
        try:
            self.queue.put_nowait((log, fn))
        except asyncio.QueueFull:
            logger.warning("Alert queue full; dropping notification candidate for %s", log.get("host"))

    async def _worker(self) -> None:
        while True:
            item = await self.queue.get()
            if item is None:
                self.queue.task_done()
                return
            log, fn = item
            try:
                await fn(log)
            except Exception:
                logger.exception("Background alert processing failed")
            finally:
                self.queue.task_done()

    async def stop(self) -> None:
        self.running = False
        if self.task and self.queue is not None:
            await self.queue.put(None)
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
            self.queue = None
        await close_http_client()


alert_dispatcher = AlertDispatcher()


def get_severity_score(level: str) -> int:
    """Numerical hierarchy for log severities."""
    hierarchy = {
        "DEBUG": 10,
        "INFO": 20,
        "NOTICE": 25,
        "WARN": 30,
        "WARNING": 30,
        "ERROR": 40,
        "CRITICAL": 50,
        "EMERGENCY": 70,
        "ALERT": 60,
    }
    return hierarchy.get(level.upper(), 20)


def should_evaluate_level(log_level: str, min_level: str) -> bool:
    """Checks if the log level meets or exceeds the configured minimum severity."""
    return get_severity_score(log_level) >= get_severity_score(min_level)


def is_host_ignored(host: str, ignore_list_str: str) -> bool:
    """Checks if host is in the comma-separated ignore list."""
    if not ignore_list_str or not ignore_list_str.strip():
        return False
    ignored = [h.strip().lower() for h in ignore_list_str.split(",") if h.strip()]
    return host.lower() in ignored


def record_incident_and_check_threshold(fingerprint: str, threshold_count: int, window_minutes: int) -> int:
    """
    Records an incident timestamp and returns the count of occurrences within window.
    Cleans up old timestamps.
    """
    now = time.time()
    cutoff = now - (window_minutes * 60)

    if fingerprint not in _incident_timestamps:
        _incident_timestamps[fingerprint] = []

    # Filter out entries older than the window
    _incident_timestamps[fingerprint] = [t for t in _incident_timestamps[fingerprint] if t >= cutoff]
    _incident_timestamps[fingerprint].append(now)
    _incident_timestamps[fingerprint] = _incident_timestamps[fingerprint][-max(100, min(threshold_count, 10000)):]
    if len(_incident_timestamps) > 4096:
        evicted = next(iter(_incident_timestamps))
        _incident_timestamps.pop(evicted)
        _incident_hosts.pop(evicted,None)

    return len(_incident_timestamps[fingerprint])


def is_in_cooldown(fingerprint: str, cooldown_seconds: int) -> bool:
    """Checks if alert is still in the cooldown period."""
    now = time.time()
    last_sent = _last_sent_timestamps.get(fingerprint, 0)
    if now - last_sent < cooldown_seconds:
        return True
    return False


def mark_alert_sent(fingerprint: str) -> None:
    """Updates the last sent timestamp for a given alert fingerprint."""
    _last_sent_timestamps[fingerprint] = time.time()


async def send_telegram_alert(
    log: Dict[str, Any],
    token: str,
    chat_id: str,
    occurrence_count: int = 1,
    window_minutes: int = 5,
) -> bool:
    """Sends a formatted alert message via Telegram Bot API."""
    if not token or not chat_id:
        return False

    level_emoji = "🔥" if log.get("level") in ("CRITICAL", "EMERGENCY", "ALERT") else "⚠️" if get_severity_score(log.get("level", "INFO")) >= 30 else "ℹ️"
    msg_preview = html.escape(str(log.get("message", ""))[:1200])
    host_clean = html.escape(str(log.get("host", "unknown")))
    app_clean = html.escape(str(log.get("app", "syslog")))
    lvl_clean = html.escape(str(log.get("level", "ERROR")))
    ts_clean = html.escape(str(log.get("timestamp", "")))

    threshold_notice = ""
    if occurrence_count > 1:
        threshold_notice = f"\n📊 <b>Schwelle erreicht:</b> {occurrence_count}. Auftreten innerhalb von {window_minutes} Min!\n"

    from network_utils import build_log_deep_link
    deep_link = build_log_deep_link(str(log.get("host", "")), app=str(log.get("app", "")))
    link_html = f'\n\n🔗 <a href="{html.escape(deep_link, quote=True)}">Logs im Dashboard öffnen</a>' if deep_link else ""

    text = (
        f"{level_emoji} <b>Syslog Alarm: {lvl_clean}</b>\n"
        f"{threshold_notice}\n"
        f"🖥 <b>Host:</b> <code>{host_clean}</code>\n"
        f"📦 <b>Dienst:</b> <code>{app_clean}</code>\n"
        f"⏰ <b>Zeit:</b> {ts_clean}\n\n"
        f"📝 <b>Nachricht:</b>\n<pre>{msg_preview}</pre>"
        f"{link_html}"
    )

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    try:
        client = _get_http_client()
        resp = await client.post(url, json=payload)
        if resp.status_code == 200:
            logger.info(f"Telegram alert sent successfully for {host_clean}/{app_clean}")
            return True
        else:
            logger.warning(f"Telegram alert failed ({resp.status_code}): {resp.text}")
    except Exception as e:
        logger.error(f"Error sending Telegram alert: {e}")

    return False


async def send_ntfy_alert(
    log: Dict[str, Any],
    topic: str,
    server: str = "https://ntfy.sh",
    occurrence_count: int = 1,
    window_minutes: int = 5,
) -> bool:
    """Sends a push notification via Ntfy (https://ntfy.sh or self-hosted)."""
    if not topic:
        return False

    srv = (server or "https://ntfy.sh").rstrip("/")
    url = f"{srv}/{topic}"

    is_crit = log.get("level") in ("CRITICAL", "EMERGENCY", "ALERT")
    is_warning = get_severity_score(log.get("level", "INFO")) >= 30
    priority = "5" if is_crit else "4" if is_warning else "3"
    tags = "rotating_light,fire" if is_crit else "warning,bell" if is_warning else "information_source,bell"

    title = f"Syslog {log.get('level')}: {log.get('host')} - {log.get('app')}"
    if occurrence_count > 1:
        title += f" ({occurrence_count}x in {window_minutes}m)"

    from network_utils import build_log_deep_link
    deep_link = build_log_deep_link(str(log.get("host", "")), app=str(log.get("app", "")))
    body = f"[{log.get('timestamp')}]\n{log.get('message')}"
    if deep_link:
        body += f"\n\nDashboard: {deep_link}"

    headers = {
        "Title": title,
        "Priority": priority,
        "Tags": tags,
    }
    if deep_link:
        headers["Click"] = deep_link

    try:
        client = _get_http_client()
        resp = await client.post(url, content=body.encode("utf-8"), headers=headers)
        if resp.status_code == 200:
            logger.info("Ntfy alert sent successfully.")
            return True
        else:
            logger.warning(f"Ntfy alert failed ({resp.status_code}): {resp.text}")
    except Exception as e:
        logger.error(f"Error sending Ntfy alert: {e}")

    return False


async def process_alert(log: Dict[str, Any]) -> None:
    """
    Main alerting pipeline: loads settings, checks level threshold,
    evaluates frequency trigger, applies cooldown, and sends notifications.
    """
    settings = database.get_all_settings()

    host = log.get("host", "unknown")
    if is_host_ignored(host, settings.get("alert_ignore_hosts", "")):
        logger.debug(f"Alert ignored for host: {host}")
        return

    from incidents import is_incident_muted
    if is_incident_muted(host, log.get("app", "syslog"), log.get("level", "INFO"), log.get("message", "")):
        logger.debug(f"Alert muted via incident state for host: {host}")
        return

    from custom_alerts import process_message_rules
    if await process_message_rules(log, settings):
        return

    min_level = settings.get("alert_min_level", "ERROR")
    log_level = log.get("level", "INFO")
    if not should_evaluate_level(log_level, min_level):
        return

    # Evaluate occurrences within the time window
    app = log.get("app", "syslog")
    import hashlib
    import re
    normalized = re.sub(r'\s+', ' ', log.get('message','')).strip()
    fingerprint = hashlib.sha256(f"{host}\0{app}\0{log_level.upper()}\0{normalized}".encode()).hexdigest()
    threshold_count = max(1, int(settings.get("alert_threshold_count", 1)))
    window_minutes = max(1, int(settings.get("alert_threshold_window_minutes", 5)))
    cooldown_seconds = max(5, int(settings.get("alert_throttle_seconds", 30)))

    current_occurrences = record_incident_and_check_threshold(fingerprint, threshold_count, window_minutes)
    _incident_hosts[fingerprint] = host

    # Check if threshold is reached (e.g., at least 2 errors)
    from notification_gate import is_escalation
    escalation = is_escalation(log, cooldown_seconds)
    if current_occurrences < threshold_count and not escalation:
        logger.debug(
            f"Incident recorded for {fingerprint}: {current_occurrences}/{threshold_count} "
            f"(waiting for threshold before alerting)"
        )
        return

    from notification_gate import send
    if settings.get('telegram_enabled') and settings.get('telegram_bot_token') and settings.get('telegram_chat_id'):
        await send(log, 'telegram', lambda: send_telegram_alert(
            log=log, token=settings['telegram_bot_token'], chat_id=settings['telegram_chat_id'],
            occurrence_count=current_occurrences, window_minutes=window_minutes), cooldown_seconds)
    if settings.get('ntfy_enabled') and settings.get('ntfy_topic'):
        await send(log, 'ntfy', lambda: send_ntfy_alert(
            log=log, topic=settings['ntfy_topic'], server=settings.get('ntfy_server','https://ntfy.sh'),
            occurrence_count=current_occurrences, window_minutes=window_minutes), cooldown_seconds)


async def test_telegram_config(token: str, chat_id: str) -> Dict[str, Any]:
    """Tests specified Telegram credentials."""
    if not token or not chat_id:
        return {"success": False, "error": "Bot-Token oder Chat-ID fehlt."}

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": "✅ <b>RSyslog Web Testnachricht</b>\nDie Verbindung zu deinem Telegram-Bot ist erfolgreich eingerichtet!",
        "parse_mode": "HTML",
    }
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                return {"success": True, "message": "Testnachricht erfolgreich an Telegram gesendet!"}
            else:
                return {"success": False, "error": f"Telegram API Fehler ({resp.status_code}): {resp.text}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def test_ntfy_config(topic: str, server: str = "https://ntfy.sh") -> Dict[str, Any]:
    """Tests specified Ntfy configuration."""
    if not topic:
        return {"success": False, "error": "Ntfy-Thema (Topic) fehlt."}

    srv = (server or "https://ntfy.sh").rstrip("/")
    url = f"{srv}/{topic}"

    headers = {
        "Title": "RSyslog Web Testnachricht",
        "Priority": "4",
        "Tags": "white_check_mark,bell",
    }
    body = "Die Verbindung zu Ntfy ist erfolgreich eingerichtet! Du empfängst ab sofort Syslog-Benachrichtigungen."

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, content=body.encode("utf-8"), headers=headers)
            if resp.status_code == 200:
                return {"success": True, "message": "Testnachricht erfolgreich an Ntfy gesendet!"}
            else:
                return {"success": False, "error": f"Ntfy Fehler ({resp.status_code}): {resp.text}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def send_test_alert() -> Dict[str, Any]:
    """Test function using current saved settings."""
    settings = database.get_all_settings()
    results = {}

    if settings.get("telegram_enabled") and settings.get("telegram_bot_token") and settings.get("telegram_chat_id"):
        res = await test_telegram_config(settings["telegram_bot_token"], settings["telegram_chat_id"])
        results["telegram"] = True if res["success"] else res["error"]
    else:
        results["telegram"] = "Telegram ist deaktiviert oder unvollständig."

    if settings.get("ntfy_enabled") and settings.get("ntfy_topic"):
        res = await test_ntfy_config(settings["ntfy_topic"], settings.get("ntfy_server", "https://ntfy.sh"))
        results["ntfy"] = True if res["success"] else res["error"]
    else:
        results["ntfy"] = "Ntfy ist deaktiviert oder Thema ist leer."

    return results


def forget_host(host):
    for fingerprint, source in list(_incident_hosts.items()):
        if source == host:
            _incident_hosts.pop(fingerprint,None)
            _incident_timestamps.pop(fingerprint,None)
            _last_sent_timestamps.pop(fingerprint,None)
