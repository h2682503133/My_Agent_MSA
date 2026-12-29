"""本地 HTTP 接口（形态 A 走 127.0.0.1；跨机时改 host + token 即可）。

路由：
    GET  /health          健康 + 抓帧状态 + vision 状态
    GET  /capture         最新一帧（JPEG）
    GET  /chat            读聊天输入框（OCR；默认主人那只，?source=ai 可切）
    GET  /owner-chat      主人输入框的轮询状态（pid / 上次读到 / 已提交数）
    POST /owner-chat      手动跑一轮 OCR → /submit（调试用）
    GET  /chatbox         chatbox 队列状态 + 集群回复拉取状态
    GET  /actions         ⟦vrc:…⟧ 动作执行器状态（队列 / 当前姿态 / 规则表）
    POST /actions/run     {"action": "挥手", "degrees": 90} 手动执行一个动作
    POST /chatbox         {"text": "...", "immediate": true, "notify": false, "typing_ms": 0}
    POST /osc             发一个 OSC 动作 {"addr": "...", "args": [...]}
    GET  /vision          当前 Perception
    POST /vision/step     手动推一次（调试用，body 为空即可）
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, osc


class PilotServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, ctx):
        super().__init__(addr, handler)
        self.ctx = ctx
        self._vision_lock = threading.Lock()

    def handle_error(self, request, client_address) -> None:
        """客户端提前断开是常态（面板轮询、curl、浏览器关页），不该刷整段 traceback。"""
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)

    def run_vision(self, force: bool = False) -> dict:
        """对最新帧跑一次感知。

        有后台 VisionWorker 时：/vision 读缓存，只有 /vision/step 才强制重算；
        没有 worker（旧路径/测试）时保持原来的按需计算。
        """
        worker = getattr(self.ctx, "vision_worker", None)
        if worker is not None:
            if force:
                result = worker.step(force=True)
                if result is None:
                    return {"enabled": True, "error": worker.last_error or "no_frame"}
                return result
            return worker.latest()
        with self._vision_lock:
            source = self.ctx.frames
            aggregator = self.ctx.aggregator
            if aggregator is None:
                return {"enabled": False, "error": self.ctx.vision_error}
            frame, _ts = source.latest()
            if frame is None:
                return {"enabled": True, "error": "no_frame"}
            perception = aggregator.step(frame)
            return perception.as_dict()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "vrc-pilot"

    # ── 工具 ─────────────────────────────────────────────────

    @property
    def ctx(self):
        return self.server.ctx  # type: ignore[attr-defined]

    def _authorized(self) -> bool:
        token = self.ctx.cfg.http.token
        if not token:
            return True
        return self.headers.get("X-Pilot-Token", "") == token

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _binary(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- 视觉测距辅助 ----
    def _camera(self, frame):
        """按当前 HMD 姿态与画面尺寸构造测距相机；没有姿态时返回 None。"""
        from .vision.measure import Camera

        poses = getattr(self.ctx, "poses", None)
        hmd = getattr(poses, "hmd", None) if poses is not None else None
        if hmd is None:
            return None
        h, w = frame.shape[:2]
        return Camera(
            width=int(w),
            height=int(h),
            vfov_deg=float(self.ctx.cfg.vision.vfov_deg),
            pos=(float(hmd.pos[0]), float(hmd.pos[1]), float(hmd.pos[2])),
            yaw_deg=float(hmd.yaw),
            pitch_deg=float(hmd.pitch),
            roll_deg=float(getattr(hmd, "roll", 0.0)),
        )

    def _camera_info(self, cam) -> dict:
        return {
            "width": cam.width,
            "height": cam.height,
            "vfov_deg": cam.vfov_deg,
            "focal_px": round(cam.focal, 1),
            "pos": [round(v, 3) for v in cam.pos],
            "yaw": round(cam.yaw_deg, 1),
            "pitch": round(cam.pitch_deg, 1),
        }

    def _query_payload(self) -> dict:
        """把 GET 的 query string 转成 dict（数字自动转 float）。"""
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(self.path).query)
        out: dict = {}
        for k, vals in qs.items():
            if not vals:
                continue
            raw = vals[0]
            try:
                out[k] = float(raw) if ("." in raw or raw.lstrip("-").isdigit()) else raw
            except ValueError:
                out[k] = raw
        return out

    def _look_measure(self, payload: dict) -> None:
        try:
            from .vision.measure import pixel_to_ground

            u = float(payload.get("u"))
            v = float(payload.get("v"))
            frame, ts = self.ctx.frames.latest()
            if frame is None:
                self._json(503, {"ok": False, "error": "no_frame"})
                return
            cam = self._camera(frame)
            if cam is None:
                self._json(503, {"ok": False, "error": "no_hmd_pose"})
                return
            if not (0 <= u < cam.width and 0 <= v < cam.height):
                self._json(400, {
                    "ok": False, "error": "pixel_out_of_bounds",
                    "frame": [cam.width, cam.height], "pixel": [u, v],
                })
                return
            res = pixel_to_ground(cam, u, v)
            if res is None:
                self._json(422, {
                    "ok": False, "error": "no_ground_intersection",
                    "hint": "射线朝上或与地面平行；请取目标脚底附近像素",
                })
                return
            out = {"ok": True, "ts": ts, "pixel": [u, v], "camera": self._camera_info(cam)}
            out.update(res)
            self._json(200, out)
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"ok": False, "error": str(exc)})

    def _look_calibrate(self, payload: dict) -> None:
        """用两次观察 + 已知位移反解焦距。mode=mirror 时目标位移是 2×。"""
        try:
            from .vision.calibrate import solve_focal

            u = float(payload.get("u"))
            v1 = float(payload.get("v1"))
            v2 = float(payload.get("v2"))
            delta = float(payload.get("delta_m") or 1.0)
            mode = str(payload.get("mode") or "plane")

            frame, ts = self.ctx.frames.latest()
            if frame is None:
                self._json(503, {"ok": False, "error": "no_frame"})
                return
            cam = self._camera(frame)
            if cam is None:
                self._json(503, {"ok": False, "error": "no_hmd_pose"})
                return

            effective = delta * (2.0 if mode == "mirror" else 1.0)
            res = solve_focal(cam, u, v1, v2, effective)
            out = {
                "ok": True,
                "ts": ts,
                "mode": mode,
                "delta_effective_m": effective,
                "assumed_vfov_deg": round(cam.vfov_deg, 2),
                "assumed_focal_px": round(cam.focal, 1),
            }
            out.update(res)
            self._json(200, out)
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"ok": False, "error": str(exc)})

    def _look_target(self, payload: dict) -> None:
        try:
            from .vision.detect import get_person_detector
            from .vision.measure import measure_bbox_bottom

            kind = str(payload.get("kind") or "person")
            frame, ts = self.ctx.frames.latest()
            if frame is None:
                self._json(503, {"ok": False, "error": "no_frame"})
                return
            cam = self._camera(frame)
            if cam is None:
                self._json(503, {"ok": False, "error": "no_hmd_pose"})
                return
            if kind != "person":
                self._json(400, {"ok": False, "error": f"unsupported_kind: {kind}"})
                return
            boxes = get_person_detector().detect(frame)
            if not boxes:
                self._json(404, {"ok": False, "error": "no_target"})
                return
            bbox = boxes[0]
            res = measure_bbox_bottom(cam, bbox)
            out = {"ok": True, "ts": ts, "kind": kind, "bbox": list(bbox),
                   "bboxes": [list(b) for b in boxes[:5]], "camera": self._camera_info(cam)}
            if res is None:
                out["measure"] = None
                out["hint"] = "目标底部射线没有落到地面（可能悬空或在画面中线以上）"
            else:
                out["measure"] = res
            self._json(200, out)
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"ok": False, "error": str(exc)})

    def log_message(self, fmt, *args):  # 静默：避免每帧刷日志
        return

    # ── 路由 ─────────────────────────────────────────────────

    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return

        path = self.path.split("?")[0]

        if path == "/health":
            ctx = self.ctx
            self._json(200, {
                "ok": True,
                "version": __version__,
                "capture": ctx.frames.status(),
                "vision": {
                    "available": ctx.aggregator is not None,
                    "error": ctx.vision_error,
                    **({} if ctx.aggregator is None else ctx.aggregator.status()),
                    **({} if getattr(ctx, "vision_worker", None) is None
                       else {"worker": ctx.vision_worker.status()}),
                },
                "autopilot": (None if getattr(ctx, "autopilot", None) is None
                              else ctx.autopilot.status()),
            })
            return

        if path == "/look/measure":
            return self._look_measure(self._query_payload())
        if path == "/look/target":
            return self._look_target(self._query_payload())

        if path == "/capture":
            query = self._query_payload()
            owner = getattr(self.ctx, "owner_frames", None)
            src = str(query.get("source") or "ai")
            frames = owner if (src == "owner" and owner is not None) else self.ctx.frames
            jpeg = frames.jpeg()
            if not jpeg:
                self._json(503, {"ok": False, "error": "no_frame",
                                 "source": src, "pid": frames.pid})
                return
            self._binary(200, jpeg, "image/jpeg")
            return

        if path == "/chat":
            from . import chat as chat_mod

            query = self._query_payload()
            owner = getattr(self.ctx, "owner_frames", None)
            wanted = str(query.get("source") or "")
            if not wanted:
                # 有主人那只就默认读它（文字识别走主人窗口，和截图不覆盖）
                wanted = "owner" if owner is not None else "ai"
            frames = owner if (wanted == "owner" and owner is not None) else self.ctx.frames
            frame, ts = frames.latest()
            if frame is None:
                self._json(503, {"ok": False, "error": "no_frame",
                                 "source": wanted, "pid": frames.pid})
                return
            result = chat_mod.read_chat(frame)
            result["ts"] = ts
            result["source"] = wanted
            result["pid"] = frames.pid
            self._json(200, {"ok": True, **result})
            return

        if path == "/owner-chat":
            poller = getattr(self.ctx, "owner_chat", None)
            if poller is None:
                self._json(503, {
                    "ok": False, "error": "owner_chat_disabled",
                    "hint": "pilot.json 的 chat_input.enabled=true，或启动时加 --owner-chat",
                })
                return
            self._json(200, {"ok": True, **poller.status()})
            return

        if path == "/pose":
            sink = getattr(self.ctx, "poses", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "pose_sink_disabled"})
                return
            self._json(200, {"ok": True, **sink.status()})
            return

        if path == "/controller":
            sink = getattr(self.ctx, "controllers", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "controller_disabled"})
                return
            self._json(200, {"ok": True, **sink.status()})
            return

        if path == "/chatbox":
            sink = getattr(self.ctx, "chatbox", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "chatbox_disabled",
                                 "hint": "pilot.json 的 chatbox.enabled=true 且未被 --no-chatbox 关闭"})
                return
            puller = getattr(self.ctx, "replies", None)
            self._json(200, {
                "ok": True,
                "chatbox": sink.status(),
                "replies": puller.status() if puller is not None else {"enabled": False},
            })
            return

        if path == "/avatar":
            keeper = getattr(self.ctx, "avatar", None)
            q = self._query_payload()
            port = int(q.get("query_port") or 0) or (keeper.query_port if keeper else 0)
            info = {"ok": True, "keeper": keeper.status() if keeper else None}
            if port:
                info["name"] = osc.read_node("/avatar/name", port=port)
                info["eyeheight"] = osc.read_node("/avatar/eyeheight", port=port)
            self._json(200, info)
            return

        if path == "/avatar/height":
            # 只读：当前身高（写请用 POST）
            keeper = getattr(self.ctx, "avatar", None)
            port = int(self._query_payload().get("query_port") or 0) or (
                keeper.query_port if keeper else 0)
            current = osc.read_node("/avatar/eyeheight", port=port) if port else None
            self._json(200, {"ok": True, "eyeheight": current, "query_port": port})
            return

        if path == "/invites":
            poller = getattr(self.ctx, "invites", None)
            if poller is None:
                self._json(503, {"ok": False, "error": "invites_disabled",
                                 "hint": "pilot.json 的 invites.enabled=true 且配好 "
                                         "VRC_API_USER / VRC_API_PASS（+ TOTP）"})
                return
            self._json(200, {"ok": True, **poller.status()})
            return

        if path == "/actions":
            runner = getattr(self.ctx, "actions", None)
            if runner is None:
                self._json(503, {"ok": False, "error": "actions_disabled",
                                 "hint": "需要 glassvr.enabled=true 且 actions.enabled=true"})
                return
            self._json(200, {"ok": True, **runner.status()})
            return

        if path == "/vision":
            # 有后台 VisionWorker 时读缓存（不重复跑 cv2）；没有时按需计算
            self._json(200, {"ok": True, "perception": self.server.run_vision()})  # type: ignore[attr-defined]
            return

        if path == "/autopilot":
            auto = getattr(self.ctx, "autopilot", None)
            if auto is None:
                self._json(503, {"ok": False, "error": "autopilot_disabled"})
                return
            self._json(200, {"ok": True, **auto.status()})
            return

        self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return

        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""

        if path == "/emote":
            # VRChat 自带 emote —— 降级通道，默认关闭（开着 FBT 时身体动画会被 tracker 覆盖）
            cfg = self.ctx.cfg.emote
            if not cfg.enabled:
                self._json(409, {
                    "ok": False,
                    "error": "emote_disabled",
                    "hint": "pilot.json 的 emote.enabled=false；FBT 开启时 emote 身体动画不可见",
                })
                return
            try:
                payload = json.loads(body or b"{}")
                emote_id = int(payload.get("id") or 0)
                osc.send(cfg.address, emote_id,
                         host=self.ctx.cfg.osc.host, port=self.ctx.cfg.osc.port)
                self._json(200, {"ok": True, "id": emote_id, "addr": cfg.address})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/chatbox":
            # 手动/外部触发的 chatbox 发送（宿主侧唯一出口）
            sink = getattr(self.ctx, "chatbox", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "chatbox_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": f"bad_json: {exc}"})
                return
            text = str(payload.get("text") or "")
            if not text.strip():
                self._json(400, {"ok": False, "error": "text_required"})
                return
            typing = payload.get("typing")
            typing_ms = payload.get("typing_ms")
            result = sink.send(
                text,
                immediate=bool(payload.get("immediate", True)),
                notify=None if payload.get("notify") is None else bool(payload.get("notify")),
                typing=None if typing is None else bool(typing),
                typing_ms=None if typing_ms is None else int(typing_ms),
                source=str(payload.get("source") or "http"),
            )
            self._json(200 if result.get("ok") else 429, result)
            return

        if path == "/owner-chat":
            # 手动跑一轮 OCR（调试：不等到轮询周期）
            poller = getattr(self.ctx, "owner_chat", None)
            if poller is None:
                self._json(503, {"ok": False, "error": "owner_chat_disabled"})
                return
            outcome = poller.poll_once()
            self._json(200, {"ok": True, "result": outcome, "status": poller.status()})
            return

        if path == "/avatar/height":
            # 手动设身高 {"m": 1.68}：会写 /avatar/eyeheight 并回读
            try:
                payload = json.loads(body or b"{}")
                meters = float(payload.get("m"))
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": f"bad_height: {exc}"})
                return
            if not (0.2 <= meters <= 5.0):
                self._json(400, {"ok": False, "error": "out_of_range(0.2..5.0)"})
                return
            osc.send("/avatar/eyeheight", meters,
                     host=self.ctx.cfg.osc.host, port=self.ctx.cfg.osc.port)
            time.sleep(0.3)
            keeper = getattr(self.ctx, "avatar", None)
            port = keeper.query_port if keeper else 0
            current = osc.read_node("/avatar/eyeheight", port=port) if port else None
            self._json(200, {"ok": True, "target": meters, "eyeheight": current,
                             "query_port": port})
            return

        if path == "/invites/login":
            # 用验证器 App 里的 30 秒动态码完成 2FA（拿到长期 session 后就不用再给）
            poller = getattr(self.ctx, "invites", None)
            if poller is None:
                self._json(503, {"ok": False, "error": "invites_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            ok = poller.submit_code(str(payload.get("code") or ""))
            self._json(200 if ok else 400,
                       {"ok": ok, "error": "" if ok else poller.last_error,
                        "status": poller.status()})
            return

        if path == "/invites/poll":
            # 手动跑一轮通知（调试：不等到 interval）
            poller = getattr(self.ctx, "invites", None)
            if poller is None:
                self._json(503, {"ok": False, "error": "invites_disabled"})
                return
            accepted = poller.poll_once()
            self._json(200, {"ok": True, "accepted": accepted, "status": poller.status()})
            return

        if path == "/actions/run":
            # 手动执行一个动作（调试：不经过 AI 回复）
            runner = getattr(self.ctx, "actions", None)
            if runner is None:
                self._json(503, {"ok": False, "error": "actions_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            action = str(payload.get("action") or "").strip()
            if not action:
                self._json(400, {"ok": False, "error": "action_required"})
                return
            result = runner.run_now(action, float(payload.get("degrees") or 0.0))
            self._json(200 if result.get("ok") else 400, result)
            return

        if path == "/look/measure":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            return self._look_measure(payload)

        if path == "/look/calibrate":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            return self._look_calibrate(payload)

        if path == "/look/target":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            return self._look_target(payload)

        if path == "/osc":
            try:
                payload = json.loads(body or b"{}")
                addr = str(payload.get("addr") or "").strip()
                if not addr.startswith("/"):
                    raise ValueError("addr 必须以 / 开头")
                args = payload.get("args") or []
                osc.send(addr, *args,
                         host=self.ctx.cfg.osc.host, port=self.ctx.cfg.osc.port)
                self._json(200, {"ok": True, "addr": addr, "args": args})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/axis":
            try:
                payload = json.loads(body or b"{}")
                axis = str(payload.get("axis") or "").strip().lstrip("/")
                if not axis:
                    raise ValueError("axis 必填（如 input/MoveForward）")
                value = float(payload.get("value", 1.0))
                seconds = float(payload.get("seconds", 0.1))
                addr = "/" + axis if not axis.startswith("/") else axis
                # 按住：本地 60Hz 连发，然后归零（HTTP 只来一次）
                elapsed = osc.hold(addr, value, max(0.02, min(5.0, seconds)),
                                   host=self.ctx.cfg.osc.host, port=self.ctx.cfg.osc.port)
                self._json(200, {"ok": True, "addr": addr, "value": value,
                                 "seconds": round(elapsed, 3)})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/controller/pose":
            sink = getattr(self.ctx, "controllers", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "controller_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
                st = sink.set_pose(hand=str(payload.get("hand") or "right"),
                                   pos=payload.get("pos"), yaw=payload.get("yaw"),
                                   pitch=payload.get("pitch"), roll=payload.get("roll"))
                self._json(200, {"ok": True, **st})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/controller/trigger":
            sink = getattr(self.ctx, "controllers", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "controller_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
                st = sink.set_trigger(str(payload.get("hand") or "right"), float(payload.get("value", 0.0)))
                self._json(200, {"ok": True, **st})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/controller/press":
            sink = getattr(self.ctx, "controllers", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "controller_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
                st = sink.press(str(payload.get("hand") or "right"),
                                str(payload.get("button") or "trigger_btn"),
                                float(payload.get("seconds") or 0.15))
                self._json(200, {"ok": True, **st})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/pose/trackers_enabled":
            sink = getattr(self.ctx, "poses", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "pose_sink_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
                st = sink.set_trackers_enabled(bool(payload.get("enabled", True)))
                self._json(200, {"ok": True, **st})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/pose/jitter":
            sink = getattr(self.ctx, "poses", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "pose_sink_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
                st = sink.set_jitter(float(payload.get("scale", 0.0)))
                self._json(200, {"ok": True, **st})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/pose/hmd":
            sink = getattr(self.ctx, "poses", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "pose_sink_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
                st = sink.set_hmd(pos=payload.get("pos"), yaw=payload.get("yaw"),
                                  pitch=payload.get("pitch"), roll=payload.get("roll"))
                self._json(200, {"ok": True, **st})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/pose/nudge":
            sink = getattr(self.ctx, "poses", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "pose_sink_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
                st = sink.nudge_hmd(yaw=payload.get("yaw", 0.0), pitch=payload.get("pitch", 0.0),
                                    roll=payload.get("roll", 0.0))
                self._json(200, {"ok": True, **st})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/pose/trackers":
            sink = getattr(self.ctx, "poses", None)
            if sink is None:
                self._json(503, {"ok": False, "error": "pose_sink_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
                raw = payload.get("positions") or {}
                rot = payload.get("rotations") or {}
                st = sink.set_trackers({int(k): tuple(v) for k, v in raw.items()},
                                       {int(k): tuple(v) for k, v in rot.items()})
                self._json(200, {"ok": True, **st})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/motion/play":
            try:
                payload = json.loads(body or b"{}")
                result = self.ctx.start_motion(
                    path=str(payload.get("file") or ""),
                    fps=float(payload.get("fps") or 60.0),
                    loop=bool(payload.get("loop", False)),
                    root_offset=payload.get("root_offset") or (0.0, 0.0, 0.0),
                )
                self._json(200, {"ok": True, **result})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": str(exc)})
            return

        if path == "/motion/stop":
            self.ctx.stop_motion()
            self._json(200, {"ok": True})
            return

        if path == "/vision/step":
            self._json(200, {"ok": True,
                             "perception": self.server.run_vision(force=True)})  # type: ignore[attr-defined]
            return

        if path == "/autopilot":
            auto = getattr(self.ctx, "autopilot", None)
            if auto is None:
                self._json(503, {"ok": False, "error": "autopilot_disabled"})
                return
            try:
                payload = json.loads(body or b"{}")
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"ok": False, "error": f"bad_json: {exc}"})
                return
            if "enabled" in payload:
                auto.set_enabled(bool(payload.get("enabled")))
            elif str(payload.get("action") or "") == "stop":
                auto.set_enabled(False)
            else:
                self._json(400, {"ok": False, "error": "need {\"enabled\":true|false}"})
                return
            self._json(200, {"ok": True, **auto.status()})
            return

        self._json(404, {"ok": False, "error": "not_found"})
