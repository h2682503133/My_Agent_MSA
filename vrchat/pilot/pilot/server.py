"""本地 HTTP 接口（形态 A 走 127.0.0.1；跨机时改 host + token 即可）。

路由：
    GET  /health          健康 + 抓帧状态 + vision 状态
    GET  /capture         最新一帧（JPEG）
    POST /osc             发一个 OSC 动作 {"addr": "...", "args": [...]}
    GET  /vision          当前 Perception
    POST /vision/step     手动推一次（调试用，body 为空即可）
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, osc


class PilotServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, ctx):
        super().__init__(addr, handler)
        self.ctx = ctx
        self._vision_lock = threading.Lock()

    def run_vision(self) -> dict:
        """对最新帧跑一次感知（互斥，避免并发抢 cv2 对象）。"""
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
                },
            })
            return

        if path == "/look/measure":
            return self._look_measure(self._query_payload())
        if path == "/look/target":
            return self._look_target(self._query_payload())

        if path == "/capture":
            jpeg = self.ctx.frames.latest_jpeg()
            if not jpeg:
                self._json(503, {"ok": False, "error": "no_frame"})
                return
            self._binary(200, jpeg, "image/jpeg")
            return

        if path == "/chat":
            from . import chat as chat_mod

            frame, ts = self.ctx.frames.latest()
            if frame is None:
                self._json(503, {"ok": False, "error": "no_frame"})
                return
            result = chat_mod.read_chat(frame)
            result["ts"] = ts
            self._json(200, {"ok": True, **result})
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

        if path == "/vision":
            self._json(200, {"ok": True, "perception": self.server.run_vision()})  # type: ignore[attr-defined]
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
            self._json(200, {"ok": True, "perception": self.server.run_vision()})  # type: ignore[attr-defined]
            return

        self._json(404, {"ok": False, "error": "not_found"})
