"""VRChat OSC bridge（M0）

把「文本 / 动作意图」翻译成 VRChat OSC 指令，发给 **AI 实例**（默认 127.0.0.1:9011），
并从 9010 收 /avatar/parameters 回传做状态查询。

前置（不在本服务范围内）：主人已手动双开并让 AI 账号进入房间。

用法：
    python deploy/vrc/bridge.py                 # 启动 HTTP 服务（默认 127.0.0.1:9350）
    python deploy/vrc/bridge.py --selftest       # 离线自检（不需要 VRChat）
    python deploy/vrc/bridge.py --dry-run        # 只打印不发送

环境变量：
    VRC_HOST              默认 127.0.0.1
    VRC_OSC_SEND_PORT     VRChat 接收指令的端口，默认 9000（实测：VRChat 绑定 9000）
    VRC_OSC_RECV_PORT     VRChat 回传参数的端口，默认 9001（bridge 监听它）
    VRC_HTTP_HOST         默认 127.0.0.1
    VRC_HTTP_PORT         默认 9350
    VRC_CHATBOX_MAX_CHARS 默认 144
    VRC_CHAT_MIN_INTERVAL 两条 chatbox 之间最小间隔秒，默认 1.5
    VRC_ACTION_MAX_SECONDS 单次动作上限，默认 3.0
    VRC_TURN_DEG_PER_SEC   满轴转头速度，默认 90 度/秒
    VRC_BOOL_AS_INT       1 时布尔用 int 0/1 发送（默认发 T/F）
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import os
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from actionspec import parse_reply
except ImportError:  # 以模块方式导入时
    from .actionspec import parse_reply

def _repo_root() -> Path:
    """向上找到含 config/ 的目录（仓库根），避免写死层级。"""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "config").is_dir():
            return parent
    return here.parents[2]


ROOT = _repo_root()
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "vrc-bridge.log"

# ── OSC 编解码（只实现用得到的部分，无第三方依赖） ─────────────────────────


def _pad4(b: bytes) -> bytes:
    """按 4 字节对齐填充（blob 用，不强制补 null）。"""
    return b + b"\x00" * ((4 - len(b) % 4) % 4)


def _osc_str(b: bytes) -> bytes:
    """OSC 字符串：先补终止 null，再对齐到 4 字节（4 的倍数时也要补满 4 个 null）。"""
    out = b + b"\x00"
    return out + b"\x00" * ((4 - len(out) % 4) % 4)


def osc_encode(address: str, *args) -> bytes:
    """最小 OSC 编码：支持 str / bool / int / float / bytes。"""
    tags = ","
    payload = b""
    for a in args:
        if isinstance(a, bool):
            tags += "T" if a else "F"
        elif isinstance(a, int):
            tags += "i"
            payload += struct.pack(">i", a)
        elif isinstance(a, float):
            tags += "f"
            payload += struct.pack(">f", a)
        elif isinstance(a, (bytes, bytearray)):
            tags += "b"
            payload += struct.pack(">i", len(a)) + _pad4(bytes(a))
        elif a is None:
            tags += "N"
        else:
            tags += "s"
            payload += _osc_str(str(a).encode("utf-8"))
    return _osc_str(address.encode("utf-8")) + _osc_str(tags.encode("utf-8")) + payload


def _read_string(data: bytes, off: int) -> tuple[str, int]:
    end = data.index(b"\x00", off)
    s = data[off:end].decode("utf-8", "replace")
    off = end + 1
    off += (4 - off % 4) % 4
    return s, off


def osc_decode(data: bytes) -> tuple[str, list]:
    address, off = _read_string(data, 0)
    tags, off = _read_string(data, off)
    args: list = []
    for tag in tags[1:]:
        if tag == "i":
            args.append(struct.unpack(">i", data[off:off + 4])[0])
            off += 4
        elif tag == "f":
            args.append(struct.unpack(">f", data[off:off + 4])[0])
            off += 4
        elif tag == "d":
            args.append(struct.unpack(">d", data[off:off + 8])[0])
            off += 8
        elif tag == "s":
            s, off = _read_string(data, off)
            args.append(s)
        elif tag == "b":
            n = struct.unpack(">i", data[off:off + 4])[0]
            off += 4
            args.append(data[off:off + n])
            off += n
            off += (4 - off % 4) % 4
        elif tag == "T":
            args.append(True)
        elif tag == "F":
            args.append(False)
        elif tag == "N":
            args.append(None)
        else:
            break
    return address, args


# ── 发送器 ─────────────────────────────────────────────────────────────────


class OscSender:
    def __init__(self, host: str, port: int, dry_run: bool = False, bool_as_int: bool = False):
        self.addr = (host, port)
        self.dry_run = dry_run
        self.bool_as_int = bool_as_int
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.count = 0

    def _coerce(self, args):
        if not self.bool_as_int:
            return args
        return [int(a) if isinstance(a, bool) else a for a in args]

    def send(self, address: str, *args) -> None:
        packet = osc_encode(address, *self._coerce(args))
        if self.dry_run:
            logging.info("[dry-run] %s %r", address, args)
            return
        self.sock.sendto(packet, self.addr)
        self.count += 1
        logging.debug("tx %s %r", address, args)


# ── 接收器（状态回传） ─────────────────────────────────────────────────────


class OscReceiver:
    def __init__(self, host: str, port: int):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.sock.bind((host, port))
        except OSError as exc:
            raise RuntimeError(
                f"OSC 接收端口 {host}:{port} 绑定失败（被 VRChat 或另一个 bridge 占用？）：{exc}"
            ) from exc
        self.sock.settimeout(0.5)
        self.params: dict[str, object] = {}
        self.avatar: str = ""
        self.last_rx: float = 0.0
        self.packets = 0
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def recent(self, window: float = 5.0) -> bool:
        return (time.time() - self.last_rx) <= window

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                address, args = osc_decode(data)
            except Exception:  # noqa: BLE001
                continue
            self.packets += 1
            self.last_rx = time.time()
            if address.startswith("/avatar/parameters/") and args:
                self.params[address.rsplit("/", 1)[-1]] = args[0]
            elif address == "/avatar/change" and args:
                self.avatar = str(args[0])
                self.params.clear()


# ── 轴 / 动作管理 ─────────────────────────────────────────────────────────


class Motion:
    """按住语义的轴 + 到期释放。

    每 50ms 把仍活跃的轴重发一次（兼容不同实现），到期后发 0 释放。
    """

    AXES = {
        "Vertical": "/input/Vertical",
        "Horizontal": "/input/Horizontal",
        "LookHorizontal": "/input/LookHorizontal",
        "LookVertical": "/input/LookVertical",
    }

    def __init__(self, sender: OscSender, max_seconds: float):
        self.sender = sender
        self.max_seconds = max_seconds
        self.lock = threading.Lock()
        self.active: dict[str, tuple[float, float]] = {}  # name -> (value, deadline)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self._stop.set()
        self.release_all()

    def push(self, name: str, value: float, seconds: float | None = None) -> None:
        if name not in self.AXES:
            raise ValueError(f"unknown axis {name}")
        value = max(-1.0, min(1.0, float(value)))
        dur = self.max_seconds if seconds is None else max(0.0, min(float(seconds), self.max_seconds))
        deadline = time.time() + dur
        with self.lock:
            self.active[name] = (value, deadline)
        self.sender.send(self.AXES[name], value)

    def release(self, name: str) -> None:
        with self.lock:
            existed = self.active.pop(name, None)
        if existed:
            self.sender.send(self.AXES[name], 0.0)

    def release_all(self) -> None:
        with self.lock:
            names = list(self.active)
            self.active.clear()
        for n in names:
            self.sender.send(self.AXES[n], 0.0)

    def _loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            with self.lock:
                expired = [n for n, (_, dl) in self.active.items() if dl <= now]
                live = [(n, v) for n, (v, dl) in self.active.items() if dl > now]
            for n in expired:
                self.release(n)
            for n, v in live:
                self.sender.send(self.AXES[n], v)
            time.sleep(0.05)


# ── Bridge ────────────────────────────────────────────────────────────────


class Bridge:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.sender = OscSender(cfg["host"], cfg["send_port"], cfg["dry_run"], cfg["bool_as_int"])
        self.receiver = OscReceiver(cfg["host"], cfg["recv_port"])
        self.motion = Motion(self.sender, cfg["action_max_seconds"])
        self.chat_lock = threading.Lock()
        self.last_chat = 0.0
        self.started = time.time()
        self._emote_path: str | None = None
        self._poses: dict = {}
        try:
            import json as _json
            from pathlib import Path as _Path
            pf = _repo_root() / "config" / "vrc" / "poses.json"
            if pf.exists():
                data = _json.loads(pf.read_text(encoding="utf-8"))
                avatar_id = self.receiver.avatar
                for aid, info in (data.get("avatars") or {}).items():
                    if aid == avatar_id:
                        self._poses = (info or {}).get("poses") or {}
                        break
                else:
                    first = next(iter((data.get("avatars") or {}).values()), {})
                    self._poses = (first or {}).get("poses") or {}
        except Exception:  # noqa: BLE001
            self._poses = {}

    def _resolve_emote_path(self) -> str:
        """动态找 emote 参数（不同 avatar 路径不同：VRCEmote / Go/VRCEmote）。

        先查 OSCQuery；查不到再退回默认名。结果缓存，切换 avatar 后可刷新。
        """
        # 空结果不缓存：换 avatar 后要能重新解析
        if self._emote_path:
            return self._emote_path
        # avatar 变化时清掉缓存
        cur_avatar = self.receiver.avatar
        if cur_avatar != getattr(self, "_emote_avatar", None):
            self._emote_path = None
            self._emote_avatar = cur_avatar
        import urllib.request

        found: list[tuple[str, str]] = []

        def walk(node, prefix=""):
            for name, child in (node.get("CONTENTS") or {}).items():
                path = prefix + "/" + name
                if child.get("TYPE"):
                    found.append((path, child.get("TYPE")))
                else:
                    walk(child, path)

        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            # 先直接探测常见路径（OSCQuery 的树对 Go/* 不展开子项）
            for cand in ("/avatar/parameters/VRCEmote", "/avatar/parameters/Go/VRCEmote"):
                try:
                    with opener.open("http://127.0.0.1:63931" + cand, timeout=2) as r:
                        node = json.loads(r.read().decode("utf-8"))
                    if node.get("TYPE") == "i":
                        self._emote_path = cand
                        self._emote_avatar = self.receiver.avatar
                        return cand
                except Exception:  # noqa: BLE001
                    continue
            with opener.open("http://127.0.0.1:63931/avatar/parameters", timeout=2) as r:
                walk(json.loads(r.read().decode("utf-8")), "/avatar/parameters")
            cands = [p for p, t in found if p.lower().endswith("vracemote") and t == "i"]
            if cands:
                self._emote_path = sorted(cands, key=len)[0]
                self._emote_avatar = self.receiver.avatar
                return self._emote_path
            # 没有任何 emote 参数 → 该模型不支持预设动作（不缓存，换模型后重试）
            self._emote_path = ""
            return ""
        except Exception:  # noqa: BLE001
            # OSCQuery 不可用时退回默认路径，避免完全不可用
            self._emote_path = "/avatar/parameters/VRCEmote"
            return self._emote_path

    def _reload_poses(self) -> None:
        """poses.json 改动后自动重载（按 mtime）。"""
        try:
            import json as _json
            from pathlib import Path as _Path
            pf = _repo_root() / "config" / "vrc" / "poses.json"
            if not pf.exists():
                return
            mt = pf.stat().st_mtime
            if getattr(self, "_poses_mtime", None) == mt:
                return
            data = _json.loads(pf.read_text(encoding="utf-8"))
            avatar_id = self.receiver.avatar
            chosen = None
            for aid, info in (data.get("avatars") or {}).items():
                if aid == avatar_id:
                    chosen = info
                    break
            if chosen is None:
                chosen = next(iter((data.get("avatars") or {}).values()), {})
            self._poses = (chosen or {}).get("poses") or {}
            self._poses_mtime = mt
        except Exception:  # noqa: BLE001
            pass

    def _current_radial(self) -> float:
        last = getattr(self, "_last_radial", None)
        if isinstance(last, (int, float)):
            return float(last)
        try:
            import urllib.request as _u
            op = _u.build_opener(_u.ProxyHandler({}))
            with op.open("http://127.0.0.1:63931/avatar/parameters/Go/PoseRadial", timeout=2) as r:
                v = json.loads(r.read().decode("utf-8")).get("VALUE") or []
            return float(v[0]) if v else 0.0
        except Exception:  # noqa: BLE001
            return 0.0

    def _chair_ids(self) -> set[int]:
        ids = set()
        for pid, spec in (self._poses or {}).items():
            if not isinstance(spec, dict):
                continue
            name = spec.get("name", "")
            if "椅子" in name:
                try:
                    ids.add(int(pid))
                except ValueError:
                    pass
        return ids

    def _is_sitting(self) -> bool:
        """是否处在“椅子坐姿”（椅子系的 emote 才有 +8 版本）。

        优先用最近一次发送的姿势编号；bridge 重启后没有记忆时，
        用 OSCQuery 读 Go/Pose + Go/Float 兜底判断：
          站立  ≈ 0.25   / 地面坐姿 ≈ 0.13 / 椅子坐姿 ≈ 0.19~0.21
        """
        last = getattr(self, "_last_pose_id", None)
        if last is not None:
            return int(last) in self._chair_ids()
        try:
            import urllib.request as _u
            op = _u.build_opener(_u.ProxyHandler({}))
            def _val(name):
                with op.open("http://127.0.0.1:63931/avatar/parameters/" + name, timeout=2) as r:
                    v = json.loads(r.read().decode("utf-8")).get("VALUE") or []
                return v[0] if v else None
            pose = _val("Go/Pose")
            flt = _val("Go/Float")
            if pose is True and isinstance(flt, (int, float)):
                return 0.175 <= float(flt) <= 0.230
        except Exception:  # noqa: BLE001
            pass
        return False

    def _probe_param(self, path: str, expect_type: str) -> bool:
        import urllib.request as _u
        try:
            op = _u.build_opener(_u.ProxyHandler({}))
            with op.open("http://127.0.0.1:63931" + path, timeout=2) as r:
                return json.loads(r.read().decode("utf-8")).get("TYPE") == expect_type
        except Exception:  # noqa: BLE001
            return False

    def _pose_capability(self) -> dict:
        """探测当前 avatar 的姿态能力（不同模型差异很大）。

        返回 {"radial": bool, "pose_bool": bool, "emote": str}：
          radial   — 有 Go/PoseRadial（连续腿开合度）
          pose_bool— 有 Go/Pose（姿态模式开关）
          emote    — emote 参数路径（VRCEmote / Go/VRCEmote），空串表示没有
        """
        avatar = self.receiver.avatar
        if getattr(self, "_cap_avatar", None) == avatar and getattr(self, "_cap", None):
            return self._cap
        cap = {
            "radial": self._probe_param("/avatar/parameters/Go/PoseRadial", "f"),
            "pose_bool": self._probe_param("/avatar/parameters/Go/Pose", "T"),
            "emote": self._resolve_emote_path(),
        }
        self._cap = cap
        self._cap_avatar = avatar
        return cap

    def start(self):
        self.receiver.start()
        self.motion.start()

    def stop(self):
        self.motion.stop()
        self.receiver.stop()

    # 状态
    def state(self) -> dict:
        return {
            "ok": True,
            "osc_recent": self.receiver.recent(),
            "avatar": self.receiver.avatar,
            "params_count": len(self.receiver.params),
            "rx_packets": self.receiver.packets,
            "params": dict(self.receiver.params),
            "tx_packets": self.sender.count,
            "send_port": self.cfg["send_port"],
            "recv_port": self.cfg["recv_port"],
            "dry_run": self.cfg["dry_run"],
            "active_axes": sorted(self.motion.active),
            "moving": float(self.receiver.params.get("VelocityMagnitude") or 0.0) > 0.1,
            "speed": round(float(self.receiver.params.get("VelocityMagnitude") or 0.0), 3),
            "uptime_sec": round(time.time() - self.started, 1),
            "hint": (
                ""
                if self.receiver.recent()
                else "OSC 未开启或无回传：在该实例里启用 Action Menu -> Options -> OSC -> Enabled"
            ),
        }

    # 文本
    def chat(self, text: str, immediate: bool = True, notify: bool = False, typing_ms: int = 0) -> dict:
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "empty_text"}
        limit = self.cfg["chatbox_max_chars"]
        truncated = len(text) > limit
        text = text[:limit]

        min_gap = self.cfg["chat_min_interval"]
        with self.chat_lock:
            wait = self.last_chat + min_gap - time.time()
            if wait > 0:
                time.sleep(wait)
            self.last_chat = time.time()

        logging.info("chat %d 字%s：%s", len(text), "（已截断）" if truncated else "", text[:60])
        if typing_ms:
            self.sender.send("/chatbox/typing", True)
            time.sleep(min(typing_ms, 2000) / 1000.0)
        self.sender.send("/chatbox/input", text, immediate, notify)
        if typing_ms:
            self.sender.send("/chatbox/typing", False)
        return {"ok": True, "sent": text, "truncated": truncated, "chars": len(text)}

    # 正文解析：从回复正文里抠出动作表达式，去掉后再发 chatbox
    def parse(self, text: str) -> dict:
        return {"ok": True, **parse_reply(text)}

    def reply(self, text: str, typing_ms: int = 0, gap_ms: int = 150) -> dict:
        parsed = parse_reply(text)
        results = []
        clean = parsed["text"]
        if clean:
            results.append({"kind": "chat", **self.chat(clean, typing_ms=typing_ms)})
        for act in parsed["actions"]:
            results.append({"kind": "action", **self.action(act["name"], act["args"])})
            if gap_ms:
                time.sleep(min(gap_ms, 1000) / 1000.0)
        return {
            "ok": True,
            "text": clean,
            "actions": parsed["actions"],
            "unknown": parsed["unknown"],
            "results": results,
        }

    # 动作
    def action(self, name: str, args: dict | None = None) -> dict:
        args = args or {}
        logging.info("action %s %s", name, args)
        if name == "stop":
            self.motion.release_all()
            return {"ok": True, "action": "stop"}

        if name == "look":
            # 视野：抬头/低头/左看/右看（桌面模式下第一人称可见；第三人称头部可能不动）
            direction0 = str(args.get("direction", "")).lower()
            # 上下与左右的默认时长不同：水平轴转得快，给短一点
            default_hold = (self.cfg.get("look_default_vertical", 0.06)
                            if direction0 in ("up", "down")
                            else self.cfg.get("look_default_horizontal", 0.8))
            try:
                hold = float(args.get("seconds", default_hold))
            except (TypeError, ValueError):
                hold = float(default_hold)
            hold = max(0.05, min(self.cfg.get("action_max_seconds", 3.0), hold))
            up = int(round(float(args.get("pitch", 0) or 0)))
            side = int(round(float(args.get("yaw", 0) or 0)))
            direction = str(args.get("direction", "")).lower()
            axis_map = {
                "up": ("LookVertical", 1), "down": ("LookVertical", -1),
                "left": ("LookHorizontal", -1), "right": ("LookHorizontal", 1),
            }
            if direction in axis_map:
                axis, val = axis_map[direction]
                self.motion.push(axis, float(val), hold)
            else:
                if up:
                    self.motion.push("LookVertical", float(1 if up > 0 else -1), hold)
                if side:
                    self.motion.push("LookHorizontal", float(1 if side > 0 else -1), hold)
            return {"ok": True, "action": "look", "direction": direction or None,
                    "pitch": up, "yaw": side, "seconds": hold}

        if name == "jump":
            self.sender.send("/input/Jump", 1)

            def _release():
                time.sleep(0.12)
                self.sender.send("/input/Jump", 0)

            threading.Thread(target=_release, daemon=True).start()
            return {"ok": True, "action": "jump"}

        if name in ("move", "turn", "look"):
            secs = float(args.get("seconds", args.get("hold_ms", 0) / 1000.0 or 1.0))
            if name == "move":
                direction = str(args.get("direction", "forward"))
                axis = {
                    "forward": ("Vertical", 1.0),
                    "back": ("Vertical", -1.0),
                    "right": ("Horizontal", 1.0),
                    "left": ("Horizontal", -1.0),
                }.get(direction)
                if not axis:
                    return {"ok": False, "error": f"bad_direction:{direction}"}
                self.motion.push(axis[0], axis[1], secs)
                return {"ok": True, "action": "move", "direction": direction, "seconds": secs}

            if name == "turn":
                deg = float(args.get("degrees", args.get("deg", 0)))
                deg = max(-180.0, min(180.0, deg))
                dur = min(abs(deg) / max(1.0, self.cfg["turn_deg_per_sec"]), self.cfg["action_max_seconds"])
                if deg == 0:
                    return {"ok": True, "action": "turn", "degrees": 0}
                self.motion.push("LookHorizontal", 1.0 if deg > 0 else -1.0, dur)
                return {"ok": True, "action": "turn", "degrees": deg, "seconds": round(dur, 2)}

            yaw = float(args.get("yaw", 0))
            pitch = float(args.get("pitch", 0))
            hold = max(0.05, min(float(args.get("hold_ms", 200)) / 1000.0, self.cfg["action_max_seconds"]))
            if yaw:
                self.motion.push("LookHorizontal", yaw, hold)
            if pitch:
                self.motion.push("LookVertical", pitch, hold)
            return {"ok": True, "action": "look", "yaw": yaw, "pitch": pitch, "seconds": hold}

        if name == "pose" or name == "stand":
            # GoGoLoco 姿态：只发 Go/VRCEmote 编号（单整数），可选 PoseRadial（幅度）。
            self._reload_poses()
            cap = self._pose_capability()
            if not cap.get("emote"):
                return {"ok": False, "error": "this_avatar_has_no_pose_support"}

            if name == "stand":
                self._last_pose_id = None
                idx = int(self.cfg.get("stand_id", 255))
                radial = None
                label = "stand"
            else:
                label = None
                radial = args.get("radial", args.get("value"))
                if args.get("name"):
                    target = str(args["name"]).strip()
                    from app import poses as _vrposes
                    hit = _vrposes.match(target, self.receiver.avatar)
                    if not hit:
                        return {"ok": False, "error": "unknown_pose_name", "name": target,
                                "known": sorted({str(v.get("name", "")) for v in (self._poses or {}).values() if isinstance(v, dict)})}
                    pid, spec = hit
                    idx = int(pid)
                    label = spec.get("name") if isinstance(spec, dict) else str(spec)
                    if radial is not None and isinstance(spec, dict) and not spec.get("radial", False):
                        radial = None
                else:
                    try:
                        idx = int(args.get("id", self.cfg.get("sit_id", 250)))
                    except (TypeError, ValueError):
                        return {"ok": False, "error": "bad_id"}

            for _ in range(8):
                self.sender.send(cap["emote"], idx)
                time.sleep(0.06)
            if radial is not None:
                try:
                    rv = max(0.0, min(1.0, float(radial)))
                except (TypeError, ValueError):
                    rv = None
                if rv is not None:
                    for _ in range(8):
                        self.sender.send("/avatar/parameters/Go/PoseRadial", rv)
                        time.sleep(0.06)
                    self._last_radial = rv
            self._last_pose_id = idx
            return {"ok": True, "action": name, "id": idx, "name": label, "via": "emote_id"}

        if name == "pose_adjust":
            # 幅度增量：读当前 Go/PoseRadial，按 delta / absolute 调整后写回
            self._reload_poses()
            cur = self._current_radial()
            if "absolute" in args:
                try:
                    target = float(args["absolute"])
                except (TypeError, ValueError):
                    return {"ok": False, "error": "bad_absolute"}
            else:
                try:
                    delta = float(args.get("delta", 0.1))
                except (TypeError, ValueError):
                    return {"ok": False, "error": "bad_delta"}
                target = cur + delta
            target = max(0.0, min(1.0, target))
            for _ in range(8):
                self.sender.send("/avatar/parameters/Go/PoseRadial", target)
                time.sleep(0.06)
            self._last_radial = target
            return {"ok": True, "action": "pose_adjust", "from": cur, "value": target}

        if name == "emote":
            # 1..8 = 站立表情；9..16 = 坐下版（坐着时自动 +8）
            try:
                n = int(round(float(args.get("index", args.get("n", 1)))))
            except (TypeError, ValueError):
                return {"ok": False, "error": "bad_index"}
            n = max(0, min(8, n))
            if n == 0:
                path = self._resolve_emote_path()
                if not path:
                    return {"ok": False, "error": "this_avatar_has_no_emote_param"}
                self.sender.send(path, 0)
                return {"ok": True, "action": "emote", "index": 0, "path": path}

            sitting = self._is_sitting()
            idx = n + 8 if sitting else n
            path = self._resolve_emote_path()
            if not path:
                return {"ok": False, "error": "this_avatar_has_no_emote_param"}
            for _ in range(6):
                self.sender.send(path, idx)
                time.sleep(0.05)
            # 动作结束后 2 秒自动补发 0，让状态复位（实测不补会卡住）
            def _auto_reset(_path=path):
                time.sleep(float(self.cfg.get("emote_hold", 1.5)))
                try:
                    for _ in range(3):
                        self.sender.send(_path, 0)
                        time.sleep(0.05)
                except Exception:  # noqa: BLE001
                    pass
            threading.Thread(target=_auto_reset, daemon=True).start()
            return {"ok": True, "action": "emote", "index": n, "sent": idx,
                    "sitting": sitting, "path": path, "auto_reset_in": float(self.cfg.get("emote_hold", 1.5))}

        if name == "param":
            pname = str(args.get("name", ""))
            value = args.get("value")
            if not pname:
                return {"ok": False, "error": "missing_name"}
            known = self.receiver.params.get(pname)
            if isinstance(known, bool):
                value = bool(value)
            elif isinstance(known, int):
                value = int(round(float(value)))
            else:
                value = float(value)
            self.sender.send(f"/avatar/parameters/{pname}", value)
            return {"ok": True, "action": "param", "name": pname, "value": value}

        return {"ok": False, "error": f"unknown_action:{name}"}


# ── HTTP ──────────────────────────────────────────────────────────────────


def make_handler(bridge: Bridge):
    class Handler(BaseHTTPRequestHandler):
        server_version = "vrc-bridge/0.1"

        def log_message(self, fmt, *a):  # 静音默认日志
            logging.debug("http " + fmt, *a)

        def _send(self, code: int, payload: dict):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except Exception:  # noqa: BLE001
                return {}

        def do_GET(self):
            if self.path.rstrip("/") == "/vrc/state":
                self._send(200, bridge.state())
            else:
                self._send(404, {"ok": False, "error": "not_found"})

        def do_POST(self):
            body = self._read_json()
            path = self.path.rstrip("/")
            if path == "/vrc/chat":
                out = bridge.chat(
                    body.get("text", ""),
                    bool(body.get("immediate", True)),
                    bool(body.get("notify", False)),
                    int(body.get("typing_ms", 0) or 0),
                )
            elif path == "/vrc/action":
                out = bridge.action(str(body.get("name", "")), body.get("args") or {})
            elif path == "/vrc/parse":
                out = bridge.parse(str(body.get("text", "")))
            elif path == "/vrc/reply":
                out = bridge.reply(
                    str(body.get("text", "")),
                    int(body.get("typing_ms", 0) or 0),
                    int(body.get("gap_ms", 150) or 0),
                )
            elif path == "/vrc/stop":
                bridge.motion.release_all()
                out = {"ok": True, "stopped": True}
            else:
                self._send(404, {"ok": False, "error": "not_found"})
                return
            self._send(200 if out.get("ok") else 400, out)

    return Handler


# ── 配置 / 入口 ────────────────────────────────────────────────────────────


def load_config(dry_run: bool = False) -> dict:
    def env(name, default):
        return os.environ.get(name, default)

    cfg = {
        "host": env("VRC_HOST", "127.0.0.1"),
        "send_port": int(env("VRC_OSC_SEND_PORT", "9000")),
        "recv_port": int(env("VRC_OSC_RECV_PORT", "9001")),
        "http_host": env("VRC_HTTP_HOST", "127.0.0.1"),
        "http_port": int(env("VRC_HTTP_PORT", "9350")),
        "chatbox_max_chars": int(env("VRC_CHATBOX_MAX_CHARS", "144")),
        "chat_min_interval": float(env("VRC_CHAT_MIN_INTERVAL", "1.5")),
        "action_max_seconds": float(env("VRC_ACTION_MAX_SECONDS", "3.0")),
        "turn_deg_per_sec": float(env("VRC_TURN_DEG_PER_SEC", "216")),
        "bool_as_int": env("VRC_BOOL_AS_INT", "0") == "1",
        "dry_run": dry_run or env("VRC_DRY_RUN", "0") == "1",
        "sit_id": int(env("VRC_SIT_ID", "250")),
        "stand_id": int(env("VRC_STAND_ID", "255")),
        "look_default_vertical": float(env("VRC_LOOK_VERTICAL_SEC", "0.06")),
        "look_default_horizontal": float(env("VRC_LOOK_HORIZONTAL_SEC", "0.8")),
    }
    cfg_path = ROOT / "config" / "vrc" / "bridge.json"
    if cfg_path.exists():
        try:
            overrides = json.loads(cfg_path.read_text(encoding="utf-8"))
            for k, v in overrides.items():
                if k in cfg and v is not None:
                    cfg[k] = v
        except Exception as exc:  # noqa: BLE001
            logging.warning("读取 %s 失败：%s", cfg_path, exc)
    return cfg


def selftest() -> int:
    fails = 0

    def check(name, cond, detail=""):
        nonlocal fails
        if cond:
            print(f"  ok    {name}")
        else:
            fails += 1
            print(f"  FAIL  {name} {detail}")

    print("OSC 编解码")
    pkt = osc_encode("/chatbox/input", "hello", True, False)
    addr, args = osc_decode(pkt)
    check("地址回环", addr == "/chatbox/input")
    check("参数回环", args == ["hello", True, False], args)
    check("32 位对齐", len(pkt) % 4 == 0)
    pkt2 = osc_encode("/input/Vertical", 0.5)
    a2, b2 = osc_decode(pkt2)
    check("float 回环", a2 == "/input/Vertical" and abs(b2[0] - 0.5) < 1e-6)

    print("UDP 收包（假 VRChat）")
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(2)
    port = rx.getsockname()[1]
    sender = OscSender("127.0.0.1", port)
    sender.send("/chatbox/input", "hi", True, False)
    data, _ = rx.recvfrom(65535)
    a3, b3 = osc_decode(data)
    check("真实 UDP 投递", a3 == "/chatbox/input" and b3[0] == "hi", (a3, b3))
    rx.close()

    print("轴释放")
    sent: list = []
    fake = OscSender("127.0.0.1", 1)  # 端口 1 不会有人接，但 dry_run 会拦下
    fake.dry_run = True
    m = Motion(fake, max_seconds=0.2)
    m.start()
    m.push("Vertical", 1.0, 0.15)
    time.sleep(0.05)
    check("轴已登记", "Vertical" in m.active)
    time.sleep(0.35)
    check("到期释放", "Vertical" not in m.active)
    m.stop()

    print("chat 截断 / 校验")
    cfg = load_config()
    cfg["recv_port"] = 0      # 自检不占真实端口
    cfg["send_port"] = 1      # 不会真发出去
    b = Bridge(cfg)
    r = b.chat("x" * 200, typing_ms=0)
    check("超长截断", r.get("ok") and r.get("truncated") and len(r.get("sent", "")) == cfg["chatbox_max_chars"], r)
    r2 = b.chat("   ")
    check("空文本拒绝", not r2.get("ok"), r2)
    r3 = b.action("turn", {"degrees": 90})
    check("转向换算", r3.get("ok") and r3.get("seconds", 0) > 0.5, r3)
    r4 = b.action("nope", {})
    check("未知动作拒绝", not r4.get("ok"), r4)
    b.stop()

    print()
    if fails:
        print(f"FAILED {fails}")
        return 1
    print("ALL OK")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="VRChat OSC bridge")
    ap.add_argument("--selftest", action="store_true", help="离线自检")
    ap.add_argument("--dry-run", action="store_true", help="只打印不发送")
    args = ap.parse_args(argv)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(LOG_FILE, encoding="utf-8")],
    )

    if args.selftest:
        return selftest()

    cfg = load_config(dry_run=args.dry_run)
    bridge = Bridge(cfg)
    bridge.start()
    httpd = ThreadingHTTPServer((cfg["http_host"], cfg["http_port"]), make_handler(bridge))
    logging.info(
        "bridge 已启动 http://%s:%s  OSC 发送→%s:%s 接收←%s  dry_run=%s",
        cfg["http_host"], cfg["http_port"], cfg["host"], cfg["send_port"], cfg["recv_port"], cfg["dry_run"],
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        bridge.stop()
        logging.info("bridge 已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
