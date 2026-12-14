"""Start the workstation TLS edge from the shared application image."""

import os
import re
import ssl
from http.client import HTTPSConnection
from pathlib import Path
from string import Template
from urllib.parse import urlsplit


def render_config(prefix: str, gateway: str, port: str) -> str:
    if not re.fullmatch(r"/[A-Za-z0-9_-]+", prefix):
        raise ValueError("STUDIO_WEB_PREFIX must be a single URL segment")
    if not re.fullmatch(r"[0-9]{4,5}", port) or not 1024 <= int(port) <= 65535:
        raise ValueError("TUBER_WORKSTATION_HTTPS_PORT must be a high TCP port (1024–65535)")
    if not re.fullmatch(r"https?://[A-Za-z0-9_.:\[\]-]+(?:/[A-Za-z0-9.%_~/-]*)?", gateway):
        raise ValueError("STUDIO_GATEWAY must be an HTTP(S) base URL")
    upstream = urlsplit(gateway)
    if not upstream.hostname or upstream.port == 0:
        raise ValueError("STUDIO_GATEWAY must identify a valid upstream")
    source = Path(__file__).with_name("workstation.nginx.template").read_text(encoding="utf-8")
    return Template(source).safe_substitute(STUDIO_WEB_PREFIX=prefix, STUDIO_GATEWAY=gateway.rstrip("/"))


def check_health() -> None:
    connection = HTTPSConnection("127.0.0.1", 8443, context=ssl._create_unverified_context(), timeout=3)
    try:
        connection.request("GET", os.environ["STUDIO_WEB_PREFIX"] + "/healthz")
        if connection.getresponse().status != 200:
            raise SystemExit("Workstation edge or Core is not ready")
    finally:
        connection.close()


if __name__ == "__main__":
    path = Path("/run/studio-nginx.conf")
    path.write_text(
        render_config(os.environ["STUDIO_WEB_PREFIX"], os.environ["STUDIO_GATEWAY"], os.environ["STUDIO_HTTPS_PORT"]),
        encoding="utf-8",
    )
    os.execv("/usr/sbin/nginx", ["nginx", "-c", str(path), "-g", "daemon off;"])
