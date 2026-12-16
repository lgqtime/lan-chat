#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""局域网聊天与文件传递 —— 零第三方依赖服务端。

只使用 Python 标准库：HTTP 服务、SSE 实时推送、multipart 流式上传、磁盘持久化。

运行：
    python server.py
    python server.py --port 9000 --max-mb 100 --data-dir D:\\lan-chat-data

默认不限制单文件大小；--max-mb N（N>0）可选设置单文件上限（MB）。
"""

from __future__ import annotations

import argparse
import bisect
import email.message
import email.utils
import json
import os
import re
import select
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

APP_NAME = "lan-chat"
VERSION = "1.1.0"

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8765

MAX_NICKNAME_LEN = 24
MAX_TEXT_LEN = 2000
MAX_FILENAME_LEN = 255
MAX_JSON_BODY = 64 * 1024
MAX_FIELD_BYTES = 16 * 1024
MAX_PARTS = 20
MULTIPART_OVERHEAD = 64 * 1024
DRAIN_LIMIT = 4 * 1024 * 1024
SSE_HEARTBEAT_SECONDS = 15

FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
DOWNLOAD_ROUTE_RE = re.compile(r"^/api/files/([0-9a-f]{32})$")

# 只开放这些静态文件，路径白名单，避免任何路径穿越。
STATIC_FILES: Dict[str, Tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def now_ms() -> int:
    return int(time.time() * 1000)


def format_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            text = f"{value:.1f}"
            if text.endswith(".0"):
                text = text[:-2]
            return f"{text} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def normalize_nickname(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("昵称不能为空")
    name = value.strip()
    if not name:
        raise ValueError("昵称不能为空")
    if len(name) > MAX_NICKNAME_LEN:
        raise ValueError(f"昵称不能超过 {MAX_NICKNAME_LEN} 个字符")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("昵称包含不可用的字符")
    return name


def normalize_text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("消息内容格式不正确")
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        ch for ch in text if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127)
    )
    text = text.strip()
    if not text:
        raise ValueError("消息内容不能为空")
    if len(text) > MAX_TEXT_LEN:
        raise ValueError(f"消息不能超过 {MAX_TEXT_LEN} 个字符")
    return text


def validate_filename(value: Any) -> str:
    """校验上传文件名。

    文件在磁盘上一律以服务器生成的随机 ID 命名，用户文件名只用于展示与下载响应头；
    这里仍然严格拒绝路径分隔符、控制字符、点目录名等，保证行为可预期。
    """
    if not isinstance(value, str):
        raise ValueError("文件名不合法")
    name = value.strip()
    if not name or name in (".", ".."):
        raise ValueError("文件名不合法：文件名不能为空，也不能是 . 或 ..")
    if "/" in name or "\\" in name:
        raise ValueError("文件名不合法：不能包含路径分隔符")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("文件名不合法：包含控制字符")
    if len(name) > MAX_FILENAME_LEN or len(name.encode("utf-8")) > 255:
        raise ValueError("文件名不合法：文件名过长")
    if name.endswith("."):
        raise ValueError("文件名不合法：不能以点结尾")
    return name


def build_content_disposition(filename: str) -> str:
    """生成支持中文文件名的 Content-Disposition，且始终作为附件下载。"""
    quoted = urllib.parse.quote(filename, safe="")
    ext = os.path.splitext(filename)[1]
    ext_ascii = "".join(ch for ch in ext if ch.isascii() and (ch.isalnum() or ch == "."))
    fallback = "download" + ext_ascii[:16]
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quoted}'


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------

class MessageStore:
    """消息存储：内存索引 + data/messages.jsonl 追加写，重启后从文件恢复。"""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.uploads_dir = self.data_dir / "uploads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.messages_file = self.data_dir / "messages.jsonl"

        self.lock = threading.RLock()
        self.messages: List[Dict[str, Any]] = []
        self.by_id: Dict[int, Dict[str, Any]] = {}
        self.files: Dict[str, Dict[str, Any]] = {}
        self.next_id = 1
        self._load()

    def _load(self) -> None:
        # 清理上次异常退出可能残留的临时上传文件。
        for stale in self.uploads_dir.glob(".tmp-*"):
            try:
                stale.unlink()
            except OSError:
                pass

        if not self.messages_file.exists():
            return

        loaded: List[Dict[str, Any]] = []
        seen_ids = set()
        with open(self.messages_file, "r", encoding="utf-8", errors="replace") as fh:
            for lineno, raw in enumerate(fh, 1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except (ValueError, TypeError):
                    print(f"[警告] 忽略 messages.jsonl 第 {lineno} 行：不是合法 JSON", flush=True)
                    continue
                if not isinstance(msg, dict) or not isinstance(msg.get("id"), int):
                    print(f"[警告] 忽略 messages.jsonl 第 {lineno} 行：缺少消息 id", flush=True)
                    continue
                if msg["id"] in seen_ids:
                    print(f"[警告] 忽略 messages.jsonl 第 {lineno} 行：消息 id 重复", flush=True)
                    continue
                if msg.get("type") not in ("text", "file"):
                    print(f"[警告] 忽略 messages.jsonl 第 {lineno} 行：未知消息类型", flush=True)
                    continue
                if msg["type"] == "file" and not isinstance(msg.get("file"), dict):
                    print(f"[警告] 忽略 messages.jsonl 第 {lineno} 行：文件消息缺少文件信息", flush=True)
                    continue
                seen_ids.add(msg["id"])
                loaded.append(msg)

        loaded.sort(key=lambda m: m["id"])
        self.messages = loaded
        for msg in loaded:
            self.by_id[msg["id"]] = msg
            if msg.get("type") == "file":
                file_info = msg.get("file") or {}
                file_id = file_info.get("id")
                if isinstance(file_id, str) and FILE_ID_RE.match(file_id):
                    self.files[file_id] = msg
        self.next_id = (loaded[-1]["id"] + 1) if loaded else 1

    def _append(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        line = json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self.lock:
            with open(self.messages_file, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
            self.messages.append(msg)
            self.by_id[msg["id"]] = msg
            if msg["type"] == "file":
                self.files[msg["file"]["id"]] = msg
            self.next_id = msg["id"] + 1
        return msg

    def add_text(self, nickname: str, text: str) -> Dict[str, Any]:
        with self.lock:
            msg = {
                "id": self.next_id,
                "type": "text",
                "nickname": nickname,
                "text": text,
                "ts": now_ms(),
            }
            return self._append(msg)

    def add_file(
        self, nickname: str, filename: str, size: int, file_id: str, content_type: str = ""
    ) -> Dict[str, Any]:
        with self.lock:
            msg = {
                "id": self.next_id,
                "type": "file",
                "nickname": nickname,
                "file": {
                    "id": file_id,
                    "name": filename,
                    "size": int(size),
                    "contentType": content_type or "application/octet-stream",
                },
                "ts": now_ms(),
            }
            return self._append(msg)

    def latest(self, limit: int, before: Optional[int] = None) -> Tuple[List[Dict[str, Any]], bool]:
        with self.lock:
            ids = [m["id"] for m in self.messages]
            end = len(self.messages) if before is None else bisect.bisect_left(ids, before)
            start = max(0, end - limit)
            return list(self.messages[start:end]), start > 0

    def after(self, after_id: int) -> List[Dict[str, Any]]:
        with self.lock:
            ids = [m["id"] for m in self.messages]
            idx = bisect.bisect_right(ids, after_id)
            return list(self.messages[idx:])

    def get_file(self, file_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            return self.files.get(file_id)


# ---------------------------------------------------------------------------
# 上传：请求体读取与 multipart 流式解析
# ---------------------------------------------------------------------------

class UploadError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class BodyReader:
    """按 Content-Length 限制请求体读取，避免读到下一个请求的数据。"""

    def __init__(self, rfile: Any, remaining: int):
        self.rfile = rfile
        self.remaining = remaining

    def read1(self, size: int = 65536) -> bytes:
        if self.remaining <= 0:
            return b""
        chunk = self.rfile.read1(min(size, self.remaining))
        if not chunk:
            return b""
        self.remaining -= len(chunk)
        return chunk

    def read_all(self, limit: Optional[int] = None) -> bytes:
        chunks: List[bytes] = []
        total = 0
        while self.remaining > 0:
            chunk = self.read1(65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if limit is not None and total > limit:
                raise UploadError(413, "请求体过大")
        return b"".join(chunks)

    def drain(self, cap: int) -> None:
        drained = 0
        while self.remaining > 0 and drained < cap:
            chunk = self.read1(65536)
            if not chunk:
                break
            drained += len(chunk)


def parse_multipart_boundary(content_type: Optional[str]) -> Optional[bytes]:
    if not content_type:
        return None
    msg = email.message.Message()
    msg["content-type"] = content_type
    if msg.get_content_type() != "multipart/form-data":
        return None
    boundary = msg.get_param("boundary")
    if isinstance(boundary, tuple):
        boundary = email.utils.collapse_rfc2231_value(boundary)
    if not boundary or not isinstance(boundary, str) or len(boundary) > 70:
        return None
    try:
        return boundary.encode("ascii")
    except UnicodeEncodeError:
        return None


def _split_disposition_params(text: str) -> List[str]:
    """按分号拆分 Content-Disposition，忽略引号内的分号。"""
    parts: List[str] = []
    buf: List[str] = []
    in_quotes = False
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\" and in_quotes:
            buf.append(ch)
            escaped = True
        elif ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
        elif ch == ";" and not in_quotes:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def parse_content_disposition(raw: bytes) -> Tuple[Optional[str], Optional[str]]:
    """解析 form-data 的 name 与 filename（支持 UTF-8 原始值与 RFC 5987 filename*）。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    parts = _split_disposition_params(text)
    if not parts or parts[0].strip().lower() != "form-data":
        raise UploadError(400, "上传请求格式错误：Content-Disposition 无效")

    params: Dict[str, str] = {}
    for segment in parts[1:]:
        if "=" not in segment:
            continue
        key, value = segment.split("=", 1)
        key = key.strip().lower()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
            # 仅还原被转义的引号与反斜杠；其余反斜杠原样保留，
            # 这样 "..\evil.txt" 会保留 Windows 路径分隔符并被文件名校验拒绝。
            value = re.sub(r'\\([\\"])', r"\1", value)
        params[key] = value

    name = params.get("name")
    filename: Optional[str] = None
    if "filename*" in params:
        try:
            charset, _lang, encoded = params["filename*"].split("'", 2)
            filename = urllib.parse.unquote(encoded, encoding=charset or "utf-8", errors="replace")
        except Exception:
            filename = None
    if filename is None and "filename" in params:
        filename = params["filename"]
    return name, filename


class MultipartUploadParser:
    """流式解析 multipart/form-data，文件边收边写入临时文件，不占用大内存。

    max_file_size 为 0 表示不限制文件大小；大于 0 时按字节数强制上限。
    """

    def __init__(self, body: BodyReader, boundary: bytes, max_file_size: int, uploads_dir: Path):
        self.body = body
        self.delimiter = b"--" + boundary
        self.max_file_size = max_file_size
        self.uploads_dir = Path(uploads_dir)
        self.buf = b""
        self.tmp_file: Any = None
        self.tmp_path: Optional[str] = None
        self.file_meta: Optional[Dict[str, Any]] = None

    # -- 底层读取 ---------------------------------------------------------
    def _read_more(self) -> None:
        chunk = self.body.read1(65536)
        if not chunk:
            raise UploadError(400, "上传内容不完整，请重试")
        self.buf += chunk

    def _read_line(self, limit: int = 16 * 1024) -> bytes:
        while True:
            idx = self.buf.find(b"\r\n")
            if idx >= 0:
                line = self.buf[:idx]
                self.buf = self.buf[idx + 2:]
                return line
            if len(self.buf) > limit:
                raise UploadError(400, "上传请求格式错误")
            self._read_more()

    def _discard_tmp(self) -> None:
        if self.tmp_file is not None:
            try:
                self.tmp_file.close()
            except OSError:
                pass
            self.tmp_file = None
        if self.tmp_path:
            try:
                os.unlink(self.tmp_path)
            except OSError:
                pass
            self.tmp_path = None

    # -- 解析 -------------------------------------------------------------
    def parse(self) -> Tuple[str, str, int, Dict[str, Any]]:
        """返回 (nickname, filename, size, {tmp_path, content_type, file_id})。

        失败时抛 UploadError，并清理临时文件。成功时临时文件保留，由调用方搬移。
        """
        try:
            return self._parse_inner()
        except Exception:
            self._discard_tmp()
            raise

    def _parse_inner(self) -> Tuple[str, str, int, Dict[str, Any]]:
        # 起始边界行（允许标准 multipart 的 preamble，但限制其大小）
        preamble = 0
        while True:
            line = self._read_line()
            if line == self.delimiter:
                break
            if line == self.delimiter + b"--":
                raise UploadError(400, "没有找到要上传的文件")
            preamble += len(line) + 2
            if preamble > 64 * 1024:
                raise UploadError(400, "上传请求格式错误")

        fields: Dict[str, str] = {}
        part_count = 0
        file_total = 0
        file_content_type = "application/octet-stream"
        file_started = False
        finished = False

        while not finished:
            part_count += 1
            if part_count > MAX_PARTS:
                raise UploadError(400, "上传表单字段过多")

            headers: Dict[bytes, bytes] = {}
            while True:
                line = self._read_line()
                if line == b"":
                    break
                if len(headers) >= 32 or b":" not in line:
                    raise UploadError(400, "上传请求格式错误")
                key, value = line.split(b":", 1)
                headers[key.strip().lower()] = value.strip()

            disposition = headers.get(b"content-disposition")
            if disposition is None:
                raise UploadError(400, "上传请求格式错误：缺少 Content-Disposition")
            field_name, filename = parse_content_disposition(disposition)

            if filename is not None:
                if file_started:
                    raise UploadError(400, "一次只能上传一个文件")
                try:
                    safe_name = validate_filename(filename)
                except ValueError as exc:
                    raise UploadError(400, str(exc))
                file_started = True
                file_content_type = (
                    headers.get(b"content-type", b"application/octet-stream")
                    .decode("latin-1", errors="replace")
                    .strip()
                    or "application/octet-stream"
                )
                if len(file_content_type) > 120:
                    file_content_type = "application/octet-stream"

                try:
                    self.tmp_file = tempfile.NamedTemporaryFile(
                        mode="wb", prefix=".tmp-", dir=str(self.uploads_dir), delete=False
                    )
                except OSError:
                    raise UploadError(500, "服务器无法保存文件，请检查磁盘空间与权限")
                self.tmp_path = self.tmp_file.name

                def file_sink(data: bytes, _name: str = safe_name) -> None:
                    nonlocal file_total
                    if not data:
                        return
                    file_total += len(data)
                    if self.max_file_size > 0 and file_total > self.max_file_size:
                        raise UploadError(
                            413,
                            f"文件超过单文件大小上限（{format_size(self.max_file_size)}）",
                        )
                    self.tmp_file.write(data)

                self._stream_part(file_sink)
                try:
                    self.tmp_file.flush()
                    os.fsync(self.tmp_file.fileno())
                    self.tmp_file.close()
                except OSError:
                    raise UploadError(500, "服务器保存文件失败，请检查磁盘空间")
                self.tmp_file = None
                self.file_meta = {
                    "name": safe_name,
                    "size": file_total,
                    "content_type": file_content_type,
                }
            else:
                if not field_name:
                    raise UploadError(400, "上传请求格式错误：缺少字段名")
                collected = bytearray()

                def field_sink(data: bytes) -> None:
                    if len(collected) + len(data) > MAX_FIELD_BYTES:
                        raise UploadError(400, "上传表单字段过长")
                    collected.extend(data)

                self._stream_part(field_sink)
                fields[field_name] = bytes(collected).decode("utf-8", errors="replace")

            # 每个 part 结束后，缓冲区的开头是 "--"（结束）或 "\r\n"（下一个 part）
            while len(self.buf) < 2:
                self._read_more()
            suffix = self.buf[:2]
            self.buf = self.buf[2:]
            if suffix == b"--":
                finished = True
            elif suffix == b"\r\n":
                finished = False
            else:
                raise UploadError(400, "上传请求格式错误")

        if not file_started or self.file_meta is None or not self.tmp_path:
            raise UploadError(400, "没有找到要上传的文件")

        try:
            nickname = normalize_nickname(fields.get("nickname", ""))
        except ValueError as exc:
            raise UploadError(400, str(exc))

        meta = dict(self.file_meta)
        meta["tmp_path"] = self.tmp_path
        return nickname, meta["name"], int(meta["size"]), meta

    def _stream_part(self, sink: Any) -> None:
        marker = b"\r\n" + self.delimiter
        keep = len(marker) - 1
        while True:
            idx = self.buf.find(marker)
            if idx >= 0:
                data = self.buf[:idx]
                self.buf = self.buf[idx + len(marker):]
                if data:
                    sink(data)
                return
            safe = len(self.buf) - keep
            if safe > 0:
                data = self.buf[:safe]
                self.buf = self.buf[safe:]
                sink(data)
            self._read_more()


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------

class SSEClient:
    """每个 SSE 连接一个客户端：消息进队列，socketpair 用于立即唤醒并感知断开。"""

    def __init__(self) -> None:
        self._items: List[bytes] = []
        self._lock = threading.Lock()
        self.wake_r, self.wake_w = socket.socketpair()
        self.wake_r.setblocking(False)
        self.wake_w.setblocking(False)

    def push(self, data: bytes) -> None:
        with self._lock:
            self._items.append(data)
        try:
            self.wake_w.send(b"x")
        except (BlockingIOError, OSError):
            pass

    def take(self) -> List[bytes]:
        with self._lock:
            items = self._items
            self._items = []
        return items

    def close(self) -> None:
        for sock in (self.wake_r, self.wake_w):
            try:
                sock.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

class ChatHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, server_address: Tuple[str, int], store: MessageStore, max_file_size: int):
        self.store = store
        self.max_file_size = max_file_size
        self._sse_lock = threading.Lock()
        self._sse_clients: set = set()
        super().__init__(server_address, ChatHandler)

    def online_count(self) -> int:
        with self._sse_lock:
            return len(self._sse_clients)

    def add_sse_client(self, client: SSEClient) -> None:
        with self._sse_lock:
            self._sse_clients.add(client)
            online = len(self._sse_clients)
        self.broadcast({"type": "online", "online": online})

    def remove_sse_client(self, client: SSEClient) -> None:
        with self._sse_lock:
            self._sse_clients.discard(client)
            online = len(self._sse_clients)
        client.close()
        self.broadcast({"type": "online", "online": online})

    def broadcast(self, payload: Dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self._sse_lock:
            clients = list(self._sse_clients)
        for client in clients:
            client.push(data)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class ChatHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LanChat/" + VERSION
    sys_version = ""
    server: ChatHTTPServer  # type: ignore[assignment]

    # -- 日志与基础响应 ---------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:
        try:
            sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] {fmt % args}\n")
            sys.stderr.flush()
        except Exception:
            pass

    def _begin_response(self) -> None:
        self._response_started = True  # type: ignore[attr-defined]

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._begin_response()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _internal_error(self) -> None:
        traceback.print_exc()
        if getattr(self, "_response_started", False):
            self.close_connection = True
            return
        try:
            self.close_connection = True
            self._send_error_json(500, "服务器内部错误，请稍后重试")
        except Exception:
            pass

    # -- GET --------------------------------------------------------------
    def do_GET(self) -> None:
        try:
            self._route_get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
        except Exception:
            self._internal_error()

    def _route_get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        if path in STATIC_FILES:
            self._serve_static(*STATIC_FILES[path])
            return
        if path == "/api/health":
            self._send_json(200, {"ok": True, "name": APP_NAME, "version": VERSION})
            return
        if path == "/api/config":
            self._send_json(
                200,
                {
                    "maxFileSize": self.server.max_file_size,
                    "maxNicknameLength": MAX_NICKNAME_LEN,
                    "maxTextLength": MAX_TEXT_LEN,
                    "version": VERSION,
                },
            )
            return
        if path == "/api/messages":
            self._handle_list_messages(query)
            return
        if path == "/api/events":
            self._handle_sse()
            return
        match = DOWNLOAD_ROUTE_RE.match(path)
        if match:
            self._handle_download(match.group(1))
            return
        self._send_error_json(404, "页面不存在或文件不存在")

    def _serve_static(self, filename: str, content_type: str) -> None:
        file_path = PUBLIC_DIR / filename
        try:
            body = file_path.read_bytes()
        except OSError:
            self._send_error_json(404, "页面不存在")
            return
        self._response_started = True  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    @staticmethod
    def _query_int(query: Dict[str, List[str]], name: str, default: Optional[int] = None) -> Optional[int]:
        values = query.get(name)
        if not values or values[0] == "":
            return default
        try:
            value = int(values[0])
        except (TypeError, ValueError):
            raise ValueError(f"参数 {name} 不合法")
        return value

    def _handle_list_messages(self, query: Dict[str, List[str]]) -> None:
        try:
            if "after" in query:
                after = self._query_int(query, "after", 0)
                if after is None or after < 0:
                    raise ValueError("参数 after 不合法")
                messages = self.server.store.after(after)
                self._send_json(
                    200,
                    {"messages": messages, "hasMore": False, "online": self.server.online_count()},
                )
                return

            limit = self._query_int(query, "limit", 200)
            if limit is None:
                limit = 200
            if limit < 1 or limit > 500:
                raise ValueError("参数 limit 需在 1 到 500 之间")
            before = self._query_int(query, "before", None)
            if before is not None and before < 1:
                raise ValueError("参数 before 不合法")
            messages, has_more = self.server.store.latest(limit, before)
            self._send_json(
                200,
                {"messages": messages, "hasMore": has_more, "online": self.server.online_count()},
            )
        except ValueError as exc:
            self._send_error_json(400, str(exc))

    def _handle_download(self, file_id: str) -> None:
        message = self.server.store.get_file(file_id)
        if message is None:
            self._send_error_json(404, "文件不存在或已被移除")
            return
        file_info = message["file"]
        file_path = self.server.store.uploads_dir / (file_id + ".bin")
        try:
            size = file_path.stat().st_size
        except OSError:
            self._send_error_json(404, "文件不存在或已被移除")
            return

        self._response_started = True  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header(
            "Content-Disposition", build_content_disposition(str(file_info.get("name", "download")))
        )
        self.send_header("Cache-Control", "private, no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _handle_sse(self) -> None:
        # 先登记客户端、再发响应头：客户端 onopen 后取历史消息时，
        # 新消息一定已经进入该客户端的队列，不会出现“历史里没有、推送也没收到”的空档。
        client = SSEClient()
        self.server.add_sse_client(client)
        try:
            self._response_started = True  # type: ignore[attr-defined]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.flush()

            while True:
                items = client.take()
                if items:
                    for data in items:
                        self.wfile.write(b"data: " + data + b"\n\n")
                    self.wfile.flush()
                    continue

                readable, _, _ = select.select(
                    [self.connection, client.wake_r], [], [], SSE_HEARTBEAT_SECONDS
                )
                if client.wake_r in readable:
                    while True:
                        try:
                            dropped = client.wake_r.recv(4096)
                        except BlockingIOError:
                            break
                        except OSError:
                            dropped = b""
                        if not dropped:
                            break
                    continue
                if self.connection in readable:
                    try:
                        peek = self.connection.recv(1, socket.MSG_PEEK)
                    except (BlockingIOError, InterruptedError):
                        peek = b"x"
                    except OSError:
                        peek = b""
                    if not peek:
                        break
                    # 客户端理论上不会在 SSE 连接上再发数据；若收到则丢弃，避免忙等。
                    try:
                        self.connection.recv(4096)
                    except OSError:
                        break
                    continue

                # 心跳：既保活，也让中间设备知道连接仍在使用。
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.server.remove_sse_client(client)
            self.close_connection = True

    # -- POST -------------------------------------------------------------
    def do_POST(self) -> None:
        try:
            self._route_post()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
        except Exception:
            self._internal_error()

    def _content_length(self) -> int:
        raw = self.headers.get("Content-Length")
        if raw is None:
            raise UploadError(411, "请求缺少 Content-Length")
        try:
            length = int(raw)
        except (TypeError, ValueError):
            raise UploadError(400, "Content-Length 不合法")
        if length < 0:
            raise UploadError(400, "Content-Length 不合法")
        return length

    def _route_post(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/api/messages":
            self._handle_post_message()
            return
        if path == "/api/upload":
            self._handle_post_upload()
            return
        # 未知 POST 路由：不读取请求体，直接关闭连接，避免 keep-alive 错位。
        self.close_connection = True
        self._send_error_json(404, "接口不存在")

    def _reject_body(self, body: BodyReader, status: int, message: str) -> None:
        # 尽量把剩余请求体读掉，客户端才能稳定收到 413 等错误响应；读不完就关闭连接。
        try:
            body.drain(DRAIN_LIMIT)
            if body.remaining == 0:
                self.close_connection = False
            else:
                self.close_connection = True
        except Exception:
            self.close_connection = True
        self._send_error_json(status, message)

    def _handle_post_message(self) -> None:
        try:
            length = self._content_length()
        except UploadError as exc:
            self.close_connection = True
            self._send_error_json(exc.status, exc.message)
            return

        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._send_error_json(411, "请使用 Content-Length 发送请求")
            return

        body = BodyReader(self.rfile, length)
        if length > MAX_JSON_BODY:
            self._reject_body(body, 413, "消息内容过长")
            return

        try:
            raw = body.read_all(MAX_JSON_BODY)
        except UploadError as exc:
            self.close_connection = True
            self._send_error_json(exc.status, exc.message)
            return
        if len(raw) != length:
            self.close_connection = True
            self._send_error_json(400, "请求数据不完整")
            return

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_error_json(400, "请求内容不是合法的 JSON")
            return
        if not isinstance(payload, dict):
            self._send_error_json(400, "请求内容格式不正确")
            return

        try:
            nickname = normalize_nickname(payload.get("nickname"))
            text = normalize_text(payload.get("text"))
        except ValueError as exc:
            self._send_error_json(400, str(exc))
            return

        message = self.server.store.add_text(nickname, text)
        self.server.broadcast({"type": "message", "message": message})
        self._send_json(201, {"message": message})

    def _handle_post_upload(self) -> None:
        try:
            length = self._content_length()
        except UploadError as exc:
            self.close_connection = True
            self._send_error_json(exc.status, exc.message)
            return

        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._send_error_json(411, "请使用 Content-Length 发送请求")
            return

        body = BodyReader(self.rfile, length)
        # max_file_size 为 0 表示不限制；只有配置了上限时才做 Content-Length 快速拒绝。
        if (
            self.server.max_file_size > 0
            and length > self.server.max_file_size + MULTIPART_OVERHEAD
        ):
            self._reject_body(
                body,
                413,
                f"文件超过单文件大小上限（{format_size(self.server.max_file_size)}）",
            )
            return

        boundary = parse_multipart_boundary(self.headers.get("Content-Type"))
        if boundary is None:
            self._reject_body(body, 400, "上传请求必须使用 multipart/form-data，并包含 boundary")
            return

        parser = MultipartUploadParser(
            body, boundary, self.server.max_file_size, self.server.store.uploads_dir
        )
        try:
            nickname, filename, size, meta = parser.parse()
        except UploadError as exc:
            self._reject_body(body, exc.status, exc.message)
            return

        # 读取可能存在的结尾 CRLF 等收尾字节；正常上传此时已读完。
        try:
            body.drain(64 * 1024)
        except Exception:
            self.close_connection = True
        if body.remaining > 0:
            self.close_connection = True

        file_id = uuid.uuid4().hex
        final_path = self.server.store.uploads_dir / (file_id + ".bin")
        tmp_path = meta["tmp_path"]
        try:
            os.replace(tmp_path, final_path)
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            self._send_error_json(500, "服务器保存文件失败，请检查磁盘空间与权限")
            return

        try:
            message = self.server.store.add_file(
                nickname, filename, size, file_id, meta.get("content_type", "")
            )
        except Exception:
            try:
                final_path.unlink()
            except OSError:
                pass
            raise

        self.server.broadcast({"type": "message", "message": message})
        self._send_json(201, {"message": message})

    # -- 未实现的方法 -----------------------------------------------------
    def do_HEAD(self) -> None:
        # 允许 HEAD 检查静态页和健康状态；其余路径按 404 处理即可。
        try:
            self._route_get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
        except Exception:
            self._internal_error()


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

def lan_ipv4_addresses() -> List[str]:
    ips = set()
    # 不发包的 UDP connect，用来拿默认路由出口网卡的地址。
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.add(ip)
        finally:
            sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                ips.add(ip)
    except OSError:
        pass
    return sorted(ips)


def print_banner(host: str, port: int, data_dir: Path, max_file_size: int) -> None:
    line = "=" * 52
    print(line, flush=True)
    print("  局域网聊天与文件传递 已启动", flush=True)
    print(line, flush=True)
    if host in ("0.0.0.0", "::", ""):
        print(f"  本机访问：   http://127.0.0.1:{port}", flush=True)
        ips = lan_ipv4_addresses()
        if ips:
            for ip in ips:
                print(f"  局域网访问： http://{ip}:{port}", flush=True)
        else:
            print("  局域网访问： 未找到局域网 IPv4 地址，请用 ipconfig 查看主机 IP", flush=True)
    else:
        print(f"  访问地址：   http://{host}:{port}", flush=True)
    print(f"  数据目录：   {data_dir}", flush=True)
    limit_text = "不限" if max_file_size <= 0 else format_size(max_file_size)
    print(f"  单文件上限： {limit_text}", flush=True)
    print("  同一局域网内的设备用浏览器打开上面的地址即可；按 Ctrl+C 停止。", flush=True)
    print(line, flush=True)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    def positive_mb(raw: str) -> float:
        try:
            value = float(raw)
        except ValueError:
            raise argparse.ArgumentTypeError("必须是大于 0 的数字")
        if not (value > 0) or value != value or value == float("inf"):
            raise argparse.ArgumentTypeError("必须是大于 0 的数字")
        return value

    env_max_raw = os.environ.get("LANCHAT_MAX_MB")
    try:
        env_port = int(os.environ.get("LANCHAT_PORT", str(DEFAULT_PORT)))
        env_max_mb: Optional[float] = None
        if env_max_raw not in (None, ""):
            env_max_mb = float(env_max_raw)
            if not (env_max_mb > 0) or env_max_mb != env_max_mb or env_max_mb == float("inf"):
                raise ValueError
    except ValueError:
        raise SystemExit(
            "环境变量 LANCHAT_PORT 必须是数字；LANCHAT_MAX_MB 若设置必须是大于 0 的数字（不设置表示不限制）"
        )

    parser = argparse.ArgumentParser(
        description="局域网聊天与文件传递（零第三方依赖，仅用 Python 标准库）"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("LANCHAT_HOST", DEFAULT_HOST),
        help=f"监听地址，默认 {DEFAULT_HOST}（局域网可访问）；只允许本机访问可设为 127.0.0.1",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=env_port,
        help=f"监听端口，默认 {DEFAULT_PORT}（也可用环境变量 LANCHAT_PORT）",
    )
    parser.add_argument(
        "--max-mb",
        type=positive_mb,
        default=env_max_mb,
        metavar="N",
        help="可选：单文件大小上限（MB，必须大于 0）；不传表示不限制大小（默认）；也可用环境变量 LANCHAT_MAX_MB",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("LANCHAT_DATA_DIR", str(DEFAULT_DATA_DIR)),
        help=f"运行数据目录，默认 {DEFAULT_DATA_DIR}（也可用环境变量 LANCHAT_DATA_DIR）",
    )
    parser.add_argument("--version", action="version", version=f"LanChat {VERSION}")
    args = parser.parse_args(argv)
    if not (0 <= args.port <= 65535):
        parser.error("--port 必须在 0 到 65535 之间")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    data_dir = Path(args.data_dir).expanduser().resolve()
    # 0 表示不限制单文件大小；只有显式配置 --max-mb / LANCHAT_MAX_MB 时才启用上限。
    max_file_size = 0 if args.max_mb is None else max(1, int(args.max_mb * 1024 * 1024))
    try:
        store = MessageStore(data_dir)
    except OSError as exc:
        print(f"启动失败：无法初始化数据目录 {data_dir} —— {exc}", file=sys.stderr, flush=True)
        return 1

    try:
        server = ChatHTTPServer((args.host, args.port), store, max_file_size)
    except OSError as exc:
        print(
            f"启动失败：无法监听 {args.host}:{args.port} —— {exc}\n"
            "请检查端口是否被占用；也可以用 --port 指定其他端口。",
            file=sys.stderr,
            flush=True,
        )
        return 1

    actual_port = server.server_address[1]
    print_banner(args.host, actual_port, data_dir, max_file_size)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n正在停止服务…", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
