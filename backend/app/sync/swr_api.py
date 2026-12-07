"""Huawei SWR helpers for the sync node: AK/SK login and "make repository public".

* Long-term registry login derived from AK/SK, exactly like
  docker-registry-mirrors' ``swr-login.sh``: user ``<region>@<AK>``, password
  ``hex(HMAC-SHA256(key=SK, msg=AK))``.
* SWR repositories are private when first pushed; anonymous edges can only pull
  public ones. ``make_public`` calls the SWR management API (``UpdateRepo``),
  signed with Huawei's APIG ``SDK-HMAC-SHA256`` scheme. Best effort: callers
  report a failure as a warning, the sync itself already succeeded.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

import httpx

_HOST_RE = re.compile(r"^swr\.([a-z0-9-]+)\.myhuaweicloud\.com$")


def region_of(registry: str) -> str | None:
    match = _HOST_RE.match(registry.split(":")[0])
    return match.group(1) if match else None


def login_from_aksk(registry: str, ak: str, sk: str) -> tuple[str, str]:
    region = region_of(registry)
    if not region:
        raise ValueError(
            f"AK/SK 登录只适用于华为云 SWR（swr.<区域>.myhuaweicloud.com）：{registry}"
        )
    password = hmac.new(sk.encode(), ak.encode(), hashlib.sha256).hexdigest()
    return f"{region}@{ak}", password


def _sign(method: str, url: str, headers: dict[str, str], body: bytes, ak: str, sk: str) -> str:
    parts = urlsplit(url)
    segments = [quote(unquote(seg), safe="-_.~") for seg in parts.path.split("/")]
    canonical_uri = "/".join(segments)
    if not canonical_uri.endswith("/"):
        canonical_uri += "/"
    query = "&".join(sorted(q for q in parts.query.split("&") if q))
    signed = sorted(k.lower() for k in headers)
    canonical_headers = "".join(f"{k}:{headers[_orig(headers, k)].strip()}\n" for k in signed)
    canonical = "\n".join(
        [
            method.upper(),
            canonical_uri,
            query,
            canonical_headers,
            ";".join(signed),
            hashlib.sha256(body).hexdigest(),
        ]
    )
    string_to_sign = "\n".join(
        [
            "SDK-HMAC-SHA256",
            headers[_orig(headers, "x-sdk-date")],
            hashlib.sha256(canonical.encode()).hexdigest(),
        ]
    )
    signature = hmac.new(sk.encode(), string_to_sign.encode(), hashlib.sha256).hexdigest()
    return f"SDK-HMAC-SHA256 Access={ak}, SignedHeaders={';'.join(signed)}, Signature={signature}"


def _orig(headers: dict[str, str], lower: str) -> str:
    return next(k for k in headers if k.lower() == lower)


async def make_public(registry: str, namespace: str, repo: str, ak: str, sk: str) -> None:
    region = region_of(registry)
    if not region:
        raise ValueError("仅华为云 SWR 支持自动设为公开")
    host = f"swr-api.{region}.myhuaweicloud.com"
    # SWR encodes "/" inside repository names as "$".
    encoded = quote(repo.replace("/", "$"), safe="")
    url = f"https://{host}/v2/manage/namespaces/{namespace}/repos/{encoded}"
    body = json.dumps({"is_public": True}).encode()
    headers = {
        "Content-Type": "application/json",
        "Host": host,
        "X-Sdk-Date": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
    }
    headers["Authorization"] = _sign("PATCH", url, headers, body, ak, sk)
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.patch(url, content=body, headers=headers)
    if resp.status_code >= 300:
        raise RuntimeError(f"设为公开失败（HTTP {resp.status_code}）：{resp.text[:200]}")
