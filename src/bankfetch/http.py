import contextlib
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx

TIMEOUT = httpx.Timeout(30.0, connect=15.0)
ACCEPT_LANGUAGE = "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7"
USER_AGENT_DEFAULT = f"bankfetch/{__import__('bankfetch').__version__}"

_KEY = (
    r"[\w\-]*(?:password|passwd|token|secret|otp|pin(?!dex)|passcode|cupcake|gatekeeper|bluebox|"
    r"encrypted|assessment|login_?id|user_?id|user|cookie|authorization|auth)[\w\-]*|value"
)
_HEADER_RE = re.compile(rf"^(?:{_KEY})$", re.I)
_JSON_RE = re.compile(
    rf'("(?:{_KEY})"\s*:\s*)("(?:[^"\\]|\\.)*"|-?\d[\w.]*)',
    re.I,
)
_FORM_RE = re.compile(rf"((?:^|[?&\s])(?:{_KEY})=)([^&\s]*)", re.I)
_BEARER_RE = re.compile(r"\b(Bearer|Basic|AMAT)\s+[A-Za-z0-9._~+/=\-]+", re.I)
_JWT_RE = re.compile(r"\beyJ[\w\-]{8,}\.[\w\-]+\.[\w\-]*")
MAX_BODY = 1000
LOG_BODY = 4096
DETAIL_FIELDS = ("error", "error_code", "error_description", "message", "code")
DETAIL_MAX = 200
SEP = " \u2013 "


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("***" if _HEADER_RE.match(str(k)) else _scrub(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def redact_text(text: str) -> str:
    stripped = text.strip()
    if stripped[:1] in "{[":
        with contextlib.suppress(ValueError):
            text = json.dumps(_scrub(json.loads(stripped)), ensure_ascii=False)
    text = _JWT_RE.sub("***", text)
    text = _JSON_RE.sub(r'\1"***"', text)
    text = _FORM_RE.sub(r"\1***", text)
    return _BEARER_RE.sub(r"\1 ***", text)


def scrub_literals(text: str, secrets: Sequence[str]) -> str:
    for value in sorted(secrets, key=len, reverse=True):
        if value:
            text = text.replace(value, "***")
    return text


def redact_url(url: str) -> str:
    return redact_text(url)


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {k: ("***" if _HEADER_RE.match(k) else v) for k, v in headers.items()}


def _body(content: bytes, limit: int = MAX_BODY) -> str:
    text = redact_text(content.decode("utf-8", "replace"))
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def error_detail(resp: httpx.Response) -> str:
    """Redacted, truncated error/error_description/message/code of a JSON error body."""
    try:
        body = json.loads(resp.text)
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    parts: list[str] = []
    for key in DETAIL_FIELDS:
        value = body.get(key)
        if value in (None, "") or isinstance(value, bool | list | dict):
            continue
        text = redact_text(str(value))[:DETAIL_MAX]
        parts.append(f"code {text}" if key == "code" else text)
    return SEP.join(parts)


def http_status(resp: httpx.Response) -> str:
    detail = error_detail(resp)
    return f"HTTP {resp.status_code}: {detail}" if detail else f"HTTP {resp.status_code}"


def make_client(
    debug: bool = False,
    log: Callable[[str], None] | None = None,
    file_log: Callable[[str], None] | None = None,
    secrets: Sequence[str] = (),
    **kwargs: Any,
) -> httpx.Client:
    stderr_emit = log or (lambda s: print(s, file=sys.stderr, flush=True))

    def emit(line: str) -> None:
        stderr_emit(line)

    def trace(make: Callable[[int], str]) -> None:
        emit(scrub_literals(make(MAX_BODY), secrets))
        if file_log:
            file_log(scrub_literals(make(LOG_BODY), secrets))

    hooks: dict[str, list[Any]] = {"request": [], "response": []}
    if debug:

        def on_request(req: httpx.Request) -> None:
            trace(lambda n: f"> {req.method} {redact_url(str(req.url))}")
            trace(lambda n: f"> headers {redact_headers(req.headers)}")
            if req.content:
                trace(lambda n: f"> body {_body(req.content, n)}")

        def on_response(resp: httpx.Response) -> None:
            resp.read()
            trace(lambda n: f"< {resp.status_code} {redact_url(str(resp.request.url))}")
            trace(lambda n: f"< headers {redact_headers(resp.headers)}")
            if resp.content:
                trace(lambda n: f"< body {_body(resp.content, n)}")

        hooks["request"].append(on_request)
        hooks["response"].append(on_response)
    kwargs["headers"] = {"Accept-Language": ACCEPT_LANGUAGE, **(kwargs.get("headers") or {})}
    kwargs.setdefault("timeout", TIMEOUT)
    kwargs.setdefault("follow_redirects", False)
    return httpx.Client(event_hooks=hooks, **kwargs)
