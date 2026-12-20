"""
Network utilities for RSyslog Web.
Detects server LAN IP addresses and generates dynamic remote connection links.
"""

import os
import socket
import subprocess
import time
import urllib.parse
from typing import Any, Dict, List, Optional
from config import config

_ip_cache_ts: float = 0.0
_ip_cache_values: List[str] = []


def get_local_ip_addresses(use_cache: bool = False) -> List[str]:
    """Detects available non-loopback IPv4 addresses on the host machine."""
    global _ip_cache_ts, _ip_cache_values
    now = time.monotonic()
    if use_cache and _ip_cache_values and (now - _ip_cache_ts < 300.0):
        return list(_ip_cache_values)
    ips = set()

    # 1. macOS ipconfig probe
    for iface in ["en0", "en1", "en2", "eth0", "wlan0"]:
        try:
            out = subprocess.check_output(
                ["ipconfig", "getifaddr", iface],
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            ).decode().strip()
            if out and not out.startswith("127."):
                ips.add(out)
        except Exception:
            pass

    # 2. Linux hostname -I
    try:
        out = subprocess.check_output(
            ["hostname", "-I"],
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        ).decode().strip()
        for candidate in out.split():
            if candidate and not candidate.startswith("127."):
                ips.add(candidate)
    except Exception:
        pass

    # 3. Standard socket probe
    try:
        host_name = socket.gethostname()
        for ip in socket.gethostbyname_ex(host_name)[2]:
            if not ip.startswith("127."):
                ips.add(ip)
    except Exception:
        pass

    # 4. Outbound socket dummy connect
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        sock_ip = s.getsockname()[0]
        s.close()
        if sock_ip and not sock_ip.startswith("127."):
            ips.add(sock_ip)
    except Exception:
        pass

    sorted_ips = sorted(list(ips))
    result = sorted_ips if sorted_ips else ["127.0.0.1"]
    _ip_cache_ts = now
    _ip_cache_values = list(result)
    return result


def get_dashboard_base_url() -> Optional[str]:
    """Returns base URL for clickable deep links in alerts."""
    explicit = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    ips = get_local_ip_addresses(use_cache=True)
    primary = ips[0] if ips else "127.0.0.1"
    if primary in ("127.0.0.1", "0.0.0.0", "localhost"):
        return None
    return f"http://{primary}:{config.WEB_PORT}"


def build_log_deep_link(host: str, level: str = "ALL", app: str = "") -> Optional[str]:
    """Builds a direct URL into the Logs view filtered for the alerting host/service."""
    base = get_dashboard_base_url()
    if not base:
        return None
    params: Dict[str, str] = {}
    if host and host != "ALL":
        params["host"] = host
    if level and level != "ALL":
        params["level"] = level
    if app and app != "ALL":
        params["app"] = app
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    return f"{base}/{query}#logs"


def get_network_connection_info(request_host: str = "") -> Dict[str, Any]:
    """
    Returns structured connection metadata for remote syslog senders.
    Prioritizes request_host if it is an actual LAN IP or domain.
    """
    available_ips = get_local_ip_addresses()
    
    # Preferred primary IP
    primary_ip = available_ips[0] if available_ips else "127.0.0.1"
    if request_host and request_host.split(":")[0] not in ("localhost", "127.0.0.1", "0.0.0.0"):
        primary_ip = request_host.split(":")[0]

    return {
        "primary_ip": primary_ip,
        "available_ips": available_ips,
        "syslog_udp_port": config.SYSLOG_UDP_PORT,
        "syslog_tcp_port": config.SYSLOG_TCP_PORT,
        "web_port": config.WEB_PORT,
        "webhook_url": f"http://{primary_ip}:{config.WEB_PORT}/api/logs",
        "udp_target": f"{primary_ip}:{config.SYSLOG_UDP_PORT}",
        "tcp_target": f"{primary_ip}:{config.SYSLOG_TCP_PORT}",
    }


def is_same_origin_request(request: Any) -> bool:
    """Validates Same-Origin browser requests, including behind HTTPS / reverse proxies."""
    sec_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_site == "cross-site":
        return False
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    parsed = urllib.parse.urlsplit(origin.lower())
    if not parsed.scheme or not parsed.netloc:
        return False

    req_scheme = (request.url.scheme or "http").lower()
    req_host = (request.headers.get("host") or request.url.netloc or "").split(",")[0].strip().lower()
    allowed = {(req_scheme, req_host), (req_scheme, (request.url.netloc or "").lower())}

    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip().lower()
    if fwd_proto or fwd_host:
        allowed.add((fwd_proto or req_scheme, fwd_host or req_host))
    # Support HTTPS-terminating reverse proxies forwarding Host without X-Forwarded-Proto
    if parsed.scheme == "https" and req_scheme == "http" and not fwd_proto and parsed.netloc == req_host:
        allowed.add(("https", req_host))

    return (parsed.scheme, parsed.netloc) in allowed
