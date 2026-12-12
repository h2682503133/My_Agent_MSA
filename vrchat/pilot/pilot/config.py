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
    port: int = 9000
    query_host: str = "127.0.0.1"
    query_port: int = 0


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
    tracking: TrackingConfig = field(default_factory=TrackingConfig)
    glassvr: GlassVrConfig = field(default_factory=GlassVrConfig)
    emote: EmoteConfig = field(default_factory=EmoteConfig)

    @staticmethod
    def load(path: str | Path | None) -> "PilotConfig":
        cfg = PilotConfig()
        if path:
            p = Path(path).expanduser()
            if p.is_file():
                raw = json.loads(p.read_text(encoding="utf-8"))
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
