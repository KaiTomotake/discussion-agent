from __future__ import annotations

import base64
import datetime
import email.utils
import http.client
import json
import math
import os
import pathlib
import sys
import time
import typing
import urllib.parse
import urllib.request

ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_BETA = "experimental-cc-routine-2026-04-01"
CONNECT_TIMEOUT_SECONDS = 10

SUPPORTED_EVENTS = ("discussion", "discussion_comment")
SUPPORTED_ACTION = "created"

RETRYABLE_STATUSES = frozenset({408, 429, 503, 529})
UNCERTAIN_STATUSES = frozenset({500, 502, 504})

DISCUSSION_FIELDS = (
    "number",
    "id",
    "node_id",
    "html_url",
    "state",
    "created_at",
    "updated_at",
)
COMMENT_FIELDS = ("id", "node_id", "html_url", "parent_id", "created_at", "updated_at")
METADATA_NOTE = "Content is not included. Fetch it from GitHub if needed."
DUPLICATE_HINT = (
    "Not retrying to avoid a duplicate session. "
    "Check claude.ai/code before re-running this job."
)


class NotSent(Exception):
    pass


class Uncertain(Exception):
    pass


def escape_command(message: str) -> str:
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def log(level: str, message: str) -> None:
    print(f"::{level}::{escape_command(message)}", flush=True)


def fail(message: str) -> typing.NoReturn:
    log("error", message)
    sys.exit(1)


def required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        fail(f"{name} is not set")
    return value


def env_positive_number(name: str) -> float:
    raw = os.environ.get(name)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        fail(f"{name} must be a number: {raw!r}")
    if not math.isfinite(value) or value <= 0:
        fail(f"{name} must be a finite number greater than 0: {raw!r}")
    return value


def env_positive_int(name: str) -> int:
    raw = os.environ.get(name)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        fail(f"{name} must be an integer: {raw!r}")
    if value < 1:
        fail(f"{name} must be 1 or greater: {raw!r}")
    return value


def env_bool(name: str) -> bool:
    raw = (os.environ.get(name) or "false").strip().lower()
    if raw not in ("true", "false"):
        fail(f"{name} must be true or false: {raw!r}")
    return raw == "true"


def env_set(name: str) -> frozenset[str]:
    raw = os.environ.get(name) or ""
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


def skip_reason(
    event: str,
    payload: dict[str, typing.Any],
    ignored_senders: frozenset[str],
    allowed_associations: frozenset[str],
) -> str | None:
    action = payload.get("action")
    if action != SUPPORTED_ACTION:
        return f"Ignored the {action!r} action (only {SUPPORTED_ACTION!r} fires the task)"
    sender = str((payload.get("sender") or {}).get("login") or "")
    if sender.lower() in ignored_senders:
        return f"Ignored an event from {sender}"
    if allowed_associations:
        subject = payload.get("comment" if event == "discussion_comment" else "discussion")
        association = str((subject or {}).get("author_association") or "NONE")
        if association.lower() not in allowed_associations:
            return f"Ignored an event from {sender} ({association})"
    return None


def is_scalar(value: typing.Any) -> bool:
    return value is not None and not isinstance(value, (dict, list))


def format_value(value: typing.Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def header(event: str, run: str, payload: dict[str, typing.Any]) -> str:
    lines = ["GitHub webhook event", f"event: {event}"]
    if payload.get("action"):
        lines.append(f"action: {payload['action']}")
    lines += [
        f"run: {run}",
        f"repository: {(payload.get('repository') or {}).get('full_name') or ''}",
        f"sender: {(payload.get('sender') or {}).get('login') or ''}",
    ]
    return "\n".join(lines)


def object_metadata(
    name: str, fields: typing.Iterable[str], payload: dict[str, typing.Any]
) -> typing.Iterator[str]:
    obj = payload.get(name)
    if not isinstance(obj, dict):
        return
    for field in fields:
        value = obj.get(field)
        if is_scalar(value):
            yield f"{name}.{field}: {format_value(value)}"
    author = (obj.get("user") or {}).get("login")
    if author:
        yield f"{name}.author: {author}"


def build_text(event: str, run: str, payload: dict[str, typing.Any]) -> str:
    lines = [
        *object_metadata("discussion", DISCUSSION_FIELDS, payload),
        *object_metadata("comment", COMMENT_FIELDS, payload),
    ]
    text = header(event, run, payload)
    if lines:
        text += "\n\nMetadata:\n" + "\n".join(lines)
    return text + "\n\n" + METADATA_NOTE


def describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def open_connection(
    url: urllib.parse.SplitResult,
) -> tuple[http.client.HTTPConnection, str, dict[str, str]]:
    https = url.scheme == "https"
    port = url.port or (443 if https else 80)
    target = urllib.parse.urlunsplit(("", "", url.path or "/", url.query, ""))
    connection_class = http.client.HTTPSConnection if https else http.client.HTTPConnection

    proxy = None
    if not urllib.request.proxy_bypass(url.hostname or ""):
        proxy = urllib.request.getproxies().get(url.scheme)
    if not proxy:
        connection = connection_class(url.hostname, port, timeout=CONNECT_TIMEOUT_SECONDS)
        return connection, target, {}

    proxy_url = urllib.parse.urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    if proxy_url.scheme != "http" or not proxy_url.hostname:
        fail(f"Only http:// proxies are supported: {proxy_url.scheme}://{proxy_url.hostname}")
    proxy_headers = {}
    if proxy_url.username:
        credentials = (
            f"{urllib.parse.unquote(proxy_url.username)}:"
            f"{urllib.parse.unquote(proxy_url.password or '')}"
        )
        proxy_headers["Proxy-Authorization"] = (
            "Basic " + base64.b64encode(credentials.encode()).decode()
        )
    proxy_port = proxy_url.port or 80
    if https:
        connection = connection_class(
            proxy_url.hostname, proxy_port, timeout=CONNECT_TIMEOUT_SECONDS
        )
        connection.set_tunnel(url.hostname, port, headers=proxy_headers)
        return connection, target, {}
    connection = http.client.HTTPConnection(
        proxy_url.hostname, proxy_port, timeout=CONNECT_TIMEOUT_SECONDS
    )
    return connection, urllib.parse.urlunsplit(url._replace(fragment="")), proxy_headers


def post(
    url: urllib.parse.SplitResult,
    body: bytes,
    headers: dict[str, str],
    read_timeout: float,
) -> tuple[int, str | None, bytes]:
    connection, target, extra_headers = open_connection(url)
    try:
        try:
            connection.connect()
        except (OSError, http.client.HTTPException) as exc:
            raise NotSent(describe(exc)) from exc
        connection.sock.settimeout(read_timeout)
        try:
            connection.request("POST", target, body=body, headers={**headers, **extra_headers})
            response = connection.getresponse()
            return response.status, response.getheader("Retry-After"), response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise Uncertain(describe(exc)) from exc
    finally:
        connection.close()


def parse_retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return 0.0
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        seconds = (when - now).total_seconds()
    return seconds if seconds > 0 else 0.0


def error_message(body: bytes) -> str:
    try:
        error = json.loads(body).get("error") or {}
        return f"{error.get('type', 'error')}: {error.get('message', '')}".strip()
    except (ValueError, AttributeError):
        return body[:300].decode("utf-8", "replace")


def report_success(body: bytes) -> None:
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    session = (
        data.get("claude_code_session_url")
        or data.get("claude_code_session_id")
        or "unknown"
    )
    log("notice", f"Sent. Session: {session}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"Claude Code session: {session}\n")


def backoff(attempt: int, base: float, maximum: float) -> float:
    return min(base * 2 ** min(attempt - 1, 64), maximum)


def fire(
    url: urllib.parse.SplitResult,
    token: str,
    text: str,
    *,
    max_attempts: int,
    backoff_base: float,
    backoff_max: float,
    request_timeout: float,
    retry_uncertain: bool,
) -> None:
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "anthropic-version": ANTHROPIC_VERSION,
        "anthropic-beta": ANTHROPIC_BETA,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "discussion-agent",
    }

    attempt = 0
    while True:
        attempt += 1
        retry_after = 0.0
        try:
            status, retry_after_header, content = post(url, body, headers, request_timeout)
        except NotSent as exc:
            reason = f"Could not connect: {exc}"
        except Uncertain as exc:
            if not retry_uncertain:
                fail(f"Could not confirm whether the request was sent ({exc}). {DUPLICATE_HINT}")
            reason = f"No response after sending: {exc}"
        else:
            if 200 <= status < 300:
                report_success(content)
                return
            reason = f"HTTP {status} {error_message(content)}"
            if status in UNCERTAIN_STATUSES:
                if not retry_uncertain:
                    fail(f"{reason}. The request may have started a session. {DUPLICATE_HINT}")
            elif status not in RETRYABLE_STATUSES:
                fail(reason)
            retry_after = parse_retry_after(retry_after_header)

        if attempt >= max_attempts:
            fail(f"Gave up after {attempt} attempts: {reason}")
        if retry_after > backoff_max:
            fail(
                f"{reason}. The API asked to wait {retry_after:.0f}s, "
                f"longer than backoff_max_seconds ({backoff_max:.0f}s)"
            )
        wait = max(backoff(attempt, backoff_base, backoff_max), retry_after)
        log("warning", f"Retrying in {wait:.0f}s (attempt {attempt} of {max_attempts}): {reason}")
        time.sleep(wait)


def main() -> None:
    if sys.version_info < (3, 10):
        fail("Python 3.10 or later is required")

    event = required_env("GITHUB_EVENT_NAME")
    if event not in SUPPORTED_EVENTS:
        fail(f"Unsupported event: {event} (only {', '.join(SUPPORTED_EVENTS)})")

    fire_url = required_env("ROUTINE_FIRE_URL")
    url = urllib.parse.urlsplit(fire_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        fail("ROUTINE_FIRE_URL must be an http or https URL")
    token = required_env("ROUTINE_TOKEN")
    options = {
        "max_attempts": env_positive_int("MAX_ATTEMPTS"),
        "backoff_base": env_positive_number("BACKOFF_BASE_SECONDS"),
        "backoff_max": env_positive_number("BACKOFF_MAX_SECONDS"),
        "request_timeout": env_positive_number("REQUEST_TIMEOUT_SECONDS"),
        "retry_uncertain": env_bool("RETRY_UNCERTAIN"),
    }
    ignored_senders = env_set("IGNORED_SENDERS")
    allowed_associations = env_set("ALLOWED_ASSOCIATIONS")

    payload = json.loads(
        pathlib.Path(required_env("GITHUB_EVENT_PATH")).read_text(encoding="utf-8")
    )
    reason = skip_reason(event, payload, ignored_senders, allowed_associations)
    if reason:
        log("notice", reason)
        return

    text = build_text(event, os.environ.get("GITHUB_RUN_ID", ""), payload)
    print(f"Built the text: {len(text)} characters", flush=True)
    fire(url, token, text, **options)


if __name__ == "__main__":
    main()
