#!/usr/bin/env python
"""chatbox 出口自测：不需要 VRChat、不需要集群、不需要 Windows 图形。

三组：
  A. split_message —— 144 字拆分规则（不丢字、不切坏）
  B. ChatboxSink  —— 真正发出的 OSC 包（假 sender 收包）
  C. RepliesPuller —— 游标推进 / 不重播 / 去重 / 剥帧块 / 类型过滤

用法：
    python tools/chatbox_selftest.py
退出码 0 = 全过，1 = 有失败。
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot.chatbox import ChatboxSink, split_message  # noqa: E402
from pilot.replies import RepliesPuller  # noqa: E402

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


def wait_until(pred, timeout: float = 3.0, step: float = 0.02) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


# ── A. 拆分规则 ──────────────────────────────────────────────

def test_split() -> None:
    print("[A] split_message")
    long_cn = "今天天气很好我们去公园散步吧。" * 20
    chunks = split_message(long_cn)
    check("每条 ≤144 字符", all(len(c) <= 144 for c in chunks), [len(c) for c in chunks])
    check("拆完不丢字", "".join(chunks) == long_cn)
    check("长文确实被拆开", len(chunks) > 1, len(chunks))

    merged = split_message("早安。\n今天也要加油。")
    check("短行合并成 1 条", len(merged) == 1 and merged[0].startswith("早安"), merged)
    check("合并后仍然 ≤144", all(len(c) <= 144 for c in merged))

    raw = "a" * 400
    hard = split_message(raw)
    check("无标点长串硬断且不丢字",
          all(len(c) <= 144 for c in hard) and "".join(hard) == raw, [len(c) for c in hard])

    check("空串 → 空列表", split_message("") == [])
    check("纯空白 → 空列表", split_message("  \n \t \n ") == [])

    no_merge = split_message("line1\nline2\nline3", merge_lines=False)
    check("merge_lines=False 保持 3 条", len(no_merge) == 3, no_merge)

    check("CJK 之间不加空格",
          split_message("早安。\n今天")[0] == "早安。今天", split_message("早安。\n今天")[0])


# ── B. OSC 发送 ──────────────────────────────────────────────

class FakeSender:
    def __init__(self) -> None:
        self.packets: list[tuple] = []
        self._lock = threading.Lock()

    def __call__(self, address: str, *args) -> None:
        with self._lock:
            self.packets.append((time.monotonic(), address, args))

    def inputs(self) -> list[tuple]:
        return [p for p in self.packets if p[1] == "/chatbox/input"]

    def addresses(self) -> list[str]:
        return [p[1] for p in self.packets]


def test_sink() -> None:
    print("[B] ChatboxSink")

    s1 = FakeSender()
    sink1 = ChatboxSink(min_interval=0.0, typing=False, sender=s1)
    sink1.start()
    r = sink1.send("你好", typing=False)
    check("入队返回 ok", bool(r.get("ok")) and r.get("queued") == 1, r)
    check("worker 发出 1 个包", wait_until(lambda: len(s1.inputs()) == 1))
    packet = s1.inputs()[0]
    check("地址为 /chatbox/input", packet[1] == "/chatbox/input")
    check("参数为 (text, immediate, notify)", packet[2] == ("你好", True, False), packet[2])
    sink1.stop()

    s2 = FakeSender()
    sink2 = ChatboxSink(min_interval=0.0, typing=False, sender=s2)
    sink2.start()
    text = "测试" * 200
    r2 = sink2.send(text, typing=False)
    check("400 字拆成 3 条", r2.get("queued") == 3, r2.get("queued"))
    check("3 条都发出", wait_until(lambda: len(s2.inputs()) == 3))
    check("拼回与原文一致", "".join(p[2][0] for p in s2.inputs()) == text)
    sink2.stop()

    s3 = FakeSender()
    sink3 = ChatboxSink(min_interval=0.25, typing=False, sender=s3)
    sink3.start()
    for i in range(3):
        sink3.send(f"m{i}", typing=False)
    wait_until(lambda: len(s3.inputs()) == 3, timeout=5)
    stamps = [p[0] for p in s3.inputs()]
    gaps = [round(b - a, 3) for a, b in zip(stamps, stamps[1:])]
    check("两条之间 ≥0.25s", all(g >= 0.24 for g in gaps), gaps)
    sink3.stop()

    s4 = FakeSender()
    sink4 = ChatboxSink(min_interval=0.0, typing=True, typing_max_ms=100, sender=s4)
    sink4.start()
    sink4.send("嗯", typing_ms=50)
    wait_until(lambda: len(s4.inputs()) == 1)
    check("typing → input → typing 顺序",
          s4.addresses() == ["/chatbox/typing", "/chatbox/input", "/chatbox/typing"],
          s4.addresses())
    check("typing 是布尔且先 true 后 false",
          s4.packets[0][2] == (True,) and s4.packets[-1][2] == (False,),
          [p[2] for p in s4.packets])
    sink4.stop()

    s5 = FakeSender()
    sink5 = ChatboxSink(queue_max=1, sender=s5)   # 故意不 start()，队列会满
    ra = sink5.send("a", typing=False)
    rb = sink5.send("b", typing=False)
    check("队列满时明确拒绝而非静默丢弃",
          bool(ra.get("ok")) and not rb.get("ok") and rb.get("error") == "queue_full", rb)


# ── C. 回复拉取 ──────────────────────────────────────────────

class FakeFetcher:
    def __init__(self, payloads: list) -> None:
        self.payloads = payloads
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float = 3.0):
        self.urls.append(url)
        idx = min(len(self.urls) - 1, len(self.payloads) - 1)
        return self.payloads[idx]


class FakeSink:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def send(self, text: str, **kwargs) -> dict:
        self.texts.append(text)
        return {"ok": True, "chunks": [text], "queued": 1}


def test_puller() -> None:
    print("[C] RepliesPuller")
    sink = FakeSink()
    stage1 = {"replies": [
        {"seq": 100, "type": "assistant_message", "text": "旧回复1", "event_id": "e1"},
        {"seq": 200, "type": "assistant_message", "text": "旧回复2", "event_id": "e2"},
    ]}
    stage2 = {"replies": [
        {"seq": 200, "type": "assistant_message", "text": "旧回复2", "event_id": "e2"},
        {"seq": 300, "type": "assistant_message",
         "text": "⟦vrc:挥手|2.0⟧ 我在这里。", "event_id": "e3"},
        {"seq": 400, "type": "task_waiting_user", "text": "等你确认", "event_id": "e4"},
    ]}
    fetcher = FakeFetcher([stage1, stage2])
    cursor_path = str(Path(tempfile.mkdtemp()) / "cursor.json")

    puller = RepliesPuller(base="http://x:5301", sink=sink, interval=0.05,
                           cursor_path=cursor_path, fetcher=fetcher)
    n1 = puller.poll_once()
    check("首轮只登记、不重播历史", n1 == 0 and sink.texts == [], sink.texts)
    check("首轮游标推进到 200", puller.cursor == 200, puller.cursor)
    check("首轮 URL 带 after 游标", "after=0" in fetcher.urls[0], fetcher.urls[0])

    n2 = puller.poll_once()
    check("第二轮把游标写进 URL", "after=200" in fetcher.urls[-1], fetcher.urls[-1])
    check("第二轮只发 1 条（唯一的真新消息）", n2 == 1 and len(sink.texts) == 1, sink.texts)
    check("⟦vrc:…⟧ 帧块被剥掉",
          sink.texts and "vrc" not in sink.texts[0] and "我在这里" in sink.texts[0], sink.texts)
    check("task_waiting_user 被类型过滤",
          all("等你确认" not in t for t in sink.texts), sink.texts)
    check("游标推进到 400", puller.cursor == 400, puller.cursor)

    check("游标已落盘", Path(cursor_path).is_file())
    resumed = RepliesPuller(base="http://x:5301", sink=sink,
                            cursor_path=cursor_path, fetcher=FakeFetcher([stage2]))
    check("新实例读出持久化游标并视为已播种",
          resumed.cursor == 400 and resumed._seeded, (resumed.cursor, resumed._seeded))
    n3 = resumed.poll_once()
    check("重启后不重播旧回复", n3 == 0 and len(sink.texts) == 1, (n3, sink.texts))

    empty = RepliesPuller(base="http://x:5301", sink=FakeSink(),
                          fetcher=FakeFetcher([{"replies": []}]))
    check("空 replies 不报错", empty.poll_once() == 0)

    bare_sink = FakeSink()
    p_bare = RepliesPuller(
        base="http://x:5301", sink=bare_sink, send_backlog=True,
        fetcher=FakeFetcher([[{"seq": 1, "type": "assistant_message",
                               "text": "裸 list 也能解析"}]]),
    )
    p_bare.poll_once()
    check("裸 list 兼容 + send_backlog 首轮即发",
          p_bare.cursor == 1 and bare_sink.texts == ["裸 list 也能解析"],
          (p_bare.cursor, bare_sink.texts))


def main() -> int:
    print("chatbox 自测（无 VRChat / 无集群依赖）\n")
    test_split()
    test_sink()
    test_puller()
    print(f"\n通过 {PASS}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + " / ".join(FAILED))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
