#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""局域网聊天 · HTTP 自动化验收测试（仅用标准库）。

运行：
    python tests/test_http.py

每个测试都会启动一个独立的服务端子进程，使用临时端口和临时数据目录，
不会污染项目默认的 data/ 目录。测试包括：首页与静态资源、发消息与参数校验、
中文文件名与任意扩展名上传/多次下载、非法文件名拒绝、默认不限大小与可选 --max-mb 上限、
分页、SSE 实时推送与在线人数、路径穿越防护、重启后消息与文件仍可访问。
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "server.py"
HOST = "127.0.0.1"
BOUNDARY = "----LanChatTestBoundary7MA4YWxkTrZu0gW"

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def build_multipart(
    filename: str,
    content: bytes,
    nickname: str = "测试员",
    boundary: str = BOUNDARY,
    include_file: bool = True,
    extra_fields: dict | None = None,
) -> tuple[bytes, str]:
    out = bytearray()
    fields = {"nickname": nickname}
    if extra_fields:
        fields.update(extra_fields)
    for key, value in fields.items():
        out += f"--{boundary}\r\n".encode("utf-8")
        out += f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
        out += str(value).encode("utf-8") + b"\r\n"
    if include_file:
        out += f"--{boundary}\r\n".encode("utf-8")
        out += (
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        out += content + b"\r\n"
    out += f"--{boundary}--\r\n".encode("utf-8")
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def read_sse_event(resp: http.client.HTTPResponse) -> dict | None:
    """从 SSE 响应中读取一个 data 事件，忽略注释心跳与空行。"""
    data_lines: list[bytes] = []
    while True:
        line = resp.fp.readline()
        if not line:
            return None
        line = line.rstrip(b"\r\n")
        if line == b"":
            if data_lines:
                return json.loads(b"\n".join(data_lines).decode("utf-8"))
            continue
        if line.startswith(b":"):
            continue
        if line.startswith(b"data:"):
            data_lines.append(line[5:].lstrip(b" "))


class LANChatHTTPTests(unittest.TestCase):
    maxDiff = None

    # ------------------------------------------------------------------
    # 测试夹具
    # ------------------------------------------------------------------
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="lanchat-test-")
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.server_logs: list[str] = []
        self.addCleanup(self._cleanup)
        self.start_server()

    def _cleanup(self) -> None:
        self.stop_server()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def start_server(self, max_mb: str | None = "1", wait: bool = True) -> None:
        self.stop_server()
        self.port = free_port()
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        cmd = [
            sys.executable,
            str(SERVER),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--data-dir",
            self.tmpdir,
        ]
        if max_mb is not None:
            cmd += ["--max-mb", max_mb]
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
        )
        if not wait:
            return
        deadline = time.time() + 12
        last_err: Exception | None = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                out = self.proc.stdout.read().decode("utf-8", errors="replace") if self.proc.stdout else ""
                raise RuntimeError(f"服务端提前退出（code={self.proc.returncode}）：\n{out}")
            try:
                conn = http.client.HTTPConnection(HOST, self.port, timeout=1)
                try:
                    conn.request("GET", "/api/health")
                    resp = conn.getresponse()
                    body = resp.read()
                    if resp.status == 200 and json.loads(body.decode("utf-8")).get("ok"):
                        return
                finally:
                    conn.close()
            except Exception as exc:  # 尚未就绪
                last_err = exc
                time.sleep(0.05)
        raise RuntimeError(f"服务端在 12 秒内未就绪：{last_err}")

    def stop_server(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=6)
        if proc.stdout is not None:
            try:
                self.server_logs.append(proc.stdout.read().decode("utf-8", errors="replace"))
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 请求辅助
    # ------------------------------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        body: bytes | str | None = None,
        headers: dict | None = None,
        timeout: float = 15,
    ) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection(HOST, self.port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def request_json(self, method: str, path: str, payload=None, raw: bytes | None = None, headers: dict | None = None):
        if raw is None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        status, resp_headers, body = self.request(method, path, body=raw, headers=hdrs)
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:
            data = None
        return status, data, body

    def post_message(self, nickname: str, text: str):
        return self.request_json("POST", "/api/messages", {"nickname": nickname, "text": text})

    def get_messages(self, query: str = ""):
        status, _, body = self.request("GET", "/api/messages" + query)
        self.assertEqual(status, 200, body)
        return json.loads(body.decode("utf-8"))

    def upload(
        self,
        filename: str,
        content: bytes,
        nickname: str = "测试员",
        timeout: float = 20,
        include_file: bool = True,
        extra_fields: dict | None = None,
    ):
        body, content_type = build_multipart(
            filename, content, nickname=nickname, include_file=include_file, extra_fields=extra_fields
        )
        status, headers, resp_body = self.request(
            "POST", "/api/upload", body=body, headers={"Content-Type": content_type}, timeout=timeout
        )
        try:
            data = json.loads(resp_body.decode("utf-8"))
        except Exception:
            data = None
        return status, data, headers

    def stream_upload(
        self,
        filename: str,
        total_size: int,
        chunk: bytes,
        nickname: str = "大文件测试",
        boundary: str = BOUNDARY,
        timeout: float = 180,
    ):
        """流式上传一个大文件：不把整个请求体拼进内存，只循环发送固定大小的 chunk。"""
        head = bytearray()
        head += f"--{boundary}\r\n".encode("utf-8")
        head += b'Content-Disposition: form-data; name="nickname"\r\n\r\n'
        head += nickname.encode("utf-8") + b"\r\n"
        head += f"--{boundary}\r\n".encode("utf-8")
        head += (
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        content_length = len(head) + total_size + len(tail)

        conn = http.client.HTTPConnection(HOST, self.port, timeout=timeout)
        try:
            conn.putrequest("POST", "/api/upload")
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(content_length))
            conn.endheaders()
            conn.send(bytes(head))
            remaining = total_size
            while remaining > 0:
                piece = chunk if remaining >= len(chunk) else chunk[:remaining]
                conn.send(piece)
                remaining -= len(piece)
            conn.send(tail)
            resp = conn.getresponse()
            resp_body = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            try:
                data = json.loads(resp_body.decode("utf-8"))
            except Exception:
                data = None
            return resp.status, data, headers
        finally:
            conn.close()

    def stream_download_sha256(self, path: str, timeout: float = 180):
        """流式下载并计算 SHA-256，避免把整个大文件读进测试进程内存。"""
        conn = http.client.HTTPConnection(HOST, self.port, timeout=timeout)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            hasher = hashlib.sha256()
            total = 0
            while True:
                data = resp.read(1024 * 1024)
                if not data:
                    break
                hasher.update(data)
                total += len(data)
            return resp.status, total, hasher.hexdigest()
        finally:
            conn.close()

    def uploads_dir(self) -> Path:
        return Path(self.tmpdir) / "uploads"

    # ------------------------------------------------------------------
    # 测试
    # ------------------------------------------------------------------
    def test_01_home_static_health_and_config(self) -> None:
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertIn("局域网聊天", body.decode("utf-8"))
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertIn("default-src 'self'", headers.get("content-security-policy", ""))
        self.assertEqual(headers.get("x-frame-options"), "DENY")

        statics = {
            "/style.css": "text/css",
            "/app.js": "text/javascript",
            "/favicon.svg": "image/svg+xml",
        }
        for path, content_type in statics.items():
            st, hd, data = self.request("GET", path)
            self.assertEqual(st, 200, path)
            self.assertIn(content_type, hd.get("content-type", ""), path)
            self.assertGreater(len(data), 50, path)

        status, headers, body = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"ok": True, "name": "lan-chat", "version": "1.1.0"})

        status, headers, body = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        cfg = json.loads(body.decode("utf-8"))
        self.assertEqual(cfg["maxFileSize"], 1 * 1024 * 1024)
        self.assertEqual(cfg["maxTextLength"], 2000)
        self.assertEqual(cfg["maxNicknameLength"], 24)
        print(f"  [证据] 首页 {status}，静态资源 3 个均 200，maxFileSize={cfg['maxFileSize']}")

    def test_02_text_message_roundtrip_and_validation(self) -> None:
        status, data, raw = self.post_message("  张三  ", "  你好，局域网！\r\n第二行  ")
        self.assertEqual(status, 201, raw)
        msg = data["message"]
        self.assertEqual(msg["id"], 1)
        self.assertEqual(msg["type"], "text")
        self.assertEqual(msg["nickname"], "张三")
        self.assertEqual(msg["text"], "你好，局域网！\n第二行")
        self.assertIsInstance(msg["ts"], int)
        self.assertGreater(msg["ts"], 1_600_000_000_000)

        listed = self.get_messages()
        self.assertEqual([m["id"] for m in listed["messages"]], [1])
        self.assertEqual(listed["messages"][0]["text"], "你好，局域网！\n第二行")
        self.assertFalse(listed["hasMore"])
        self.assertEqual(listed["online"], 0)

        invalid_payloads = [
            ({"nickname": "  ", "text": "hi"}, "空昵称"),
            ({"nickname": "名" * 25, "text": "hi"}, "昵称超长"),
            ({"nickname": "张三", "text": "   "}, "空消息"),
            ({"nickname": "张三", "text": "字" * 2001}, "消息超长"),
            ({"nickname": "张三", "text": 123}, "消息非字符串"),
            ({"nickname": 123, "text": "hi"}, "昵称非字符串"),
            ({"text": "hi"}, "缺少昵称"),
            ({"nickname": "张三"}, "缺少消息"),
            (["not", "an", "object"], "JSON 不是对象"),
        ]
        for payload, label in invalid_payloads:
            st, d, b = self.request_json("POST", "/api/messages", payload)
            self.assertEqual(st, 400, f"{label}: {b!r}")
            self.assertIn("error", d or {}, label)

        # 非法 JSON
        st, d, b = self.request_json("POST", "/api/messages", raw=b"{not-json")
        self.assertEqual(st, 400)
        # 超大 JSON（>128KB）应在 413 与大小限制之间被拒绝
        st, d, b = self.request_json("POST", "/api/messages", {"nickname": "张三", "text": "a" * 130000})
        self.assertIn(st, (400, 413))
        # 2000 个字符是允许的上限
        st, d, b = self.post_message("张三", "字" * 2000)
        self.assertEqual(st, 201, b)
        self.assertEqual(len(d["message"]["text"]), 2000)

        listed = self.get_messages()
        self.assertEqual([m["id"] for m in listed["messages"]], [1, 2])
        print("  [证据] 文本消息 201，9 种非法参数均 400，超长 JSON 被拒，2000 字边界 201")

    def test_03_upload_download_chinese_filename_and_multiple_downloads(self) -> None:
        filename = "验收报告-中文文件名（终版）.txt"
        content = ("第一行：局域网文件传递验收\n第二行：内容必须逐字节一致\n".encode("utf-8") * 300) + bytes(range(256))
        expected_sha = hashlib.sha256(content).hexdigest()

        status, data, headers = self.upload(filename, content, nickname="文件发送员")
        self.assertEqual(status, 201, data)
        msg = data["message"]
        self.assertEqual(msg["type"], "file")
        self.assertEqual(msg["nickname"], "文件发送员")
        file_info = msg["file"]
        self.assertEqual(file_info["name"], filename)
        self.assertEqual(file_info["size"], len(content))
        self.assertRegex(file_info["id"], r"^[0-9a-f]{32}$")

        # 原文件没有以用户文件名落盘；uploads 中只有随机 ID 命名的 .bin
        stored = sorted(p.name for p in self.uploads_dir().iterdir())
        self.assertEqual(stored, [file_info["id"] + ".bin"])

        listed = self.get_messages()
        self.assertEqual([m["id"] for m in listed["messages"]], [1])
        self.assertEqual(listed["messages"][0]["file"]["name"], filename)

        download_path = f"/api/files/{file_info['id']}"
        for attempt in (1, 2):
            status, hd, body = self.request("GET", download_path)
            self.assertEqual(status, 200, f"第 {attempt} 次下载失败")
            self.assertEqual(len(body), len(content))
            self.assertEqual(hashlib.sha256(body).hexdigest(), expected_sha, f"第 {attempt} 次下载内容不一致")
            self.assertEqual(hd.get("content-type"), "application/octet-stream")
            self.assertIn("private", hd.get("cache-control", ""))
            self.assertEqual(hd.get("x-content-type-options"), "nosniff")
            disposition = hd.get("content-disposition", "")
            self.assertTrue(disposition.startswith("attachment;"), disposition)
            self.assertIn(
                "filename*=UTF-8''" + urllib.parse.quote(filename, safe=""), disposition
            )

        # 同一份文件再上传一次（另一个昵称），应得到新的文件 ID，旧文件仍可下载
        status, data2, _ = self.upload(filename, content, nickname="另一位同事")
        self.assertEqual(status, 201, data2)
        self.assertNotEqual(data2["message"]["file"]["id"], file_info["id"])
        status, _, body = self.request("GET", download_path)
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(body).hexdigest(), expected_sha)
        print(
            f"  [证据] 中文文件名上传 201（{len(content)} 字节，sha256={expected_sha[:16]}…），"
            "两次独立下载内容一致，Content-Disposition 含 UTF-8 文件名"
        )

    def test_03b_arbitrary_extensions_and_chinese_names(self) -> None:
        cases = [
            ("验收 报告#1 & 100% 完成.v2.自定义扩展", "自定义扩展名、空格与符号\n".encode("utf-8")),
            ("archive.tar.gz", b"\x1f\x8b\x08\x00" + bytes(range(256)) * 24),
            ("page.html", b"<!doctype html><html><body><script>alert('xss')</script></body></html>"),
            ("vector.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
            ("program.exe", b"MZ" + bytes(range(256)) * 32),
            ("README", b"no extension, plain text\n"),
            ("数据包.7z", b"7z\xbc\xaf\x27\x1c" + bytes(range(256)) * 8),
            (".env.local", b"FORMAT_TEST=demo\n"),
            ("表情😀文件.扩展名", "emoji filename\n".encode("utf-8")),
        ]
        for name, content in cases:
            st, data, _ = self.upload(name, content, nickname="格式测试员")
            self.assertEqual(st, 201, f"{name}: {data}")
            file_info = data["message"]["file"]
            self.assertEqual(file_info["name"], name)
            self.assertEqual(file_info["size"], len(content))
            st, hd, body = self.request("GET", f"/api/files/{file_info['id']}")
            self.assertEqual(st, 200, name)
            self.assertEqual(body, content, f"{name} 下载内容不一致")
            self.assertEqual(
                hashlib.sha256(body).hexdigest(), hashlib.sha256(content).hexdigest(), name
            )
            self.assertEqual(hd.get("content-type"), "application/octet-stream", name)
            self.assertEqual(hd.get("x-content-type-options"), "nosniff", name)
            disposition = hd.get("content-disposition", "")
            self.assertTrue(disposition.startswith("attachment;"), f"{name}: {disposition}")
            self.assertIn(
                "filename*=UTF-8''" + urllib.parse.quote(name, safe=""), disposition, name
            )

        listed = self.get_messages()
        self.assertEqual(len(listed["messages"]), len(cases))
        self.assertEqual(
            sorted(p.name for p in self.uploads_dir().iterdir()),
            sorted(m["file"]["id"] + ".bin" for m in listed["messages"]),
        )
        print(
            f"  [证据] {len(cases)} 种任意扩展名/中文名（含无扩展名、.tar.gz、.exe、HTML、SVG、"
            "自定义中文扩展名、emoji、点文件）均上传 201、下载字节一致，全部强制 attachment"
        )

    def test_04_illegal_filenames_rejected(self) -> None:
        cases = [
            "../evil.txt",
            "..\\evil.txt",
            "a/b.txt",
            "a\\b.txt",
            "..",
            ".",
            "",
            "bad\x00name.txt",
            "bad\nname.txt",
            "C:\\Windows\\evil.txt",
            "x" * 300 + ".txt",
            "trailing.",
        ]
        for name in cases:
            st, data, _ = self.upload(name, b"evil-content")
            label = name.replace("\x00", "\\0").replace("\n", "\\n")
            self.assertEqual(st, 400, f"文件名 {label!r} 未被拒绝：{data}")
            self.assertIn("error", data or {}, label)

        # 上传内容中没有被夹带的文件，也没有消息落库
        self.assertEqual(self.get_messages()["messages"], [])
        self.assertEqual(list(self.uploads_dir().iterdir()), [])
        self.assertFalse((Path(self.tmpdir) / "evil.txt").exists())
        self.assertFalse((Path(self.tmpdir) / "uploads" / "evil.txt").exists())

        # 拒绝之后服务仍正常
        st, data, _ = self.upload("正常文件.txt", "ok".encode("utf-8"))
        self.assertEqual(st, 201, data)
        self.assertEqual(len(self.get_messages()["messages"]), 1)
        print(f"  [证据] {len(cases)} 种非法文件名全部返回 400，uploads/ 无残留，随后正常上传 201")

    def test_05_oversized_upload_rejected(self) -> None:
        too_big = b"a" * (1024 * 1024 + 1)
        status, data, _ = self.upload("超大文件.bin", too_big, timeout=30)
        self.assertEqual(status, 413, data)
        self.assertIn("超过", (data or {}).get("error", ""))
        self.assertEqual(self.get_messages()["messages"], [])
        self.assertEqual(list(self.uploads_dir().iterdir()), [])

        # 远超上限的请求在读取前就被拒绝（Content-Length 快速判断）
        status, data, _ = self.upload("更大的文件.bin", b"b" * (3 * 1024 * 1024), timeout=30)
        self.assertEqual(status, 413, data)
        self.assertEqual(list(self.uploads_dir().iterdir()), [])

        # 服务仍可正常上传
        status, data, _ = self.upload("小文件.txt", b"small")
        self.assertEqual(status, 201, data)
        print("  [证据] 上限 1 MB：1MB+1 字节与 3MB 上传均返回 413，无残留文件，随后正常上传 201")

    def test_06_pagination(self) -> None:
        for i in range(1, 8):
            st, _, b = self.post_message("分页测试", f"第 {i} 条")
            self.assertEqual(st, 201, b)

        page = self.get_messages("?limit=3")
        self.assertEqual([m["id"] for m in page["messages"]], [5, 6, 7])
        self.assertTrue(page["hasMore"])

        page = self.get_messages("?limit=3&before=5")
        self.assertEqual([m["id"] for m in page["messages"]], [2, 3, 4])
        self.assertTrue(page["hasMore"])

        page = self.get_messages("?limit=3&before=2")
        self.assertEqual([m["id"] for m in page["messages"]], [1])
        self.assertFalse(page["hasMore"])

        newer = self.get_messages("?after=6")
        self.assertEqual([m["id"] for m in newer["messages"]], [7])

        newer = self.get_messages("?after=7")
        self.assertEqual(newer["messages"], [])

        for bad in ("?limit=abc", "?limit=0", "?limit=501", "?before=0", "?after=-1"):
            st, _, _ = self.request("GET", "/api/messages" + bad)
            self.assertEqual(st, 400, bad)
        print("  [证据] 分页：limit=3 返回 5,6,7；before=5 返回 2,3,4；before=2 返回 1；after=6 返回 7；非法分页参数 400")

    def test_07_sse_realtime_and_online_count(self) -> None:
        conn_a = http.client.HTTPConnection(HOST, self.port, timeout=6)
        conn_b = None
        try:
            conn_a.request("GET", "/api/events", headers={"Accept": "text/event-stream"})
            resp_a = conn_a.getresponse()
            self.assertEqual(resp_a.status, 200)
            self.assertIn("text/event-stream", resp_a.getheader("Content-Type", ""))
            ev = read_sse_event(resp_a)
            self.assertEqual(ev, {"type": "online", "online": 1}, "A 连接后应收到在线人数 1")

            conn_b = http.client.HTTPConnection(HOST, self.port, timeout=6)
            conn_b.request("GET", "/api/events", headers={"Accept": "text/event-stream"})
            resp_b = conn_b.getresponse()
            self.assertEqual(resp_b.status, 200)
            ev_b = read_sse_event(resp_b)
            self.assertEqual(ev_b, {"type": "online", "online": 2}, "B 连接后应收到在线人数 2")
            ev_a = read_sse_event(resp_a)
            self.assertEqual(ev_a, {"type": "online", "online": 2}, "A 应收到在线人数变为 2")

            self.assertEqual(self.get_messages()["online"], 2)

            st, data, raw = self.post_message("实时测试", "SSE 推送验收消息")
            self.assertEqual(st, 201, raw)
            for label, resp in (("A", resp_a), ("B", resp_b)):
                ev = read_sse_event(resp)
                self.assertEqual(ev["type"], "message", f"{label} 未收到 message 事件")
                self.assertEqual(ev["message"]["id"], data["message"]["id"], label)
                self.assertEqual(ev["message"]["text"], "SSE 推送验收消息", label)
                self.assertEqual(ev["message"]["nickname"], "实时测试", label)

            # 关闭 B（连同响应对象，确保底层 socket 真正关闭），A 应立即收到在线人数回落
            try:
                resp_b.close()
            except Exception:
                pass
            conn_b.close()
            conn_b = None
            deadline = time.time() + 5
            got_offline = None
            while time.time() < deadline:
                ev = read_sse_event(resp_a)
                if ev and ev.get("type") == "online":
                    got_offline = ev
                    break
            self.assertEqual(got_offline, {"type": "online", "online": 1}, "B 断开后 A 应收到在线人数 1")
            self.assertEqual(self.get_messages()["online"], 1)
            print("  [证据] SSE：A 连接 online=1，B 连接双方收到 online=2，发消息双方即时收到，B 关闭后 A 收到 online=1")
        finally:
            if conn_b is not None:
                conn_b.close()
            conn_a.close()

    def test_08_persistence_across_restart(self) -> None:
        content = "重启后仍然能下载的文件内容 ✓\n".encode("utf-8") * 50
        sha = hashlib.sha256(content).hexdigest()
        status, upload_data, _ = self.upload("持久化-中文.txt", content, nickname="持久化测试")
        self.assertEqual(status, 201, upload_data)
        status, text_data, _ = self.post_message("持久化测试", "重启前的文字消息")
        self.assertEqual(status, 201, text_data)
        old_file_id = upload_data["message"]["file"]["id"]

        before = self.get_messages()["messages"]
        self.assertEqual([m["id"] for m in before], [1, 2])

        # 重启：沿用同一数据目录（服务重新拉起后监听新的临时端口）
        self.stop_server()
        self.assertTrue((self.uploads_dir() / (old_file_id + ".bin")).exists())
        self.assertTrue((Path(self.tmpdir) / "messages.jsonl").exists())
        self.start_server()
        # 允许一次重试：旧连接/端口释放可能略慢时重新拉起
        try:
            after = self.get_messages()
        except (ConnectionRefusedError, OSError):
            self.start_server()
            after = self.get_messages()

        self.assertEqual([m["id"] for m in after["messages"]], [1, 2])
        self.assertEqual(after["messages"][1]["text"], "重启前的文字消息")
        file_msg = after["messages"][0]
        self.assertEqual(file_msg["file"]["name"], "持久化-中文.txt")
        self.assertEqual(file_msg["file"]["id"], old_file_id)

        status, headers, body = self.request("GET", f"/api/files/{old_file_id}")
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(body).hexdigest(), sha)

        # 重启后继续发消息，ID 不重复
        status, data, _ = self.post_message("持久化测试", "重启后的新消息")
        self.assertEqual(status, 201, data)
        self.assertEqual(data["message"]["id"], 3)
        all_msgs = self.get_messages()["messages"]
        self.assertEqual([m["id"] for m in all_msgs], [1, 2, 3])
        print("  [证据] 重启前后消息 id [1,2] 保留，文件 sha256 一致；重启后新消息 id=3")

    def test_09_path_traversal_and_unknown_routes(self) -> None:
        probes = [
            "/../server.py",
            "/%2e%2e/server.py",
            "/..%2fserver.py",
            "/server.py",
            "/public/index.html",
            "/api/files/../server.py",
            "/api/files/..%2f..%2fserver.py",
            "/api/files/" + "0" * 32,
            "/api/does-not-exist",
        ]
        for path in probes:
            st, _, body = self.request("GET", path)
            self.assertEqual(st, 404, f"{path} 应返回 404")
            text = body.decode("utf-8", errors="replace")
            self.assertNotIn("ThreadingHTTPServer", text)
            self.assertNotIn("import argparse", text)

        # 非法的文件 ID 格式同样 404
        st, _, _ = self.request("GET", "/api/files/not-a-file-id")
        self.assertEqual(st, 404)

        # 未知 POST 接口
        st, _, _ = self.request("POST", "/api/unknown", body=b"x", headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 404)

        # 非 multipart 上传
        st, _, body = self.request(
            "POST", "/api/upload", body=b"hello", headers={"Content-Type": "text/plain"}
        )
        self.assertEqual(st, 400)
        self.assertIn("multipart/form-data", json.loads(body.decode("utf-8"))["error"])
        print(f"  [证据] {len(probes) + 3} 个越权/未知/非 multipart 请求全部被拒（404/400），未泄露源码")

    def test_10_upload_error_paths_are_atomic(self) -> None:
        # 缺少昵称：文件不应落库也不应残留
        st, data, _ = self.upload("无昵称.txt", b"data", nickname="   ")
        self.assertEqual(st, 400, data)
        self.assertEqual(self.get_messages()["messages"], [])
        self.assertEqual(list(self.uploads_dir().iterdir()), [])

        # 没有文件字段
        st, data, _ = self.upload("", b"", include_file=False)
        self.assertEqual(st, 400, data)
        self.assertEqual(self.get_messages()["messages"], [])

        # 错误的 boundary
        body, _ = build_multipart("a.txt", b"x")
        st, _, raw = self.request(
            "POST", "/api/upload", body=body, headers={"Content-Type": "multipart/form-data; boundary=wrong"}
        )
        self.assertEqual(st, 400, raw)
        self.assertEqual(list(self.uploads_dir().iterdir()), [])

        # 成功上传后 messages.jsonl 中恰好一条记录
        st, _, _ = self.upload("原子性.txt", b"atomic")
        self.assertEqual(st, 201)
        lines = [ln for ln in (Path(self.tmpdir) / "messages.jsonl").read_text("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["file"]["name"], "原子性.txt")
        print("  [证据] 缺昵称/缺文件/错误 boundary 均 400 且无残留；成功上传后 messages.jsonl 恰好 1 行")

    def test_11_default_unlimited_config_and_banner(self) -> None:
        # 不传 --max-mb：maxFileSize=0（不限），启动 banner 显示「不限」
        self.start_server(max_mb=None)
        st, _, body = self.request("GET", "/api/config")
        self.assertEqual(st, 200, body)
        cfg = json.loads(body.decode("utf-8"))
        self.assertEqual(cfg["maxFileSize"], 0)
        self.assertEqual(cfg["maxTextLength"], 2000)
        st, _, page = self.request("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("局域网聊天", page.decode("utf-8"))
        self.stop_server()
        banner = self.server_logs[-1]
        self.assertIn("单文件上限： 不限", banner)
        self.assertNotIn("单文件上限： 200 MB", banner)
        print("  [证据] 不带 --max-mb 启动：maxFileSize=0（不限），banner 显示「单文件上限： 不限」，首页 200")

    def test_12_default_unlimited_accepts_over_200mb_file(self) -> None:
        # 默认不限时，实际流式上传并下载超过旧默认上限 200 MB 的文件，校验完整性与落盘大小。
        self.start_server(max_mb=None)
        st, _, body = self.request("GET", "/api/config")
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body.decode("utf-8"))["maxFileSize"], 0)

        filename = "超大文件-超过200MB-中文名.bin"
        total_size = 200 * 1024 * 1024 + 1  # 209,715,201 字节，刚好超过旧默认的 200 MiB
        chunk = bytes(range(256)) * 4096  # 1 MiB 可重复内容
        hasher = hashlib.sha256()
        remaining = total_size
        while remaining > 0:
            piece = chunk if remaining >= len(chunk) else chunk[:remaining]
            hasher.update(piece)
            remaining -= len(piece)
        expected_sha = hasher.hexdigest()

        started = time.time()
        status, data, _ = self.stream_upload(filename, total_size, chunk, nickname="大文件发送员")
        upload_seconds = time.time() - started
        self.assertEqual(status, 201, data)
        msg = data["message"]
        self.assertEqual(msg["type"], "file")
        self.assertEqual(msg["nickname"], "大文件发送员")
        self.assertEqual(msg["file"]["name"], filename)
        self.assertEqual(msg["file"]["size"], total_size)
        file_id = msg["file"]["id"]

        stored = self.uploads_dir() / (file_id + ".bin")
        self.assertTrue(stored.exists())
        self.assertEqual(stored.stat().st_size, total_size)

        started = time.time()
        dl_status, dl_size, dl_sha = self.stream_download_sha256(f"/api/files/{file_id}")
        download_seconds = time.time() - started
        self.assertEqual(dl_status, 200)
        self.assertEqual(dl_size, total_size)
        self.assertEqual(dl_sha, expected_sha)
        self.assertEqual(len(self.get_messages()["messages"]), 1)
        self.assertEqual(
            sorted(p.name for p in self.uploads_dir().iterdir()), [file_id + ".bin"]
        )
        print(
            f"  [证据] 默认不限：流式上传 {total_size} 字节（> 200 MiB）返回 201，"
            f"上传 {upload_seconds:.1f}s；下载 {dl_size} 字节，SHA-256 一致，下载 {download_seconds:.1f}s"
        )

    def test_13_cli_help_banner_and_max_mb_validation(self) -> None:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        # --help：说明 --max-mb 是可选的，不传即不限制；不再出现旧默认 200
        help_proc = subprocess.run(
            [sys.executable, str(SERVER), "--help"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=20,
        )
        help_text = help_proc.stdout.decode("utf-8", errors="replace")
        self.assertEqual(help_proc.returncode, 0, help_text)
        self.assertIn("--max-mb N", help_text)
        self.assertIn("不传表示不限制大小（默认）", help_text)
        self.assertNotIn("默认 200", help_text)

        # 可选上限必须大于 0
        for bad in ("0", "-1", "abc"):
            proc = subprocess.run(
                [sys.executable, str(SERVER), "--max-mb", bad],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0, f"--max-mb {bad} 应被拒绝")
            out = proc.stdout.decode("utf-8", errors="replace")
            self.assertTrue(("大于 0" in out) or ("invalid" in out), out)

        # 设置 --max-mb 1：config 为 1 MiB，banner 显示具体上限
        self.start_server(max_mb="1")
        st, _, body = self.request("GET", "/api/config")
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body.decode("utf-8"))["maxFileSize"], 1 * 1024 * 1024)
        self.stop_server()
        self.assertIn("单文件上限： 1 MB", self.server_logs[-1])
        print("  [证据] --help 说明「不传表示不限制大小（默认）」；--max-mb 0/-1/abc 被拒；显式 --max-mb 1 时 config=1 MiB 且 banner 显示 1 MB")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(LANChatHTTPTests)
    runner = unittest.TextTestRunner(stream=sys.stdout, verbosity=2)
    result = runner.run(suite)
    total = result.testsRun
    failed = len(result.failures) + len(result.errors)
    print(f"\n=== 结果：共 {total} 项，通过 {total - failed}，失败/错误 {failed} ===")
    sys.exit(0 if result.wasSuccessful() else 1)
