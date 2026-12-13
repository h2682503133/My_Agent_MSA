#!/usr/bin/env python
"""chatbox 端到端自测：真 pilot 进程 + 假 OSC 收包端 + 假 /replies 服务。

验证的是「真 HTTP 路由 + 真 UDP 包」，不是内部函数：
  1. POST /chatbox  → 假 OSC 端收到 /chatbox/input，长文本按 144 字拆成多条
  2. GET  /chatbox  → 状态里有 sent / running / cursor
  3. 假 /replies 新增一条 → pilot 自动拉取 → 剥掉 ⟦vrc:…⟧ → 发进 chatbox
  4. 游标落盘、且请求 URL 带 after=

不碰真实 VRChat（OSC 端口被改到测试端口），也不写仓库（配置与游标都在临时目录）。

用法：
    python tools/chatbox_e2e.py
退出码 0 = 全过。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
OSC_PORT = 19077
FAKE_PORT = 15399
PILOT_PORT = 15401

PASS = 0
FAIL = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail="") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  FAIL {name}   {detail!r}")


def wait_until(pred, timeout: float = 10.0, step: float = 0.05) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


# ── 最小 OSC 解码（只支持 pilot 用到的 s/T/F/i/f） ─────────────

def _read_string(data: bytes, offset: int) -> tuple[str, int]:
    end = data.index(b"\x00", offset)
    text = data[offset:end].decode("utf-8", "replace")
    nxt = (end + 1 + 3) // 4 * 4
    return text, nxt


def decode_osc(data: bytes):
    address, offset = _read_string(data, 0)
    tags, offset = _read_string(data, offset)
    args: list = []
    for tag in tags[1:]:
        if tag == "T":
            args.append(True)
        elif tag == "F":
            args.append(False)
        elif tag == "i":
            args.append(struct.unpack(">i", data[offset:offset + 4])[0])
            offset += 4
        elif tag == "f":
            args.append(struct.unpack(">f", data[offset:offset + 4])[0])
            offset += 4
        elif tag == "s":
            text, offset = _read_string(data, offset)
            args.append(text)
    return address, args


class OscReceiver:
    """假 VRChat：收 UDP 并解码。"""

    def __init__(self, port: int) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.settimeout(0.2)
        self.packets: list[tuple[str, list]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, _ = self.sock.recvfrom(65535)
            except (socket.timeout, OSError):
                continue
            try:
                self.packets.append(decode_osc(data))
            except Exception:
                pass

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        self.sock.close()

    def inputs(self) -> list[str]:
        return [args[0] for addr, args in self.packets
                if addr == "/chatbox/input" and args]

    def typing(self) -> list[bool]:
        return [bool(args[0]) for addr, args in self.packets
                if addr == "/chatbox/typing" and args]


# ── 假 /replies 服务 ────────────────────────────────────────

REPLIES: list[dict] = []
REPLY_LOCK = threading.Lock()
SEEN_AFTER: list[int] = []


class FakeRepliesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path != "/replies":
            self.send_error(404)
            return
        raw_after = (parse_qs(parsed.query).get("after") or ["0"])[0]
        try:
            after = int(raw_after)
        except ValueError:
            after = 0
        SEEN_AFTER.append(after)
        with REPLY_LOCK:
            items = [r for r in REPLIES if r["seq"] > after]
        body = json.dumps({"replies": items}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


def http_json(path: str, payload=None, timeout: float = 3.0) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{PILOT_PORT}{path}"
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
    with opener.open(req, timeout=timeout) as resp:
        return json.load(resp)


def main() -> int:
    print("chatbox 端到端自测（真 pilot 进程）\n")

    # 配置与游标都放临时目录，避免污染仓库
    tmpdir = Path(tempfile.mkdtemp(prefix="pilot-e2e-"))
    cfg_src = ROOT / "pilot.json"
    cfg_dst = tmpdir / "pilot.json"
    shutil.copyfile(cfg_src, cfg_dst)
    # 本测试只验 chatbox / replies 通路：关掉主人输入框 OCR，
    # 免得它去绑本机真实存在的 VRChat 窗口（测试必须自洽，不依赖机器状态）
    raw = json.loads(cfg_dst.read_text(encoding="utf-8-sig"))
    raw.setdefault("chat_input", {})["enabled"] = False
    cfg_dst.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    replies_server = ThreadingHTTPServer(("127.0.0.1", FAKE_PORT), FakeRepliesHandler)
    replies_server.daemon_threads = True
    threading.Thread(target=replies_server.serve_forever, daemon=True).start()

    receiver = OscReceiver(OSC_PORT)
    receiver.start()

    env = os.environ.copy()
    env["VRC_PILOT_OSC_PORT"] = str(OSC_PORT)
    env["VRC_PILOT_CHANNEL_BASE"] = f"http://127.0.0.1:{FAKE_PORT}"
    env["VRC_PILOT_CHATBOX_MIN_INTERVAL"] = "0.05"   # 加速：真实默认 1.5s
    env["VRC_PILOT_PID"] = "999999"                  # 不存在的 pid，别去抓真窗口
    log_path = tmpdir / "pilot.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", "main.py", "--config", str(cfg_dst),
         "--host", "127.0.0.1", "--port", str(PILOT_PORT), "--no-push"],
        cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT,
    )

    try:
        alive = wait_until(lambda: _health_ok(), timeout=40)
        check("pilot 起来了（/health 通）", alive)
        if not alive:
            print(log_path.read_text(encoding="utf-8")[-2000:])
            return 1

        # ── 1. POST /chatbox：长文本拆分 ──
        long_text = "边牧" * 100        # 200 字 → 144 + 56 两条
        res = http_json("/chatbox", {"text": long_text, "typing": False})
        check("POST /chatbox 返回 ok", res.get("ok") is True, res)
        check("200 字拆成 2 条", res.get("queued") == 2, res.get("queued"))
        got = wait_until(lambda: len(receiver.inputs()) >= 2, timeout=10)
        check("假 OSC 端收到 2 个 /chatbox/input", got, len(receiver.inputs()))
        check("拼回与原文一致", "".join(receiver.inputs()[:2]) == long_text,
              receiver.inputs())
        check("单条都不超过 144 字", all(len(t) <= 144 for t in receiver.inputs()))

        # ── 2. GET /chatbox 状态 ──
        status = http_json("/chatbox")["chatbox"]
        check("状态里 sent 计数正确", status.get("sent", 0) >= 2, status.get("sent"))
        check("状态里 osc 指向测试端口", str(OSC_PORT) in status.get("osc", ""), status.get("osc"))
        replies_status = http_json("/chatbox")["replies"]
        check("拉取线程在跑", replies_status.get("running") is True, replies_status)
        check("已带 after 游标访问 /replies", bool(SEEN_AFTER), SEEN_AFTER[:3])

        wait_until(lambda: http_json("/chatbox")["replies"].get("seeded"), timeout=10)
        before = len(receiver.inputs())

        # ── 3. 新回复 → 自动拉取 → 剥帧块 → chatbox ──
        with REPLY_LOCK:
            REPLIES.extend([
                {"seq": 2000, "event_id": "e2000", "type": "assistant_message",
                 "text": "⟦vrc:点头|0.8⟧ 收到啦，我这就过去。", "images": [],
                 "session_id": "s1", "at": time.time()},
                {"seq": 2001, "event_id": "e2001", "type": "task_waiting_user",
                 "text": "等你确认", "images": [], "session_id": "s1", "at": time.time()},
            ])
        arrived = wait_until(lambda: len(receiver.inputs()) > before, timeout=15)
        check("新回复被自动送进 chatbox", arrived, len(receiver.inputs()))
        new_text = receiver.inputs()[before] if arrived else ""
        check("⟦vrc:…⟧ 已被剥掉", "vrc" not in new_text and "收到啦" in new_text, new_text)
        check("task_waiting_user 没被发出去",
              all("等你确认" not in t for t in receiver.inputs()), receiver.inputs())

        state = http_json("/chatbox")["replies"]
        check("游标推进到 2001", state.get("cursor") == 2001, state.get("cursor"))
        check("forwarded 计数 ≥1", state.get("forwarded", 0) >= 1, state.get("forwarded"))
        check("拉取无错误", not state.get("last_error"), state.get("last_error"))

        cursor_file = tmpdir / ".pilot-chatbox-cursor.json"
        check("游标已落盘到配置同目录", cursor_file.is_file(), str(cursor_file))
        if cursor_file.is_file():
            saved = json.loads(cursor_file.read_text(encoding="utf-8"))
            check("落盘游标 = 2001", saved.get("cursor") == 2001, saved)

        # ── 4. 关掉时不要留下异常 ──
        log_file.flush()
        tail = log_path.read_text(encoding="utf-8", errors="replace")
        check("启动日志里有 chatbox 与拉取提示",
              "chatbox" in tail and "拉取" in tail, tail[-500:])
        check("没有 Traceback", "Traceback" not in tail, tail[-800:])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        receiver.stop()
        replies_server.shutdown()
        replies_server.server_close()

    print(f"\n通过 {PASS}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + " / ".join(FAILED))
        print(f"pilot 日志：{log_path}")
    else:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0 if FAIL == 0 else 1


def _health_ok() -> bool:
    try:
        return bool(http_json("/health", timeout=1.5).get("ok"))
    except Exception:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
