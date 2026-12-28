#!/usr/bin/env python3
"""
WeCom Local Message API Gateway & Non-Intrusive Auto-Reply Agent
================================================================
Supports:
  1. Direct AXUIElement reading even when WeCom is MINIMIZED (Cmd+M) or HIDDEN (Cmd+H).
  2. macOS Notification Center Banner monitoring (including iPhone Mirroring)
     when WeCom is CLOSED TO TRAY (Cmd+W / red X).
  3. Ultra-fast Semantic Recruitment Classifier via:
       - Alibaba Cloud Bailian (`qwen3.8-flash` primary + `deepseek-v4.1-flash` failover,
         direct no-proxy HTTPS keep-alive, `enable_thinking=False`)
       - Generic OpenAI-compatible endpoints & optional Gemini / Jev providers
       - Optional local Regex fallback when configured.
  4. Confidence-graded actions (high confidence -> configured send_mode; medium confidence -> draft)
     + Automatic Wake -> Reply ("报名") -> Auto Re-Minimize/Hide & restore previous app.
"""

from __future__ import annotations

import argparse
import atexit
import http.client
import json
import logging
import os
import queue
import re
import select
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
BRIDGE_BIN = BASE_DIR / "wecom-bridge"
BRIDGE_SRC = BASE_DIR / "WeComBridge.swift"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("wecom-agent")

DEFAULT_CLASSIFIER_PROMPT = (
    "你正在帮一名研究生监控「国家舆情报告工作总群」的新消息。\n"
    "这个群的日常运作方式是：老师或课题负责人随时会在群里派发新的报告/研判/调研/值班任务，同学看到后直接在群里回复「报名」来抢名额。\n"
    "老师发派任务时的表达方式非常随意口语化，常常省略「需要/招募/请报名」等字眼，也可能把报告形式、人数（数字或汉字）和具体选题/新闻标题/公文通知标题按任意顺序拼成一句话。\n\n"
    "请结合真实职场/高校课题组语境，自主判断下面这条单条消息是不是【刚刚发起的、正在找人/缺人、需要群里同学现在回复报名去认领的新任务】。\n\n"
    "判断核心原则（只看真实意图，不死扣关键词）：\n"
    "- is_recruitment=true：发消息的人正在公开征集/寻找同学来接手或参与一个新任务/报告/项目（无论是否写明具体人数、无论人数写在哪里、无论是否带「招募/报名」字样）。\n"
    "- is_recruitment=false：所有非「正在公开招人报名」的情况，包括但不限于：同学跟帖回应、已满员/截止/筛选前几名/叫人拉群、对已报名或已有成员布置具体要求或催稿、汇报已完成或正在进行的工作、纯转发通知但未派任务找人、询问旧任务、普通闲聊、格式规范/放假/会议公告、聊天记录转发。\n\n"
    "请输出严格 JSON：is_recruitment（布尔）、confidence（0到1，越确定越高）、reply_text（默认'报名'；仅当明确要求扣1/+1时给对应口令）、reason（15字以内简述理由）。"
)


_SSL_CONTEXT: ssl.SSLContext | None = None


def get_ssl_context() -> ssl.SSLContext:
    """Return an SSLContext backed by macOS system CA roots (/etc/ssl/cert.pem) when available."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is not None:
        return _SSL_CONTEXT
    if os.path.exists("/etc/ssl/cert.pem"):
        _SSL_CONTEXT = ssl.create_default_context(cafile="/etc/ssl/cert.pem")
    else:
        _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


class GeminiKeepAliveClient:
    """
    Thread-safe persistent HTTPS Keep-Alive client for `generativelanguage.googleapis.com`.
    Eliminates repeated Clash CONNECT + TLS 1.3 handshakes (~1.8s-3.4s cold -> ~0.7s warm)
    and transparently reconnects once on stale sockets.
    """

    HOST = "generativelanguage.googleapis.com"
    PORT = 443

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn: http.client.HTTPSConnection | None = None
        self._last_used: float = 0.0
        atexit.register(self.close)

    def _close_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _open_locked(self, timeout: float) -> http.client.HTTPSConnection:
        proxies = urllib.request.getproxies()
        https_proxy = proxies.get("https") or proxies.get("http")
        ctx = get_ssl_context()
        if https_proxy:
            p = urllib.parse.urlparse(https_proxy if "://" in https_proxy else f"http://{https_proxy}")
            conn = http.client.HTTPSConnection(p.hostname or "127.0.0.1", p.port or 80, timeout=timeout, context=ctx)
            conn.set_tunnel(self.HOST, self.PORT)
        else:
            conn = http.client.HTTPSConnection(self.HOST, self.PORT, timeout=timeout, context=ctx)
        self._conn = conn
        return conn

    def request_json(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, str]:
        req_headers = {"Connection": "keep-alive", **(headers or {})}
        with self._lock:
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    # Drop sockets idle longer than 50s proactively before proxy/Google tears them down
                    if self._conn is not None and (time.monotonic() - self._last_used) > 50.0:
                        self._close_locked()
                    reused = self._conn is not None
                    conn = self._conn or self._open_locked(timeout)
                    conn.timeout = timeout
                    if conn.sock is not None:
                        conn.sock.settimeout(timeout)
                    conn.request(method, path, body=body, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read().decode("utf-8", errors="replace")
                    status = resp.status
                    self._last_used = time.monotonic()
                    if resp.will_close:
                        self._close_locked()
                    return status, raw
                except (
                    http.client.HTTPException,
                    BrokenPipeError,
                    ConnectionResetError,
                    ssl.SSLError,
                    OSError,
                ) as exc:
                    last_exc = exc
                    self._close_locked()
                    is_timeout = isinstance(exc, TimeoutError) or ("timed out" in str(exc).lower())
                    # Retry once if the reused keep-alive socket went stale, or on transient non-timeout reset;
                    # never hang twice on a fresh socket that already timed out (fail fast to backup provider!).
                    if attempt == 0 and (reused or not is_timeout):
                        continue
                    break
            assert last_exc is not None
            raise last_exc

    def keepalive_ping(self, model: str, api_key: str) -> None:
        """Zero-token metadata GET to keep the Clash->Google TLS socket hot across quiet periods."""
        if not api_key or not model:
            return
        with self._lock:
            idle = time.monotonic() - self._last_used
            if self._conn is not None and idle < 40.0:
                return
        path = f"/v1beta/models/{urllib.parse.quote(model)}?key={urllib.parse.quote(api_key)}"
        try:
            self.request_json("GET", path, body=None, headers={}, timeout=3.0)
        except Exception:
            pass


class OpenAICompatibleKeepAliveClient:
    """
    Thread-safe persistent HTTPS Keep-Alive client for OpenAI-compatible domestic endpoints
    (e.g. Alibaba Cloud Bailian `dashscope.aliyuncs.com`).
    Supports `bypass_proxy=True` to connect directly to China mainland endpoints without Clash proxy latency/drops.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: dict[tuple[str, int, bool], tuple[http.client.HTTPSConnection, float]] = {}
        atexit.register(self.close)

    def _close_key_locked(self, key: tuple[str, int, bool]) -> None:
        entry = self._conns.pop(key, None)
        if entry is not None:
            try:
                entry[0].close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            for key in list(self._conns.keys()):
                self._close_key_locked(key)

    def _open_locked(self, host: str, port: int, bypass_proxy: bool, timeout: float) -> http.client.HTTPSConnection:
        ctx = get_ssl_context()
        https_proxy = None
        if not bypass_proxy:
            proxies = urllib.request.getproxies()
            https_proxy = proxies.get("https") or proxies.get("http")
        if https_proxy:
            p = urllib.parse.urlparse(https_proxy if "://" in https_proxy else f"http://{https_proxy}")
            conn = http.client.HTTPSConnection(p.hostname or "127.0.0.1", p.port or 80, timeout=timeout, context=ctx)
            conn.set_tunnel(host, port)
        else:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
        self._conns[(host, port, bypass_proxy)] = (conn, time.monotonic())
        return conn

    def request_json(
        self,
        method: str,
        host: str,
        port: int,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 2.5,
        bypass_proxy: bool = True,
    ) -> tuple[int, str]:
        req_headers = {"Connection": "keep-alive", **(headers or {})}
        key = (host, port, bypass_proxy)
        with self._lock:
            last_exc: Exception | None = None
            for attempt in range(2):
                entry = self._conns.get(key)
                if entry is not None and (time.monotonic() - entry[1]) > 50.0:
                    self._close_key_locked(key)
                    entry = None
                reused = entry is not None
                try:
                    conn = entry[0] if entry is not None else self._open_locked(host, port, bypass_proxy, timeout)
                    conn.timeout = timeout
                    if conn.sock is not None:
                        conn.sock.settimeout(timeout)
                    conn.request(method, path, body=body, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read().decode("utf-8", errors="replace")
                    status = resp.status
                    if resp.will_close:
                        self._close_key_locked(key)
                    else:
                        self._conns[key] = (conn, time.monotonic())
                    return status, raw
                except (
                    http.client.HTTPException,
                    BrokenPipeError,
                    ConnectionResetError,
                    ssl.SSLError,
                    OSError,
                ) as exc:
                    last_exc = exc
                    self._close_key_locked(key)
                    is_timeout = isinstance(exc, TimeoutError) or ("timed out" in str(exc).lower())
                    if attempt == 0 and (reused or not is_timeout):
                        continue
                    break
            assert last_exc is not None
            raise last_exc

    def keepalive_ping(self, base_url: str, api_key: str, bypass_proxy: bool = True) -> None:
        """Zero-token GET /models to keep the direct Beijing Bailian TLS socket hot."""
        if not api_key or not base_url:
            return
        parsed = urllib.parse.urlparse(base_url)
        host = parsed.hostname or "dashscope.aliyuncs.com"
        port = parsed.port or 443
        key = (host, port, bypass_proxy)
        with self._lock:
            entry = self._conns.get(key)
            if entry is not None and (time.monotonic() - entry[1]) < 40.0:
                return
        base_path = parsed.path.rstrip("/")
        path = f"{base_path}/models"
        try:
            self.request_json(
                "GET",
                host=host,
                port=port,
                path=path,
                body=None,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=3.0,
                bypass_proxy=bypass_proxy,
            )
        except Exception:
            pass


_GEMINI_HTTP_CLIENT = GeminiKeepAliveClient()
_OPENAI_COMPAT_HTTP_CLIENT = OpenAICompatibleKeepAliveClient()


def ensure_bridge_binary() -> Path:
    """Ensure the native Swift AXUIElement bridge binary is compiled."""
    if BRIDGE_BIN.exists() and os.access(BRIDGE_BIN, os.X_OK):
        if not BRIDGE_SRC.exists() or BRIDGE_BIN.stat().st_mtime >= BRIDGE_SRC.stat().st_mtime:
            return BRIDGE_BIN
    logger.info("Compiling WeComBridge.swift -> %s ...", BRIDGE_BIN)
    subprocess.run(
        ["swiftc", "-O", str(BRIDGE_SRC), "-o", str(BRIDGE_BIN)],
        check=True,
    )
    return BRIDGE_BIN


class BridgeClient:
    """
    Wrapper around the compiled `wecom-bridge` native binary.
    Uses a SINGLE persistent `wecom-bridge daemon` worker process over stdin/stdout JSONL
    so macOS WindowServer / TCC / trustd / syspolicyd never suffer short-lived AX process
    churn or WindowServer Mach port exhaustion.
    """

    def __init__(self, binary_path: Path | None = None) -> None:
        self.binary_path = binary_path or ensure_bridge_binary()
        self._ui_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._stdout_buf = bytearray()
        atexit.register(self.close)

    def _kill_daemon_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._stdout_buf.clear()
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._proc_lock:
            self._kill_daemon_locked()

    def _ensure_daemon_locked(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._kill_daemon_locked()
        self._proc = subprocess.Popen(
            [str(self.binary_path), "daemon"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        return self._proc

    def _read_line_locked(self, proc: subprocess.Popen[bytes], timeout: float) -> bytes | None:
        if proc.stdout is None:
            return None
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            nl = self._stdout_buf.find(b"\n")
            if nl != -1:
                line = bytes(self._stdout_buf[:nl])
                del self._stdout_buf[: nl + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                return None
            chunk = os.read(fd, 65536)
            if not chunk:
                return None
            self._stdout_buf.extend(chunk)

    def _request(self, payload: dict[str, Any], timeout: float = 8.0) -> dict[str, Any]:
        req_bytes = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._proc_lock:
            last_err = "unknown"
            for attempt in range(2):
                try:
                    proc = self._ensure_daemon_locked()
                    assert proc.stdin is not None
                    proc.stdin.write(req_bytes)
                    proc.stdin.flush()
                    line = self._read_line_locked(proc, timeout=timeout)
                    if line is None:
                        last_err = f"wecom-bridge daemon timeout or EOF on {payload.get('cmd')}"
                        self._kill_daemon_locked()
                        if attempt == 0:
                            continue
                        return {"ok": False, "error": last_err}
                    return json.loads(line.decode("utf-8"))
                except Exception as exc:
                    last_err = str(exc)
                    self._kill_daemon_locked()
                    if attempt == 0:
                        continue
            return {"ok": False, "error": last_err}

    def snapshot(self) -> dict[str, Any]:
        res = self._request({"cmd": "snapshot"}, timeout=5.0)
        res.setdefault("sessions", [])
        res.setdefault("messages", [])
        return res

    def notifications(self) -> dict[str, Any]:
        res = self._request({"cmd": "notifications"}, timeout=5.0)
        res.setdefault("banners", [])
        res.setdefault("wecomState", {})
        return res

    def wake(self) -> dict[str, Any]:
        with self._ui_lock:
            return self._request({"cmd": "wake"}, timeout=6.0)

    def hide(self, style: str = "hide", restore_app: str | None = None) -> dict[str, Any]:
        with self._ui_lock:
            req: dict[str, Any] = {"cmd": "hide", "style": style}
            if restore_app:
                req["restore_app"] = restore_app
            return self._request(req, timeout=5.0)

    def switch_session(self, session_name: str) -> dict[str, Any]:
        with self._ui_lock:
            return self._request({"cmd": "switch", "session": session_name}, timeout=8.0)

    def send_message(
        self,
        text: str,
        mode: str = "draft",
        session_name: str | None = None,
        min_members: int = 0,
        required_members: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._ui_lock:
            req: dict[str, Any] = {"cmd": "send", "text": text, "mode": mode}
            if session_name:
                req["session"] = session_name
            if min_members > 0:
                req["min_members"] = int(min_members)
            if required_members:
                req["required_members"] = [str(m).strip() for m in required_members if str(m).strip()]
            return self._request(req, timeout=10.0)


def create_default_bridge() -> Any:
    """Return the macOS Swift AX BridgeClient."""
    if sys.platform != "darwin":
        raise RuntimeError("WeCom Auto-Reply Assistant currently supports macOS only.")
    return BridgeClient()


def group_matches_target(group_name: str, target_groups: list[str]) -> str | None:
    """
    Strict EXACT group name match (zero fuzzy/substring matching!).
    Prevents ever confusing a similarly named subgroup (e.g. '国家舆情报告工作群')
    with the target group ('国家舆情报告工作总群').
    """
    clean_g = (group_name or "").strip()
    if not clean_g:
        return None
    for tg in target_groups:
        clean_t = (tg or "").strip()
        if not clean_t:
            continue
        if clean_t == "*" or clean_t == clean_g:
            return tg
    return None


def roster_overlap_count(visible_members: list[str], required_members: list[str]) -> int:
    """Count how many required roster names appear in the right-sidebar groupMembers list."""
    if not visible_members or not required_members:
        return 0
    vis_set = {str(m).strip() for m in visible_members if str(m).strip()}
    return sum(1 for r in required_members if str(r).strip() in vis_set)


def resolve_effective_active_title(cfg: dict[str, Any], active_chat: dict[str, Any] | None) -> str:
    """
    Route A width-independent group identification:
      1. If AX already resolved a non-empty exact chat title, trust it directly.
      2. If title is empty '' (e.g. during a signup flood / 'N条新消息' / pinned same-width group),
         verify right-sidebar physical memberCount >= min_member_count AND groupMembers roster overlap
         against configured rules to recover the exact group name with zero width-guessing.
    """
    chat = active_chat or {}
    raw_title = (chat.get("title") or "").strip()
    if raw_title:
        return raw_title

    member_count = chat.get("memberCount")
    visible_members = chat.get("groupMembers") or []
    if member_count is None or not visible_members:
        return ""

    for rule in cfg.get("rules", []):
        if not rule.get("enabled", True):
            continue
        min_members = int(rule.get("min_member_count", 0) or 0)
        req_members = [str(m).strip() for m in (rule.get("required_group_members") or []) if str(m).strip()]
        tgs = [g.strip() for g in rule.get("target_groups", []) if g.strip() and g.strip() != "*"]
        if min_members <= 0 or not req_members or len(tgs) != 1:
            continue
        if int(member_count) < min_members:
            continue
        needed = min(4, len(req_members))
        if roster_overlap_count(visible_members, req_members) >= needed:
            return tgs[0]
    return ""


def is_monitored_group(cfg: dict[str, Any], group_name: str) -> bool:
    """Return True if group_name exactly matches any enabled rule's target_groups."""
    if not (group_name or "").strip():
        return False
    for rule in cfg.get("rules", []):
        if not rule.get("enabled", True):
            continue
        tgs = [g.strip() for g in rule.get("target_groups", []) if g.strip()]
        if group_matches_target(group_name, tgs):
            return True
    return False


def looks_like_forwarded_chat_record(content: str) -> bool:
    """Detect forwarded multi-message chat history cards so quoted old recruitments never trigger."""
    if not content:
        return False
    if "的聊天记录" in content:
        return True
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if len(lines) >= 3:
        speaker_lines = sum(1 for ln in lines if re.match(r"^[\u4e00-\u9fffA-Za-z0-9_]{2,10}[:：]\s*\S", ln))
        if speaker_lines >= 2:
            return True
    return False


def match_rule(
    rule: dict[str, Any],
    group_name: str,
    sender: str,
    content: str,
    is_outgoing: bool,
    self_names: list[str],
    is_announcement: bool = False,
    ignore_placeholder: bool = True,
) -> tuple[bool, str]:
    """Local fast regex/keyword matcher (used directly or as zero-latency fallback)."""
    if not rule.get("enabled", True):
        return False, "rule_disabled"

    if is_outgoing:
        return False, "outgoing_message"

    clean_sender = sender.strip()
    if clean_sender and any(clean_sender == s.strip() for s in self_names if s.strip()):
        return False, "sender_is_self"

    clean_content = content.replace("\ufffc", "").strip()
    if ignore_placeholder and not clean_content:
        return False, "placeholder_or_empty_content"

    target_groups: list[str] = [g.strip() for g in rule.get("target_groups", []) if g.strip()]
    if not target_groups:
        return False, "no_target_groups_configured"

    if not group_matches_target(group_name, target_groups):
        return False, f"group_not_matched({group_name})"

    allowed_senders: list[str] = [s.strip() for s in rule.get("allowed_senders", []) if s.strip()]
    if allowed_senders:
        sender_matched = any(
            (a == "*" or a == clean_sender or a.lower() in clean_sender.lower())
            for a in allowed_senders
        )
        if not sender_matched:
            return False, f"sender_not_allowed({clean_sender})"

    blocked_senders: list[str] = [s.strip() for s in rule.get("blocked_senders", []) if s.strip()]
    if blocked_senders and clean_sender:
        if any(b == clean_sender or b.lower() in clean_sender.lower() for b in blocked_senders):
            return False, f"sender_blocked({clean_sender})"

    if rule.get("only_announcements", False) and not is_announcement:
        return False, "not_an_announcement"

    exclude_keywords: list[str] = [k for k in rule.get("exclude_keywords", []) if k]
    for ex_kw in exclude_keywords:
        if ex_kw.lower() in clean_content.lower():
            return False, f"excluded_keyword({ex_kw})"

    require_mention = (rule.get("require_mention") or "").strip()
    if require_mention and require_mention.lower() not in clean_content.lower():
        return False, f"missing_mention({require_mention})"

    keywords: list[str] = [k for k in rule.get("keywords", []) if k]
    regex_pattern = (rule.get("regex") or "").strip()

    if not keywords and not regex_pattern and not require_mention:
        return True, "matched_group_all_content"

    if keywords:
        for kw in keywords:
            if kw.lower() in clean_content.lower():
                return True, f"matched_keyword({kw})"

    if regex_pattern:
        try:
            m = re.search(regex_pattern, clean_content, flags=re.IGNORECASE)
            if m:
                return True, f"matched_regex({m.group(0)})"
        except re.error as exc:
            return False, f"invalid_regex({exc})"

    if require_mention and not keywords and not regex_pattern:
        return True, f"matched_mention({require_mention})"

    return False, "content_not_matched"


def check_group_and_sender_preconditions(
    rule: dict[str, Any],
    group_name: str,
    sender: str,
    content: str,
    is_outgoing: bool,
    self_names: list[str],
    is_announcement: bool = False,
    ignore_placeholder: bool = True,
    min_chars: int = 5,
    member_count: int | None = None,
    enforce_member_count: bool = True,
) -> tuple[bool, str]:
    """
    0ms local pre-filter before calling Gemini / Jev API:
    checks enabled, outgoing, self, empty, forwarded chat record, min length,
    exact target_groups, min_member_count, allowed/blocked senders, exclude_keywords.
    """
    if not rule.get("enabled", True):
        return False, "rule_disabled"
    if is_outgoing:
        return False, "outgoing_message"
    clean_sender = sender.strip()
    if clean_sender and any(clean_sender == s.strip() for s in self_names if s.strip()):
        return False, "sender_is_self"
    clean_content = content.replace("\ufffc", "").strip()
    if ignore_placeholder and not clean_content:
        return False, "placeholder_or_empty_content"
    if looks_like_forwarded_chat_record(clean_content):
        return False, "forwarded_chat_record"
    if len(clean_content) < min_chars:
        return False, f"too_short({len(clean_content)}<{min_chars})"

    target_groups: list[str] = [g.strip() for g in rule.get("target_groups", []) if g.strip()]
    if not target_groups:
        return False, "no_target_groups_configured"
    if not group_matches_target(group_name, target_groups):
        return False, f"group_not_matched({group_name})"

    min_members = int(rule.get("min_member_count", 0) or 0)
    if enforce_member_count and min_members > 0:
        if member_count is None or int(member_count) < min_members:
            return False, f"member_count_too_small({member_count}<{min_members})"

    allowed_senders: list[str] = [s.strip() for s in rule.get("allowed_senders", []) if s.strip()]
    if allowed_senders:
        if not any(a == "*" or a == clean_sender or a.lower() in clean_sender.lower() for a in allowed_senders):
            return False, f"sender_not_allowed({clean_sender})"

    blocked_senders: list[str] = [s.strip() for s in rule.get("blocked_senders", []) if s.strip()]
    if blocked_senders and clean_sender:
        if any(b == clean_sender or b.lower() in clean_sender.lower() for b in blocked_senders):
            return False, f"sender_blocked({clean_sender})"

    if rule.get("only_announcements", False) and not is_announcement:
        return False, "not_an_announcement"

    for ex_kw in [k for k in rule.get("exclude_keywords", []) if k]:
        if ex_kw.lower() in clean_content.lower():
            return False, f"excluded_keyword({ex_kw})"

    return True, "preconditions_passed"


def classify_with_gemini_decisions(
    cls_cfg: dict[str, Any],
    group_name: str,
    sender: str,
    content: str,
    is_announcement: bool,
    default_reply: str = "报名",
) -> dict[str, Any]:
    """
    Google Gemini Decisions API (`POST https://generativelanguage.googleapis.com/v1beta/decisions`)
    powered by `gemini-decision-1`: zero output tokens, single-pass calibrated `noul` + `choice`.
    """
    api_key = (cls_cfg.get("api_key") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        return {"ok": False, "error": "no_gemini_api_key"}

    model = (cls_cfg.get("model") or "gemini-decision-1").strip()
    timeout_sec = float(cls_cfg.get("timeout_seconds", 4.5))
    instructions = (cls_cfg.get("prompt") or DEFAULT_CLASSIFIER_PROMPT).strip()

    input_text = (
        f"群聊名称：{group_name}\n"
        f"消息类型：{'群公告卡片' if is_announcement else '普通群消息'}\n"
        f"发送人：{sender or '未知'}\n"
        f"消息内容：{content}"
    )

    payload = {
        "model": model,
        "input": input_text,
        "questions": {
            "is_recruitment": {
                "type": "noul",
                "instructions": instructions,
            },
            "reply_action": {
                "type": "choice",
                "instructions": "如果这条消息是老师/负责人发起的招募通知（包括'N位/个/名同学 + 选题'极简格式或群公告招募），应当如何回复？",
                "criteria": {
                    "signup": "任务/报告招募通知（含极简'N位同学+选题'、群公告招募、或未指定特定口令时）回复'报名'",
                    "plus_one": "招募通知明确要求群里扣1或回复'1'或'+1'",
                    "ignore": "不是招募通知、已满员截止、拉群指令、后续催稿、或是同学跟帖/日常讨论",
                },
            },
        },
    }

    t0 = time.monotonic()
    try:
        status_code, raw_body = _GEMINI_HTTP_CLIENT.request_json(
            "POST",
            "/v1beta/decisions",
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            timeout=timeout_sec,
        )
        if status_code >= 400:
            return {"ok": False, "error": f"gemini_decisions_http_{status_code}: {raw_body[:300]}"}
        data = json.loads(raw_body)
        latency_ms = int((time.monotonic() - t0) * 1000)
        answers = data.get("answers") or {}
        noul_ans = answers.get("is_recruitment") or {}
        choice_ans = answers.get("reply_action") or {}

        prob = float(noul_ans.get("noul", 0.0))
        choice = (choice_ans.get("choice") or "signup").strip()
        probs = choice_ans.get("probabilities") or {}
        if choice == "plus_one":
            reply_text = "1"
        elif choice == "signup":
            reply_text = default_reply
        else:
            reply_text = default_reply

        # Dual-head consensus: require BOTH noul >= draft_threshold AND reply_action != "ignore"
        is_rec = (prob >= float(cls_cfg.get("draft_threshold", 0.60))) and (choice != "ignore")
        return {
            "ok": True,
            "provider": f"gemini_decisions({model})",
            "latency_ms": latency_ms,
            "is_recruitment": is_rec,
            "confidence": prob,
            "reply_text": reply_text,
            "reason": f"noul={prob:.3f}, choice={choice}({probs.get(choice, 0.0):.2f})",
        }
    except Exception as exc:
        return {"ok": False, "error": f"gemini_decisions_error: {exc}"}


def classify_with_gemini(
    cls_cfg: dict[str, Any],
    group_name: str,
    sender: str,
    content: str,
    is_announcement: bool,
    default_reply: str = "报名",
) -> dict[str, Any]:
    """
    Ultra-fast structured semantic classification using Google AI Studio Gemini Flash-Lite
    (`gemini-3.5-flash-lite` with thinkingLevel="minimal" + strict responseSchema).
    """
    api_key = (cls_cfg.get("api_key") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        return {"ok": False, "error": "no_gemini_api_key"}

    model = (cls_cfg.get("model") or "gemini-3.5-flash-lite").strip()
    timeout_sec = float(cls_cfg.get("timeout_seconds", 4.5))
    system_instruction = (cls_cfg.get("prompt") or DEFAULT_CLASSIFIER_PROMPT).strip()
    thinking_level = (cls_cfg.get("thinking_level") or "minimal").strip()

    user_text = (
        f"群聊名称：{group_name}\n"
        f"消息类型：{'群公告卡片' if is_announcement else '普通群消息'}\n"
        f"发送人：{sender or '未知'}\n"
        f"消息内容：{content}"
    )

    gen_config: dict[str, Any] = {
        "temperature": 0.0,
        "maxOutputTokens": 120,
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "is_recruitment": {"type": "BOOLEAN"},
                "confidence": {"type": "NUMBER"},
                "reply_text": {"type": "STRING"},
                "reason": {"type": "STRING"},
            },
            "required": ["is_recruitment", "confidence", "reply_text", "reason"],
        },
    }

    # Gemini 3.x uses thinkingLevel="minimal"; Gemini 2.5 uses thinkingBudget=0
    if "2.5" in model:
        gen_config["thinkingConfig"] = {"thinkingBudget": 0}
    else:
        gen_config["thinkingConfig"] = {"thinkingLevel": thinking_level}

    payload = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": user_text}]}],
        "generationConfig": gen_config,
    }

    path = f"/v1beta/models/{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
    t0 = time.monotonic()
    try:
        status_code, raw_body = _GEMINI_HTTP_CLIENT.request_json(
            "POST",
            path,
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            timeout=timeout_sec,
        )
        if status_code >= 400:
            return {"ok": False, "error": f"gemini_http_{status_code}: {raw_body[:300]}"}
        data = json.loads(raw_body)
        latency_ms = int((time.monotonic() - t0) * 1000)
        candidates = data.get("candidates") or []
        if not candidates:
            return {"ok": False, "error": "empty_gemini_candidates", "latency_ms": latency_ms}
        parts = candidates[0].get("content", {}).get("parts") or []
        raw_text = "".join(p.get("text", "") for p in parts).strip()
        parsed = json.loads(raw_text)
        return {
            "ok": True,
            "provider": f"gemini({model})",
            "latency_ms": latency_ms,
            "is_recruitment": bool(parsed.get("is_recruitment", False)),
            "confidence": float(parsed.get("confidence", 0.0)),
            "reply_text": (parsed.get("reply_text") or default_reply).strip() or default_reply,
            "reason": (parsed.get("reason") or "").strip(),
        }
    except Exception as exc:
        return {"ok": False, "error": f"gemini_error: {exc}"}


def classify_with_openai_compatible(
    cls_cfg: dict[str, Any],
    group_name: str,
    sender: str,
    content: str,
    is_announcement: bool,
    default_reply: str = "报名",
) -> dict[str, Any]:
    """
    Ultra-fast structured semantic classification via OpenAI-compatible domestic endpoints
    (default: Alibaba Cloud Bailian `qwen3.8-flash` with `enable_thinking=False` + direct no-proxy keep-alive).
    """
    provider_label = (cls_cfg.get("provider") or "bailian").strip().lower()
    api_key = (
        cls_cfg.get("api_key")
        or os.environ.get("DASHSCOPE_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    ).strip()
    if not api_key:
        return {"ok": False, "error": f"no_{provider_label}_api_key"}

    base_url = (cls_cfg.get("base_url") or "https://dashscope.aliyuncs.com/compatible-mode/v1").strip().rstrip("/")
    model = (cls_cfg.get("model") or "qwen3.8-flash").strip()
    timeout_sec = float(cls_cfg.get("timeout_seconds", 2.5))
    bypass_proxy = bool(cls_cfg.get("bypass_proxy", provider_label == "bailian"))
    system_instruction = (cls_cfg.get("prompt") or DEFAULT_CLASSIFIER_PROMPT).strip()

    user_text = (
        f"群聊名称：{group_name}\n"
        f"消息类型：{'群公告卡片' if is_announcement else '普通群消息'}\n"
        f"发送人：{sender or '未知'}\n"
        f"消息内容：{content}"
    )

    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": user_text},
        ],
        "temperature": 0.0,
        "max_tokens": 128,
        "response_format": {"type": "json_object"},
    }
    if cls_cfg.get("enable_thinking") is False or (provider_label == "bailian" and cls_cfg.get("enable_thinking") is None):
        payload["enable_thinking"] = False

    parsed_url = urllib.parse.urlparse(base_url)
    host = parsed_url.hostname or "dashscope.aliyuncs.com"
    port = parsed_url.port or 443
    path = f"{parsed_url.path.rstrip('/')}/chat/completions"

    t0 = time.monotonic()
    try:
        status_code, raw_body = _OPENAI_COMPAT_HTTP_CLIENT.request_json(
            "POST",
            host=host,
            port=port,
            path=path,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=timeout_sec,
            bypass_proxy=bypass_proxy,
        )
        if status_code >= 400:
            return {"ok": False, "error": f"{provider_label}_http_{status_code}: {raw_body[:300]}"}
        data = json.loads(raw_body)
        latency_ms = int((time.monotonic() - t0) * 1000)
        choices = data.get("choices") or []
        if not choices:
            return {"ok": False, "error": f"empty_{provider_label}_choices", "latency_ms": latency_ms}
        raw_text = ((choices[0].get("message") or {}).get("content") or "").strip()
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE | re.DOTALL).strip()
        parsed = json.loads(raw_text)
        return {
            "ok": True,
            "provider": f"{provider_label}({model})",
            "latency_ms": latency_ms,
            "is_recruitment": bool(parsed.get("is_recruitment", False)),
            "confidence": float(parsed.get("confidence", 0.0)),
            "reply_text": (parsed.get("reply_text") or default_reply).strip() or default_reply,
            "reason": (parsed.get("reason") or "").strip(),
        }
    except Exception as exc:
        return {"ok": False, "error": f"{provider_label}_error: {exc}"}


def _dispatch_semantic_classifier(
    cls_cfg: dict[str, Any],
    group_name: str,
    sender: str,
    content: str,
    is_announcement: bool,
    default_reply: str = "报名",
) -> dict[str, Any]:
    provider = (cls_cfg.get("provider") or "").strip().lower()
    if provider in ("bailian", "openai_compatible", "openai"):
        return classify_with_openai_compatible(cls_cfg, group_name, sender, content, is_announcement, default_reply)
    if provider == "gemini_decisions":
        return classify_with_gemini_decisions(cls_cfg, group_name, sender, content, is_announcement, default_reply)
    if provider == "gemini":
        return classify_with_gemini(cls_cfg, group_name, sender, content, is_announcement, default_reply)
    if provider == "jev":
        return classify_with_jev(cls_cfg, group_name, sender, content, is_announcement, default_reply)
    return {"ok": False, "error": f"unsupported_provider({provider})"}


def classify_with_jev(
    cls_cfg: dict[str, Any],
    group_name: str,
    sender: str,
    content: str,
    is_announcement: bool,
    default_reply: str = "报名",
) -> dict[str, Any]:
    """Optional TypeSafe AI Jev System One classifier (`POST https://api.typesafe.ai/v1/systemone`)."""
    api_key = (cls_cfg.get("api_key") or os.environ.get("TYPESAFE_API_KEY") or os.environ.get("JEV_API_KEY") or "").strip()
    if not api_key:
        return {"ok": False, "error": "no_typesafe_api_key"}

    model = (cls_cfg.get("model") or "jev-latest").strip()
    timeout_sec = float(cls_cfg.get("timeout_seconds", 4.0))
    state = (
        f"群聊名称：{group_name}\n"
        f"消息类型：{'群公告' if is_announcement else '普通群消息'}\n"
        f"发送人：{sender or '未知'}\n"
        f"消息内容：{content}"
    )

    payload = {
        "model": model,
        "state": state,
        "questions": {
            "is_recruitment": {
                "type": "noul",
                "instructions": cls_cfg.get("prompt") or DEFAULT_CLASSIFIER_PROMPT,
            },
            "reply_style": {
                "type": "choice",
                "options": ["报名", "1", "ignore"],
                "instructions": "如果是招募报名通知，应该回复'报名'还是'1'？不是招募则选'ignore'。",
            },
        },
    }
    req = urllib.request.Request(
        "https://api.typesafe.ai/v1/systemone",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec, context=get_ssl_context()) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        latency_ms = int((time.monotonic() - t0) * 1000)
        answers = data.get("answers") or {}
        prob = float((answers.get("is_recruitment") or {}).get("noul", 0.0))
        choice = ((answers.get("reply_style") or {}).get("choice") or default_reply).strip()
        reply_text = default_reply if choice in ("", "ignore") else choice
        return {
            "ok": True,
            "provider": f"jev({model})",
            "latency_ms": latency_ms,
            "is_recruitment": prob >= float(cls_cfg.get("draft_threshold", 0.6)),
            "confidence": prob,
            "reply_text": reply_text,
            "reason": f"jev_noul={prob:.3f}",
        }
    except Exception as exc:
        return {"ok": False, "error": f"jev_error: {exc}"}


def evaluate_rule_with_classifier(
    cfg: dict[str, Any],
    rule: dict[str, Any],
    group_name: str,
    sender: str,
    content: str,
    is_outgoing: bool,
    is_announcement: bool = False,
    member_count: int | None = None,
    enforce_member_count: bool = True,
) -> dict[str, Any]:
    """
    Unified two-stage recruitment classifier:
      - Stage 0: 0ms local precondition filter (exact group, min_member_count, self, forwarded chat, length, exclude_keywords)
      - Stage 1: Semantic classifier (`gemini_decisions` / `gemini` / `jev`) if enabled & API key available
        * confidence >= auto_threshold  -> matched=True, recommended_mode=agent.send_mode
        * draft_threshold <= conf < auto_threshold -> matched=True, recommended_mode="draft"
      - Fallback: Local regex matcher ONLY if provider == "regex" OR fallback_to_regex=True (and NEVER auto-sends on fallback; capped to draft!)
    """
    agent_cfg = cfg.get("agent", {})
    cls_cfg = cfg.get("classifier", {})
    self_names = agent_cfg.get("self_names", ["我"])
    ignore_placeholder = bool(agent_cfg.get("ignore_placeholder_messages", True))
    global_send_mode = (agent_cfg.get("send_mode") or "draft").lower()
    default_reply = (rule.get("reply_template") or "报名").strip()

    provider = (cls_cfg.get("provider") or "regex").lower()
    min_chars = int(cls_cfg.get("min_chars", 5))
    auto_threshold = float(cls_cfg.get("auto_threshold", 0.92))
    draft_threshold = float(cls_cfg.get("draft_threshold", 0.70))
    fallback_to_regex = bool(cls_cfg.get("fallback_to_regex", False))

    semantic_providers = ("bailian", "openai_compatible", "openai", "gemini_decisions", "gemini", "jev")

    # Stage 0: Fast local precondition check
    pre_ok, pre_reason = check_group_and_sender_preconditions(
        rule=rule,
        group_name=group_name,
        sender=sender,
        content=content,
        is_outgoing=is_outgoing,
        self_names=self_names,
        is_announcement=is_announcement,
        ignore_placeholder=ignore_placeholder,
        min_chars=min_chars if provider in semantic_providers else 1,
        member_count=member_count,
        enforce_member_count=enforce_member_count,
    )
    if not pre_ok:
        return {
            "matched": False,
            "reason": pre_reason,
            "confidence": 0.0,
            "reply_text": "",
            "recommended_mode": global_send_mode,
            "source": "precondition",
        }

    # Stage 1: Semantic Classifier (Primary + optional automatic hot Failover to backup provider!)
    if provider in semantic_providers:
        cls_res = _dispatch_semantic_classifier(cls_cfg, group_name, sender, content, is_announcement, default_reply)
        used_failover = False

        if not cls_res.get("ok"):
            primary_err = cls_res.get("error", "unknown")
            fb_cfg = cls_cfg.get("fallback_classifier")
            if isinstance(fb_cfg, dict) and (fb_cfg.get("provider") or "").strip().lower() in semantic_providers:
                fb_merged = dict(fb_cfg)
                if "prompt" not in fb_merged and "prompt" in cls_cfg:
                    fb_merged["prompt"] = cls_cfg["prompt"]
                if not (fb_merged.get("api_key") or "").strip():
                    fb_provider = (fb_merged.get("provider") or "").strip().lower()
                    if fb_provider == provider and (cls_cfg.get("api_key") or "").strip():
                        fb_merged["api_key"] = cls_cfg["api_key"]
                logger.warning(
                    "[Classifier Failover] Primary %s(%s) failed (%s); failing over to %s(%s).",
                    provider,
                    cls_cfg.get("model", ""),
                    primary_err,
                    fb_merged.get("provider", ""),
                    fb_merged.get("model", ""),
                )
                fb_res = _dispatch_semantic_classifier(fb_merged, group_name, sender, content, is_announcement, default_reply)
                if fb_res.get("ok"):
                    cls_res = fb_res
                    used_failover = True
                else:
                    cls_res = {
                        "ok": False,
                        "error": f"{primary_err}; failover_failed: {fb_res.get('error', 'unknown')}",
                    }

        if cls_res.get("ok"):
            is_rec = bool(cls_res.get("is_recruitment", False))
            conf = float(cls_res.get("confidence", 0.0))
            reply_text = cls_res.get("reply_text") or default_reply
            detail_reason = cls_res.get("reason") or ""
            lat = cls_res.get("latency_ms", 0)
            src = cls_res.get("provider", provider)
            if used_failover:
                src = f"{src}[failover]"

            if is_rec and conf >= auto_threshold:
                return {
                    "matched": True,
                    "reason": f"{src}({conf:.2f}, {lat}ms): {detail_reason}",
                    "confidence": conf,
                    "reply_text": reply_text,
                    "recommended_mode": global_send_mode,
                    "source": src,
                }
            if is_rec and conf >= draft_threshold:
                return {
                    "matched": True,
                    "reason": f"{src}_draft_band({conf:.2f}, {lat}ms): {detail_reason}",
                    "confidence": conf,
                    "reply_text": reply_text,
                    "recommended_mode": "draft",
                    "source": src,
                }
            return {
                "matched": False,
                "reason": f"{src}_rejected(is_rec={is_rec}, conf={conf:.2f}, {lat}ms): {detail_reason}",
                "confidence": conf,
                "reply_text": "",
                "recommended_mode": global_send_mode,
                "source": src,
            }

        # Classifier call failed or no API key configured
        err_msg = cls_res.get("error", "unknown")
        if not fallback_to_regex:
            return {
                "matched": False,
                "reason": f"classifier_failed({err_msg})",
                "confidence": 0.0,
                "reply_text": "",
                "recommended_mode": global_send_mode,
                "source": provider,
            }
        logger.debug("Classifier (%s) unavailable (%s); falling back to local regex.", provider, err_msg)

    # Fallback / Regex mode
    rx_ok, rx_reason = match_rule(
        rule=rule,
        group_name=group_name,
        sender=sender,
        content=content,
        is_outgoing=is_outgoing,
        self_names=self_names,
        is_announcement=is_announcement,
        ignore_placeholder=ignore_placeholder,
    )
    # Fallback / Regex mode: NEVER allow fallback regex to auto-send when semantic classifier failed!
    fallback_mode = "draft" if provider != "regex" else global_send_mode
    return {
        "matched": rx_ok,
        "reason": f"regex_fallback({rx_reason})" if provider != "regex" else rx_reason,
        "confidence": 1.0 if rx_ok else 0.0,
        "reply_text": default_reply if rx_ok else "",
        "recommended_mode": fallback_mode,
        "source": "regex_fallback" if provider != "regex" else "regex",
    }


def _normalize_banner_compare_text(text: str) -> str:
    """Normalize emoji placeholders ([玫瑰] vs \\ufffc) and whitespace for exact banner-to-bubble equality checks."""
    cleaned = re.sub(r"\[[^\[\]\n]{1,8}\]|\ufffc", "", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def parse_notification_banner_header_and_body(combined_text: str) -> tuple[str, str, str]:
    """
    Split a macOS Notification Center banner string into (chat_title, inferred_sender, body_text).
    Only chat_title (NEVER the message body!) is allowed to match rule target_groups.
    Examples:
      '国家舆情报告工作总群 | 王老师: 需要5个同学写应急简报' -> ('国家舆情报告工作总群', '王老师', '需要5个同学写应急简报')
      '企业微信 | 国家舆情报告工作总群 | 王老师: 需要5个同学' -> ('国家舆情报告工作总群', '王老师', '需要5个同学')
      '王老师 | 明天需要6位同学做专报' -> ('王老师', '王老师', '明天需要6位同学做专报')
    """
    parts = [p.strip() for p in (combined_text or "").split("|") if p.strip()]
    # Strip leading app label if present
    while len(parts) >= 2 and parts[0] in ("企业微信", "WeCom", "UniWeCom", "企业微信（iPhone）", "企业微信 (iPhone)"):
        parts = parts[1:]
    if not parts:
        return "", "", ""
    chat_title = parts[0]
    body_raw = " | ".join(parts[1:]).strip() if len(parts) > 1 else ""

    inferred_sender = ""
    body_clean = body_raw
    if (
        len(parts) >= 3
        and ":" not in parts[1]
        and "：" not in parts[1]
        and " " not in parts[1]
        and 1 <= len(parts[1]) <= 15
        and parts[1] not in ("企业微信", "群公告")
    ):
        # macOS 27 3-line banner layout: [chat_title, sender/subtitle, body]
        inferred_sender = parts[1]
        body_clean = " | ".join(parts[2:]).strip()
    else:
        m_sender = re.match(r"^([^\s|:：]{1,12})[:：]\s*(.*)$", body_raw, flags=re.DOTALL)
        if m_sender:
            cand = m_sender.group(1).strip()
            if cand not in ("企业微信", "群公告"):
                inferred_sender = cand
                body_clean = m_sender.group(2).strip()
        elif body_raw:
            # 1-on-1 DM banner often omits "sender: " prefix; sender is the chat title
            inferred_sender = chat_title
    return chat_title, inferred_sender, body_clean


def match_notification_banner(
    cfg: dict[str, Any],
    combined_text: str,
) -> dict[str, Any]:
    """
    Inspect a macOS Notification Center banner string (sender-agnostic!).
    Strictly matches target_groups ONLY against the parsed banner chat title (never message body!).
    """
    agent_cfg = cfg.get("agent", {})
    wake_keywords = agent_cfg.get("wake_banner_keywords", ["群公告", "@所有人"])
    rules = cfg.get("rules", [])

    banner_chat_title, inferred_sender, body_for_cls = parse_notification_banner_header_and_body(combined_text)
    if not banner_chat_title or not body_for_cls:
        return {
            "matched": False,
            "trigger_type": None,
            "target_group": None,
            "rule": None,
            "reason": "banner_missing_title_or_body",
            "confidence": 0.0,
            "reply_text": "",
            "recommended_mode": "draft",
        }

    last_monitored_reason = ""
    for rule in rules:
        if not rule.get("enabled", True):
            continue
        target_groups = [g.strip() for g in rule.get("target_groups", []) if g.strip()]
        matched_group = group_matches_target(banner_chat_title, target_groups)
        if not matched_group:
            continue

        ev = evaluate_rule_with_classifier(
            cfg=cfg,
            rule=rule,
            group_name=matched_group,
            sender=inferred_sender,
            content=body_for_cls,
            is_outgoing=False,
            is_announcement=("群公告" in body_for_cls),
            enforce_member_count=False,
        )
        if ev["matched"]:
            return {
                "matched": True,
                "trigger_type": "direct_rule",
                "target_group": matched_group,
                "inferred_sender": inferred_sender,
                "rule": rule,
                "reason": ev["reason"],
                "confidence": ev["confidence"],
                "reply_text": ev["reply_text"],
                "recommended_mode": ev["recommended_mode"],
            }
        last_monitored_reason = ev.get("reason") or last_monitored_reason

        for wk in wake_keywords:
            if wk and wk.lower() in body_for_cls.lower():
                return {
                    "matched": True,
                    "trigger_type": "announcement_wake",
                    "target_group": matched_group,
                    "inferred_sender": inferred_sender,
                    "rule": rule,
                    "reason": f"banner_wake_keyword({wk})",
                    "confidence": 0.0,
                    "reply_text": rule.get("reply_template", "报名"),
                    "recommended_mode": (agent_cfg.get("send_mode") or "draft").lower(),
                }

    return {
        "matched": False,
        "trigger_type": None,
        "target_group": None,
        "rule": None,
        "reason": last_monitored_reason or "banner_not_matched",
        "confidence": 0.0,
        "reply_text": "",
        "recommended_mode": "draft",
    }


class WeComAutoReplyEngine:
    """
    Stateful engine supporting:
      - Open window monitoring
      - Minimized / Hidden window direct AX monitoring + auto-wake & re-minimize
      - Closed-to-tray macOS Notification Center banner monitoring + auto-wake & re-hide
      - Google AI Studio (gemini-3.5-flash-lite) / Jev / Regex classification
    """

    def __init__(self, config_path: Path, bridge: Any | None = None) -> None:
        self.config_path = config_path
        self.config_lock = threading.Lock()
        self.config = self._load_config()
        self.bridge = bridge or create_default_bridge()

        self.sessions_baseline_initialized = False
        self.banners_baseline_initialized = False
        self.initialized_groups: set[str] = set()
        self.seen_fingerprints: set[str] = set()
        self.seen_banner_fps: set[str] = set()
        self.seen_session_previews: dict[str, str] = {}
        self.last_viewport_fps_by_group: dict[str, set[str]] = {}
        self.recent_self_replies: set[str] = set()
        self.last_reply_time_by_key: dict[str, float] = {}
        self._reply_lock = threading.Lock()

        self.last_snapshot: dict[str, Any] = {}
        self.last_notifications: dict[str, Any] = {}
        self.message_history: list[dict[str, Any]] = []
        self.reply_history: list[dict[str, Any]] = []
        self.sse_subscribers: list[queue.Queue[dict[str, Any]]] = []
        self.sse_lock = threading.Lock()

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None
        self._last_open_banner_poll: float = 0.0
        self._last_window_state: str | None = None

    @property
    def baseline_initialized(self) -> bool:
        return self.sessions_baseline_initialized

    def _load_config(self) -> dict[str, Any]:
        if self.config_path.exists():
            with open(self.config_path, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    def get_config(self) -> dict[str, Any]:
        with self.config_lock:
            return json.loads(json.dumps(self.config))

    def update_config(self, new_config: dict[str, Any]) -> dict[str, Any]:
        with self.config_lock:
            self.config = new_config
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, ensure_ascii=False, indent=2)
            return json.loads(json.dumps(self.config))

    def subscribe_sse(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=100)
        with self.sse_lock:
            self.sse_subscribers.append(q)
        return q

    def unsubscribe_sse(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self.sse_lock:
            if q in self.sse_subscribers:
                self.sse_subscribers.remove(q)

    def broadcast_event(self, event_type: str, data: dict[str, Any]) -> None:
        evt = {
            "event": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
        with self.sse_lock:
            for q in list(self.sse_subscribers):
                try:
                    q.put_nowait(evt)
                except queue.Full:
                    pass

    def _in_cooldown(self, group_name: str, rule: dict[str, Any], default_cooldown: float) -> tuple[bool, float]:
        rule_id = rule.get("id") or rule.get("name") or "default"
        cooldown_key = f"{group_name}::{rule_id}"
        rule_cooldown = float(rule.get("cooldown_seconds", default_cooldown))
        elapsed = time.time() - self.last_reply_time_by_key.get(cooldown_key, 0.0)
        if elapsed < rule_cooldown:
            return True, rule_cooldown - elapsed
        return False, 0.0

    def _mark_replied(self, group_name: str, rule: dict[str, Any], reply_text: str) -> float | None:
        rule_id = rule.get("id") or rule.get("name") or "default"
        cooldown_key = f"{group_name}::{rule_id}"
        prev_ts = self.last_reply_time_by_key.get(cooldown_key)
        self.last_reply_time_by_key[cooldown_key] = time.time()
        self.recent_self_replies.add(reply_text.strip())
        return prev_ts

    def _restore_cooldown(self, group_name: str, rule: dict[str, Any], prev_ts: float | None) -> None:
        rule_id = rule.get("id") or rule.get("name") or "default"
        cooldown_key = f"{group_name}::{rule_id}"
        if prev_ts is None:
            self.last_reply_time_by_key.pop(cooldown_key, None)
        else:
            self.last_reply_time_by_key[cooldown_key] = prev_ts

    def _execute_reply_with_auto_wake(
        self,
        group_name: str,
        trigger_sender: str,
        trigger_content: str,
        is_announcement: bool,
        rule: dict[str, Any],
        reason: str,
        reply_text: str,
        effective_mode: str,
        confidence: float,
        reply_source: str,
        was_minimized: bool,
        was_hidden_or_closed: bool,
        switch_needed: bool = False,
        trigger_source: str = "window",
    ) -> dict[str, Any]:
        cfg = self.get_config()
        agent_cfg = cfg.get("agent", {})
        auto_rehide = bool(agent_cfg.get("auto_rehide_after_wake", True))
        default_cooldown = float(agent_cfg.get("cooldown_seconds", 5.0))
        skip_if_self_below = bool(agent_cfg.get("skip_if_self_replied_below", True))
        min_members = int(rule.get("min_member_count", 0) or 0)
        required_members = [str(m).strip() for m in (rule.get("required_group_members") or []) if str(m).strip()]

        if not reply_text:
            return {"ok": False, "error": "Empty reply text"}

        with self._reply_lock:
            in_cd, rem = self._in_cooldown(group_name, rule, default_cooldown)
            if in_cd:
                logger.info("Skipping duplicate reply in '%s' inside reply lock (%.1fs remaining).", group_name, rem)
                return {"ok": False, "error": f"cooldown_active({rem:.1f}s)"}

            prev_app: str | None = None
            woke_by_agent = False

            if was_minimized or was_hidden_or_closed:
                wake_res = self.bridge.wake()
                prev_app = wake_res.get("previousAppBundleId")
                woke_by_agent = True
                if not wake_res.get("ok"):
                    logger.error("Failed to wake WeCom before replying: %s", wake_res.get("error"))
                    return wake_res

            def _maybe_rehide() -> dict[str, Any] | None:
                if woke_by_agent and auto_rehide:
                    time.sleep(0.20)
                    rehide_style = "minimize" if was_minimized else "hide"
                    return self.bridge.hide(style=rehide_style, restore_app=prev_app)
                return None

            # If triggered from sidebar preview (group was not active), switch FIRST with closed-loop retry,
            # then verify Route A physical identity (exact title OR 100+ members + roster fingerprint),
            # and verify we haven't already replied manually!
            if switch_needed:
                fresh_snap: dict[str, Any] = {}
                fresh_chat: dict[str, Any] = {}
                fresh_title = ""
                raw_title = ""
                fresh_members: Any = None
                roster_hits = 0
                needed_roster = min(4, len(required_members))
                last_switch_err = ""

                for switch_attempt in range(2):
                    sw = self.bridge.switch_session(group_name)
                    if not sw.get("ok"):
                        last_switch_err = str(sw.get("error") or "switch_failed")
                        if switch_attempt == 0:
                            time.sleep(0.15)
                            continue
                        logger.warning("[Sidebar Abort] Failed to switch to '%s': %s", group_name, last_switch_err)
                        _maybe_rehide()
                        return {"ok": False, "error": last_switch_err}

                    time.sleep(0.12)
                    for settle in range(2):
                        fresh_snap = self.bridge.snapshot()
                        fresh_chat = fresh_snap.get("activeChat") or {}
                        raw_title = (fresh_chat.get("title") or "").strip()
                        fresh_title = resolve_effective_active_title(cfg, fresh_chat)
                        fresh_members = fresh_chat.get("memberCount")
                        roster_hits = roster_overlap_count(fresh_chat.get("groupMembers") or [], required_members)
                        members_ok = (min_members <= 0) or (fresh_members is not None and int(fresh_members) >= min_members)
                        roster_ok = (not required_members) or (roster_hits >= needed_roster)
                        if fresh_title == group_name and members_ok and roster_ok:
                            break
                        if raw_title and raw_title != group_name:
                            # Clicked into a different chat (or window was behind another app); retry switch once
                            break
                        if settle == 0 and fresh_snap.get("ok"):
                            time.sleep(0.15)

                    members_ok = (min_members <= 0) or (fresh_members is not None and int(fresh_members) >= min_members)
                    roster_ok = (not required_members) or (roster_hits >= needed_roster)
                    if fresh_title == group_name and members_ok and roster_ok:
                        break
                    if switch_attempt == 0:
                        logger.info(
                            "[Sidebar Retry] Attempt 1 landed on raw='%s' resolved='%s' members=%s roster=%d/%d; retrying switch to '%s'...",
                            raw_title,
                            fresh_title,
                            fresh_members,
                            roster_hits,
                            len(required_members),
                            group_name,
                        )
                        time.sleep(0.12)

                if fresh_title != group_name:
                    logger.warning(
                        "[Sidebar Abort] Active chat '%s' (raw='%s', members=%s, roster=%d/%d, win=%s) != exact target '%s'. Refusing to send.",
                        fresh_title,
                        raw_title,
                        fresh_members,
                        roster_hits,
                        len(required_members),
                        fresh_snap.get("window"),
                        group_name,
                    )
                    _maybe_rehide()
                    return {"ok": False, "error": f"title_mismatch({fresh_title}!={group_name})"}
                if min_members > 0 and (fresh_members is None or int(fresh_members) < min_members):
                    logger.warning(
                        "[Sidebar Abort] Group '%s' memberCount=%s < required %d. Refusing to send.",
                        fresh_title,
                        fresh_members,
                        min_members,
                    )
                    _maybe_rehide()
                    return {"ok": False, "error": f"member_count_too_small({fresh_members}<{min_members})"}
                if required_members and roster_hits < needed_roster:
                    logger.warning(
                        "[Sidebar Abort] Group '%s' roster overlap %d/%d < required %d. Refusing to send.",
                        fresh_title,
                        roster_hits,
                        len(required_members),
                        needed_roster,
                    )
                    _maybe_rehide()
                    return {"ok": False, "error": f"roster_mismatch({roster_hits}<{needed_roster})"}

                # Record all visible messages in this switched group so next poll won't re-trigger!
                fresh_msgs = fresh_snap.get("messages") or []
                fp_cnt: dict[str, int] = {}
                fresh_keys: list[str] = []
                for m in fresh_msgs:
                    bfp = m.get("fingerprint") or ""
                    if not bfp:
                        fresh_keys.append("")
                        continue
                    fp_cnt[bfp] = fp_cnt.get(bfp, 0) + 1
                    occ = fp_cnt[bfp]
                    k = bfp if occ == 1 else f"{bfp}#{occ}"
                    fresh_keys.append(k)
                    self.seen_fingerprints.add(k)
                self.initialized_groups.add(fresh_title)
                self.last_viewport_fps_by_group[fresh_title] = {k for k in fresh_keys if k}

                # Check if self already replied manually in recent bottom messages (prevents double-send!)
                if skip_if_self_below and fresh_msgs:
                    self_already = bool(fresh_msgs[-1].get("isOutgoing", False)) or any(
                        bool(m.get("isOutgoing", False)) and (m.get("content") or "").strip() == reply_text.strip()
                        for m in fresh_msgs[-6:]
                    )
                    if self_already:
                        logger.info("[Sidebar Abort] Already replied recently in '%s'; skipping.", group_name)
                        _maybe_rehide()
                        return {"ok": False, "error": "already_replied_below"}

            # Lock cooldown BEFORE sending so concurrent/subsequent cycles can never send twice!
            prev_cd_ts = self._mark_replied(group_name, rule, reply_text)

            send_kwargs: dict[str, Any] = {
                "text": reply_text,
                "mode": effective_mode,
                "session_name": group_name,
                "min_members": min_members,
            }
            if required_members and isinstance(self.bridge, BridgeClient) and type(self.bridge) is BridgeClient:
                send_kwargs["required_members"] = required_members
            send_res = self.bridge.send_message(**send_kwargs)
            # If pre-send safety/anchor check aborted BEFORE anything was sent, release the 300s cooldown lock!
            if not send_res.get("ok"):
                err_txt = str(send_res.get("error") or "")
                if any(k in err_txt for k in ("Safety abort", "not visible", "not found", "Input anchor", "not running", "bring WeCom")):
                    self._restore_cooldown(group_name, rule, prev_cd_ts)

            rehide_res = None
            should_rehide = woke_by_agent and auto_rehide and (
                effective_mode == "auto" or bool(agent_cfg.get("auto_rehide_on_draft", False))
            )
            if should_rehide:
                time.sleep(0.25)
                rehide_style = "minimize" if was_minimized else "hide"
                rehide_res = self.bridge.hide(style=rehide_style, restore_app=prev_app)

            reply_record = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "group": group_name,
                "triggerSource": trigger_source,
                "triggerSender": trigger_sender,
                "triggerContent": trigger_content,
                "isAnnouncement": is_announcement,
                "ruleName": rule.get("name", ""),
                "matchReason": reason,
                "confidence": confidence,
                "replyText": reply_text,
                "replySource": reply_source,
                "sendMode": effective_mode,
                "sendResult": send_res,
                "rehideResult": rehide_res,
            }
            self.reply_history.append(reply_record)
            self.broadcast_event("auto_reply", reply_record)
            logger.info(
                "[Auto-Reply] source=%s group='%s' sender='%s' conf=%.2f mode='%s' reply='%s' ok=%s rehid=%s%s",
                trigger_source,
                group_name,
                trigger_sender,
                confidence,
                effective_mode,
                reply_text,
                send_res.get("ok"),
                bool(rehide_res and rehide_res.get("ok")),
                f" err={send_res.get('error')!r}" if not send_res.get("ok") else "",
            )
            return reply_record

    def evaluate_message(
        self,
        group_name: str,
        sender: str,
        content: str,
        is_outgoing: bool = False,
        is_announcement: bool = False,
        member_count: int | None = None,
        enforce_member_count: bool = False,
    ) -> dict[str, Any]:
        """Dry-run evaluate whether a message triggers any configured rule (using Gemini/Jev/Regex)."""
        cfg = self.get_config()
        rules = cfg.get("rules", [])

        evaluations = []
        for rule in rules:
            ev = evaluate_rule_with_classifier(
                cfg=cfg,
                rule=rule,
                group_name=group_name,
                sender=sender,
                content=content,
                is_outgoing=is_outgoing,
                is_announcement=is_announcement,
                member_count=member_count,
                enforce_member_count=enforce_member_count,
            )
            evaluations.append({
                "rule_id": rule.get("id", ""),
                "rule_name": rule.get("name", ""),
                **ev,
            })
            if ev["matched"]:
                return {
                    "matched": True,
                    "matched_rule": rule.get("name", ""),
                    "reason": ev["reason"],
                    "confidence": ev["confidence"],
                    "reply_text": ev["reply_text"],
                    "reply_source": ev["source"],
                    "send_mode": ev["recommended_mode"],
                    "evaluations": evaluations,
                }

        return {
            "matched": False,
            "matched_rule": None,
            "evaluations": evaluations,
        }

    def poll_notifications_once(self, window_is_closed: bool = True) -> dict[str, Any]:
        """Poll macOS Notification Center banners (works even when WeCom is closed to tray / iPhone Mirroring)."""
        notif = self.bridge.notifications()
        self.last_notifications = notif
        if not notif.get("ok"):
            return notif

        cfg = self.get_config()
        agent_cfg = cfg.get("agent", {})
        if not bool(agent_cfg.get("wake_on_notification_banner", True)):
            return notif

        agent_enabled = bool(agent_cfg.get("enabled", True))
        default_cooldown = float(agent_cfg.get("cooldown_seconds", 5.0))
        auto_rehide = bool(agent_cfg.get("auto_rehide_after_wake", True))
        send_on_direct_banner = bool(agent_cfg.get("send_on_direct_banner_match", False))

        wecom_state = notif.get("wecomState") or {}
        was_minimized = bool(wecom_state.get("minimized", False))
        was_hidden_or_closed = window_is_closed or bool(wecom_state.get("hidden", False)) or (wecom_state.get("windowCount", 0) == 0)

        banners = notif.get("banners") or []
        if not self.banners_baseline_initialized:
            for banner in banners:
                fp = banner.get("fingerprint") or ""
                if fp:
                    self.seen_banner_fps.add(fp)
            self.banners_baseline_initialized = True
            return notif

        for banner in banners:
            fp = banner.get("fingerprint") or ""
            if not fp or fp in self.seen_banner_fps:
                continue
            self.seen_banner_fps.add(fp)

            combined = banner.get("combinedText") or ""
            self.broadcast_event("notification_banner", banner)

            if not agent_enabled:
                continue

            res = match_notification_banner(cfg, combined)
            if not res.get("matched"):
                b_title, b_sender, _ = parse_notification_banner_header_and_body(combined)
                if b_title and is_monitored_group(cfg, b_title):
                    logger.info(
                        "[Banner Ignored] group='%s' sender='%s' reason=%s text='%s'",
                        b_title,
                        b_sender,
                        res.get("reason", ""),
                        combined[:80],
                    )
                continue

            rule = res["rule"]
            target_group = res["target_group"]
            trigger_type = res["trigger_type"]
            reason = res["reason"]
            inferred_sender = res.get("inferred_sender") or ""

            in_cd, rem = self._in_cooldown(target_group, rule, default_cooldown)
            if in_cd:
                logger.info("Skipping banner trigger in '%s' due to cooldown (%.1fs remaining).", target_group, rem)
                continue

            logger.info("[Banner Match] type=%s group='%s' reason=%s text='%s'", trigger_type, target_group, reason, combined[:80])

            prev_app: str | None = None
            woke_by_agent = False
            if was_minimized or was_hidden_or_closed:
                wake_res = self.bridge.wake()
                prev_app = wake_res.get("previousAppBundleId")
                woke_by_agent = True
                if not wake_res.get("ok"):
                    logger.error("Banner wake failed: %s", wake_res.get("error"))
                    continue

            fresh_snap = self.bridge.snapshot()
            fresh_chat = fresh_snap.get("activeChat") or {}
            active_title = resolve_effective_active_title(cfg, fresh_chat)
            fresh_members = fresh_chat.get("memberCount")
            min_members = int(rule.get("min_member_count", 0) or 0)
            req_members_b = [str(m).strip() for m in (rule.get("required_group_members") or []) if str(m).strip()]

            if target_group != "*" and active_title != target_group:
                switch_ok = False
                last_sw_err = None
                for sw_attempt in range(2):
                    sw = self.bridge.switch_session(target_group)
                    if sw.get("ok"):
                        time.sleep(0.12)
                        fresh_snap = self.bridge.snapshot()
                        fresh_chat = fresh_snap.get("activeChat") or {}
                        active_title = resolve_effective_active_title(cfg, fresh_chat)
                        fresh_members = fresh_chat.get("memberCount")
                        if active_title == target_group:
                            switch_ok = True
                            break
                        last_sw_err = f"post-switch activeChat='{active_title}'"
                    else:
                        last_sw_err = sw.get("error")
                    if sw_attempt == 0:
                        logger.warning(
                            "[Banner Switch Retry] attempt 1 for '%s' got %s; retrying once.",
                            target_group,
                            last_sw_err,
                        )
                        time.sleep(0.20)
                if not switch_ok:
                    logger.warning(
                        "[Banner Abort] Failed to switch to '%s' after 2 attempts (activeChat='%s'): %s. Refusing to send to wrong chat.",
                        target_group,
                        active_title,
                        last_sw_err,
                    )
                    if woke_by_agent and auto_rehide:
                        rehide_style = "minimize" if was_minimized else "hide"
                        self.bridge.hide(style=rehide_style, restore_app=prev_app)
                    continue

            if target_group != "*" and active_title != target_group:
                logger.warning(
                    "[Banner Abort] Post-switch activeChat '%s' != exact target '%s'. Refusing to send.",
                    active_title,
                    target_group,
                )
                if woke_by_agent and auto_rehide:
                    rehide_style = "minimize" if was_minimized else "hide"
                    self.bridge.hide(style=rehide_style, restore_app=prev_app)
                continue

            if min_members > 0 and (fresh_members is None or int(fresh_members) < min_members):
                logger.warning(
                    "[Banner Abort] Group '%s' memberCount=%s < required %d. Refusing to send.",
                    active_title,
                    fresh_members,
                    min_members,
                )
                if woke_by_agent and auto_rehide:
                    rehide_style = "minimize" if was_minimized else "hide"
                    self.bridge.hide(style=rehide_style, restore_app=prev_app)
                continue

            fresh_msgs = fresh_snap.get("messages") or []
            fp_cnt_b: dict[str, int] = {}
            fresh_keys_b: list[str] = []
            for m in fresh_msgs:
                bfp = m.get("fingerprint") or ""
                if not bfp:
                    fresh_keys_b.append("")
                    continue
                fp_cnt_b[bfp] = fp_cnt_b.get(bfp, 0) + 1
                occ = fp_cnt_b[bfp]
                k = bfp if occ == 1 else f"{bfp}#{occ}"
                fresh_keys_b.append(k)
                self.seen_fingerprints.add(k)
            if active_title:
                self.initialized_groups.add(active_title)
                self.last_viewport_fps_by_group[active_title] = {k for k in fresh_keys_b if k}

            reply_tpl_b = (rule.get("reply_template") or "报名").strip()
            already_signed_up_b = any(
                bool(m.get("isOutgoing", False)) and (m.get("content") or "").strip() == reply_tpl_b
                for m in fresh_msgs[-8:]
            )
            if already_signed_up_b:
                logger.info("Skipping banner trigger in '%s': already sent '%s' in recent messages.", active_title, reply_tpl_b)
                if woke_by_agent and auto_rehide:
                    rehide_style = "minimize" if was_minimized else "hide"
                    self.bridge.hide(style=rehide_style, restore_app=prev_app)
                continue

            verified_item = None
            _, _, banner_body_raw = parse_notification_banner_header_and_body(combined)
            banner_body_stripped = (banner_body_raw or "").rstrip()
            banner_body_norm = _normalize_banner_compare_text(banner_body_stripped)
            can_reuse_banner_cls = (
                trigger_type == "direct_rule"
                and not banner_body_stripped.endswith(("...", "…"))
                and len(banner_body_norm) >= 6
            )

            # Fast zero-risk reuse: if the real bubble inside the verified target group is
            # character-for-character identical (ignoring [玫瑰]/\ufffc emoji tags) to the untruncated
            # banner text that Gemini ALREADY classified 1s ago, reuse that classification instead of
            # paying a second redundant 700-1000ms HTTPS round-trip!
            if can_reuse_banner_cls:
                self_names_b = agent_cfg.get("self_names", ["我"])
                ignore_ph_b = bool(agent_cfg.get("ignore_placeholder_messages", True))
                min_chars_b = int((cfg.get("classifier") or {}).get("min_chars", 5))
                for idx in range(len(fresh_msgs) - 1, max(-1, len(fresh_msgs) - 8), -1):
                    cand = fresh_msgs[idx]
                    has_self_below = any(bool(later.get("isOutgoing", False)) for later in fresh_msgs[idx + 1:])
                    if has_self_below:
                        continue
                    cand_norm = _normalize_banner_compare_text(cand.get("content") or "")
                    if cand_norm != banner_body_norm:
                        continue
                    pre_ok_b, _ = check_group_and_sender_preconditions(
                        rule=rule,
                        group_name=active_title,
                        sender=cand.get("sender") or "",
                        content=cand.get("content") or "",
                        is_outgoing=bool(cand.get("isOutgoing", False)),
                        self_names=self_names_b,
                        is_announcement=bool(cand.get("isAnnouncement", False)),
                        ignore_placeholder=ignore_ph_b,
                        min_chars=min_chars_b,
                        member_count=fresh_members,
                        enforce_member_count=True,
                    )
                    if pre_ok_b:
                        verified_item = (
                            cand,
                            {
                                "matched": True,
                                "reason": f"exact_bubble_reused({reason})",
                                "confidence": float(res.get("confidence", 0.0)),
                                "reply_text": res.get("reply_text") or reply_tpl_b,
                                "recommended_mode": res.get("recommended_mode") or (agent_cfg.get("send_mode") or "draft").lower(),
                            },
                        )
                        break

            if verified_item is None:
                for idx in range(len(fresh_msgs) - 1, max(-1, len(fresh_msgs) - 8), -1):
                    cand = fresh_msgs[idx]
                    has_self_below = any(bool(later.get("isOutgoing", False)) for later in fresh_msgs[idx + 1:])
                    if has_self_below:
                        continue
                    ev = evaluate_rule_with_classifier(
                        cfg=cfg,
                        rule=rule,
                        group_name=active_title,
                        sender=cand.get("sender") or "",
                        content=cand.get("content") or "",
                        is_outgoing=bool(cand.get("isOutgoing", False)),
                        is_announcement=bool(cand.get("isAnnouncement", False)),
                        member_count=fresh_members,
                        enforce_member_count=True,
                    )
                    if ev["matched"]:
                        verified_item = (cand, ev)
                        break

            should_send = False
            final_sender = inferred_sender
            final_content = combined
            final_is_ann = ("群公告" in combined)
            final_reason = reason
            final_reply = res.get("reply_text") or rule.get("reply_template", "报名")
            final_mode = res.get("recommended_mode") or (agent_cfg.get("send_mode") or "draft").lower()
            final_conf = float(res.get("confidence", 0.0))

            if verified_item is not None:
                cand, ev = verified_item
                should_send = True
                final_sender = cand.get("sender") or inferred_sender
                final_content = cand.get("content") or combined
                final_is_ann = bool(cand.get("isAnnouncement", False))
                final_reason = f"banner+verified({ev['reason']})"
                final_reply = ev["reply_text"]
                final_mode = ev["recommended_mode"]
                final_conf = ev["confidence"]
            elif trigger_type == "direct_rule" and send_on_direct_banner:
                should_send = True
                final_reason = f"banner_direct_fastpath({reason})"

            if should_send and final_reply:
                with self._reply_lock:
                    in_cd_now, rem_now = self._in_cooldown(active_title, rule, default_cooldown)
                    if in_cd_now:
                        logger.info("Skipping duplicate banner reply in '%s' inside lock (%.1fs remaining).", active_title, rem_now)
                        if woke_by_agent and auto_rehide:
                            rehide_style = "minimize" if was_minimized else "hide"
                            self.bridge.hide(style=rehide_style, restore_app=prev_app)
                        continue
                    prev_cd_b = self._mark_replied(active_title, rule, final_reply)
                    banner_send_kwargs: dict[str, Any] = {
                        "text": final_reply,
                        "mode": final_mode,
                        "session_name": active_title,
                        "min_members": min_members,
                    }
                    if req_members_b and isinstance(self.bridge, BridgeClient) and type(self.bridge) is BridgeClient:
                        banner_send_kwargs["required_members"] = req_members_b
                    send_res = self.bridge.send_message(**banner_send_kwargs)
                    if not send_res.get("ok"):
                        err_txt_b = str(send_res.get("error") or "")
                        if any(k in err_txt_b for k in ("Safety abort", "not visible", "not found", "Input anchor", "not running", "bring WeCom")):
                            self._restore_cooldown(active_title, rule, prev_cd_b)
                rehide_res = None
                if woke_by_agent and auto_rehide and (
                    final_mode == "auto" or bool(agent_cfg.get("auto_rehide_on_draft", False))
                ):
                    time.sleep(0.25)
                    rehide_style = "minimize" if was_minimized else "hide"
                    rehide_res = self.bridge.hide(style=rehide_style, restore_app=prev_app)

                reply_record = {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "group": active_title or target_group,
                    "triggerSource": "notification_banner",
                    "triggerSender": final_sender,
                    "triggerContent": final_content,
                    "isAnnouncement": final_is_ann,
                    "ruleName": rule.get("name", ""),
                    "matchReason": final_reason,
                    "confidence": final_conf,
                    "replyText": final_reply,
                    "sendMode": final_mode,
                    "sendResult": send_res,
                    "rehideResult": rehide_res,
                }
                self.reply_history.append(reply_record)
                self.broadcast_event("auto_reply", reply_record)
                logger.info(
                    "[Banner Auto-Reply] group='%s' conf=%.2f mode='%s' reply='%s' reason=%s ok=%s",
                    active_title or target_group,
                    final_conf,
                    final_mode,
                    final_reply,
                    final_reason,
                    send_res.get("ok"),
                )
            else:
                if woke_by_agent and auto_rehide:
                    rehide_style = "minimize" if was_minimized else "hide"
                    self.bridge.hide(style=rehide_style, restore_app=prev_app)
                    logger.info("Woke for banner '%s' but full bubble did not match recruitment rule; re-hid WeCom.", combined[:50])

        return notif

    def poll_once(self) -> dict[str, Any]:
        """Take one poll cycle across open/minimized/hidden window and notification banners."""
        cfg = self.get_config()
        agent_cfg = cfg.get("agent", {})

        snap = self.bridge.snapshot()
        self.last_snapshot = snap

        poll_sec = float((cfg.get("server") or {}).get("poll_interval_seconds", 0.15))
        if not snap.get("ok"):
            if self._last_window_state != "closed":
                logger.info(
                    "[Window State] WeCom window state changed: %s -> closed (banner polling active at %.2fs).",
                    self._last_window_state or "startup",
                    poll_sec,
                )
                self._last_window_state = "closed"
            self.poll_notifications_once(window_is_closed=True)
            return snap

        was_minimized = bool(snap.get("minimized", False))
        was_hidden = bool(snap.get("hidden", False))
        cur_win_state = "minimized" if was_minimized else ("hidden" if was_hidden else "open")
        if self._last_window_state != cur_win_state:
            if self._last_window_state is not None or cur_win_state != "open":
                logger.info(
                    "[Window State] WeCom window state changed: %s -> %s (banner poll interval=%s).",
                    self._last_window_state or "startup",
                    cur_win_state,
                    f"{poll_sec:.2f}s" if cur_win_state != "open" else f"{float(agent_cfg.get('banner_poll_interval_seconds', 1.5)):.1f}s",
                )
            self._last_window_state = cur_win_state

        if bool(agent_cfg.get("always_watch_banners", True)):
            # When minimized or hidden, WeCom DirectUI pauses AX sidebar updates — poll banners at full 0.4s speed!
            banner_interval = 0.0 if (was_minimized or was_hidden) else float(agent_cfg.get("banner_poll_interval_seconds", 1.5))
            now_mono = time.monotonic()
            if (not self.banners_baseline_initialized) or (now_mono - self._last_open_banner_poll >= banner_interval):
                self._last_open_banner_poll = now_mono
                self.poll_notifications_once(window_is_closed=False)
        active_chat = snap.get("activeChat") or {}
        active_title = resolve_effective_active_title(cfg, active_chat)
        active_member_count = active_chat.get("memberCount")
        messages = snap.get("messages") or []
        sessions = snap.get("sessions") or []

        agent_enabled = bool(agent_cfg.get("enabled", True))
        auto_switch = bool(agent_cfg.get("auto_switch_group", True))
        default_cooldown_sec = float(agent_cfg.get("cooldown_seconds", 5.0))
        skip_if_self_below = bool(agent_cfg.get("skip_if_self_replied_below", True))
        log_only_target = bool(agent_cfg.get("log_only_target_groups", True))
        active_is_monitored = is_monitored_group(cfg, active_title)
        rules = cfg.get("rules", [])

        # 1. Sidebar preview monitoring
        active_session_preview_changed = False
        if not self.sessions_baseline_initialized:
            for s in sessions:
                s_name = s.get("name") or ""
                s_last = s.get("lastMessage") or ""
                if s_name:
                    self.seen_session_previews[s_name] = s_last
            self.sessions_baseline_initialized = True
        else:
            for s in sessions:
                s_name = s.get("name") or ""
                s_last = s.get("lastMessage") or ""
                if not s_name:
                    continue
                prev_last = self.seen_session_previews.get(s_name)
                if prev_last != s_last:
                    self.seen_session_previews[s_name] = s_last
                    if s_name == active_title:
                        active_session_preview_changed = True
                    if prev_last is not None and s_last:
                        sender_part = s.get("lastSender") or ""
                        content_part = s_last.split(": ", 1)[1] if ": " in s_last else s_last
                        self.broadcast_event("session_preview_updated", {
                            "group": s_name,
                            "sender": sender_part,
                            "content": content_part,
                            "rawPreview": s_last,
                            "time": s.get("time", ""),
                        })
                        if agent_enabled and auto_switch and s_name != active_title:
                            for rule in rules:
                                ev = evaluate_rule_with_classifier(
                                    cfg=cfg,
                                    rule=rule,
                                    group_name=s_name,
                                    sender=sender_part,
                                    content=content_part,
                                    is_outgoing=False,
                                    is_announcement=("群公告" in s_last),
                                    enforce_member_count=False,
                                )
                                if not ev["matched"]:
                                    if ev.get("source") != "precondition":
                                        logger.info(
                                            "[Classifier Rejected] source=sidebar group='%s' sender='%s' reason=%s content='%s'",
                                            s_name,
                                            sender_part,
                                            ev.get("reason", ""),
                                            content_part[:60],
                                        )
                                    elif is_monitored_group(cfg, s_name) and str(ev.get("reason", "")).startswith(
                                        ("excluded_keyword", "forwarded_chat_record", "sender_blocked")
                                    ):
                                        logger.info(
                                            "[Precondition Skipped] source=sidebar group='%s' sender='%s' reason=%s content='%s'",
                                            s_name,
                                            sender_part,
                                            ev.get("reason", ""),
                                            content_part[:60],
                                        )
                                    continue
                                in_cd, rem = self._in_cooldown(s_name, rule, default_cooldown_sec)
                                if in_cd:
                                    logger.info("Skipping sidebar trigger in '%s' due to cooldown (%.1fs remaining).", s_name, rem)
                                    continue
                                logger.info("[Sidebar Match] group='%s' sender='%s' reason=%s", s_name, sender_part, ev["reason"])
                                self._execute_reply_with_auto_wake(
                                    group_name=s_name,
                                    trigger_sender=sender_part,
                                    trigger_content=content_part,
                                    is_announcement=("群公告" in s_last),
                                    rule=rule,
                                    reason=f"sidebar({ev['reason']})",
                                    reply_text=ev["reply_text"],
                                    effective_mode=ev["recommended_mode"],
                                    confidence=ev["confidence"],
                                    reply_source=ev["source"],
                                    was_minimized=was_minimized,
                                    was_hidden_or_closed=was_hidden,
                                    switch_needed=True,
                                    trigger_source="sidebar_preview",
                                )
                                break

        # Assign per-frame occurrence keys so identical repeated messages (e.g. resending the exact same recruitment text)
        # get distinct fingerprints ("fp#1", "fp#2", ...) while still deduplicating the already-visible copy!
        fp_counter: dict[str, int] = {}
        msg_keys: list[str] = []
        for m in messages:
            base_fp = m.get("fingerprint") or ""
            if not base_fp:
                msg_keys.append("")
                continue
            fp_counter[base_fp] = fp_counter.get(base_fp, 0) + 1
            occ = fp_counter[base_fp]
            msg_keys.append(base_fp if occ == 1 else f"{base_fp}#{occ}")

        # 2. Per-group baseline initialization
        current_fps = {k for k in msg_keys if k}
        if active_title and active_title not in self.initialized_groups:
            for msg, key in zip(messages, msg_keys):
                if key:
                    self.seen_fingerprints.add(key)
                if (not log_only_target) or active_is_monitored:
                    self.message_history.append({
                        **msg,
                        "group": active_title,
                        "observedAt": snap.get("timestamp"),
                        "baseline": True,
                    })
            self.initialized_groups.add(active_title)
            self.last_viewport_fps_by_group[active_title] = current_fps
            if (not log_only_target) or active_is_monitored:
                logger.info(
                    "Initialized per-group baseline on activeChat='%s' (minimized=%s, members=%s, %d messages, %d sessions).",
                    active_title,
                    was_minimized,
                    active_member_count,
                    len(messages),
                    len(sessions),
                )
            return snap

        # 3. Scroll-up guard
        prev_fps = self.last_viewport_fps_by_group.get(active_title, set())
        self.last_viewport_fps_by_group[active_title] = current_fps

        unseen_indices = [
            i for i, key in enumerate(msg_keys)
            if key and (key not in self.seen_fingerprints)
        ]

        active_in_sessions = bool(active_title) and any((s.get("name") or "") == active_title for s in sessions)
        is_scroll_jump = (
            bool(prev_fps)
            and len(current_fps & prev_fps) == 0
            and not active_session_preview_changed
            and (len(unseen_indices) >= 1 if active_in_sessions else len(unseen_indices) >= 3)
        )

        seen_before_frame = set(self.seen_fingerprints)

        for idx in unseen_indices:
            msg = messages[idx]
            fp = msg_keys[idx]
            self.seen_fingerprints.add(fp)

            sender = msg.get("sender") or ""
            content = msg.get("content") or ""
            is_outgoing = bool(msg.get("isOutgoing", False))
            is_announcement = bool(msg.get("isAnnouncement", False))

            has_seen_below = any(
                bool(msg_keys[later_i]) and (msg_keys[later_i] in seen_before_frame)
                for later_i in range(idx + 1, len(messages))
            )
            has_self_reply_below = any(
                bool(later.get("isOutgoing", False))
                for later in messages[idx + 1:]
            )
            is_scrolled_history = is_scroll_jump or has_seen_below

            observed = {
                **msg,
                "group": active_title,
                "observedAt": snap.get("timestamp"),
                "baseline": is_scrolled_history,
            }
            if (not log_only_target) or active_is_monitored:
                self.message_history.append(observed)
                if len(self.message_history) > 500:
                    self.message_history = self.message_history[-500:]

            if is_scrolled_history:
                continue

            if (not log_only_target) or active_is_monitored:
                self.broadcast_event("new_message", observed)
                logger.info(
                    "[New Message] group='%s' minimized=%s members=%s sender='%s' ann=%s outgoing=%s content='%s'",
                    active_title,
                    was_minimized,
                    active_member_count,
                    sender,
                    is_announcement,
                    is_outgoing,
                    content,
                )

            if not active_is_monitored:
                continue
            if not agent_enabled:
                continue
            if skip_if_self_below and has_self_reply_below:
                continue
            if content.strip() in self.recent_self_replies:
                continue

            for rule in rules:
                ev = evaluate_rule_with_classifier(
                    cfg=cfg,
                    rule=rule,
                    group_name=active_title,
                    sender=sender,
                    content=content,
                    is_outgoing=is_outgoing,
                    is_announcement=is_announcement,
                    member_count=active_member_count,
                    enforce_member_count=True,
                )
                if not ev["matched"]:
                    if ev.get("source") != "precondition":
                        logger.info(
                            "[Classifier Rejected] source=window group='%s' sender='%s' reason=%s content='%s'",
                            active_title,
                            sender,
                            ev.get("reason", ""),
                            content[:60],
                        )
                    continue

                in_cd, rem = self._in_cooldown(active_title, rule, default_cooldown_sec)
                if in_cd:
                    logger.info("Skipping auto-reply in '%s' due to cooldown (%.1fs remaining).", active_title, rem)
                    continue

                self._execute_reply_with_auto_wake(
                    group_name=active_title,
                    trigger_sender=sender,
                    trigger_content=content,
                    is_announcement=is_announcement,
                    rule=rule,
                    reason=ev["reason"],
                    reply_text=ev["reply_text"],
                    effective_mode=ev["recommended_mode"],
                    confidence=ev["confidence"],
                    reply_source=ev["source"],
                    was_minimized=was_minimized,
                    was_hidden_or_closed=was_hidden,
                    switch_needed=False,
                    trigger_source="minimized_window" if was_minimized else ("hidden_window" if was_hidden else "active_window"),
                )
                break

        return snap

    def start_background_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="wecom-poller", daemon=True)
        self._thread.start()
        self._keepalive_thread = threading.Thread(target=self._run_keepalive_loop, name="gemini-keepalive", daemon=True)
        self._keepalive_thread.start()

    def stop_background_loop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3.0)
        if self._keepalive_thread:
            self._keepalive_thread.join(timeout=2.0)
        if hasattr(self.bridge, "close"):
            try:
                self.bridge.close()
            except Exception:
                pass

    def _run_keepalive_loop(self) -> None:
        """Keep Primary & Backup classifier TLS sockets hot (0 tokens)."""
        while not self._stop_event.is_set():
            try:
                cls_cfg = self.get_config().get("classifier", {})
                primary_provider = (cls_cfg.get("provider") or "").strip().lower()
                primary_key = (cls_cfg.get("api_key") or "").strip()
                targets = [cls_cfg]
                if isinstance(cls_cfg.get("fallback_classifier"), dict):
                    fb = dict(cls_cfg["fallback_classifier"])
                    if not (fb.get("api_key") or "").strip() and (fb.get("provider") or "").strip().lower() == primary_provider:
                        fb["api_key"] = primary_key
                    targets.append(fb)
                pinged: set[tuple[str, str]] = set()
                for t_cfg in targets:
                    provider = (t_cfg.get("provider") or "").strip().lower()
                    if provider in ("bailian", "openai_compatible", "openai"):
                        key = (t_cfg.get("api_key") or os.environ.get("DASHSCOPE_API_KEY") or "").strip()
                        base_url = (t_cfg.get("base_url") or "https://dashscope.aliyuncs.com/compatible-mode/v1").strip()
                        bypass = bool(t_cfg.get("bypass_proxy", provider == "bailian"))
                        dedup_key = (provider, base_url)
                        if key and dedup_key not in pinged:
                            pinged.add(dedup_key)
                            _OPENAI_COMPAT_HTTP_CLIENT.keepalive_ping(base_url, key, bypass_proxy=bypass)
                    elif provider in ("gemini", "gemini_decisions"):
                        key = (t_cfg.get("api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()
                        model = (t_cfg.get("model") or "gemini-3.5-flash-lite").strip()
                        dedup_key = (provider, model)
                        if key and dedup_key not in pinged:
                            pinged.add(dedup_key)
                            _GEMINI_HTTP_CLIENT.keepalive_ping(model, key)
            except Exception:
                pass
            self._stop_event.wait(45.0)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.exception("Error in poll_once: %s", exc)
            interval = float(self.get_config().get("server", {}).get("poll_interval_seconds", 0.15))
            self._stop_event.wait(max(0.1, interval))


class WeComAPIHandler(BaseHTTPRequestHandler):
    """HTTP REST + SSE Request Handler for the WeCom Local Message API."""

    engine: WeComAutoReplyEngine

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw) if raw.strip() else {}

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/api/status"):
            snap = self.engine.last_snapshot or self.engine.poll_once()
            cfg = self.engine.get_config()
            cls_cfg = cfg.get("classifier", {})
            has_primary_key = bool(
                cls_cfg.get("api_key")
                or os.environ.get("DASHSCOPE_API_KEY")
                or os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
            )
            fb_cfg = cls_cfg.get("fallback_classifier") if isinstance(cls_cfg.get("fallback_classifier"), dict) else None
            self._send_json({
                "ok": bool(snap.get("ok")) or bool(self.engine.last_notifications.get("ok")),
                "windowAccessible": bool(snap.get("ok")),
                "minimized": bool(snap.get("minimized", False)),
                "hidden": bool(snap.get("hidden", False)),
                "pid": snap.get("pid") or (self.engine.last_notifications.get("wecomState") or {}).get("pid"),
                "trusted": snap.get("trusted"),
                "activeChat": snap.get("activeChat"),
                "classifier": {
                    "provider": cls_cfg.get("provider", "regex"),
                    "model": cls_cfg.get("model"),
                    "bypassProxy": bool(cls_cfg.get("bypass_proxy", False)),
                    "apiKeyConfigured": has_primary_key,
                    "fallbackToRegex": cls_cfg.get("fallback_to_regex", True),
                    "fallbackClassifier": (
                        {
                            "provider": fb_cfg.get("provider"),
                            "model": fb_cfg.get("model"),
                            "apiKeyConfigured": bool(
                                fb_cfg.get("api_key")
                                or (
                                    (fb_cfg.get("provider") or "").strip().lower()
                                    == (cls_cfg.get("provider") or "").strip().lower()
                                    and has_primary_key
                                )
                                or os.environ.get("DASHSCOPE_API_KEY")
                            ),
                        }
                        if fb_cfg
                        else None
                    ),
                },
                "agent": cfg.get("agent"),
                "rulesCount": len(cfg.get("rules", [])),
                "initializedGroups": sorted(self.engine.initialized_groups),
                "observedMessagesCount": len(self.engine.message_history),
                "autoRepliesCount": len(self.engine.reply_history),
                "recentReplies": self.engine.reply_history[-10:],
            })
            return

        if path == "/api/snapshot":
            self._send_json(self.engine.poll_once())
            return

        if path == "/api/notifications":
            self._send_json(self.engine.bridge.notifications())
            return

        if path == "/api/sessions":
            refresh = query.get("refresh", ["1"])[0] != "0"
            snap = self.engine.poll_once() if refresh or not self.engine.last_snapshot else self.engine.last_snapshot
            self._send_json({
                "ok": bool(snap.get("ok")),
                "minimized": bool(snap.get("minimized", False)),
                "timestamp": snap.get("timestamp"),
                "activeChat": snap.get("activeChat"),
                "sessions": snap.get("sessions", []),
            })
            return

        if path == "/api/messages":
            refresh = query.get("refresh", ["1"])[0] != "0"
            snap = self.engine.poll_once() if refresh or not self.engine.last_snapshot else self.engine.last_snapshot
            group_filter = (query.get("group", [""])[0] or "").strip()
            limit = int(query.get("limit", ["100"])[0])

            history = self.engine.message_history
            if group_filter:
                history = [
                    m for m in history
                    if group_filter.lower() in (m.get("group") or "").lower()
                ]
            self._send_json({
                "ok": bool(snap.get("ok")),
                "minimized": bool(snap.get("minimized", False)),
                "timestamp": snap.get("timestamp"),
                "activeChat": snap.get("activeChat"),
                "liveMessages": snap.get("messages", []),
                "observedHistory": history[-limit:],
            })
            return

        if path == "/api/config":
            safe_cfg = self.engine.get_config()
            cls_block = safe_cfg.get("classifier")
            if isinstance(cls_block, dict):
                if cls_block.get("api_key"):
                    cls_block["api_key"] = "***configured***"
                fb_block = cls_block.get("fallback_classifier")
                if isinstance(fb_block, dict) and fb_block.get("api_key"):
                    fb_block["api_key"] = "***configured***"
            self._send_json(safe_cfg)
            return

        if path == "/api/events":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

            sub_q = self.engine.subscribe_sse()
            try:
                hello = json.dumps({"event": "connected", "timestamp": datetime.now(timezone.utc).isoformat()})
                self.wfile.write(f"event: connected\ndata: {hello}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        evt = sub_q.get(timeout=15.0)
                        ev_name = evt.get("event", "message")
                        ev_data = json.dumps(evt, ensure_ascii=False)
                        self.wfile.write(f"event: {ev_name}\ndata: {ev_data}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.engine.unsubscribe_sse(sub_q)
            return

        self._send_json({"ok": False, "error": f"Unknown endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"ok": False, "error": f"Invalid JSON body: {exc}"}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/switch":
            session_name = (body.get("session") or "").strip()
            if not session_name:
                self._send_json({"ok": False, "error": "Missing 'session' field"}, status=HTTPStatus.BAD_REQUEST)
                return
            res = self.engine.bridge.switch_session(session_name)
            self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/send":
            text = (body.get("text") or "").strip()
            mode = (body.get("mode") or self.engine.get_config().get("agent", {}).get("send_mode", "draft")).strip()
            session_name = (body.get("session") or "").strip() or None
            if not text:
                self._send_json({"ok": False, "error": "Missing 'text' field"}, status=HTTPStatus.BAD_REQUEST)
                return
            self.engine.recent_self_replies.add(text)
            res = self.engine.bridge.send_message(text=text, mode=mode, session_name=session_name)
            self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/evaluate":
            group_name = body.get("group") or (self.engine.last_snapshot.get("activeChat") or {}).get("title") or ""
            sender = body.get("sender") or ""
            content = body.get("content") or ""
            is_outgoing = bool(body.get("isOutgoing", False))
            is_announcement = bool(body.get("isAnnouncement", False))
            res = self.engine.evaluate_message(
                group_name=group_name,
                sender=sender,
                content=content,
                is_outgoing=is_outgoing,
                is_announcement=is_announcement,
            )
            self._send_json({"ok": True, **res})
            return

        if path == "/api/evaluate-banner":
            text = body.get("text") or ""
            res = match_notification_banner(self.engine.get_config(), text)
            self._send_json({
                "ok": True,
                "matched": res["matched"],
                "trigger_type": res["trigger_type"],
                "target_group": res["target_group"],
                "inferred_sender": res.get("inferred_sender"),
                "confidence": res.get("confidence"),
                "reply_text": res.get("reply_text"),
                "recommended_mode": res.get("recommended_mode"),
                "reason": res["reason"],
                "rule_name": (res["rule"] or {}).get("name") if res["rule"] else None,
            })
            return

        self._send_json({"ok": False, "error": f"Unknown POST endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path == "/api/config":
            try:
                body = self._read_json_body()
                updated = self.engine.update_config(body)
                self._send_json({"ok": True, "config": updated})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        self._send_json({"ok": False, "error": f"Unknown PUT endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)


def main() -> None:
    parser = argparse.ArgumentParser(description="WeCom Local Message API & Auto-Reply Agent")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--host", type=str, default=None, help="Override HTTP bind host")
    parser.add_argument("--port", type=int, default=None, help="Override HTTP bind port")
    parser.add_argument("--once", action="store_true", help="Run one snapshot + poll cycle and print JSON")
    parser.add_argument("--log-file", type=Path, default=BASE_DIR / "agent.log", help="Persistent rotating log file path")
    args = parser.parse_args()

    if not args.once and args.log_file:
        try:
            fh = RotatingFileHandler(
                str(args.log_file),
                maxBytes=5 * 1024 * 1024,
                backupCount=2,
                encoding="utf-8",
            )
            fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            logging.getLogger().addHandler(fh)
        except Exception as exc:
            logger.warning("Failed to attach persistent log file %s: %s", args.log_file, exc)

    engine = WeComAutoReplyEngine(config_path=args.config)
    if args.once:
        snap = engine.poll_once()
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return

    cfg = engine.get_config()
    host = args.host or cfg.get("server", {}).get("host", "127.0.0.1")
    port = args.port or int(cfg.get("server", {}).get("port", 18080))

    engine.poll_once()
    engine.start_background_loop()

    WeComAPIHandler.engine = engine
    httpd = ThreadingHTTPServer((host, port), WeComAPIHandler)
    logger.info("WeCom Local Message API & Auto-Reply Agent listening on http://%s:%d", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        engine.stop_background_loop()
        httpd.server_close()


if __name__ == "__main__":
    main()
