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
    chatbox: object | None = None
    replies: object | None = None
    owner_frames: object | None = None
    owner_chat: object | None = None
    actions: object | None = None
    invites: object | None = None
    avatar: object | None = None
    vision_worker: object | None = None
    autopilot: object | None = None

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
        """读速度与角速度，用来判断“真的在动”还是场景噪声。

        读不到（OSCQuery 没有 avatar 节点 / 桌面模式）返回 (None, None)，
        由 FlowProvider 退化为纯画面运动判断（不能当成 0 速度而永久关掉 TTC）。
        """
        port = cfg.osc.query_port or 0
        speed = osc.read_param("VelocityMagnitude", port=port) if port else None
        angular = osc.read_param("AngularY", port=port) if port else None
        if speed is None and angular is None:
            return (None, None)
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


def _log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _build_chatbox(cfg, config_path: str, log, actions=None):
    """宿主侧 chatbox 出口 + 集群回复拉取。返回 (chatbox, puller)。"""
    from pilot.chatbox import ChatboxSink
    from pilot.replies import RepliesPuller

    c = cfg.chatbox
    sink = ChatboxSink(
        host=cfg.osc.host, port=cfg.osc.port,
        max_chars=c.max_chars, min_interval=c.min_interval, merge_lines=c.merge_lines,
        typing=c.typing, typing_max_ms=c.typing_max_ms, notify=c.notify, queue_max=c.queue_max,
    )
    sink.start()
    log(f"chatbox → {cfg.osc.host}:{cfg.osc.port}（{c.max_chars} 字/条，"
        f"间隔 {c.min_interval}s）")

    if not c.pull_enabled:
        return sink, None

    cursor_path = c.cursor_path
    if not cursor_path:
        from pathlib import Path as _Path

        cursor_path = str(_Path(config_path).parent / ".pilot-chatbox-cursor.json")

    puller = RepliesPuller(
        base=cfg.channel.base, sink=sink, path=c.replies_path, interval=c.poll_interval,
        types=c.types, strip_blocks=c.strip_blocks, send_backlog=c.send_backlog,
        cursor_path=cursor_path, timeout=c.timeout, max_batch=c.max_batch,
        on_segments=actions.submit if actions is not None else None,
        log=log,
    )
    puller.start()
    log(f"拉取 {cfg.channel.base}{c.replies_path}（每 {c.poll_interval}s，"
        f"游标 {puller.cursor}）")
    return sink, puller


def _build_owner_chat(cfg, log):
    """主人那只实例（无 OSC）的输入框 OCR → /submit。返回 (frames, poller)。"""
    from pilot import win32
    from pilot.owner_chat import OwnerChatPoller

    def _resolve() -> int:
        return win32.resolve_owner_pid(cfg.chat_input.pid, cfg.osc.port, cfg.osc.owner_port)[0]

    pid, reason = win32.resolve_owner_pid(cfg.chat_input.pid, cfg.osc.port, cfg.osc.owner_port)
    frames = FrameSource(cfg, pid=pid, allow_resize=False, auto_detect=False,
                         pid_resolver=_resolve, name="owner")
    frames.start()
    poller = OwnerChatPoller(
        frames=frames, base=cfg.channel.base,
        submit_path=cfg.chat_input.submit_path,
        interval=cfg.chat_input.poll_interval,
        stable_seconds=cfg.chat_input.stable_seconds,
        min_chars=cfg.chat_input.min_chars,
        dedupe_history=cfg.chat_input.dedupe_history,
        submit_enabled=cfg.chat_input.submit_enabled,
        timeout=cfg.chat_input.timeout,
        bind_reason=reason,
        log=log,
    )
    poller.start()
    if pid:
        log(f"主人输入框：pid={pid}（{reason}），每 {cfg.chat_input.poll_interval}s OCR，"
            f"停顿 {cfg.chat_input.stable_seconds}s 提交")
    else:
        log(f"主人输入框：暂未绑定（{reason}），每 3s 重试；主人那只起来后会自动接上")
    return frames, poller


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="vrc-pilot（Windows 执行端）")
    parser.add_argument("--config", default="pilot.json")
    parser.add_argument("--host", default=None, help="HTTP 监听地址（跨机时用 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="HTTP 端口，默认 5401")
    parser.add_argument("--pid", type=int, default=None, help="VRChat 进程号（0=按 OSC 端口自动识别）")
    parser.add_argument("--no-push", action="store_true", help="不向渠道服务推帧")
    parser.add_argument("--no-chatbox", action="store_true",
                        help="不启动 chatbox 出口与回复拉取（离线调试用）")
    parser.add_argument("--owner-chat", action="store_true",
                        help="启动主人输入框 OCR → /submit（另一只无 OSC 的实例）")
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
    if args.owner_chat:
        cfg.chat_input.enabled = True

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

    # 动作执行器（⟦vrc:…⟧ → PoseSink / GlassVR）
    actions = None
    if cfg.actions.enabled and poses is not None:
        from pilot.actions import ActionRunner
        from pilot import kimodo_gen

        kg = None
        km = getattr(cfg, "kimodo", None)
        if km is not None and getattr(km, "enabled", False):
            kg = kimodo_gen.KimodoGenerator(
                python=getattr(km, "python", ""),
                workdir=getattr(km, "workdir", ""),
                out_dir=getattr(km, "out_dir", ""),
                hf_home=getattr(km, "hf_home", ""),
                text_encoders=getattr(km, "text_encoders", ""),
                motions_dir=getattr(km, "motions_dir", "") or None,
                on_log=_log,
            )
            kg._on_ready = lambda job: actions.on_kimodo_ready(job) if actions else None
            if kg.start():
                _log("Kimodo 生成器：已启动（生产者线程）")
            else:
                _log(f"Kimodo 生成器：不可用（{kg.last_error}）")

        actions = ActionRunner(poses=poses, controllers=controllers,
                               head_seconds=cfg.actions.head_seconds,
                               default_posture=cfg.actions.default_posture,
                               scale=cfg.actions.scale,
                               transition_seconds=cfg.actions.transition_seconds,
                               walk_enabled=cfg.actions.walk_enabled,
                               walk_cycle_hz=cfg.actions.walk_cycle_hz,
                               walk_stride=cfg.actions.walk_stride,
                               walk_speed=cfg.actions.walk_speed,
                               osc_host=cfg.osc.host, osc_port=cfg.osc.port,
                               kimodo=kg,
                               on_log=_log)
        actions.start()
        if kg is not None:
            kg._on_ready = actions.on_kimodo_ready
        # 启动就把默认姿态摆上（PoseSink 默认只喂 3 个 tracker，胸/膝/肘会缺数据 → 姿态歪）
        boot = actions.apply_posture(cfg.actions.default_posture)
        if boot.get("ok"):
            _log(f"动作执行器：就绪（{len(actions.states)} 个姿态，"
                 f"{len(actions.status()['motion_rules'])} 个动作文件）"
                 f"，已摆好默认姿态 {cfg.actions.default_posture}")
        else:
            _log(f"动作执行器：就绪，但默认姿态 '{cfg.actions.default_posture}' 摆不上（{boot.get('error')}）")
    elif cfg.actions.enabled:
        _log("动作执行器：未启动（PoseSink 关闭，见 glassvr.enabled）")

    # chatbox 出口（宿主侧唯一 OSC 发送方）+ 集群回复拉取
    chatbox = None
    puller = None
    if cfg.chatbox.enabled and not args.no_chatbox and not args.print_perception:
        try:
            chatbox, puller = _build_chatbox(cfg, args.config, _log, actions)
        except Exception as exc:  # noqa: BLE001 —— chatbox 挂了不该拖垮抓帧/OSC
            print(f"chatbox 启动失败（其余功能照常）: {exc}", flush=True)

    # 主人输入框（另一只实例，无 OSC）→ /submit
    owner_frames = None
    owner_poller = None
    if cfg.chat_input.enabled and not args.print_perception:
        try:
            owner_frames, owner_poller = _build_owner_chat(cfg, _log)
        except Exception as exc:  # noqa: BLE001 —— 主人那路挂了不该拖垮 AI 那路
            print(f"主人输入框启动失败（其余功能照常）: {exc}", flush=True)

    # 窗口丢了就按 OSC 端口重新认一次 AI 那只（VRChat 重启后 pid 会变）
    # 身高保持（VRChat 每次启动会回到模型原生高度；AI 侧自动启动 VR 没人能拉滑杆）
    avatar = None
    if cfg.avatar.height > 0 and not args.print_perception:
        try:
            from pilot.avatar import AvatarHeightKeeper

            avatar = AvatarHeightKeeper(target=cfg.avatar.height,
                                        osc_host=cfg.osc.host, osc_port=cfg.osc.port,
                                        interval=cfg.avatar.interval,
                                        tolerance=cfg.avatar.tolerance,
                                        on_log=_log)
            avatar.start()
            _log(f"身高保持：目标 {cfg.avatar.height:.2f}m，每 {cfg.avatar.interval}s 校验一次")
        except Exception as exc:  # noqa: BLE001
            print(f"身高保持启动失败（其余功能照常）: {exc}", flush=True)

    # 邀请自动同意（VR 里不方便开菜单）
    invites = None
    if cfg.invites.enabled and not args.print_perception:
        try:
            from pilot.vrcapi import InvitePoller, Transport, load_credentials

            creds = load_credentials(cfg.invites.secret_path or ".vrc_secret.json")
            if not creds:
                _log("邀请同意：未启用（缺少 VRC_API_USER / VRC_API_PASS，"
                     "或 .vrc_secret.json 不存在）")
            else:
                kinds = ("invite", "requestInvite")
                if cfg.invites.accept_friend_request:
                    kinds = kinds + ("friendRequest",)
                from pilot import owner as owner_mod

                _owner_port = cfg.invites.owner_port or cfg.osc.owner_port

                def _owner_account():
                    return owner_mod.owner_account(_owner_port)

                def _current_instance():
                    try:
                        _pid = win32.find_osc_owner_pid(cfg.osc.port)
                        return owner_mod.location_for_pid(_pid)
                    except Exception:  # noqa: BLE001
                        return ""

                invites = InvitePoller(accept_kinds=kinds, interval=cfg.invites.interval,
                                       transport=Transport(
                                           cookie_path=cfg.invites.session_path or
                                           ".vrc_session.json"),
                                       instance_provider=_current_instance,
                                       owner_resolver=_owner_account,
                                       owner_only=cfg.invites.owner_only,
                                       on_log=_log)
                if invites.start(creds):
                    _log(f"邀请同意：已登录 {invites.user.get('displayName', '?')}，"
                         f"每 {cfg.invites.interval}s 轮询，同意 {', '.join(kinds)}")
                elif invites.last_error == "need_2fa_code":
                    _log("邀请同意：需要 2FA 动态码 —— POST /invites/login "
                         '{"code":"123456"} 用验证器里的 6 位码登录一次（之后 session 会缓存）')
                else:
                    _log(f"邀请同意：登录失败（{invites.last_error}）")
                    invites = None
        except Exception as exc:  # noqa: BLE001
            print(f"邀请同意启动失败（其余功能照常）: {exc}", flush=True)

    frames = FrameSource(cfg, pid_resolver=lambda: win32.find_osc_owner_pid(cfg.osc.port))
    ctx = Context(cfg=cfg, frames=frames, aggregator=aggregator, vision_error=vision_error,
                  poses=poses, controllers=controllers, chatbox=chatbox, replies=puller,
                  owner_frames=owner_frames, owner_chat=owner_poller, actions=actions,
                  invites=invites, avatar=avatar)
    frames.start()

    # P5：视觉后台循环（与抓帧/推送解耦；/vision 直接读缓存）
    if aggregator is not None and not args.print_perception:
        from pilot.vision_worker import VisionWorker

        ctx.vision_worker = VisionWorker(frames, aggregator, fps=cfg.vision.fps, on_log=_log)
        ctx.vision_worker.start()
        _log(f"视觉循环：后台 {cfg.vision.fps:.0f} fps（抓帧/推送解耦）")

    # P3：保守闭环（默认关；POST /autopilot 才真正发轴）
    if not args.print_perception:
        from pilot.autopilot import Autopilot

        def _perception_provider():
            return ctx.vision_worker.latest() if ctx.vision_worker is not None else None

        ctx.autopilot = Autopilot(cfg=cfg.autopilot,
                                  perception_provider=_perception_provider,
                                  osc_host=cfg.osc.host, osc_port=cfg.osc.port,
                                  on_move=(actions.set_walking if actions is not None else None),
                                  on_log=_log)
        ctx.autopilot.start()
        _log(f"自动行走：{'ON' if cfg.autopilot.enabled else 'OFF（默认关闭）'} "
             f"ttc_stop={cfg.autopilot.ttc_stop} lateral_turn={cfg.autopilot.lateral_turn} "
             f"free_forward={cfg.autopilot.free_forward}")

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
        if ctx.autopilot is not None:
            ctx.autopilot.stop()
        if ctx.vision_worker is not None:
            ctx.vision_worker.stop()
        frames.stop()
        if owner_poller is not None:
            owner_poller.stop()
        if owner_frames is not None:
            owner_frames.stop()
        if actions is not None:
            actions.stop()
        if invites is not None:
            invites.stop()
        if avatar is not None:
            avatar.stop()
        if puller is not None:
            puller.stop()
        if chatbox is not None:
            chatbox.stop()
        if poses is not None:
            poses.stop()
        if controllers is not None:
            controllers.stop()


if __name__ == "__main__":
    sys.exit(main())
