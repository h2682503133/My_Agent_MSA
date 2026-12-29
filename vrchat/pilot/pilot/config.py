"""配置加载：JSON 文件 + 命令行覆盖 + 环境变量覆盖。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class HttpConfig:
    host: str = "127.0.0.1"
    port: int = 5401
    token: str = ""


@dataclass
class CaptureConfig:
    pid: int = 0
    fps: float = 15.0
    push_every_n: int = 3
    jpeg_width: int = 1280
    jpeg_quality: int = 75
    push_width: int = 1280
    push_quality: int = 75
    resize_width: int = 0      # >0 时自动把窗口客户区改成这个尺寸（提速抓帧）
    resize_height: int = 0
    resize_restore: bool = True  # 退出（含 Ctrl+C）时还原原尺寸
    resize_state: str = ""      # 记录原始尺寸的 json 路径（退出被强杀时用它还原）


@dataclass
class OscConfig:
    host: str = "127.0.0.1"
    port: int = 9000            # AI 实例的 OSC 输入端口（双端口方案下改成 9010）
    query_host: str = "127.0.0.1"
    query_port: int = 0
    owner_port: int = 0         # 主人实例的 OSC 端口；>0 时按端口精确认主人（免排除法）


@dataclass
class ChannelConfig:
    base: str = "http://127.0.0.1:5301"
    push_enabled: bool = True


@dataclass
class VisionConfig:
    enabled: bool = True
    fps: float = 15.0
    width: int = 320
    height: int = 180
    vfov_deg: float = 60.0
    providers: dict[str, Any] = field(
        default_factory=lambda: {
            "flow": {"enabled": True},
            "horizon": {"enabled": True},
            "freespace": {"enabled": True},
        }
    )


@dataclass
class AutopilotConfig:
    """P3 保守视觉闭环。默认关闭，必须显式开启才会发 /input 轴。"""
    enabled: bool = False
    tick_hz: float = 10.0
    ttc_stop: float = 1.2           # TTC 小于它 → 停
    lateral_turn: float = 0.3       # |lateral_bias| 大于它 → 原地小转
    free_forward: float = 0.45      # free.center 大于等于它 → 前进（实测干净主世界通道约 0.5~0.6）
    forward_speed: float = 0.6      # /input/Vertical
    turn_speed: float = 0.5         # /input/LookHorizontal
    turn_sign: float = 1.0          # 正数 = 向右转（按真机方向可翻）
    stale_seconds: float = 0.8      # 感知超过这个时间没更新 → 停
    max_turn_seconds: float = 2.5   # 连续原地转向超过这个时长 → 停（防原地转圈）


@dataclass
class TrackingConfig:
    enabled: bool = False   # 只有显式开启才允许发 /tracking/trackers/*


@dataclass
class GlassVrConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    hmd_port: int = 9100
    tracker_ports: list[int] = field(default_factory=lambda: [9201, 9202, 9203])
    right_port: int = 9001
    left_port: int = 9002
    controller_type: str = "touch"
    rate_hz: float = 60.0


@dataclass
class ChatboxConfig:
    """VRChat chatbox 出口（宿主侧唯一的 OSC 发送方）+ 集群回复拉取。

    背景：P4 之后 admin-panel 的 OSC 实现已删；集群 vrchat-service 虽实现了 chatbox，
    但在 pod 内发往 127.0.0.1:9000 到不了宿主。因此由 pilot 承担发送。
    """
    enabled: bool = True
    max_chars: int = 144          # VRChat 单条上限
    min_interval: float = 1.5     # 两条之间最小间隔（秒），否则会被吞
    merge_lines: bool = True      # 合并相邻短行，减少发送条数
    typing: bool = True           # 先发 /chatbox/typing 再发正文
    typing_max_ms: int = 1200     # "正在输入"时长上限（按字数估算）
    notify: bool = False          # 默认不响通知音
    queue_max: int = 64
    strip_blocks: bool = True     # 剥掉 ⟦vrc:…⟧ 帧块（服务端 /replies 里没剥）
    # ── 拉取侧 ──
    pull_enabled: bool = True
    replies_path: str = "/replies"
    poll_interval: float = 2.0    # 服务端 deque(maxlen=200)，别调太大
    send_backlog: bool = False    # 首次启动是否把历史回复也发一遍
    types: list[str] = field(default_factory=lambda: ["assistant_message"])
    timeout: float = 3.0
    max_batch: int = 50
    cursor_path: str = ""         # 空 = 不持久化游标（重启会重播）


@dataclass
class ChatInputConfig:
    """主人输入框 OCR → /submit。

    主人那只实例**没有 OSC**（9000 被先生起的 AI 实例占住），所以只能按排除法认：
    所有 VRChat 窗口的 pid − AI pid。候选不唯一就返回 0，绝不猜。
    """
    enabled: bool = False         # 默认关：确认能认出主人那只之后再开
    pid: int = 0                  # 0 = 排除法自动识别
    poll_interval: float = 1.5
    stable_seconds: float = 3.0   # 文字不变这么久才算"说完了"（1.2s 太容易抢话）
    min_chars: int = 2
    dedupe_history: int = 5      # 已投递历史长度：命中历史就不再投
    submit_enabled: bool = True   # False = 只读不提交（调试 OCR 用）
    submit_path: str = "/submit"
    timeout: float = 8.0


@dataclass
class ActionsConfig:
    """⟦vrc:…⟧ 动作段的执行器（走 PoseSink / GlassVR，不走 VRChat OSC tracker）。"""
    enabled: bool = True
    head_seconds: float = 0.8        # 点头/摇头这类"做一下就回正"的保持时长
    default_posture: str = "stand"
    scale: float = 1.0               # 整体身高缩放：states.json 的坐标一律乘这个数
    transition_seconds: float = 0.35  # 姿态切换平滑过渡时长（0=瞬切）
    walk_enabled: bool = True         # 自动行走时是否播放程序化走路步态
    walk_cycle_hz: float = 1.4        # 走路循环频率（步/秒）
    walk_stride: float = 0.12         # 脚前后摆动幅度（米）
    walk_speed: float = 0.6           # 显式走路动作的 /input/Vertical 速度


@dataclass
class KimodoConfig:
    """Kimodo 在线动作生成（生产者线程）。

    路径留空则用 kimodo_gen.py 里的默认值（D:\\DuanKou\\tools\\kimodo\\...）。
    """
    enabled: bool = True
    python: str = ""
    workdir: str = ""
    out_dir: str = ""
    hf_home: str = ""
    text_encoders: str = ""
    motions_dir: str = ""


@dataclass
class InvitesConfig:
    """用 Web API 自动同意邀请（VR 模式下不方便开菜单）。

    凭据放在环境变量 VRC_API_USER / VRC_API_PASS / VRC_API_TOTP，
    或 `secret_path` 指向的本地 json（默认 `.vrc_secret.json`，已 gitignore）。
    """
    enabled: bool = False
    interval: float = 10.0
    accept_friend_request: bool = False   # 加好友默认交给人
    secret_path: str = ""
    session_path: str = ""                # 登录 session 缓存（默认 .vrc_session.json）
    owner_only: bool = True               # 只同意主人的 requestInvite（主人 id 自动识别）
    owner_port: int = 0                   # 主人那只 VRChat 的 OSC 端口；0=用 osc.owner_port


@dataclass
class AvatarConfig:
    """把身高锁成固定值（VRChat 每次启动会回到模型原生高度）。"""
    height: float = 0.0          # 目标身高（米）；0 = 不干预
    interval: float = 5.0
    tolerance: float = 0.02


@dataclass
class EmoteConfig:
    """VRChat 自带 emote（/avatar/parameters/VRCEmote）的降级通道。

    默认关闭：开着 FBT 时 emote 的身体动画会被 tracker 覆盖，基本看不见；
    只有关掉 tracker / 或将 tracker 静音时才作为兜底使用。
    """
    enabled: bool = False
    address: str = "/avatar/parameters/VRCEmote"


@dataclass
class PilotConfig:
    http: HttpConfig = field(default_factory=HttpConfig)
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    osc: OscConfig = field(default_factory=OscConfig)
    channel: ChannelConfig = field(default_factory=ChannelConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    autopilot: AutopilotConfig = field(default_factory=AutopilotConfig)
    tracking: TrackingConfig = field(default_factory=TrackingConfig)
    glassvr: GlassVrConfig = field(default_factory=GlassVrConfig)
    emote: EmoteConfig = field(default_factory=EmoteConfig)
    chatbox: ChatboxConfig = field(default_factory=ChatboxConfig)
    chat_input: ChatInputConfig = field(default_factory=ChatInputConfig)
    actions: ActionsConfig = field(default_factory=ActionsConfig)
    kimodo: KimodoConfig = field(default_factory=KimodoConfig)
    invites: InvitesConfig = field(default_factory=InvitesConfig)
    avatar: AvatarConfig = field(default_factory=AvatarConfig)

    @staticmethod
    def load(path: str | Path | None) -> "PilotConfig":
        cfg = PilotConfig()
        if path:
            p = Path(path).expanduser()
            if p.is_file():
                # utf-8-sig：容忍 Windows 编辑器（记事本 / PowerShell Set-Content）写出的 BOM，
                # 纯 utf-8 会因为 BOM 抛 "Unexpected UTF-8 BOM" 直接启动失败
                raw = json.loads(p.read_text(encoding="utf-8-sig"))
                cfg._apply(raw)
        cfg._apply_env()
        return cfg

    def _apply(self, raw: dict) -> None:
        if not isinstance(raw, dict):
            return
        h = raw.get("http") or {}
        self.http = HttpConfig(
            host=str(h.get("host", self.http.host)),
            port=int(h.get("port", self.http.port)),
            token=str(h.get("token", self.http.token)),
        )
        c = raw.get("capture") or {}
        self.capture = CaptureConfig(
            pid=int(c.get("pid", self.capture.pid) or 0),
            fps=float(c.get("fps", self.capture.fps)),
            push_every_n=max(1, int(c.get("push_every_n", self.capture.push_every_n))),
            jpeg_width=int(c.get("jpeg_width", self.capture.jpeg_width)),
            jpeg_quality=int(c.get("jpeg_quality", self.capture.jpeg_quality)),
            push_width=int(c.get("push_width", self.capture.push_width)),
            push_quality=int(c.get("push_quality", self.capture.push_quality)),
            resize_width=int(c.get("resize_width", self.capture.resize_width) or 0),
            resize_height=int(c.get("resize_height", self.capture.resize_height) or 0),
            resize_restore=bool(c.get("resize_restore", self.capture.resize_restore)),
            resize_state=str(c.get("resize_state", self.capture.resize_state) or ""),
        )
        o = raw.get("osc") or {}
        self.osc = OscConfig(
            host=str(o.get("host", self.osc.host)),
            port=int(o.get("port", self.osc.port)),
            query_host=str(o.get("query_host", self.osc.query_host)),
            query_port=int(o.get("query_port", self.osc.query_port)),
            owner_port=int(o.get("owner_port", self.osc.owner_port) or 0),
        )
        ch = raw.get("channel") or {}
        self.channel = ChannelConfig(
            base=str(ch.get("base", self.channel.base)).rstrip("/"),
            push_enabled=bool(ch.get("push_enabled", self.channel.push_enabled)),
        )
        g = raw.get("glassvr") or {}
        self.glassvr = GlassVrConfig(
            enabled=bool(g.get("enabled", self.glassvr.enabled)),
            host=str(g.get("host", self.glassvr.host)),
            hmd_port=int(g.get("hmd_port", self.glassvr.hmd_port)),
            tracker_ports=[int(x) for x in (g.get("tracker_ports") or self.glassvr.tracker_ports)],
            right_port=int(g.get("right_port", self.glassvr.right_port)),
            left_port=int(g.get("left_port", self.glassvr.left_port)),
            controller_type=str(g.get("controller_type", self.glassvr.controller_type)),
            rate_hz=float(g.get("rate_hz", self.glassvr.rate_hz)),
        )
        t = raw.get("tracking") or {}
        self.tracking = TrackingConfig(enabled=bool(t.get("enabled", self.tracking.enabled)))
        em = raw.get("emote") or {}
        self.emote = EmoteConfig(
            enabled=bool(em.get("enabled", self.emote.enabled)),
            address=str(em.get("address", self.emote.address)),
        )
        cb = raw.get("chatbox") or {}
        self.chatbox = ChatboxConfig(
            enabled=bool(cb.get("enabled", self.chatbox.enabled)),
            max_chars=int(cb.get("max_chars", self.chatbox.max_chars)),
            min_interval=float(cb.get("min_interval", self.chatbox.min_interval)),
            merge_lines=bool(cb.get("merge_lines", self.chatbox.merge_lines)),
            typing=bool(cb.get("typing", self.chatbox.typing)),
            typing_max_ms=int(cb.get("typing_max_ms", self.chatbox.typing_max_ms)),
            notify=bool(cb.get("notify", self.chatbox.notify)),
            queue_max=int(cb.get("queue_max", self.chatbox.queue_max)),
            strip_blocks=bool(cb.get("strip_blocks", self.chatbox.strip_blocks)),
            pull_enabled=bool(cb.get("pull_enabled", self.chatbox.pull_enabled)),
            replies_path=str(cb.get("replies_path", self.chatbox.replies_path)),
            poll_interval=float(cb.get("poll_interval", self.chatbox.poll_interval)),
            send_backlog=bool(cb.get("send_backlog", self.chatbox.send_backlog)),
            types=[str(x) for x in (cb.get("types") or self.chatbox.types)],
            timeout=float(cb.get("timeout", self.chatbox.timeout)),
            max_batch=int(cb.get("max_batch", self.chatbox.max_batch)),
            cursor_path=str(cb.get("cursor_path", self.chatbox.cursor_path) or ""),
        )
        ci = raw.get("chat_input") or {}
        self.chat_input = ChatInputConfig(
            enabled=bool(ci.get("enabled", self.chat_input.enabled)),
            pid=int(ci.get("pid", self.chat_input.pid) or 0),
            poll_interval=float(ci.get("poll_interval", self.chat_input.poll_interval)),
            stable_seconds=float(ci.get("stable_seconds", self.chat_input.stable_seconds)),
            min_chars=int(ci.get("min_chars", self.chat_input.min_chars)),
            dedupe_history=int(ci.get("dedupe_history", self.chat_input.dedupe_history)),
            submit_enabled=bool(ci.get("submit_enabled", self.chat_input.submit_enabled)),
            submit_path=str(ci.get("submit_path", self.chat_input.submit_path)),
            timeout=float(ci.get("timeout", self.chat_input.timeout)),
        )
        ac = raw.get("actions") or {}
        self.actions = ActionsConfig(
            enabled=bool(ac.get("enabled", self.actions.enabled)),
            head_seconds=float(ac.get("head_seconds", self.actions.head_seconds)),
            default_posture=str(ac.get("default_posture", self.actions.default_posture)),
            scale=float(ac.get("scale", self.actions.scale)),
            transition_seconds=float(ac.get("transition_seconds",
                                            self.actions.transition_seconds)),
            walk_enabled=bool(ac.get("walk_enabled", self.actions.walk_enabled)),
            walk_cycle_hz=float(ac.get("walk_cycle_hz", self.actions.walk_cycle_hz)),
            walk_stride=float(ac.get("walk_stride", self.actions.walk_stride)),
            walk_speed=float(ac.get("walk_speed", self.actions.walk_speed)),
        )
        km = raw.get("kimodo") or {}
        self.kimodo = KimodoConfig(
            enabled=bool(km.get("enabled", self.kimodo.enabled)),
            python=str(km.get("python", self.kimodo.python) or ""),
            workdir=str(km.get("workdir", self.kimodo.workdir) or ""),
            out_dir=str(km.get("out_dir", self.kimodo.out_dir) or ""),
            hf_home=str(km.get("hf_home", self.kimodo.hf_home) or ""),
            text_encoders=str(km.get("text_encoders", self.kimodo.text_encoders) or ""),
            motions_dir=str(km.get("motions_dir", self.kimodo.motions_dir) or ""),
        )
        iv = raw.get("invites") or {}
        self.invites = InvitesConfig(
            enabled=bool(iv.get("enabled", self.invites.enabled)),
            interval=float(iv.get("interval", self.invites.interval)),
            accept_friend_request=bool(iv.get("accept_friend_request",
                                             self.invites.accept_friend_request)),
            secret_path=str(iv.get("secret_path", self.invites.secret_path) or ""),
            session_path=str(iv.get("session_path", self.invites.session_path) or ""),
            owner_only=bool(iv.get("owner_only", self.invites.owner_only)),
            owner_port=int(iv.get("owner_port", self.invites.owner_port) or 0),
        )
        av = raw.get("avatar") or {}
        self.avatar = AvatarConfig(
            height=float(av.get("height", self.avatar.height) or 0.0),
            interval=float(av.get("interval", self.avatar.interval)),
            tolerance=float(av.get("tolerance", self.avatar.tolerance)),
        )
        v = raw.get("vision") or {}
        providers = dict(self.vision.providers)
        for name in ("flow", "horizon", "freespace"):
            if name in v and isinstance(v[name], dict):
                providers[name] = {**providers.get(name, {}), **v[name]}
        self.vision = VisionConfig(
            enabled=bool(v.get("enabled", self.vision.enabled)),
            fps=float(v.get("fps", self.vision.fps)),
            width=int(v.get("width", self.vision.width)),
            height=int(v.get("height", self.vision.height)),
            vfov_deg=float(v.get("vfov_deg", self.vision.vfov_deg)),
            providers=providers,
        )
        au = raw.get("autopilot") or {}
        self.autopilot = AutopilotConfig(
            enabled=bool(au.get("enabled", self.autopilot.enabled)),
            tick_hz=float(au.get("tick_hz", self.autopilot.tick_hz)),
            ttc_stop=float(au.get("ttc_stop", self.autopilot.ttc_stop)),
            lateral_turn=float(au.get("lateral_turn", self.autopilot.lateral_turn)),
            free_forward=float(au.get("free_forward", self.autopilot.free_forward)),
            forward_speed=float(au.get("forward_speed", self.autopilot.forward_speed)),
            turn_speed=float(au.get("turn_speed", self.autopilot.turn_speed)),
            turn_sign=float(au.get("turn_sign", self.autopilot.turn_sign)),
            stale_seconds=float(au.get("stale_seconds", self.autopilot.stale_seconds)),
            max_turn_seconds=float(au.get("max_turn_seconds",
                                          self.autopilot.max_turn_seconds)),
        )

    def _apply_env(self) -> None:
        """少量环境变量覆盖，方便跨机部署时不用改文件。"""
        host = os.environ.get("VRC_PILOT_HOST")
        if host:
            self.http.host = host
        port = os.environ.get("VRC_PILOT_PORT")
        if port:
            self.http.port = int(port)
        token = os.environ.get("VRC_PILOT_TOKEN")
        if token:
            self.http.token = token
        base = os.environ.get("VRC_PILOT_CHANNEL_BASE")
        if base:
            self.channel.base = base.rstrip("/")
        osc_host = os.environ.get("VRC_PILOT_OSC_HOST")
        if osc_host:
            self.osc.host = osc_host
        osc_port = os.environ.get("VRC_PILOT_OSC_PORT")
        if osc_port:
            self.osc.port = int(osc_port)
        pid = os.environ.get("VRC_PILOT_PID")
        if pid:
            self.capture.pid = int(pid)
        chatbox = os.environ.get("VRC_PILOT_CHATBOX")
        if chatbox is not None:
            self.chatbox.enabled = chatbox not in ("0", "false", "False", "")
        pull = os.environ.get("VRC_PILOT_CHATBOX_PULL")
        if pull is not None:
            self.chatbox.pull_enabled = pull not in ("0", "false", "False", "")
        min_interval = os.environ.get("VRC_PILOT_CHATBOX_MIN_INTERVAL")
        if min_interval:
            self.chatbox.min_interval = float(min_interval)
