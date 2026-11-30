"""HTTP JSON 入口（给 Windows 侧 admin-panel 用，与 gRPC 并存）。

端点：
  GET  /health                     → {ok, version}
  POST /parse   {text, avatar_id}  → {text, actions:[{name,args}], unknown, error}
  GET  /poses?avatar_id=           → {poses:[...], stand_id, sit_id}

为什么要有 HTTP：admin-panel 是 C#，现有服务调用都用 HttpClient，
不引入 gRPC 依赖也能对接；容器内两者共存，gRPC 供服务间调用。
"""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

if __package__ in (None, ""):  # 允许 `python app/http_api.py` 直接跑
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import actionspec, channel, config, poses

# 最新一帧 VRChat 画面（admin-panel 推、tool-runtime 的 image-view 取）
_shot = {"bytes": b"", "at": 0.0, "ctype": "image/png"}


def _resolve_pose_args(args: dict, avatar_id: str) -> dict:
    out = dict(args)
    if out.get("name") and not out.get("id"):
        hit = poses.match(str(out["name"]), avatar_id)
        if not hit:
            out["error"] = "unknown_pose_name"
            return out
        pid, spec = hit
        out["id"] = int(pid)
        out["name"] = spec.get("name", pid)
        if out.get("radial") is not None and not spec.get("radial"):
            out.pop("radial", None)
    return out


def parse_payload(text: str, avatar_id: str = "") -> dict:
    result = actionspec.parse_reply(text or "")
    actions = []
    error = ""
    for act in result.get("actions") or []:
        name = act.get("name", "")
        args = dict(act.get("args") or {})
        if name == "pose":
            args = _resolve_pose_args(args, avatar_id)
            if args.get("error"):
                error = str(args["error"])
                break
        elif name == "stand":
            args = {"id": poses.stand_id(avatar_id)}
        actions.append({"name": name, "args": args})
    return {
        "text": result.get("text", ""),
        "actions": actions if not error else [],
        "unknown": list(result.get("unknown") or []),
        "error": error,
    }


def sequence_payload(text: str, avatar_id: str = "") -> dict:
    """有序条目：块间文本 → message，块内动作 → actions。"""
    result = actionspec.parse_sequence(text or "")
    items = []
    for item in result.get("items") or []:
        if item.get("kind") == "message":
            items.append({"kind": "message", "text": item.get("text", "")})
            continue
        actions = []
        for act in item.get("actions") or []:
            name = act.get("name", "")
            args = dict(act.get("args") or {})
            if name == "pose":
                args = _resolve_pose_args(args, avatar_id)
                if args.get("error"):
                    return {"items": [], "unknown": result.get("unknown") or [],
                            "error": str(args["error"])}
            elif name == "stand":
                args = {"id": poses.stand_id(avatar_id)}
            actions.append({"name": name, "args": args})
        items.append({"kind": "actions", "actions": actions})
    return {"items": items, "unknown": result.get("unknown") or [], "error": ""}


class _Handler(BaseHTTPRequestHandler):
    server_version = "vrchat-service/1.0"
    # 默认是 HTTP/1.0（每次响应就关连接），kubectl port-forward 会因此反复报
    # "broken pipe" 并断开；HTTP/1.1 + 正确的 Content-Length 可以保持连接。
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # noqa: A003
        return

    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/health":
            self._send(200, {"ok": True, "version": config.SERVICE_VERSION})
            return
        if url.path == "/shot/check":
            data = _shot.get("bytes") or b""
            self._send(200, {
                "ok": len(data) > 0,
                "bytes": len(data),
                "ctype": _shot.get("ctype") or "",
                "age": round(time.time() - float(_shot.get("at") or 0), 2),
            })
            return
        if url.path == "/shot/latest.png":
            data = _shot.get("bytes") or b""
            if not data:
                self._send(404, {"error": "no_shot_yet"})
                return
            self.send_response(200)
            self.send_header("Content-Type", _shot.get("ctype") or "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Shot-Age", f"{time.time() - _shot.get('at', 0):.1f}")
            self.end_headers()
            self.wfile.write(data)
            return
        if url.path == "/replies":
            q = parse_qs(url.query)
            after = int((q.get("after") or ["0"])[0] or 0) if "after" in q else None
            self._send(200, {"replies": channel.drain_replies(after)})
            return
        if url.path == "/config":
            self._send(200, channel.default_identity())
            return
        if url.path == "/poses":
            avatar_id = (parse_qs(url.query).get("avatar_id") or [""])[0]
            items = []
            for pid, spec in sorted(poses.poses(avatar_id).items(), key=lambda kv: int(kv[0])):
                items.append({
                    "id": int(pid),
                    "name": spec.get("name", ""),
                    "keywords": spec.get("keywords") or [],
                    "radial": bool(spec.get("radial")),
                })
            self._send(200, {
                "poses": items,
                "stand_id": poses.stand_id(avatar_id),
                "sit_id": poses.sit_id(avatar_id),
            })
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self):  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/shot":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length) if length else b""
            except (ValueError, OSError):
                self._send(400, {"error": "bad_body"})
                return
            if not data:
                self._send(400, {"error": "empty_body"})
                return
            _shot["bytes"] = data
            _shot["at"] = time.time()
            _shot["ctype"] = (self.headers.get("Content-Type") or "image/png").split(";")[0].strip() or "image/png"
            self._send(200, {"ok": True, "bytes": len(data), "ctype": _shot["ctype"]})
            return

        if url.path == "/submit":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send(400, {"error": "bad_json"})
                return
            text = str(payload.get("text") or "").strip()
            if not text:
                self._send(400, {"error": "empty_text"})
                return
            result = channel.submit(
                text,
                session_mode=str(payload.get("session_mode") or ""),
                user_id=str(payload.get("user_id") or ""),
                agent_id=str(payload.get("agent_id") or ""),
                session_id=str(payload.get("session_id") or ""),
                images=[str(x) for x in (payload.get("images") or [])],
                client_message_id=str(payload.get("client_message_id") or ""),
                scheduler_target=str(payload.get("scheduler_target") or ""),
            )
            self._send(200 if result.get("ok") else 502, result)
            return

        if url.path == "/sequence":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send(400, {"error": "bad_json"})
                return
            self._send(200, sequence_payload(str(payload.get("text") or ""),
                                             str(payload.get("avatar_id") or "")))
            return

        if url.path != "/parse":
            self._send(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send(400, {"error": "bad_json"})
            return
        text = str(payload.get("text") or "")
        avatar_id = str(payload.get("avatar_id") or "")
        try:
            self._send(200, parse_payload(text, avatar_id))
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": f"internal: {exc}"})


def serve_http(address: str = "0.0.0.0:5301") -> ThreadingHTTPServer:
    host, _, port_s = address.rpartition(":")
    server = ThreadingHTTPServer((host or "0.0.0.0", int(port_s or 5301)), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    channel.start_subscriber()
    return server


if __name__ == "__main__":
    srv = serve_http(config.HTTP_LISTEN)
    print(f"vrchat-service http listening on {config.HTTP_LISTEN}", flush=True)
    threading.Event().wait()
