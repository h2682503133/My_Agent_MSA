"""Smoke test for per-profile HTTPS proxy routing."""

import os
import sys
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.provider_client import ProviderClient  # noqa: E402

relay = os.getenv("CQU_PROXY_URL", "").strip()
if not relay:
    raise SystemExit("set CQU_PROXY_URL to the restricted relay, e.g. http://host.docker.internal:9444")

profile = {
    "provider": "openai_compatible",
    "api_url": "https://tokens.cqu.edu.cn/api/hss-model/v1/chat/completions",
    "model": "deepseek-v4.1-flash-1214",
    "api_key": "",
    "proxy_url": relay,
    "temperature": 0,
}
# Verification uses a harmless 404 route; no key is read or sent.
probe_url = "https://tokens.cqu.edu.cn/__cqu_relay_connectivity_probe__"
headers = {}
try:
    ProviderClient()._request(
        "GET", probe_url, headers, {}, proxy_url=profile["proxy_url"]
    )
except Exception as exc:
    # Expected: the probe path is not a CQU API route. A provider HTTP error means
    # CONNECT + TLS + HTTP all completed; network/proxy errors are re-raised too,
    # so distinguish by the HTTP status text.
    if "HTTP 404" not in str(exc):
        raise
    print("CQU HTTPS probe: HTTP 404 (expected; CONNECT/TLS reached CQU)")
print("TLS destination:", urlparse(probe_url).hostname)
