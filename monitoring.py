"""Heartbeat-based host status and periodic retention cleanup."""
import asyncio
import logging
import time
import database

logger = logging.getLogger(__name__)


def collect_dashboard_payload():
    """Shared dashboard collector used by HTTP requests and background pre-warming."""
    from storage_policy import status
    summary = database.get_dashboard_summary()
    summary['ingestion'] = database.get_ingestion_metrics()
    summary['storage_policy'] = status()
    summary['measured_at'] = time.time()
    return summary


async def observe_log(log):
    if log.get('app') == 'resource-monitor' and log.get('message') == 'HEARTBEAT':
        await asyncio.to_thread(database.touch_monitored_host, log['host'])


async def maintenance():
    from metrics_cache import refresh as refresh_snapshot
    last_cleanup = 0
    last_storage_warning = float('-inf')
    # Pre-warm the dashboard snapshot immediately on startup so opening or waking
    # a browser tab responds from RAM without waiting on cold disk pages.
    try:
        await asyncio.to_thread(refresh_snapshot, 'dashboard', collect_dashboard_payload)
    except Exception:
        logger.exception('Initial dashboard warm-up failed')
    # Let initial HTTP requests settle before disk-heavy retention/trim runs.
    await asyncio.sleep(30)
    while True:
        # Status/DNS failures must not skip retention or storage enforcement.
        try:
            await asyncio.to_thread(database.mark_offline_hosts)
            await asyncio.to_thread(database.expire_stale_pending_hosts)
        except Exception:
            logger.exception('Host status update failed')
        try:
            if last_cleanup == 0 or time.monotonic() - last_cleanup >= 3600:
                settings = await asyncio.to_thread(database.get_all_settings)
                await asyncio.to_thread(database.delete_logs_older_than, settings['retention_days'])
                last_cleanup = time.monotonic()
        except Exception:
            logger.exception('Retention cleanup failed')
        try:
            from storage_policy import trim_database
            await asyncio.to_thread(trim_database)
        except Exception:
            logger.exception('Size cleanup failed')
        try:
            await asyncio.to_thread(database.ensure_log_counters)
            from analysis_cache import cleanup as cleanup_analyses
            await asyncio.to_thread(lambda: cleanup_analyses(database.get_db_connection()))
            from storage_policy import status
            storage = await asyncio.to_thread(status)
            if storage['warning'] and time.monotonic() - last_storage_warning >= 3600:
                from alerter import process_alert
                entry = await asyncio.to_thread(database.insert_log, host='rsyslog', app='storage-monitor',
                    level='WARN', message=storage['message'])
                await process_alert(entry)
                last_storage_warning = time.monotonic()
            from host_resolution import refresh_known_sources
            await asyncio.to_thread(refresh_known_sources)
        except Exception:
            logger.exception('Background maintenance failed')
        try:
            await asyncio.to_thread(refresh_snapshot, 'dashboard', collect_dashboard_payload)
        except Exception:
            logger.exception('Background dashboard refresh failed')
        await asyncio.sleep(30)
