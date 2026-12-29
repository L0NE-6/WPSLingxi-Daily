#!/usr/bin/env python3
"""WPS Lingxi Daily - multi-account daily check-in and balance verification."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import requests

VERSION = "1.2.0"
PRIMARY_BASE = "https://lingxi.wps.cn"
FALLBACK_BASE = "https://lingxi.kdocs.cn"
TASKS_PATH = "/api/public/v1/tasks"
BALANCE_PATH = "/api/public/v1/credits/balance"
CHECKIN_KEY = "daily_check_in"
DEFAULT_TIMEOUT = 20
COOKIECLOUD_TIMEOUT = 30
BEIJING = timezone(timedelta(hours=8))
AGENT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Lingxi Claw/1.3.36 Chrome/144.0.7559.236 "
    "Electron/40.8.2 Safari/537.36"
)
ONE_TIME_TASK_TEXT = "请用两三句话介绍一下你自己，包括你擅长的任务类型"
TASKS_PLANS_PATH = "/api/aioffice/v1/sessions/plans"
COWORK_SESSIONS_PATH = "/api/aioffice/v1/cowork/sessions"
CREDITS_RUNS_PATH = "/api/public/v1/credits/runs"
AGENT_CHAT_PATH = "/api/public/v1/agent-runtime/chat/completions"
IMCHAT_CHANNELS_PATH = "/api/imchat/v1/channels"
MONTHLY_PRIVILEGE_PATH = "/api/public/v1/privileges/monthly"
MONTHLY_STATUS_PATH = MONTHLY_PRIVILEGE_PATH + "/status"
MONTHLY_AUTO_CLAIM_PATH = MONTHLY_PRIVILEGE_PATH + "/auto_claim"
MONTHLY_CLAIM_PATH = MONTHLY_PRIVILEGE_PATH + "/claim"

_SECRET_RE = re.compile(
    r"(?i)(cookie|wps_sid|authorization|token|uuid|password)(\s*[:=]\s*)([^\s;,]+)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization|proxy-authorization)(\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+"
)
_COOKIE_HEADER_RE = re.compile(r"(?i)\b(cookie|set-cookie)(\s*[:=]\s*)[^\r\n]+")
_COOKIE_PAIR_RE = re.compile(
    r"(?i)\b("
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|wps_sid|uid|token|"
    r"uuid|password|key|session|csrf|jwt"
    r")=([^;\s&]+)"
)
_URL_RE = re.compile(r"(?i)\bhttps?://[^\s\"'<>]+")
_UUID_RE = re.compile(
    r"(?i)\b(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32})\b"
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(^|[_-])("
    r"cookie|wps_sid|authorization|token|uuid|password|secret|webhook|bark|"
    r"uid|session|csrf|jwt|api[_-]?key"
    r")($|[_-])"
)


class WpsError(Exception):
    pass


class NetworkError(WpsError):
    pass


class ProtocolError(WpsError):
    pass


class AuthError(WpsError):
    pass


class ApiError(WpsError):
    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        code: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class CookieCloudError(ValueError):
    pass


class CookieCloudDependencyError(CookieCloudError):
    pass


@dataclass(frozen=True)
class Account:
    label: str
    cookie: str
    error: str = ""


@dataclass(frozen=True)
class CookieCloudProfile:
    label: str
    url: str = field(repr=False)
    uuid: str = field(repr=False)
    password: str = field(repr=False)


@dataclass
class AccountResult:
    account: Account
    ok: bool
    outcome: str
    message: str
    credit: float = 0
    detail: Dict[str, Any] = field(default_factory=dict)


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (LookupError, ValueError):
            pass


def _sanitize(text: Any, limit: int = 300) -> str:
    value = _COOKIE_HEADER_RE.sub(r"\1\2[redacted]", str(text))
    value = value.replace("\r", " ").replace("\n", " ").strip()
    value = _AUTH_HEADER_RE.sub(r"\1\2[redacted]", value)
    value = _SECRET_RE.sub(r"\1\2[redacted]", value)
    value = _COOKIE_PAIR_RE.sub(r"\1=[redacted]", value)
    value = _URL_RE.sub("[redacted-url]", value)
    value = _UUID_RE.sub("[redacted-uuid]", value)
    return value[:limit]


def _sanitize_label(label: Any) -> str:
    raw = str(label)
    if "://" in raw or re.search(r"(?i)\buuid\b", raw):
        return "[redacted-label]"
    return _sanitize(raw, limit=80)


def _sanitize_detail(value: Any) -> Any:
    if isinstance(value, dict):
        name = value.get("name")
        redact_value = isinstance(name, str) and bool(_SENSITIVE_KEY_RE.search(name))
        return {
            str(key): (
                "[redacted]"
                if _SENSITIVE_KEY_RE.search(str(key))
                or (redact_value and str(key).lower() == "value")
                else _sanitize_detail(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_detail(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_detail(item) for item in value]
    if isinstance(value, str):
        return _sanitize(value, limit=2000)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _sanitize(value, limit=2000)


def _split_entries(raw: str) -> List[str]:
    if not raw:
        return []
    return [item.strip() for item in re.split(r"[\r\n&]+", raw) if item.strip()]


def _normalize_cookie(value: str) -> str:
    text = value.strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if not text or len(text) > 8192 or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("invalid cookie")
    if not re.search(r"(?i)(?:^|;\s*)wps_sid\s*=", text):
        if ";" in text:
            raise ValueError("cookie must contain wps_sid")
        text = "wps_sid=" + text
    return text


def parse_accounts(raw: str) -> List[Account]:
    accounts: List[Account] = []
    for index, entry in enumerate(_split_entries(raw), 1):
        if entry.startswith("#"):
            continue
        label = f"WPS-{index}"
        cookie = entry
        if "|" in entry:
            parts = [part.strip() for part in entry.split("|")]
            if len(parts) >= 3 and parts[1] and parts[2]:
                label = parts[0]
                cookie = f"wps_sid={parts[1]}; uid={parts[2]}"
            elif len(parts) == 2:
                label, cookie = parts[0], parts[1]
        try:
            cookie = _normalize_cookie(cookie)
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from exc
        accounts.append(Account(label or f"WPS-{index}", cookie))
    return accounts


def parse_cookiecloud_profiles(
    raw: Optional[str] = None,
    *,
    errors: Optional[List[Tuple[str, str]]] = None,
) -> List[CookieCloudProfile]:
    profiles: List[CookieCloudProfile] = []
    text = _env("WPSLINGXI_COOKIECLOUD_PROFILES") if raw is None else raw

    def report(label: str, message: str) -> None:
        if errors is None:
            raise CookieCloudError(message)
        errors.append((label, message))

    for index, line in enumerate(text.splitlines(), 1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        parts = [part.strip() for part in entry.split("|", 3)]
        if len(parts) != 4 or not all(parts):
            report(
                f"CookieCloud-{index}",
                f"CookieCloud 第 {index} 行格式错误，应为 备注|URL|UUID|密码",
            )
            continue
        label, url, uuid, password = parts
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError:
            report(label, f"{label}: CookieCloud URL 无效")
            continue
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            report(label, f"{label}: CookieCloud URL 无效")
            continue
        if parsed.username or parsed.password:
            report(label, f"{label}: CookieCloud URL 不能包含内嵌凭据")
            continue
        profiles.append(
            CookieCloudProfile(label=label, url=url, uuid=uuid, password=password)
        )

    if raw is None:
        single = {
            "url": _env("WPSLINGXI_COOKIECLOUD_URL"),
            "uuid": _env("WPSLINGXI_COOKIECLOUD_UUID"),
            "password": _env("WPSLINGXI_COOKIECLOUD_PASSWORD"),
        }
        configured = [bool(value) for value in single.values()]
        if any(configured) and not all(configured):
            report(
                "CookieCloud",
                "CookieCloud 单账号配置不完整，需要同时设置 URL、UUID 和 PASSWORD",
            )
        elif all(configured):
            try:
                parsed = urllib.parse.urlsplit(single["url"])
            except ValueError:
                report("CookieCloud", "CookieCloud URL 无效")
                parsed = None
            if parsed is not None and (
                parsed.scheme not in ("http", "https") or not parsed.netloc
            ):
                report("CookieCloud", "CookieCloud URL 无效")
            elif parsed is not None and (parsed.username or parsed.password):
                report("CookieCloud", "CookieCloud URL 不能包含内嵌凭据")
            elif parsed is not None:
                profiles.append(
                    CookieCloudProfile(
                        label="CookieCloud",
                        url=single["url"],
                        uuid=single["uuid"],
                        password=single["password"],
                    )
                )
    return profiles


def _default_cookiecloud_factory(url: str, uuid: str, password: str) -> Any:
    try:
        from PyCookieCloud import PyCookieCloud
    except ImportError as exc:
        raise CookieCloudDependencyError(
            "未安装 PyCookieCloud，请先执行 pip install -r requirements.txt"
        ) from exc
    return PyCookieCloud(url, uuid, password)


def _cookiecloud_domain_score(domain: str) -> int:
    value = domain.strip().lower()
    if "://" in value:
        try:
            host = urllib.parse.urlsplit(value).hostname or ""
        except ValueError:
            return 0
    else:
        host = value.lstrip(".").split("/", 1)[0].split(":", 1)[0]
    if host == "lingxi.wps.cn":
        return 100
    if host == "wps.cn":
        return 90
    if host.endswith(".wps.cn"):
        return 80
    if host == "lingxi.kdocs.cn":
        return 70
    if host == "kdocs.cn":
        return 60
    if host.endswith(".kdocs.cn"):
        return 50
    return 0


def _safe_cookie_value(value: Any) -> Optional[str]:
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    text = str(value)
    if not text or len(text) > 4096:
        return None
    if any(ord(char) < 32 or ord(char) == 127 or char == ";" for char in text):
        return None
    return text


def _fetch_cookiecloud_data(client: Any) -> Any:
    result: queue.Queue[Any] = queue.Queue(maxsize=1)

    def worker() -> None:
        try:
            result.put(("ok", client.get_decrypted_data()))
        except Exception as exc:
            result.put(("error", exc))

    thread = threading.Thread(target=worker, name="cookiecloud-fetch", daemon=True)
    thread.start()
    try:
        status, payload = result.get(timeout=COOKIECLOUD_TIMEOUT)
    except queue.Empty:
        raise CookieCloudError(
            f"CookieCloud 拉取超时（超过 {COOKIECLOUD_TIMEOUT} 秒）"
        ) from None
    if status == "error":
        raise payload
    return payload


def extract_cookiecloud_cookie(
    cookie_data: Mapping[str, Any],
    *,
    label: str,
) -> str:
    domains = sorted(
        (
            (domain, _cookiecloud_domain_score(domain))
            for domain in cookie_data
            if isinstance(domain, str)
        ),
        key=lambda item: (-item[1], item[0].lower()),
    )
    for domain, score in domains:
        if score <= 0:
            continue
        items = cookie_data.get(domain)
        if not isinstance(items, list):
            continue
        groups: Dict[Tuple[str, str], Dict[str, str]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").lower()
            if name not in ("wps_sid", "uid"):
                continue
            value = _safe_cookie_value(item.get("value"))
            if not value:
                continue
            item_domain = str(item.get("domain") or domain).strip().lower()
            item_path = str(item.get("path") or "/").strip() or "/"
            groups.setdefault((item_domain, item_path), {})[name] = value
        candidates = [
            (group, values)
            for group, values in groups.items()
            if "wps_sid" in values
        ]
        candidates.sort(
            key=lambda item: (
                0 if "uid" in item[1] else 1,
                0 if item[0][1] == "/" else 1,
                0
                if item[0][0].lstrip(".") == domain.lstrip(".").lower()
                else 1,
                len(item[0][1]),
                item[0][0],
                item[0][1],
            )
        )
        if candidates:
            values = candidates[0][1]
            cookie = f"wps_sid={values['wps_sid']}"
            if "uid" in values:
                cookie += f"; uid={values['uid']}"
            return cookie
    raise CookieCloudError(f"{label}: CookieCloud 中没有可用的 wps_sid")


def load_cookiecloud_accounts(
    profiles: Optional[Sequence[CookieCloudProfile]] = None,
    *,
    factory: Optional[Callable[[str, str, str], Any]] = None,
) -> List[Account]:
    parse_errors: List[Tuple[str, str]] = []
    profiles = (
        list(profiles)
        if profiles is not None
        else parse_cookiecloud_profiles(errors=parse_errors)
    )
    accounts: List[Account] = [
        Account(label=_sanitize_label(label), cookie="", error=_sanitize(message))
        for label, message in parse_errors
    ]
    if not profiles:
        return accounts
    client_factory = factory or _default_cookiecloud_factory
    for profile in profiles:
        safe_label = _sanitize_label(profile.label)
        try:
            client = client_factory(profile.url, profile.uuid, profile.password)
            cookie_data = _fetch_cookiecloud_data(client)
        except CookieCloudDependencyError as exc:
            accounts.append(
                Account(label=safe_label, cookie="", error=_sanitize(exc))
            )
            continue
        except CookieCloudError as exc:
            accounts.append(
                Account(label=safe_label, cookie="", error=_sanitize(exc))
            )
            continue
        except Exception as exc:
            accounts.append(
                Account(
                    label=safe_label,
                    cookie="",
                    error=(
                        f"{safe_label}: CookieCloud 拉取或解密失败"
                        f"（{type(exc).__name__}）"
                    ),
                )
            )
            continue
        if not isinstance(cookie_data, dict):
            accounts.append(
                Account(
                    label=safe_label,
                    cookie="",
                    error=f"{safe_label}: CookieCloud 未返回可用的 cookie_data",
                )
            )
            continue
        try:
            cookie = extract_cookiecloud_cookie(cookie_data, label=safe_label)
        except CookieCloudError as exc:
            accounts.append(
                Account(
                    label=safe_label,
                    cookie="",
                    error=_sanitize(exc),
                )
            )
            continue
        accounts.append(Account(label=profile.label, cookie=cookie))
    return accounts


def _account_identity(account: Account) -> str:
    for part in account.cookie.split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name.strip().lower() == "wps_sid" and value.strip():
            return "wps_sid=" + value.strip()
    return account.cookie


def load_accounts(
    *,
    cookiecloud_factory: Optional[Callable[[str, str, str], Any]] = None,
) -> List[Account]:
    raw = _env("WPSLINGXI_COOKIES") or _env("WPSLINGXI_COOKIE")
    accounts = parse_accounts(raw) if raw else []
    accounts.extend(load_cookiecloud_accounts(factory=cookiecloud_factory))

    unique: List[Account] = []
    seen = set()
    for account in accounts:
        if account.error:
            unique.append(account)
            continue
        identity = _account_identity(account)
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(account)
    return unique


def make_session(account: Account) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Cookie": account.cookie,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        }
    )
    return session


def _message(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("hint", "message", "msg", "error", "result"):
            value = payload.get(key)
            if value:
                return _sanitize(value)
    return ""


def request_json(
    session: requests.Session,
    base: str,
    method: str,
    path: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    headers: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    try:
        response = session.request(method, base + path, json=body, timeout=timeout, headers=headers)
    except requests.RequestException as exc:
        raise NetworkError(_sanitize(f"网络请求失败：{exc}")) from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise ProtocolError(f"服务端返回非 JSON（HTTP {response.status_code}）") from exc
    if not isinstance(payload, dict):
        raise ProtocolError("服务端响应不是对象")
    if response.status_code in (401, 403) or payload.get("result") == "UserUnauthorized":
        raise AuthError(_sanitize(_message(payload) or "WPS 登录态已失效"))
    if not 200 <= response.status_code < 300:
        raise ApiError(
            _sanitize(f"HTTP {response.status_code}：{_message(payload) or '请求失败'}"),
            status=response.status_code,
            code=str(payload.get("code") or ""),
        )
    return payload


def _data(payload: Dict[str, Any]) -> Any:
    return payload.get("data") if "data" in payload else payload


def list_tasks(session: requests.Session, base: str) -> List[Dict[str, Any]]:
    payload = request_json(session, base, "GET", TASKS_PATH)
    data = _data(payload)
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list):
        raise ProtocolError("任务中心缺少 data.tasks")
    return [task for task in tasks if isinstance(task, dict)]


def find_daily(tasks: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    for task in tasks:
        if str(task.get("task_key") or "") == CHECKIN_KEY:
            return task
    raise ProtocolError("任务中心没有 daily_check_in")


def task_claimed(task: Dict[str, Any]) -> bool:
    return str(task.get("status") or "").lower() in ("claimed", "completed", "complete", "done")


def beijing_today() -> str:
    return datetime.now(timezone.utc).astimezone(BEIJING).strftime("%Y-%m-%d")


def claim_date(task: Dict[str, Any], today: Optional[str] = None) -> str:
    today = today or beijing_today()
    extra = task.get("extra") if isinstance(task.get("extra"), dict) else {}
    days = extra.get("check_in_days")
    if isinstance(days, list):
        for item in days:
            if isinstance(item, dict) and item.get("date") == today:
                return today
        for item in days:
            if isinstance(item, dict) and item.get("status") == "available" and item.get("date"):
                return str(item["date"])
    return today


def get_balance(session: requests.Session, base: str) -> float:
    payload = request_json(session, base, "GET", BALANCE_PATH)
    data = _data(payload)
    if not isinstance(data, dict):
        raise ProtocolError("余额接口缺少 data")
    for key in ("total_balance", "balance"):
        try:
            value = float(data.get(key))
            if value >= 0:
                return value
        except (TypeError, ValueError):
            continue
    raise ProtocolError("余额接口缺少有效 total_balance/balance")


def claim_task(
    session: requests.Session,
    base: str,
    key: str,
    date: Optional[str] = None,
) -> Dict[str, Any]:
    path = f"/api/public/v1/tasks/{urllib.parse.quote(key)}/claim"
    if date:
        path += f"?date={urllib.parse.quote(date)}"
    payload = request_json(session, base, "POST", path, body={})
    result = payload.get("result")
    if result and result != "ok":
        raise ApiError(
            _sanitize(payload.get("hint") or _message(payload) or f"领取失败：{result}")
        )
    return payload


def claim_daily(
    session: requests.Session,
    base: str,
    date: str,
) -> Dict[str, Any]:
    return claim_task(session, base, CHECKIN_KEY, date)


def is_one_time_task(task: Mapping[str, Any]) -> bool:
    if not isinstance(task, Mapping):
        return False
    if str(task.get("task_key") or "") == CHECKIN_KEY:
        return False
    return str(task.get("type") or "").lower() == "one_time" or bool(task.get("action"))


def task_claimable(task: Mapping[str, Any]) -> bool:
    return str(task.get("status") or "").lower() == "claimable"


def task_incomplete(task: Mapping[str, Any]) -> bool:
    return str(task.get("status") or "").lower() in ("incomplete", "available", "doing")


def _agent_headers(cookie: str) -> Dict[str, str]:
    return {
        "Cookie": cookie,
        "User-Agent": AGENT_UA,
        "Referer": f"{PRIMARY_BASE}/",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Client-Type": "lingxi_claw",
        "X-Client-Lang": "zh-CN",
        "X-Cc-Agent-Type": "lingxi_claw",
        "X-Request-Id": str(uuid.uuid4()),
    }


def pick_task_model(session: requests.Session, base: str, cookie: str) -> str:
    try:
        payload = request_json(
            session, base, "GET", TASKS_PLANS_PATH, headers=_agent_headers(cookie)
        )
        data = _data(payload) or {}
        models = data.get("models") if isinstance(data, dict) else None
        skip = {"auto", "plan_pro", "plan_max"}
        if isinstance(models, list):
            for m in models:
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("key") or m.get("id") or "").strip()
                if mid and mid not in skip:
                    return mid
    except WpsError:
        pass
    return "deepseek-v4.1-flash-1214"


def _put_execution_status(
    session: requests.Session,
    base: str,
    cookie: str,
    session_id: str,
    group_id: str,
    status: str,
) -> None:
    body: Dict[str, Any] = {
        "group_id": group_id,
        "status": status,
        "run_token": group_id,
    }
    if status == "running":
        body["lease_seconds"] = 90
    if status == "completed":
        body["terminal_reason"] = "completed"
    try:
        session.request(
            "PUT",
            f"{base}/api/public/v1/sessions/{urllib.parse.quote(session_id)}/execution_status",
            json=body,
            headers=_agent_headers(cookie),
            timeout=15,
        )
    except Exception:
        pass


def run_task_conversation(
    session: requests.Session,
    base: str,
    cookie: str,
    *,
    client_type: str = "lingxi_claw",
    session_mode: Optional[str] = None,
    current_mode: Optional[str] = None,
    text: str = ONE_TIME_TASK_TEXT,
) -> Tuple[bool, str]:
    """一次性任务对话：cowork_client 会话 → run → running → 对话 → completed。"""
    model = pick_task_model(session, base, cookie)
    headers = _agent_headers(cookie)
    session_body: Dict[str, Any] = {
        "session_type": "cowork_client",
        "agent_version": 2,
        "client_type": client_type,
        "env": {
            "device_id": uuid.uuid4().hex,
            "device_name": "magpie",
            "work_space_dir": "/tmp",
        },
    }
    if session_mode:
        session_body["session_mode"] = session_mode
    try:
        sp = request_json(
            session, base, "POST", COWORK_SESSIONS_PATH,
            body=session_body, headers=headers,
        )
        sd = _data(sp) or {}
        session_id = str(sd.get("session_id") or "") if isinstance(sd, dict) else ""
        if not session_id:
            return False, "建会话未返回 session_id"

        run_body: Dict[str, Any] = {
            "client_request_id": str(int(time.time() * 1000)),
            "session_id": session_id,
            "model_provider": "lingxi",
            "model_id": model,
            "client_type": client_type,
            "agent_input": {
                "text": text,
                "files": [],
                "file_ids": [],
                "expect_model": model,
                "refs": [],
                "permission_mode": "default",
                "current_mode": current_mode or "agent",
                "browser_plugin_enabled": False,
            },
        }
        rp = request_json(
            session, base, "POST", CREDITS_RUNS_PATH,
            body=run_body, headers=headers,
        )
        rd = _data(rp) or {}
        run_id = str(rd.get("run_id") or "") if isinstance(rd, dict) else ""
        group_id = str(rd.get("group_id") or run_id) if isinstance(rd, dict) else run_id
        if not run_id:
            return False, "领 run 未返回 run_id"

        _put_execution_status(session, base, cookie, session_id, group_id, "running")
        chat_headers = _agent_headers(cookie)
        chat_headers["x-cc-session-id"] = session_id
        chat_headers["x-cc-run-id"] = run_id
        chat_body = {
            "stream": False,
            "model": model,
            "messages": [{"role": "user", "content": text}],
            "max_tokens": 4096,
        }
        try:
            request_json(
                session, base, "POST", AGENT_CHAT_PATH,
                body=chat_body, headers=chat_headers, timeout=120,
            )
        finally:
            _put_execution_status(session, base, cookie, session_id, group_id, "completed")
        return True, "对话完成"
    except Exception as exc:
        return False, _sanitize(exc, 120)


def run_expert_conversation_via_aigc(
    session: requests.Session,
    base: str,
    cookie: str,
    text: str = ONE_TIME_TASK_TEXT,
) -> Tuple[bool, str]:
    """专家模式兜底：网页端同款 aigc 平面（session_mode=expert + with_expert）。"""
    headers = {
        "Cookie": cookie,
        "User-Agent": AGENT_UA,
        "Referer": f"{base}/",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Client-Type": "lingxi-web",
        "X-Cc-Version": "1",
        "X-Cc-Entrance": "default",
    }
    try:
        sp = request_json(
            session, base, "POST", "/api/aigc/v3/assistant/sessions",
            body={"session_mode": "expert"}, headers=headers,
        )
        sd = _data(sp) or {}
        sid = str(sd.get("session_id") or "") if isinstance(sd, dict) else ""
        if not sid:
            return False, "aigc 会话未返回 session_id"
        body = {
            "question": text,
            "expect_model": "plan_pro",
            "user_input": {"text": text},
            "thinking": "auto",
            "with_mcp": False,
            "with_expert": True,
        }
        request_json(
            session, base, "POST",
            f"/api/aigc/v3/assistant/sessions/{urllib.parse.quote(sid)}/completions",
            body=body, headers=headers, timeout=120,
        )
        return True, "aigc 专家对话完成"
    except Exception as exc:
        return False, _sanitize(exc, 120)


def run_group_task_conversation(
    session: requests.Session,
    base: str,
    cookie: str,
    text: str = ONE_TIME_TASK_TEXT,
) -> Tuple[bool, str]:
    """群聊任务：cowork_web 会话 → WS user.input → 建群 → 解散。"""
    try:
        import websocket  # type: ignore
    except ImportError:
        return False, "未安装 websocket-client，跳过群聊任务"
    headers = _agent_headers(cookie)
    headers["Origin"] = base
    headers["Referer"] = f"{base}/advanced/chat"
    headers["Accept"] = "application/json, text/plain, */*"
    try:
        sp = request_json(
            session, base, "POST", COWORK_SESSIONS_PATH,
            body={"session_type": "cowork_web"}, headers=headers,
        )
        sd = _data(sp) or {}
        session_id = str(sd.get("session_id") or "") if isinstance(sd, dict) else ""
        if not session_id:
            return False, "cowork_web 会话未返回 session_id"
    except Exception as exc:
        return False, _sanitize(exc, 120)

    ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
    ws_url = f"{ws_base}/api/aioffice/v1/sessions/{urllib.parse.quote(session_id)}/completions/ws"
    opened = False
    ws = None
    try:
        ws = websocket.create_connection(
            ws_url,
            header=[
                f"Cookie: {cookie}",
                f"User-Agent: {AGENT_UA}",
                f"Origin: {base}",
            ],
            timeout=60,
        )
        ws.send(json.dumps({
            "event": "user.input",
            "data": {
                "agent_input": {
                    "text": text,
                    "files": [],
                    "refs": [],
                    "expect_model": "plan_pro",
                    "reasoning_effort": "low",
                    "permission_mode": "default",
                    "current_mode": "agent",
                    "browser_plugin_enabled": False,
                },
                "headers": {"client_type": "lingxi_claw", "open_position": "clawapp"},
            },
        }))
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                frame = ws.recv()
            except Exception:
                break
            if not frame:
                continue
            try:
                event = json.loads(frame).get("event")
            except Exception:
                continue
            if event in ("run.end", "stream.end", "done"):
                opened = True
                break
            if event in ("error", "force.stop"):
                break
    except Exception as exc:
        return False, _sanitize(exc, 100)
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
    if not opened:
        return False, "WS 对话未完成"

    try:
        cp = request_json(
            session, base, "POST", IMCHAT_CHANNELS_PATH,
            body={"session_id": session_id, "expect_model": "plan_pro"},
            headers=headers,
        )
        cd = _data(cp) or {}
        channel_id = str(cd.get("channel_id") or "") if isinstance(cd, dict) else ""
        if not channel_id:
            return False, "建群未返回 channel_id"
        try:
            session.request(
                "DELETE",
                f"{base}{IMCHAT_CHANNELS_PATH}/{urllib.parse.quote(channel_id)}",
                headers=headers,
                timeout=15,
            )
        except Exception:
            pass
        return True, "建群 ✓"
    except Exception as exc:
        return False, _sanitize(exc, 100)


def complete_one_time_tasks(
    session: requests.Session,
    base: str,
    cookie: str,
    tasks: Sequence[Mapping[str, Any]],
    balance_before: Optional[float],
) -> Dict[str, Any]:
    """处理一次性任务：领取可领 → 做可做的 → 重拉 → 领取 → 回读。"""
    out: Dict[str, Any] = {
        "claimed": 0,
        "credit": 0,
        "done": 0,
        "total": 0,
        "notes": [],
        "tasks": [],
    }
    items = [t for t in tasks if is_one_time_task(t)]
    out["total"] = len(items)
    if not items:
        return out

    def claim_key(key: str) -> None:
        try:
            payload = claim_task(session, base, key)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            value = data.get("reward_amount") or data.get("reward") or 0
            try:
                value = float(value)
            except (TypeError, ValueError):
                value = 0.0
            out["claimed"] += 1
            if value > 0:
                out["credit"] += value
        except Exception as exc:
            out["notes"].append(f"{key} 领取失败：{_sanitize(exc, 60)}")

    for task in items:
        if task_claimable(task):
            claim_key(str(task.get("task_key") or ""))

    incomplete = [t for t in items if task_incomplete(t) and t.get("action")]
    if incomplete:
        if balance_before is not None and balance_before <= 0:
            out["notes"].append("余额不足，跳过需要消耗智点的一次性任务")
        else:
            need_expert = any(t.get("action") == "expert_mode" for t in incomplete)
            need_client = any(t.get("action") == "download_client" for t in incomplete)
            need_group = any(t.get("action") == "group_chat" for t in incomplete)
            if need_client or need_expert:
                ok, detail = run_task_conversation(
                    session, base, cookie,
                    client_type="lingxi_claw",
                    session_mode="expert" if need_expert else None,
                    current_mode="expert" if need_expert else None,
                )
                if ok:
                    out["notes"].append(
                        "客户端+专家对话 ✓" if need_expert else "客户端对话 ✓"
                    )
                else:
                    out["notes"].append(
                        ("客户端+专家" if need_expert else "客户端") + f"对话失败({detail})"
                    )
                    if need_expert:
                        aok, adetail = run_expert_conversation_via_aigc(
                            session, base, cookie
                        )
                        out["notes"].append(
                            "aigc 专家对话 ✓" if aok else f"aigc 专家对话失败({adetail})"
                        )
            if need_group:
                gok, gdetail = run_group_task_conversation(session, base, cookie)
                out["notes"].append(
                    f"建群 ✓({gdetail})" if gok else f"建群失败({gdetail})"
                )

    try:
        after_actions = list_tasks(session, base)
    except WpsError:
        after_actions = []
    claimed_keys = set()
    for task in after_actions:
        if is_one_time_task(task) and task_claimable(task):
            key = str(task.get("task_key") or "")
            if key not in claimed_keys:
                claimed_keys.add(key)
                claim_key(key)

    try:
        final_tasks = [t for t in list_tasks(session, base) if is_one_time_task(t)]
    except WpsError:
        final_tasks = []
    out["tasks"] = [
        {
            "task_key": str(t.get("task_key") or ""),
            "status": str(t.get("status") or ""),
            "action": str(t.get("action") or ""),
        }
        for t in final_tasks
    ]
    out["done"] = sum(
        1 for t in final_tasks if task_claimed(t) or task_claimable(t)
    )
    return out


GROWTH_PLAN_PATH = "/api/public/v1/growth_plan"
GROWTH_PLAN_CLAIM_PATH = "/api/public/v1/growth_plan/tasks/%s/claim"


def _gp_claim(session: requests.Session, base: str, key: str, body: Optional[Dict[str, Any]] = None) -> bool:
    try:
        payload = request_json(
            session,
            base,
            "POST",
            GROWTH_PLAN_CLAIM_PATH % urllib.parse.quote(str(key), safe=""),
            body=body or {},
        )
        return payload.get("result") == "ok" or payload.get("code") == 0 or payload.get("result") is None
    except WpsError:
        return False


def run_growth_plan(session: requests.Session, base: str, cookie: str) -> Dict[str, Any]:
    """灵犀成长计划（/api/public/v1/growth_plan）：每日专家模式对话 + 成长任务 + 连续活跃里程碑。"""
    out: Dict[str, Any] = {"claimed": 0, "credit": 0.0, "notes": [], "total": 0, "done": 0}
    try:
        payload = request_json(session, base, "GET", GROWTH_PLAN_PATH)
    except Exception:
        return out
    if str(payload.get("result") or "ok") not in ("ok", ""):
        return out
    data = _data(payload) or {}
    if not isinstance(data, dict):
        return out
    tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
    out["total"] = len(tasks)
    out["done"] = sum(1 for t in tasks if task_claimed(t))

    # 每日专家模式对话：未完成先跑一次专家模式对话，再回读
    if any(task_incomplete(t) and str(t.get("action") or "") == "expert_mode" for t in tasks):
        try:
            ok, detail = run_task_conversation(
                session, base, cookie, session_mode="expert", current_mode="expert"
            )
            out["notes"].append("成长计划专家对话 ✓" if ok else f"成长计划专家对话失败({detail})")
        except WpsError:
            pass
        try:
            payload2 = request_json(session, base, "GET", GROWTH_PLAN_PATH)
            data2 = _data(payload2) or {}
            if isinstance(data2, dict):
                data = data2
        except WpsError:
            pass

    for item in data.get("login_reward") or []:
        if isinstance(item, dict) and str(item.get("status") or "") == "claimable":
            if _gp_claim(session, base, str(item.get("task_key") or "")):
                out["claimed"] += 1
                out["credit"] += float(item.get("reward_amount") or 0)
                out["notes"].append(f"登录奖励 +{item.get('reward_amount') or 0}")
    for t in data.get("tasks") or []:
        if isinstance(t, dict) and str(t.get("status") or "") == "claimable":
            if _gp_claim(session, base, str(t.get("task_key") or "")):
                out["claimed"] += 1
                out["credit"] += float(t.get("reward_amount") or 0)
                out["notes"].append(f"{t.get('title') or t.get('task_key')} +{t.get('reward_amount') or 0}")
    for m in data.get("milestones") or []:
        if not isinstance(m, dict):
            continue
        for node in m.get("nodes") or []:
            if isinstance(node, dict) and str(node.get("status") or "") == "claimable":
                body = {"period_key": node.get("period_key")} if node.get("period_key") else {}
                if _gp_claim(session, base, str(m.get("task_key") or ""), body):
                    out["claimed"] += 1
                    out["credit"] += float(node.get("reward_amount") or 0)
                    out["notes"].append(f"连续活跃 {node.get('day')} 天 +{node.get('reward_amount') or 0}")
    return out



def _float_or_zero(value: Any) -> float:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 else 0.0


def _monthly_headers() -> Dict[str, str]:
    return {
        "X-Client-Type": "wps-pc",
        "X-Client-Channel": "lingxiapp",
        "X-Biz-Type": "lingxi",
        "X-Client-Product": "lingxi",
        "X-Client-Language": "zh-CN",
        "User-Agent": "Lingxi/1.3.41",
    }


def _monthly_post(
    session: requests.Session,
    base: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """POST 每月权益接口，返回 (status_code, payload)；网络/非 JSON 抛 WpsError。"""
    try:
        resp = session.request(
            "POST",
            base + path,
            json=body if body is not None else {},
            timeout=DEFAULT_TIMEOUT,
            headers=_monthly_headers(),
        )
    except requests.RequestException as exc:
        raise NetworkError(_sanitize("网络请求失败：%s" % exc)) from exc
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ProtocolError("服务端返回非 JSON（HTTP %s）" % resp.status_code) from exc
    if not isinstance(payload, dict):
        raise ProtocolError("服务端响应不是对象")
    return resp.status_code, payload


def parse_monthly_captcha(raw: str) -> Optional[Dict[str, str]]:
    """极验 getValidate() 四字段 JSON → /privileges/monthly/claim 的请求体。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    params: Dict[str, str] = {}
    for field in ("lot_number", "captcha_output", "pass_token", "gen_time"):
        value = obj.get(field)
        if not isinstance(value, str) or not value:
            return None
        params[field] = value
    return {
        "captcha_type": "geetest",
        "captcha_params": json.dumps(params, separators=(",", ":")),
    }


def run_monthly_privileges(session: requests.Session, base: str) -> Dict[str, Any]:
    """体验版每月免费权益（每月 800 智点，独立于成长计划）。

    POST /api/public/v1/privileges/monthly/status → status=auto_claim / manual_claim / granted…
    auto_claim 时直接 POST /auto_claim；manual_claim 需极验滑块，可用
    WPSLINGXI_MONTHLY_CAPTCHA 传入 getValidate() 四字段 JSON 代为提交。
    非体验版账号返回 403 PermissionDenied：记为不适用，不影响签到结论。
    """
    out: Dict[str, Any] = {
        "visible": False,
        "status": "",
        "reward": 0.0,
        "granted": 0.0,
        "claimed": 0,
        "notes": [],
    }
    try:
        code, payload = _monthly_post(session, base, MONTHLY_STATUS_PATH)
    except WpsError as exc:
        out["notes"].append("每月权益状态查询跳过：%s" % _sanitize(exc))
        return out
    result = str(payload.get("result") or "ok")
    if code == 401:
        raise AuthError(_sanitize(_message(payload) or "WPS 登录态已失效"))
    if code == 403 and result == "PermissionDenied":
        out["notes"].append("每月体验版权益不适用（无权限）")
        return out
    if code >= 400 or result not in ("ok", ""):
        out["notes"].append(
            "每月权益状态查询跳过：%s" % _sanitize(_message(payload) or ("HTTP %d" % code))
        )
        return out
    data = _data(payload)
    if not isinstance(data, dict):
        return out
    out["visible"] = True
    out["status"] = str(data.get("status") or "")
    out["reward"] = _float_or_zero(data.get("reward_amount"))
    out["granted"] = _float_or_zero(data.get("granted_amount"))
    status = out["status"].lower()
    if status == "auto_claim":
        try:
            code2, payload2 = _monthly_post(session, base, MONTHLY_AUTO_CLAIM_PATH)
            result2 = str(payload2.get("result") or "ok")
            data2 = _data(payload2)
            if code2 < 400 and result2 in ("ok", "") and isinstance(data2, dict):
                out["status"] = str(data2.get("status") or out["status"])
                out["granted"] = _float_or_zero(data2.get("granted_amount"))
                if out["granted"] > 0:
                    out["claimed"] = 1
                    out["notes"].append("每月权益自动领取 +%g" % out["granted"])
                else:
                    out["notes"].append("每月权益自动领取未到账（status=%s）" % out["status"])
            else:
                out["notes"].append(
                    "每月权益自动领取失败：%s"
                    % _sanitize(_message(payload2) or ("HTTP %d" % code2))
                )
        except WpsError as exc:
            out["notes"].append("每月权益自动领取失败：%s" % _sanitize(exc))
    elif status == "manual_claim":
        body = parse_monthly_captcha(_env("WPSLINGXI_MONTHLY_CAPTCHA"))
        if body:
            try:
                code2, payload2 = _monthly_post(session, base, MONTHLY_CLAIM_PATH, body=body)
                result2 = str(payload2.get("result") or "ok")
                data2 = _data(payload2)
                if (
                    code2 < 400
                    and result2 in ("ok", "")
                    and isinstance(data2, dict)
                    and _float_or_zero(data2.get("granted_amount")) > 0
                ):
                    out["status"] = str(data2.get("status") or out["status"])
                    out["granted"] = _float_or_zero(data2.get("granted_amount"))
                    out["claimed"] = 1
                    out["notes"].append("每月权益领取 +%g" % out["granted"])
                else:
                    out["notes"].append(
                        "每月权益领取失败：%s"
                        % _sanitize(_message(payload2) or ("HTTP %d" % code2))
                    )
            except WpsError as exc:
                out["notes"].append("每月权益领取失败：%s" % _sanitize(exc))
        else:
            out["notes"].append(
                "每月体验版权益待领取（%g 智点）：需过极验滑块，可把 getValidate() 四字段 JSON 填到 WPSLINGXI_MONTHLY_CAPTCHA"
                % out["reward"]
            )
    return out


def _run_on_base(account: Account, session: requests.Session, base: str) -> AccountResult:
    tasks_before = list_tasks(session, base)
    daily_before = find_daily(tasks_before)
    one_time_before = [t for t in tasks_before if is_one_time_task(t)]
    if not daily_before and not one_time_before:
        raise ProtocolError("任务中心没有 daily_check_in")

    daily_done = bool(daily_before and task_claimed(daily_before))
    actionable = [
        t for t in one_time_before
        if task_claimable(t) or (task_incomplete(t) and t.get("action"))
    ]
    if daily_done and not actionable:
        gp = None
        try:
            gp = run_growth_plan(session, base, account.cookie,)
        except Exception:
            gp = None
        monthly = None
        try:
            monthly = run_monthly_privileges(session, base)
        except Exception:
            monthly = None
        bits = []
        credit = 0.0
        if gp and gp.get("claimed"):
            bits.append(f"成长计划领取 {gp['claimed']} 项 +{gp['credit']:g}")
            credit += gp["credit"]
            if gp.get("notes"):
                bits.append("；".join(gp["notes"]))
        if monthly and monthly.get("claimed"):
            bits.append(f"每月权益领取 +{monthly['granted']:g}")
            credit += monthly["granted"]
        if monthly and monthly.get("notes"):
            bits.append("；".join(monthly["notes"]))
        return AccountResult(
            account=account,
            ok=True,
            outcome="claimed" if credit > 0 else "done",
            message=_sanitize("；".join(bits) or "服务端确认今日已签到"),
            credit=credit,
            detail={
                "base": base,
                "task": daily_before,
                "growth_plan": gp,
                "monthly_privilege": monthly,
            },
        )

    balance_before: Optional[float] = None
    try:
        balance_before = get_balance(session, base)
    except WpsError:
        balance_before = None

    daily_claimed = False
    daily_after = daily_before
    tasks_after_daily = tasks_before
    if daily_before and not daily_done:
        date = claim_date(daily_before)
        claim_daily(session, base, date)
        tasks_after_daily = list_tasks(session, base)
        daily_after = find_daily(tasks_after_daily)
        if not task_claimed(daily_after):
            raise ApiError("签到提交后，任务回读仍不是 claimed")
        daily_claimed = True

    one_time = (
        complete_one_time_tasks(
            session, base, account.cookie, tasks_after_daily, balance_before
        )
        if one_time_before
        else {"claimed": 0, "credit": 0, "done": 0, "total": 0, "notes": [], "tasks": []}
    )

    balance_after: Optional[float] = None
    try:
        balance_after = get_balance(session, base)
    except WpsError:
        balance_after = None

    growth_plan = None
    try:
        growth_plan = run_growth_plan(session, base, account.cookie,)
    except Exception:
        growth_plan = None

    monthly = None
    try:
        monthly = run_monthly_privileges(session, base)
    except Exception:
        monthly = None

    daily_delta = 0.0
    if daily_claimed and balance_before is not None and balance_after is not None:
        daily_delta = max(0.0, balance_after - balance_before - one_time["credit"])

    parts: List[str] = []
    credit = 0.0
    if daily_claimed:
        if daily_delta > 0:
            parts.append(f"服务端确认签到，余额 +{daily_delta:g}")
        else:
            parts.append("服务端确认签到")
        credit += daily_delta
    elif daily_before and daily_done:
        parts.append("今日已签到")
    if one_time["total"]:
        parts.append(f"一次性任务 {one_time['done']}/{one_time['total']} 已完成")
        credit += one_time["credit"]
        if one_time["claimed"]:
            parts.append(f"领取 {one_time['claimed']} 项 +{one_time['credit']:g}")
    if one_time["notes"]:
        parts.append("；".join(one_time["notes"]))
    if growth_plan and growth_plan.get("claimed"):
        parts.append(f"成长计划领取 {growth_plan['claimed']} 项 +{growth_plan['credit']:g}")
        credit += growth_plan["credit"]
    if growth_plan and growth_plan.get("notes"):
        parts.append("；".join(growth_plan["notes"]))
    if monthly and monthly.get("claimed"):
        parts.append(f"每月权益领取 +{monthly['granted']:g}")
        credit += monthly["granted"]
    if monthly and monthly.get("notes"):
        parts.append("；".join(monthly["notes"]))

    outcome = "claimed" if ((daily_claimed and daily_delta > 0) or one_time["claimed"] > 0 or (growth_plan or {}).get("claimed", 0) > 0 or (monthly or {}).get("claimed", 0) > 0) else "done"
    return AccountResult(
        account=account,
        ok=True,
        outcome=outcome,
        message=_sanitize("；".join(parts) or "服务端确认今日已签到"),
        credit=credit if credit > 0 else 0,
        detail={
            "base": base,
            "date": claim_date(daily_before) if daily_before else "",
            "task_before": daily_before,
            "task_after": daily_after,
            "balance_before": balance_before,
            "balance_after": balance_after,
            "one_time": one_time,
            "monthly_privilege": monthly,
        },
    )


def run_account(
    account: Account,
    *,
    session: Optional[requests.Session] = None,
) -> AccountResult:
    if account.error:
        raise AuthError(account.error)
    owns_session = session is None
    session = session or make_session(account)
    try:
        last_error: Optional[WpsError] = None
        for base in (PRIMARY_BASE, FALLBACK_BASE):
            try:
                return _run_on_base(account, session, base)
            except (AuthError, ApiError) as exc:
                if isinstance(exc, ApiError) and exc.status not in (401, 403, 404):
                    raise
                last_error = exc
                continue
        raise last_error or AuthError("WPS 登录态已失效")
    finally:
        if owns_session:
            session.close()


def append_jsonl(path: str, result: AccountResult) -> None:
    if not path:
        return
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "provider": "wps-lingxi",
        "label": _sanitize_label(result.account.label),
        "outcome": result.outcome,
        "ok": result.ok,
        "credit": result.credit,
        "message": _sanitize(result.message),
        "detail": _sanitize_detail(result.detail),
    }
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def format_summary(results: Sequence[AccountResult]) -> str:
    lines = [f"🟦 WPS Lingxi Daily v{VERSION}", f"账号数: {len(results)}"]
    for result in results:
        icon = "✅" if result.ok else "❌"
        label = _sanitize_label(result.account.label)
        message = _sanitize(result.message)
        lines.append(
            f"{icon} {label} · {result.outcome} · "
            f"{message} · credit={result.credit:g}"
        )
    lines.append(f"结果: {sum(1 for item in results if item.ok)}/{len(results)} 成功")
    return "\n".join(lines)


def _notify_enabled(results: Sequence[AccountResult]) -> bool:
    mode = _env("WPSLINGXI_NOTIFY").lower()
    if mode in ("0", "off", "false", "none"):
        return False
    if mode in ("fail", "failure", "failed"):
        return any(not result.ok for result in results)
    return True


def _post(url: str, **kwargs: Any) -> None:
    try:
        response = requests.post(url, timeout=DEFAULT_TIMEOUT, **kwargs)
        if response.status_code >= 400:
            print(f"⚠️ 推送失败 HTTP {response.status_code}", file=sys.stderr)
    except requests.RequestException as exc:
        print(f"⚠️ 推送异常：{type(exc).__name__}", file=sys.stderr)


def notify(text: str, results: Sequence[AccountResult]) -> None:
    if not _notify_enabled(results):
        return
    title = "WPS Lingxi Daily 签到报告"
    pushplus = _env("PUSHPLUS_TOKEN")
    if pushplus:
        _post(
            "https://www.pushplus.plus/send",
            json={"token": pushplus, "title": title, "content": text, "template": "markdown"},
        )
    bark = _env("BARK_URL")
    if bark:
        _post(bark.rstrip("/"), json={"title": title, "body": text})
    serverchan = _env("SERVERCHAN_SENDKEY")
    if serverchan:
        _post(f"https://sctapi.ftqq.com/{serverchan}.send", data={"title": title, "desp": text})
    wxpusher = _env("WXPUSHER_APP_TOKEN")
    wx_uids = [item.strip() for item in re.split(r"[,;]", _env("WXPUSHER_UID")) if item.strip()]
    if wxpusher and wx_uids:
        _post(
            "https://wxpusher.zjiecode.com/api/send/message",
            json={
                "appToken": wxpusher,
                "content": text,
                "summary": title,
                "contentType": 1,
                "uids": wx_uids,
            },
        )
    wecom = _env("WECOM_WEBHOOK")
    if wecom:
        _post(wecom, json={"msgtype": "markdown", "markdown": {"content": text}})
    dingtalk = _env("DINGTALK_WEBHOOK")
    if dingtalk:
        secret = _env("DINGTALK_SECRET")
        url = dingtalk
        if secret:
            timestamp = str(int(time.time() * 1000))
            string_to_sign = f"{timestamp}\n{secret}"
            sign = base64.b64encode(
                hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha256).digest()
            ).decode()
            separator = "&" if "?" in url else "?"
            url += f"{separator}timestamp={timestamp}&sign={urllib.parse.quote(sign)}"
        _post(url, json={"msgtype": "markdown", "markdown": {"title": title, "text": text}})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="WPS Lingxi multi-account daily check-in")
    parser.add_argument("--only", type=int, default=0, help="only run the 1-based account index")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument(
        "--jsonl",
        default=os.getenv("WPSLINGXI_JSONL") or "wpslingxi_results.jsonl",
        help="append one JSON object per account",
    )
    parser.add_argument("--version", action="version", version=VERSION)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    try:
        accounts = load_accounts()
    except ValueError as exc:
        print(f"❌ 账号配置错误：{_sanitize(exc)}", file=sys.stderr)
        return 2
    if args.only:
        if args.only < 1 or args.only > len(accounts):
            print(f"❌ --only 超出范围：{args.only}", file=sys.stderr)
            return 2
        accounts = [accounts[args.only - 1]]
    if not accounts:
        print(
            "❌ 未配置静态 Cookie 或 WPSLINGXI_COOKIECLOUD_*",
            file=sys.stderr,
        )
        return 2

    results: List[AccountResult] = []
    for account in accounts:
        if account.error:
            result = AccountResult(
                account=account,
                ok=False,
                outcome="failed",
                message=_sanitize(account.error),
            )
        else:
            try:
                result = run_account(account)
            except Exception as exc:
                result = AccountResult(
                    account=account,
                    ok=False,
                    outcome="failed",
                    message=_sanitize(exc),
                )
        results.append(result)
        append_jsonl(args.jsonl, result)

    summary = format_summary(results)
    print("\n" + summary)
    if not args.no_notify:
        notify(summary, results)
    return 0 if all(result.ok for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
