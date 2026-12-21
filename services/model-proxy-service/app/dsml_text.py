"""DSML 原生调用标记的归一化（model-proxy 侧适配）。

模型（deepseek-v4-flash）会把训练期的工具调用标记写进 **content 正文**，形如：

    <||DSML|| calls>
    <||DSML|| invoke name="shell">
    <||DSML|| parameter name="command" string="true">ls -la</||DSML|| parameter>
    </||DSML|| invoke>
    </||DSML|| calls>

本系统只认文本协议 `工具调用:名字|参数…`，orchestrator 的解析器不认这套标记。

处理原则（2026-12-22 修复后）：
1. 正文已有 `工具调用:` 行 → 只把标记剥掉（模型已用协议表达，标记是重复/噪声）；
2. 正文没有 → 把能解析出的 invoke（无论有没有 calls 外壳）转成 `工具调用:工具名|参数`
   追加到原文末尾；
3. **识别不出 invoke 时，原文原样保留**——绝不把正文清成空串（旧版会把裸 invoke
   直接删掉、或 calls 块里 invoke 正则没匹配上就整块删掉，出现 558 -> 0 字符，下游
   报「因不知名原因输出已丢失」）。任何情况下非空输入都不会变空。

兼容 **ASCII `|` 与全角 `｜`（U+FF5C）** 两种竖线、`calls` / `tool_calls` / `function_calls`、
invoke/parameter 上的任意属性（如 `string="true"`）。

> 踩过的坑：线上真实输出用的是**全角竖线** `<｜｜DSML｜｜ calls>`，第一版正则只写了
> ASCII `\|`，于是整个标记原样漏过（模型输出 150 token 的标记块，一条都没被清掉）。
"""

from __future__ import annotations

import re

# 竖线：ASCII `|` 或全角 `｜`（U+FF5C），允许 1~2 个（真实输出常见双竖线）
_BAR = r"[|｜]"
_OPEN = r"<" + _BAR + r"{1,2}\s*DSML\s*" + _BAR + r"{1,2}"
_CLOSE = r"</" + _BAR + r"{1,2}\s*DSML\s*" + _BAR + r"{1,2}"

_CALLS_RE = re.compile(
    _OPEN + r"\s*(?:tool_)?(?:function_)?calls\s*>(.*?)"
    + _CLOSE + r"\s*(?:tool_)?(?:function_)?calls\s*>",
    re.S | re.I,
)
# invoke：name 前后允许任意属性（旧正则要求 name 后面紧接 '>'，多一个属性就匹配不上）
_INVOKE_RE = re.compile(
    _OPEN + r"\s*invoke\b([^>]*)>(.*?)" + _CLOSE + r"\s*invoke\s*>",
    re.S | re.I,
)
# parameter：name 与其它属性顺序不限
_PARAM_RE = re.compile(
    _OPEN + r"\s*parameter\b([^>]*)>(.*?)" + _CLOSE + r"\s*parameter\s*>",
    re.S | re.I,
)
# name="..." 属性（用于 invoke / parameter 的属性串）
_NAME_ATTR_RE = re.compile(r"""\bname\s*=\s*["']([^"']*)["']""")
# 任意残留标记（开/闭、带不带关键字、孤立的闭合标签都算）
_ANY_MARKER_RE = re.compile(_OPEN + r"[^>]*>|" + _CLOSE + r"[^>]*>", re.I)

_SHELL_TOOLS = {"shell", "run-shell", "command"}
_PROTOCOL_HEAD = "工具调用:"


def has_dsml(text: str) -> bool:
    """正文里是否出现 DSML 标记。"""
    return bool(_ANY_MARKER_RE.search(str(text or "")))


def _protocol_line(tool_name: str, params: list[tuple[str, str]]) -> str:
    if tool_name in _SHELL_TOOLS and len(params) == 1 and params[0][0] == "command":
        return f"工具调用:shell|{params[0][1]}"
    args = "|".join(value for _, value in params)
    return f"工具调用:{tool_name}|{args}" if args else f"工具调用:{tool_name}"


def _extract_invokes(block: str) -> list[str]:
    """从一段文本里解析 invoke → 协议行；解析不出的 invoke 忽略（由调用方兜底）。"""
    lines: list[str] = []
    for invoke in _INVOKE_RE.finditer(str(block or "")):
        name_match = _NAME_ATTR_RE.search(invoke.group(1) or "")
        name = (name_match.group(1) or "").strip() if name_match else ""
        if not name:
            continue
        params: list[tuple[str, str]] = []
        for p in _PARAM_RE.finditer(invoke.group(2) or ""):
            p_name_match = _NAME_ATTR_RE.search(p.group(1) or "")
            if not p_name_match:
                continue
            params.append(
                ((p_name_match.group(1) or "").strip(), (p.group(2) or "").strip())
            )
        lines.append(_protocol_line(name, params))
    return lines


def adapt_text(text: str) -> str:
    """把 DSML 标记归一化；拿不准时保留原文，绝不返回空串。"""
    raw = str(text or "")
    if not raw or not _ANY_MARKER_RE.search(raw):
        return raw

    converted: list[str] = []

    def _repl_calls(match: re.Match) -> str:
        converted.extend(_extract_invokes(match.group(1) or ""))
        return ""

    out = _CALLS_RE.sub(_repl_calls, raw)

    # 裸 invoke（没有 calls 外壳 / 外壳没匹配上）：能解析就转协议行（旧版直接删掉）
    def _repl_invoke(match: re.Match) -> str:
        converted.extend(_extract_invokes(match.group(0)))
        return ""

    out = _INVOKE_RE.sub(_repl_invoke, out)

    has_protocol_line = _PROTOCOL_HEAD in out

    # 识别不出任何 invoke、正文也没有协议行 → 原文原样保留
    if not converted and not has_protocol_line:
        return raw

    out = _ANY_MARKER_RE.sub("", out)  # 残余标记（含孤立闭合标签）
    out = "\n".join(line.rstrip() for line in out.splitlines()).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)

    if converted and not has_protocol_line:
        tail = "\n".join(converted)
        out = f"{out}\n{tail}".strip() if out else tail

    # 底线：非空输入绝不变空
    return out if out.strip() else raw
