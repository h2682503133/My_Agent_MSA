"""出站回复标记解析（llbot 侧，纯函数，无第三方依赖）。

只作用于 assistant_message / assistant_intermediate 的可见回复文本：
- `[[noreply]]`：整条回复静默（不发任何气泡），调用方照常 ack 成功。
- `[[split]]`：把回复按标记拆成多段，按序逐条发送；最多 5 段，超出部分并进最后一段。
  段内空白会 trim，空段丢弃；只有附件没有正文时保留一个空段让附件发出。

约定：图片/文件只跟第一段走（由调用方处理，避免重复发图）。
"""

from __future__ import annotations

import re

_NOREPLY_RE = re.compile(r"\[\[\s*noreply\s*\]\]", re.I)
_SPLIT_RE = re.compile(r"\[\[\s*split\s*\]\]", re.I)

MAX_SEGMENTS = 5


def parse_reply(text: str, *, has_attachment: bool = False) -> tuple[bool, list[str]]:
    """解析回复标记。

    返回 (suppress, parts)：
    - suppress=True：整条静默（`[[noreply]]` 出现），parts 为空；
    - suppress=False：parts 为要依次发送的文本段（可能为空列表 = 没东西可发）。
    """
    raw = str(text or "")
    if _NOREPLY_RE.search(raw):
        return True, []

    parts = [p.strip() for p in _SPLIT_RE.split(raw)]
    parts = [p for p in parts if p]

    if len(parts) > MAX_SEGMENTS:
        head = parts[: MAX_SEGMENTS - 1]
        tail = "\n".join(parts[MAX_SEGMENTS - 1 :]).strip()
        parts = head + ([tail] if tail else [])

    if not parts:
        # 只有附件（图/文件）时给一个空文本段，让调用方把附件发出去
        return False, ([""] if has_attachment else [])
    return False, parts
