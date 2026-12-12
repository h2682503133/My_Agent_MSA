#!/usr/bin/env python
"""vrc-pilot 入口。

用法：
    python main.py --config pilot.json
    python main.py --config pilot.json --pid 77364 --port 5401
    python main.py --print-perception      # 只跑感知、打印指标，不起 HTTP（离线校准）
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, field

from pilot import config as pilot_config
from pilot import win32
from pilot.frames import FrameSource
from pilot.server import PilotServer, Handler


@dataclass
class Context:
    cfg: pilot_config.PilotConfig
    frames: FrameSource
    aggregator: object | None = None
    vision_error: str = ""
    _motion_thread: object | None = None
    _motion_stop: object | None = None
    motion_state: dict = field(default_factory=dict)
    poses: object | None = None
    controllers: object | None = None

    def start_motion(self, path: str, fps: float, loop: bool, root_offset) -> dict:
        """启动一段骨骼动画播放（后台线程，HTTP 立即返回）。"""
        import threading

        from pilot import motion as motion_mod

        if not path:
            raise ValueError("file 必填（.npz/.json）")
        motion = motion_mod.load_motion(path)
        self.stop_motion()

        stop_event = threading.Event()
        state = {"file": path, "frames": motion.frames, "fps": fps, "loop": loop,
                 "played": 0, "done": False, "error": ""}
        self.motion_state = state

        def runner() -> None:
            try:
                while not stop_event.is_set():
                    state["played"] = motion_mod.play(
                        motion, fps=fps, loop=False,
                        host=self.cfg.osc.host, port=self.cfg.osc.port,
                        root_offset=root_offset,
                    )
                    if not loop:
                        break
            except Exception as exc:  # noqa: BLE001
                state["error"] = str(exc)
            finally:
                state["done"] = True
                try:
                    motion_mod.stop(host=self.cfg.osc.host, port=self.cfg.osc.port)
                except Exception:
                    pass

        thread = threading.Thread(target=runner, name="motion", daemon=True)
        thread.start()
        self._motion_thread = thread
        self._motion_stop = stop_event
        return {"file": path, "frames": motion.frames, "fps": fps, "loop": loop}

    def stop_motion(self) -> None:
        stop = self._motion_stop
        if stop is not None:
            stop.set()
            self._motion_stop = None
        thread = self._motion_thread
        if thread is not None:
            thread.join(timeout=2.0)
            self._motion_thread = None


def _build_aggregator(cfg):
    try:
        from pilot.vision import build_aggregator
    except Exception as exc:  # noqa: BLE001  —— 没装 opencv 就降级
        return None, f"vision_unavailable: {exc}"

    from pilot import osc

    def probe():
        """读速度与角速度，用来判断“真的在动”还是场景噪声。"""
        port = cfg.osc.query_port or 0
        speed = osc.read_param("VelocityMagnitude", port=port) if port else None
        angular = osc.read_param("AngularY", port=port) if port else None
        return (float(speed or 0.0), float(angular or 0.0))

    try:
        return build_aggregator(cfg.vision, probe=probe), ""
    except Exception as exc:  # noqa: BLE001
        return None, f"vision_init_failed: {exc}"


def _print_loop(ctx: Context, seconds: float, interval: float) -> None:
    """离线校准：只打印感知指标，不发任何指令。"""
    end = time.time() + seconds
    while time.time() < end:
        frame, ts = ctx.frames.latest()
        if frame is None:
            time.sleep(0.2)
            print("no_frame (抓图还没起来)", flush=True)
            continue
        per = ctx.aggregator.step(frame)
        print(
            f"ts={per.ts:.2f} ttc={per.ttc} bias={per.lateral_bias:+.2f} "
            f"pitch={per.pitch_deg} free={per.free} "
            f"timings={ctx.aggregator.timings}",
            flush=True,
        )
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="vrc-pilot（Windows 执行端）")
    parser.add_argument("--config", default="pilot.json")
    parser.add_argument("--host", default=None, help="HTTP 监听地址（跨机时用 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="HTTP 端口，默认 5401")
    parser.add_argument("--pid", type=int, default=None, help="VRChat 进程号（0=按 OSC 端口自动识别）")
    parser.add_argument("--no-push", action="store_true", help="不向渠道服务推帧")
    parser.add_argument("--print-perception", action="store_true", help="只打印感知指标，不起 HTTP")
    parser.add_argument("--duration", type=float, default=10.0, help="--print-perception 的时长（秒）")
    parser.add_argument("--restore-window", action="store_true", help="按状态文件还原窗口尺寸后退出")
    parser.add_argument("--play-motion", default="", help="直接播放一段骨骼动画（.npz/.json）后退出")
    parser.add_argument("--motion-fps", type=float, default=60.0, help="动作播放帧率")
    parser.add_argument("--motion-loop", action="store_true", help="循环播放")
    args = parser.parse_args(argv)

    win32.ensure_dpi_aware()

    cfg = pilot_config.PilotConfig.load(args.config)
    if args.host:
        cfg.http.host = args.host
    if args.port:
        cfg.http.port = args.port
    if args.pid is not None:
        cfg.capture.pid = args.pid
    if args.no_push:
        cfg.channel.push_enabled = False

    # 状态文件：记录被自动改尺寸前的原始大小
    if not cfg.capture.resize_state:
        from pathlib import Path as _Path

        cfg.capture.resize_state = str(_Path(args.config).parent / ".pilot-resize.json")

    if args.restore_window:
        import json as _json
        from pathlib import Path as _Path2

        state_path = _Path2(cfg.capture.resize_state)
        if not state_path.is_file():
            print("没有可还原的尺寸记录", flush=True)
            return 1
        state = _json.loads(state_path.read_text(encoding="utf-8"))
        pid = int(state.get("pid") or 0) or win32.find_osc_owner_pid(cfg.osc.port)
        target = win32.pick_window(pid)
        if target is None:
            print(f"找不到窗口（pid={pid}）", flush=True)
            return 1
        ok = win32.resize_client(target.hwnd, int(state["width"]), int(state["height"]))
        print(f"还原为 {state['width']}x{state['height']}: {'ok' if ok else 'failed'}", flush=True)
        if ok:
            state_path.unlink(missing_ok=True)
        return 0 if ok else 1

    if args.play_motion:
        from pilot import motion as motion_mod

        m = motion_mod.load_motion(args.play_motion)
        print(f"播放 {args.play_motion}: {m.frames} 帧 @{args.motion_fps}fps "
              f"→ {cfg.osc.host}:{cfg.osc.port}", flush=True)
        played = motion_mod.play(m, fps=args.motion_fps, loop=args.motion_loop,
                                 host=cfg.osc.host, port=cfg.osc.port)
        motion_mod.stop(host=cfg.osc.host, port=cfg.osc.port)
        print(f"完成，共 {played} 帧", flush=True)
        return 0

    aggregator, vision_error = (None, "disabled") if not cfg.vision.enabled else _build_aggregator(cfg)

    if not cfg.osc.query_port:
        from pilot import osc as _osc
        from pilot import win32 as _win32

        _pid = cfg.capture.pid or _win32.find_osc_owner_pid(cfg.osc.port)
        _port = _osc.discover_query_port(_pid) if _pid else 0
        if _port:
            cfg.osc.query_port = _port
            print(f"OSCQuery 端口自动发现: {_port}", flush=True)

    # GlassVR 姿态输出（常驻 60Hz）
    poses = None
    if getattr(cfg, "glassvr", None) and cfg.glassvr.enabled:
        from pilot.pose_sink import PoseSink

        poses = PoseSink(host=cfg.glassvr.host, hmd_port=cfg.glassvr.hmd_port,
                         tracker_ports=cfg.glassvr.tracker_ports, rate_hz=cfg.glassvr.rate_hz)
        poses.start()

    controllers = None
    if getattr(cfg, "glassvr", None) and cfg.glassvr.enabled:
        from pilot.controller import ControllerSink

        controllers = ControllerSink(host=cfg.glassvr.host,
                                     right_port=getattr(cfg.glassvr, "right_port", 9001),
                                     left_port=getattr(cfg.glassvr, "left_port", 9002),
                                     rate_hz=cfg.glassvr.rate_hz,
                                     controller_type=getattr(cfg.glassvr, 'controller_type', 'touch'))
        controllers.start()

    frames = FrameSource(cfg)
    ctx = Context(cfg=cfg, frames=frames, aggregator=aggregator, vision_error=vision_error, poses=poses, controllers=controllers)
    frames.start()

    try:
        if args.print_perception:
            _print_loop(ctx, args.duration, 1.0 / max(1.0, cfg.vision.fps))
            return 0

        server = PilotServer(
            (cfg.http.host, cfg.http.port),
            Handler,
            ctx,
        )
        print(
            f"vrc-pilot {__import__('pilot').__version__} 监听 http://{cfg.http.host}:{cfg.http.port}"
            f"  pid={cfg.capture.pid or 'auto'}  push={'on' if cfg.channel.push_enabled else 'off'}"
            f"  vision={'on' if aggregator else 'off(' + vision_error + ')'}",
            flush=True,
        )
        server.serve_forever()
        return 0
    except KeyboardInterrupt:
        print("bye", flush=True)
        return 0
    finally:
        frames.stop()
        if poses is not None:
            poses.stop()
        if controllers is not None:
            controllers.stop()


if __name__ == "__main__":
    sys.exit(main())
