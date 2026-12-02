"""RU Gateway — HTTP-выход из России через Yandex Cloud Function.

Одна функция, три режима:

1. Без параметров          -> {"ip": ..., "country": ...}   (проверка «я жив»)
2. GET  ?u=<url>&m=<GET>   -> JSON {status, headers, body(base64)}
3. GET  ?u=<url>&raw=1     -> тело ответа как есть (для curl/отладки)
   POST JSON {url, method, headers, body, b64}

Зачем: песочница Кузи выходит в интернет через Испанию. Российские сайты
(FL.ru, Kwork, Avito, Яндекс) отдают капчу и «проблема с IP». Через эту
функцию запрос выходит из пула Яндекса (страна RU), поэтому сайты видят
российского клиента — без VPN, TUN и каких-либо туннелей.

Деплой (Cloud Shell):
    yc serverless function version create \
        --function-id d4e2c9sj0brk7vr3vfl7 \
        --runtime python312 --entrypoint proxy.main \
        --source-path ./gateway.zip --memory 512m \
        --execution-timeout 60s
"""
from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")

# заголовки, которые нельзя/незачем пробрасывать наверх
DROP_REQ = {
    "host", "connection", "content-length", "accept-encoding",
    "proxy-connection", "transfer-encoding", "te", "upgrade",
    "x-real-ip", "x-forwarded-for", "x-ycf-request-id", "x-request-id",
}
# заголовки, которые ломают ответ после того, как мы его распаковали сами
DROP_RESP = {
    "content-encoding", "content-length", "transfer-encoding",
    "connection", "keep-alive",
}

MAX_BYTES = 3_000_000  # больше Cloud Functions всё равно не отдаст


def _b64d(s: str) -> bytes:
    s = s.strip()
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)


_PCT = re.compile(r"%[0-9A-Fa-f]{2}")


def _clean_url(url: str) -> str:
    """Приводит URL к виду, который переварит urllib: IDNA-хост + %-кодирование.

    Уже закодированные последовательности (%XX) не трогаем — иначе двойное
    кодирование ломает кириллические и заэкранированные пути.
    """
    p = urllib.parse.urlsplit(url)
    host = p.hostname or ""
    try:
        host = host.encode("idna").decode()
    except UnicodeError:
        pass
    netloc = host
    if p.port:
        netloc = f"{host}:{p.port}"
    if p.username:
        auth = p.username + (f":{p.password}" if p.password else "")
        netloc = f"{auth}@{netloc}"

    def enc(part: str) -> str:
        out, i = [], 0
        while i < len(part):
            if part[i] == "%" and _PCT.match(part, i):
                out.append(part[i:i + 3])
                i += 3
                continue
            out.append(urllib.parse.quote(part[i], safe="!$&'()*+,;=:@/?"))
            i += 1
        return "".join(out)

    return urllib.parse.urlunsplit(
        (p.scheme, netloc, enc(p.path), enc(p.query), ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Редиректы не глотаем: браузер должен получить 3xx и Set-Cookie сам."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _ip_info(extra: str = "") -> dict:
    """Куда выходит сама функция."""
    try:
        req = urllib.request.Request(
            "https://ipinfo.io/json", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode())
        out = {"ip": d.get("ip"), "country": d.get("country"),
               "city": d.get("city"), "org": d.get("org")}
    except Exception as e:                                   # noqa: BLE001
        out = {"ip": None, "country": None, "error": f"{type(e).__name__}: {e}"}
    if extra:
        out["note"] = extra
    return out


def _json(code: int, payload: dict) -> dict:
    return {
        "statusCode": code,
        "headers": {"content-type": "application/json; charset=utf-8",
                    "access-control-allow-origin": "*"},
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _fetch(url: str, method: str, headers: dict, data: bytes | None) -> dict:
    if not url.startswith(("http://", "https://")):
        return _json(400, {"error": "url must be http(s)"})

    hdrs = {k: v for k, v in (headers or {}).items()
            if k.lower() not in DROP_REQ}
    hdrs.setdefault("User-Agent", UA)
    hdrs["Accept-Encoding"] = "identity"

    url = _clean_url(url)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    started = time.time()
    try:
        with _OPENER.open(req, timeout=45) as r:
            body = r.read(MAX_BYTES + 1)
            status = r.status
            resp_headers = [(k, v) for k, v in r.getheaders()
                            if k.lower() not in DROP_RESP]
    except urllib.error.HTTPError as e:          # 4xx/5xx — это тоже ответ
        body = e.read(MAX_BYTES + 1)
        status = e.code
        resp_headers = [(k, v) for k, v in (e.headers or {}).items()
                        if k.lower() not in DROP_RESP]
    except Exception as e:                                   # noqa: BLE001
        return _json(502, {"error": f"{type(e).__name__}: {e}",
                           "url": url})

    truncated = len(body) > MAX_BYTES
    if truncated:
        body = body[:MAX_BYTES]

    return {
        "status": status,
        "headers": resp_headers,
        "body_b64": base64.b64encode(body).decode(),
        "size": len(body),
        "truncated": truncated,
        "elapsed_ms": int((time.time() - started) * 1000),
        "via": "yandex-cloud-ru",
    }


def main(event: dict, context=None) -> dict:
    event = event or {}
    q = event.get("queryStringParameters") or {}
    method = (event.get("httpMethod") or "GET").upper()

    url = q.get("u") or q.get("url")
    headers = q.get("headers")
    body_b64 = q.get("body")

    if not url and method == "POST":
        raw = event.get("body") or ""
        if event.get("isBase64Encoded"):
            raw = _b64d(raw).decode("utf-8", "replace")
        if raw.strip():
            try:
                spec = json.loads(raw)
            except ValueError:
                return _json(400, {"error": "POST body must be JSON"})
            url = spec.get("url")
            method = (spec.get("method") or "POST").upper()
            headers = spec.get("headers")
            body_b64 = spec.get("body")

    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except ValueError:
            return _json(400, {"error": "headers must be JSON"})

    if not url:
        return _json(200, _ip_info())

    data = _b64d(body_b64) if body_b64 else None
    result = _fetch(url, method, headers or {}, data)
    if result.get("statusCode"):
        return result

    if q.get("raw"):
        return {
            "statusCode": result["status"],
            "headers": {"content-type": "application/octet-stream",
                        "x-gateway-via": "yandex-cloud-ru"},
            "body": result["body_b64"],
            "isBase64Encoded": True,
        }
    return _json(200, result)
