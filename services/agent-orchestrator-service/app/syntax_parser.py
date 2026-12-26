"""
从原 core/Agent/syntax_parser.py 拆出并适配。

保留解析协议：
- 对话:target|content
- 工具调用:tool|arg1|arg2
- 工具调用:shell|raw linux command
- 询问:xxx
- 切换:xxx
- 切换到xxx智能体
- 定时任务:类型|时间|内容

另含“伪指令”清理：`→tool: …` 这类箭头写法不是协议，历史注入前会被剔除
（成因见下方 `_MISFORMAT_DIRECTIVE_RE` 的注释）。
"""

from __future__ import annotations

import json
import re

# 伪指令（模型自己发明、从未被解析过的写法）：`→tool: …` / `←main: …` / `⇒alice: …`
#
# 已确认的成因：旧版 `main_memory` 把转交记录渲染成 `→{agent_id}: {content}`，
# main 每轮都能在「本次任务中的记忆」里读到它，于是把 `→tool: …` 当成
# `对话:tool|…` 的替代写法——之后一路复读该格式，却**从不真正转交**
# （`_find_command_block` 不认箭头，整段被当普通回复返回并原样记进历史，
# 历史又强化了这个错误示范，形成自锁）。
#
# 这里的处理是"三道一起上"：
# 1. 渲染改用不撞车的词（`render_dispatch_memory` / `render_return_memory`）；
# 2. 历史注入前剔除旧写法（`strip_misformatted_directives`），把已经污染的历史一次性洗掉；
# 3. 模型再写出箭头写法时进日志（`has_misformatted_directive`），不静默。
# 注意**说话人前缀**：历史里的正文会带 `<main>: ` 前缀（记历史时加的），
# 所以真实形态往往是 `<main>: →tool: …` —— 箭头前面还有一段前缀。
# 正则必须容忍它，否则线上这条规则会整条落空（实测踩过）。
_SPEAKER_PREFIX_RE = r"(?:<[^>\n]{1,64}>[ \t]*[:：][ \t]*)?"
_MISFORMAT_DIRECTIVE_RE = re.compile(
    r"^[ \t]*" + _SPEAKER_PREFIX_RE + r"[ \t]*(?:→|←|⇒|➔|➜)"
    r"[ \t]*[A-Za-z0-9_.\-]{1,32}[ \t]*[:：][ \t]*"
)


def render_dispatch_memory(target_agent_id: str, content: str) -> str:
    """main 的「本次任务记忆」里，一条**已转交**记录。刻意不用 `id:` 前缀。"""
    return f"【已转交 {target_agent_id}】{content}"


def render_return_memory(agent_id: str, output: str) -> str:
    """main 的「本次任务记忆」里，一条**已返回**记录。"""
    return f"【{agent_id} 返回】{output}"


def has_misformatted_directive(text: str) -> bool:
    """文本里是否出现伪指令行（用于打日志，不参与任何解析）。"""
    return any(_MISFORMAT_DIRECTIVE_RE.match(line) for line in str(text or "").splitlines())


def strip_misformatted_directives(text: str) -> str:
    """剔除伪指令行（`→agent: …` 这类）。

    只做**历史注入前**的清洗，不改存储：库里保留模型当时真实说了什么，
    但喂给模型的历史里不再出现这种格式 —— 否则模型会一直照着它学
    （`_find_command_block` 不认箭头，这些行从来没被当成指令执行过）。

    整行删除而不是"去掉前缀保留正文"：与真指令的行为对齐
    （真指令被解析时，记录的也只有它前面的说明文本）。
    """
    raw = str(text or "")
    if not raw:
        return raw
    lines = raw.splitlines()
    kept = [line for line in lines if not _MISFORMAT_DIRECTIVE_RE.match(line)]
    if len(kept) == len(lines):
        return raw
    return "\n".join(kept).strip()


_COMMAND_NAMES = ("对话", "工具调用", "切换", "模式", "定时任务", "世界书")
_COMMAND_LINE_RE = re.compile(
    r"^\s*(?:[-*•`]\s*)?(?:" + "|".join(map(re.escape, _COMMAND_NAMES)) + r")\s*:"
)
_SHELL_TOOL_NAMES = {"shell", "run-shell", "command"}
# 内容类工具：最后一个参数可能包含 | 和换行，需用 split("|", 2) 保留
# browser 的 eval 参数是一段 JS，里面可能含 |（字符串拼接/正则）；必须整体保留
_CONTENT_TOOLS = {"file-write", "codex", "browser", "ask-lead", "talk-lead"}
# 位置敏感工具：保留空槽，保证 fetch 参数不错位
_POSITIONAL_TOOLS = {"fetch"}
_PRIORITY_SHELL_RE = re.compile(r"^\s*(?:[-*•`]\s*)?工具调用\s*:\s*shell\s*\|\s*(.*)$")
# 用于在文本任意位置（非行首）匹配指令关键字，处理模型先说一段话再输出指令的场景
_INLINE_COMMAND_RE = re.compile(
    r"(?:对话|工具调用|切换|定时任务|世界书)\s*:"
)
_INLINE_SHELL_RE = re.compile(r"工具调用\s*:\s*shell\s*\|\s*")
# 询问指令：必须是独立关键字，前面不能是汉字/字母/数字，
# 避免「请询问:」「我询问:」「想询问:」这类自然语言被误判为询问指令。
_QUESTION_CMD_RE = re.compile(r"(?<![一-龥A-Za-z0-9])询问\s*:\s*(.*)$", re.S)
# 指令关键字的起始位置，用于提取指令前的说明文本（中间过程转发给用户）。
# **必须与 _find_command_block 的口径一致：只认行首**（可带前导空白与列表符）。
# 反例（真实事故）：正文里写了 `对话:` 这种带反引号的词，未锚定时会被当成指令起点，
# 说明文本被从词中间截断推给用户（"…反而把" 之后全丢），而指令本身又没被识别。
# 询问仍按它自己的边界规则（任意位置，但前面不能是汉字/字母/数字）。
_INSTRUCTION_START_RE = re.compile(
    r"^[ \t]*(?:[-*•`]\s*)?(?:对话|工具调用|切换|模式|定时任务|世界书)\s*:"
    r"|(?<![一-龥A-Za-z0-9])询问\s*:"
    r"|^[ \t]*切换到\w+智能体",
    re.MULTILINE,
)


def _clean_shell_command(command: str) -> str:
    """去掉模型用反引号包裹 shell 指令时残留的尾部反引号。

    仅在反引号数量为奇数时清理（反引号包裹场景），
    避免误伤 shell 命令替换（如 echo `date`）中的合法反引号。
    """
    command = (command or "").strip()
    if command.count("`") % 2 == 1:
        command = command.rstrip("`").rstrip()
    return command


def clean_ai_thinking(text: str) -> str:
    """彻底清洗 AI 思考内容，防止语法解析误触发"""
    if not text or not isinstance(text, str):
        return ""
    if "</think>" in text:
        text = text.split("</think>")[-1]
    return text.strip()


# 模型自己写出的"首段"：可带时间戳 + 自己的 id，形如
#   `[10-28 23:09] <main>: …` / `<main>: …`
# 这是它在模仿历史注入格式（history_time_stamp + 说话人前缀），会污染回复；
# 尤其定时任务轮，它编的时间戳和实际触发时间对不上。
# 冒号**可省略**：模型有时只写 `<main>正文` 或整个包一层 `<main>…</main>`，
# 冒号版本没匹配上时，指令就不再处于"行首"而解析失败，工具调用会被当正文发出去。
_SELF_PREFIX_RE = re.compile(
    r"^[ \t]*(?:\[[^\]\n]{1,32}\][ \t]*)?<(?P<who>[^>\n]{1,64})>[ \t]*(?:[:：][ \t]*)?"
)


def strip_self_prefix(text: str, agent_id: str) -> str:
    """去掉模型自己加的开头归属（只清**自己**，别人的发言不动）。

    - `[10-28 23:09] <main>: 你好` → `你好`（agent_id == "main"）
    - `<main>: 你好` / `<main>你好` → `你好`（冒号可省略）
    - `<main>工具调用:…</main>` → `工具调用:…`（连闭合标签一起去掉，
      否则指令不在行首，解析不到就会被当正文发给用户）
    - `[10-28 23:09] <luna>: 她说…` → 原样（那是引用别人）
    - 无前缀 → 原样
    """
    raw = str(text or "")
    who = str(agent_id or "").strip()
    if not raw or not who:
        return raw
    match = _SELF_PREFIX_RE.match(raw)
    if not match:
        return raw
    if match.group("who").strip().lower() != who.lower():
        return raw
    body = raw[match.end():]
    # 整体被包了一层 `<main>…</main>`：把闭合标签也去掉
    closing = re.compile(r"</" + re.escape(match.group("who").strip()) + r">\s*$", re.IGNORECASE)
    body = closing.sub("", body)
    return body.strip()


# 模型有时把协议名/整条指令包进 markdown 强调符：
#   **工具调用:web-search|关键词|10**      **对话:target|content**
#   **工具调用**:x          *工具调用:x*       __对话:y__
# 这些写法会让行首解析失配，退化成 inline 匹配，并把结尾的 ** 吃进参数。
_PROTO_WORDS = r"工具调用|对话|询问|切换|模式|定时任务|世界书"
_EMPH = r"(?:\*{1,3}|_{1,3})"
# 协议名前面的强调符：**工具调用:  ->  工具调用:
_EMPH_BEFORE_PROTO_RE = re.compile(rf"{_EMPH}\s*(?=(?:{_PROTO_WORDS})\s*[:：])")
# 协议名后面、冒号前面的强调符：工具调用**:  ->  工具调用:
_EMPH_AFTER_PROTO_RE = re.compile(rf"({_PROTO_WORDS})\s*{_EMPH}\s*(?=[:：])")
# 行尾强调符（整条指令被包裹时）：工具调用:x|y**  ->  工具调用:x|y
_TRAIL_EMPH_RE = re.compile(rf"\s*{_EMPH}\s*$")
_COMMAND_TAIL_RE = re.compile(rf"^(?:{_PROTO_WORDS})\s*[:：]")
# 参数值的终止符：inline 匹配可能把 `** 后面的正文` 一起吃进来
_VALUE_STOP = ("**", "__")


def _cut_at_emphasis(value: str) -> str:
    """参数值里出现**不配对**的强调符就截断（那是包裹指令的残骸，后面属于正文）。

    配对出现（如 `对话:t|**重要**内容`）视为正文里的粗体，原样保留。
    """
    for mark in _VALUE_STOP:
        if value.count(mark) % 2 == 1:
            idx = value.find(mark)
            if idx > 0:
                return value[:idx].rstrip()
    return value.rstrip()


def strip_emphasis_wrapping(text: str) -> str:
    """去掉包在协议指令外面的 markdown 强调符，正文其它内容不动。"""
    raw = str(text or "")
    if not raw:
        return raw
    raw = _EMPH_BEFORE_PROTO_RE.sub("", raw)
    raw = _EMPH_AFTER_PROTO_RE.sub(r"\1", raw)
    out = []
    for line in raw.splitlines():
        stripped = line.strip()
        if _COMMAND_TAIL_RE.match(stripped.lstrip("*-•` ")):
            line = _TRAIL_EMPH_RE.sub("", line)
        out.append(line)
    return "\n".join(out)


def strip_stray_emphasis(text: str) -> str:
    """去掉正文里残留的 ** / __（markdown 不会渲染，念出来就是一堆星号）。"""
    return re.sub(r"\*\*|__", "", str(text or ""))


def _normalize_text(text: str) -> str:
    # **工具调用:…** / **对话**:… 这类 markdown 包裹先剥掉，否则行首解析失配
    text = strip_emphasis_wrapping(text)
    text = (text or "").replace("：", ":").strip()
    # 兼容模型把协议关键字顺序写反：调用工具:xxx → 工具调用:xxx
    # （否则 _find_command_block 匹配不到，工具调用会被当成普通回复直接返回）
    text = text.replace("调用工具:", "工具调用:")
    return text


def extract_command_prefix(full_text: str) -> str:
    """
    提取第一条指令关键字之前的说明文本。

    例：好的，我先搜索一下。工具调用:web-search|关键词|10
    → 好的，我先搜索一下。
    指令在行首（或没有指令）时返回空串。
    """
    if not full_text:
        return ""
    match = _INSTRUCTION_START_RE.search(full_text)
    if not match:
        return ""
    prefix = full_text[: match.start()]
    # 指令若以列表符（- * •）起始，去掉前缀末尾的列表符
    prefix = re.sub(r"[-*•`]\s*$", "", prefix).strip()
    return prefix


def _is_command_line(line: str) -> bool:
    return bool(_COMMAND_LINE_RE.match(line or ""))


def _find_command_inline(full_text: str, command_name: str) -> str | None:
    """
    行首匹配失败时的 fallback：在文本任意位置搜索指令关键字。

    处理部分模型喜欢先说一段话再输出指令的场景，例如：
        好的，我来帮您处理这个问题。对话:target|content
    """
    pattern = re.compile(rf"{re.escape(command_name)}\s*:\s*")
    match = pattern.search(full_text)
    if not match:
        return None

    start = match.end()
    remaining = full_text[start:]

    # 截取到下一个指令关键字或文本末尾
    next_match = _INLINE_COMMAND_RE.search(remaining)
    if next_match:
        value = remaining[:next_match.start()].strip()
    else:
        value = remaining.strip()
    value = _cut_at_emphasis(value)

    return value or None


def _find_command_block(full_text: str, command_name: str, allow_multiline: bool = False) -> str | None:
    """
    查找行首协议指令。

    注意：`询问:` 不使用本函数；它按兼容原逻辑的方式在最后判断，
    只要文本任意位置出现 `询问:`，就取其后的全部内容作为用户可见问题。
    """
    pattern = re.compile(rf"^\s*(?:[-*•`]\s*)?{re.escape(command_name)}\s*:\s*(.*)$")
    lines = full_text.splitlines() or [full_text]

    for index, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue

        value_lines = [_cut_at_emphasis(match.group(1).strip())]
        if allow_multiline:
            for extra_line in lines[index + 1:]:
                if _is_command_line(extra_line):
                    break
                value_lines.append(extra_line.rstrip())

        value = "\n".join(value_lines).strip()
        return value or None

    # 行首匹配失败时，原来会退回"整段任意位置"的匹配（兼容「先说一句话再挂指令」）。
    # 按要求收紧为**只认行首**：先注释掉观察几天，确认无碍后再决定删或恢复。
    # 恢复：取消下面这行注释，并去掉 `return None`。
    # return _find_command_inline(full_text, command_name)
    return None


def _find_question_tail(full_text: str) -> str | None:
    """
    兼容 `询问:xxx` 的原始宽松写法。

    和其他协议不同，`询问:` 允许出现在段落中间（前面是标点/空白）；
    但「询问:」必须是独立指令关键字，前面不能是汉字/字母/数字，
    避免「请询问:」「我询问:」等自然语言被误判为询问指令。
    """
    match = _QUESTION_CMD_RE.search(full_text)
    if not match:
        return None
    return match.group(1).strip()


def _parse_tool_call(tool_line: str) -> dict | None:
    """
    解析工具调用。

    普通工具继续使用 `|` 分隔参数：
        工具调用:file-read|a.txt

    shell 类工具只按第一个 `|` 切分，后面的内容作为原始 shell command
    完整保留，避免 `ps aux | grep python` 里的管道被协议层吞掉。

    fetch 系列工具（fetch / fetch-outline）保留空槽，保证位置参数不错位：
        工具调用:fetch|url|GET||问题
        → args = ["url", "GET", "", "问题"]（query 落在第 5 个位置）
    """
    if not tool_line:
        return None

    # 兼容模型用反引号包裹指令/参数（如 工具调用:xxx|内容`），避免污染参数
    tool_line = tool_line.strip().strip("`")

    first_part = tool_line.split("|", 1)[0].strip()
    if not first_part:
        return None

    if first_part in _SHELL_TOOL_NAMES:
        command = ""
        if "|" in tool_line:
            _, command = tool_line.split("|", 1)
        command = command.strip()
        if not command:
            return None
        return {
            "tool": first_part,
            "args": [command],
            "kwargs": {"command": command},
        }

    if first_part in _CONTENT_TOOLS:
        # 内容工具的最后一个参数可能包含 | 和换行，
        # 用 split("|", 2) 保留第二个 | 之后的所有内容作为最后一个参数
        parts = tool_line.split("|", 2)
        tool_name = parts[0].strip()
        args = [p.strip().strip("`") for p in parts[1:] if p.strip().strip("`")]
        if not tool_name:
            return None
        return {
            "tool": tool_name,
            "args": args,
            "kwargs": {},
        }

    if first_part in _POSITIONAL_TOOLS:
        # 位置敏感工具：保留空槽，避免 fetch|url|GET||问题 的 query 错位
        parts = tool_line.split("|")
        tool_name = parts[0].strip()
        args = [p.strip().strip("`") for p in parts[1:]]
        if not tool_name:
            return None
        return {
            "tool": tool_name,
            "args": args,
            "kwargs": {},
        }

    parts = tool_line.split("|")
    tool_name = parts[0].strip()
    args = [p.strip().strip("`") for p in parts[1:] if p.strip().strip("`")]
    if not tool_name:
        return None
    return {
        "tool": tool_name,
        "args": args,
        "kwargs": {},
    }


def _find_priority_shell_call(full_text: str) -> tuple[str, dict] | tuple[None, None]:
    """
    最高优先级识别 `工具调用:shell|...`。

    shell 命令本身经常包含 `|`、`>`、`&&`、`;` 等 shell 语法，
    因此不能等普通工具协议解析。只要任何一行命中 `工具调用:shell|`，
    就把它视作本轮唯一工具调用，并保留其后的原始命令文本。

    如果 shell 命令写成多行，则会继续读取后续非协议行，直到遇到
    下一条 `对话:` / `工具调用:` / `切换:` / `定时任务:`。
    """
    lines = full_text.splitlines() or [full_text]

    for index, line in enumerate(lines):
        match = _PRIORITY_SHELL_RE.match(line)
        if not match:
            continue

        command_lines = [match.group(1).strip()]
        for extra_line in lines[index + 1:]:
            if _is_command_line(extra_line):
                break
            command_lines.append(extra_line.rstrip())

        command = _clean_shell_command("\n".join(command_lines))
        if not command:
            return None, None

        tool_line = f"shell|{command}"
        return tool_line, {
            "tool": "shell",
            "args": [command],
            "kwargs": {"command": command},
        }

    # 行首匹配失败时，原来会退回"整段任意位置"的匹配（同 _find_command_block）。
    # 按要求收紧为**只认行首**：先注释掉观察几天。
    # 恢复：取消下面这行注释，并去掉 `return None, None`。
    # return _find_priority_shell_inline(full_text)
    return None, None


def _find_priority_shell_inline(full_text: str):
    """_find_priority_shell_call 的内联 fallback。处理 shell 命令出现在段落中间的场景。"""
    match = _INLINE_SHELL_RE.search(full_text)
    if not match:
        return None, None

    remaining = full_text[match.end():]
    next_match = _INLINE_COMMAND_RE.search(remaining)
    if next_match:
        command = _clean_shell_command(remaining[:next_match.start()])
    else:
        command = _clean_shell_command(remaining)

    if not command:
        return None, None

    tool_line = f"shell|{command}"
    return tool_line, {
        "tool": "shell",
        "args": [command],
        "kwargs": {"command": command},
    }



# 模型有时会用 XML 风格的 `<tool-call>…</tool-call>` 包一条工具调用
# （尤其是从别的 agent 框架迁移来的提示词习惯）。它不在我们的协议里，
# 原样留在正文里既不会执行，用户还会看到一坨标签。
# 处理方式：把块内容提取出来，转换成 `工具调用:<内容>` 追加到正文末尾，
# 让后面的解析逻辑照常吃；正文里不留标签。
# 变体：<tool-call> / <tool_call> / <toolcall> / <tool> / <function_call> / <function>
# （模型见过的框架格式各不相同，统一按"文本化工具调用"提升成协议行）
_TOOL_TAG = r"(?:tool[-_\s]?call|function[-_\s]?call|tool|function)"
_TOOL_CALL_BLOCK_RE = re.compile(
    r"<\s*" + _TOOL_TAG + r"\s*>(.*?)<\s*/\s*" + _TOOL_TAG + r"\s*>",
    re.IGNORECASE | re.DOTALL,
)


def promote_tool_call_blocks(text: str) -> str:
    """把 `<tool-call>X</tool-call>` 提升成末尾的 `工具调用:X` 指令。

    - 单块/多块都支持；多块会逐行追加（解析层只取第一条，与既有限制一致）；
    - 块内如果是多行，压成一行（`工具调用:` 是单行指令）；
    - 没有块时原样返回（不做任何改写）。
    """
    raw = str(text or "")
    if not raw:
        return raw
    blocks = [m.strip() for m in _TOOL_CALL_BLOCK_RE.findall(raw)]
    if not blocks:
        return raw

    body = _TOOL_CALL_BLOCK_RE.sub("", raw).strip()
    lines: list[str] = []
    for block in blocks:
        if not block:
            continue
        one_line = " ".join(part.strip() for part in block.splitlines() if part.strip())
        # 块里已经写了协议名（常见：<toolcall>工具调用:x|y</toolcall>）就别再拼一层
        one_line = re.sub(r"^(?:工具调用|调用工具)\s*[:：]\s*", "", one_line)
        if one_line:
            lines.append(f"工具调用:{one_line}")
    if not lines:
        return body
    return (body + "\n\n" if body else "") + "\n".join(lines)


# 协议名（`对话:` / `工具调用:` 等）被 <...> / `...` / 代码块包起来的写法。
# 起因：模型的训练语料里有 DSML、`<tool-call>`、Claude 风格 `<tool_use>` 这类"文本化调用"，
# 在没有原生 function-calling 通道时会退化成带标记的文本。解析层只认行首协议名，
# 所以这里先把外层包裹剥掉，正文其它部分（含 `<main>:` 说话人前缀）不动。
_COMMAND_NAMES = ("工具调用", "对话", "询问", "切换")
_WRAP_OPEN_RE = re.compile(r"^\s*<\s*(工具调用|对话|询问|切换)\s*[:：]\s*(.*)$")
_WRAP_CLOSE_RE = re.compile(r"^\s*(?:>|</\s*(?:工具调用|对话|询问|切换)\s*>)\s*$")
_BACKTICK_LINE_RE = re.compile(
    r"^\s*(?P<mark>`{1,3}|~{1,3})?\s*(?P<body>(?:工具调用|对话|询问|切换)\s*[:：].*?)\s*(?P=mark)?\s*$"
)
_FENCE_ONLY_RE = re.compile(r"^\s*(?:```|~~~)\s*$")


def unwrap_command_wrappers(text: str) -> str:
    """把被 `<...>`/反引号/代码块包裹的协议行还原成裸协议行。没有包裹时原样返回。"""
    raw = str(text or "")
    if not raw:
        return raw
    lines = raw.splitlines()
    out: list[str] = []
    in_tag_wrap = False
    for line in lines:
        if in_tag_wrap:
            if _WRAP_CLOSE_RE.match(line):
                in_tag_wrap = False
                continue
            out.append(line)
            continue
        m = _WRAP_OPEN_RE.match(line)
        if m:
            name, rest = m.group(1), m.group(2)
            rest = rest.strip()
            if rest.endswith(">"):
                rest = rest[:-1].rstrip()
                out.append(f"{name}:{rest}" if rest else f"{name}:")
                continue
            in_tag_wrap = True
            out.append(f"{name}:{rest}" if rest else f"{name}:")
            continue
        if _FENCE_ONLY_RE.match(line):
            continue
        m2 = _BACKTICK_LINE_RE.match(line)
        if m2 and m2.group("mark"):
            out.append(m2.group("body").strip())
            continue
        out.append(line)
    return "\n".join(out)



# ── 标签化指令（2026-12-05）──────────────────────────────────────────────
# 模型喜欢用 <tool>…</tool> / <dialog>…</dialog> 这类"每种指令一个标签"的写法。
# 这里把已知标签块提升成行首协议，块外内容原样保留（仍是正文）。
# 不写标签、直接行首写协议的旧写法继续支持（兼容）。
_TAG_COMMANDS = {
    "tool": "工具调用", "工具调用": "工具调用",
    "dialog": "对话", "对话": "对话",
    "ask": "询问", "询问": "询问",
    "switch": "切换", "切换": "切换",
    "mode": "模式", "模式": "模式",
    "timer": "定时任务", "定时任务": "定时任务",
}
_TEXT_WRAP_TAGS = ("text", "reply", "正文", "回复")

_TAG_ALT = "|".join(sorted((re.escape(k) for k in _TAG_COMMANDS), key=len, reverse=True))
_TAG_BLOCK_RE = re.compile(
    r"<\s*(?P<tag>" + _TAG_ALT + r")(?P<attrs>[^>]*)>(?P<body>.*?)<\s*/\s*(?P=tag)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_TEXT_BLOCK_RE = re.compile(
    r"<\s*(?:" + "|".join(_TEXT_WRAP_TAGS) + r")>(.*?)<\s*/\s*(?:"
    + "|".join(_TEXT_WRAP_TAGS) + r")\s*>",
    re.IGNORECASE | re.DOTALL,
)
_ATTR_NAME_RE = re.compile(r"""name\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_ANY_CMD_PREFIX_RE = re.compile(r"^\s*(工具调用|对话|询问|切换|模式|定时任务)\s*[:：]\s*")

# 通用 XML 风格工具调用：<工具名>参数</工具名>（如 <shell>ls -la</shell>）。
# 只当标签名是 TOOL.json 里声明的工具名时才转换，避免把普通 HTML/XML 标签误当工具。
_GENERIC_TOOL_TAG_RE = re.compile(
    r"<\s*(?P<tag>[A-Za-z_][\w.-]{0,63})(?P<attrs>[^>]*)>(?P<body>.*?)<\s*/\s*(?P=tag)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_FALLBACK_TOOL_NAMES = frozenset({
    "shell", "fetch", "download", "dsh", "codex", "ask-lead", "browser",
    "image-view", "image-gen", "reply-image", "send-file", "viking-search",
    "web-search", "deepseek-web-search", "file-read", "file-write",
    "process-write", "process-remove",
})
_TOOL_NAMES_CACHE: dict = {"key": None, "names": frozenset()}


def _known_tool_names() -> frozenset[str]:
    """从 TOOL.json 读取工具名（按 mtime/size 缓存）；失败时退回核心工具名单。"""
    try:
        from app import config

        path = config.SYSTEM_PROMPT_DIR / "TOOL.json"
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if _TOOL_NAMES_CACHE.get("key") == key:
            return _TOOL_NAMES_CACHE["names"]
        data = json.loads(path.read_text(encoding="utf-8"))
        names: set[str] = set()
        for section in data.get("sections") or []:
            if not isinstance(section, dict):
                continue
            for tool in section.get("tools") or []:
                if isinstance(tool, dict):
                    name = str(tool.get("name") or "").strip().lower()
                    if name:
                        names.add(name)
        result = frozenset(names) | _FALLBACK_TOOL_NAMES
        _TOOL_NAMES_CACHE.update(key=key, names=result)
        return result
    except Exception:  # noqa: BLE001
        return _FALLBACK_TOOL_NAMES



# 私密块：内容不发给用户，但要留在会话历史里（带标签），并且参与记忆提取。
# 未闭合 → 不剥（当正文发出去，宁可多说也不静默丢内容）。
_SILENT_TAGS = ("silent", "aside", "not-send", "not_send", "无声", "内心")
_SILENT_ALT = "|".join(sorted((re.escape(t) for t in _SILENT_TAGS), key=len, reverse=True))
_SILENT_BLOCK_RE = re.compile(
    r"<\s*(?:" + _SILENT_ALT + r")\s*>.*?<\s*/\s*(?:" + _SILENT_ALT + r")\s*>",
    re.IGNORECASE | re.DOTALL,
)


def strip_silent_blocks(text: str) -> str:
    """剥掉 <silent>…</silent> 这类私密块（发送给用户的视图用）。

    - 只处理**闭合**块；未闭合原样保留（当正文）
    - 多个块、跨行都支持
    - 历史/记忆写入用的是原文，不经过这里
    """
    raw = str(text or "")
    if not raw or "<" not in raw:
        return raw
    cleaned = _SILENT_BLOCK_RE.sub("", raw)
    # 剥掉块后可能留下多余空行，压一下但不破坏正常段落
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def promote_tagged_commands(text: str, known_tools: set[str] | frozenset[str] | None = None) -> str:
    """把 <tool>/<dialog>/<ask>/<switch>/<mode>/<timer> 以及 <工具名>参数</工具名> 提升成行首协议。

    - 块内已写协议前缀 → 原样保留（尊重模型显式写法）
    - 块内没写前缀     → 用标签对应的指令名补上
    - <tool name="xxx"> → 补成 工具调用:xxx|<参数>
    - <shell>...</shell> 这类标签名是工具名的 → 补成 工具调用:shell|<参数>
    - 未闭合 / 未知标签 → 不动（当正文）
    - <text>/<reply>   → 只剥标签，内容仍算正文
    """
    raw = str(text or "")
    if not raw:
        return raw

    commands: list[str] = []
    tool_names = (
        frozenset(str(x).strip().lower() for x in known_tools if str(x).strip())
        if known_tools is not None
        else _known_tool_names()
    )

    def _stash(match: re.Match) -> str:
        tag = match.group("tag").strip().lower()
        attrs = match.group("attrs") or ""
        body = " ".join(line.strip() for line in (match.group("body") or "").splitlines() if line.strip())
        if not body:
            return ""
        command = _TAG_COMMANDS.get(tag, "")
        if _ANY_CMD_PREFIX_RE.match(body):
            commands.append(body)
            return ""
        attr_name = _ATTR_NAME_RE.search(attrs)
        if attr_name and command == "工具调用":
            commands.append(f"工具调用:{attr_name.group(1).strip()}|{body}")
            return ""
        commands.append(f"{command}:{body}" if command else body)
        return ""

    body_text = _TAG_BLOCK_RE.sub(_stash, raw)

    # 通用 XML 工具标签：<工具名>参数</工具名>（保留参数内换行，shell 多行命令才能跑）
    def _stash_tool_tag(match: re.Match) -> str:
        tag = match.group("tag").strip().lower()
        if tag not in tool_names:
            return match.group(0)
        attrs = match.group("attrs") or ""
        body = str(match.group("body") or "").strip()
        if not body:
            return match.group(0)
        if _ANY_CMD_PREFIX_RE.match(body):
            commands.append(body)
            return ""
        attr_name = _ATTR_NAME_RE.search(attrs)
        name = attr_name.group(1).strip() if attr_name else tag
        commands.append(f"工具调用:{name}|{body}")
        return ""

    body_text = _GENERIC_TOOL_TAG_RE.sub(_stash_tool_tag, body_text)

    if not commands:
        # 没有已知指令块时，至少把 <text>/<reply> 这类包裹剥掉
        return _TEXT_BLOCK_RE.sub(lambda m: m.group(1), body_text)

    body_text = _TEXT_BLOCK_RE.sub(lambda m: m.group(1), body_text).strip()
    joined = "\n".join(commands)
    return (body_text + "\n\n" + joined) if body_text else joined


def parse_syntax(agent, task):
    raw_text = task.consume_temp_dialog_output()
    raw_text = clean_ai_thinking(raw_text)
    # 标签化指令：<tool>/<dialog>/<ask>/<switch>/<mode>/<timer> → 行首协议
    raw_text = promote_tagged_commands(raw_text)
    # 旧写法兜底：`<tool-call>…</tool-call>` → 末尾 `工具调用:…`
    raw_text = promote_tool_call_blocks(raw_text)
    # `<工具调用:…>` / `工具调用:…` / 代码块包裹 → 还原成裸协议行
    raw_text = unwrap_command_wrappers(raw_text)
    full_text = _normalize_text(raw_text)

    reply = full_text
    prefix = extract_command_prefix(full_text)
    agent_call = None
    tool_call = None
    question = None
    timer_task = None
    switch_call = None

    # 最高优先级：shell 原始命令。
    # 只要命中 `工具调用:shell|...`，就不要再解析其它协议，避免 shell
    # 管道/重定向/多行命令被普通工具分隔逻辑或对话/切换逻辑干扰。
    priority_tool_line, priority_tool_call = _find_priority_shell_call(full_text)
    if priority_tool_call:

        task.begin_work_episode()   # 真的调工具了：把本轮请求补记进 tool_log（纯对话不记）
        task.tool_log.append("调用工具:" + priority_tool_line)
        stack_parts = []
        if task.tool_log:
            stack_parts.append("【本轮已执行的工具】\n" + "\n".join(task.tool_log))
        stack_content = "\n".join(stack_parts) if stack_parts else ""
        task.push_context(agent, stack_content, kind="tool")

        task.set_temp_dialog_output({
            "final_reply": reply,
            "reply": full_text,
            "prefix": prefix,
            "tool_call": priority_tool_call,
            "agent_call": None,
            "question": None,
            "timer_task": None,
            "switch_call": None,
        })
        return

    # 保持和原项目接近的优先级：先解析智能体调用。
    agent_line = _find_command_block(full_text, "对话", allow_multiline=True)
    if agent_line and "|" in agent_line:
        target_id, content = agent_line.split("|", 1)
        target_id = target_id.strip()
        content = content.strip()
        if target_id and content:
            agent_call = {
                "target_id": target_id,
                "content": content,
            }

    # 然后解析工具调用。
    tool_line = _find_command_block(full_text, "工具调用", allow_multiline=True)
    if tool_line:

        task.begin_work_episode()   # 同上（普通工具调用分支）
        task.tool_log.append("调用工具:" + tool_line)
        stack_parts = []
        if task.tool_log:
            stack_parts.append("【本轮已执行的工具】\n" + "\n".join(task.tool_log))
        stack_content = "\n".join(stack_parts) if stack_parts else ""
        task.push_context(agent, stack_content, kind="tool")

        tool_call = _parse_tool_call(tool_line)

    switch_target = None
    pure_switch = False

    # 切换智能体：更新默认智能体；若本轮只输出切换指令，则转成一次真实的 agent_call。
    switch_line = _find_command_block(full_text, "切换", allow_multiline=False)
    if switch_line:
        agent_id = switch_line.strip()
        if agent_id:
            switch_target = agent_id
            # 允许 preamble 文本：只要没有其他指令关键字，视为纯切换
            has_other = bool(
                _find_command_block(full_text, "对话")
                or _find_command_block(full_text, "工具调用")
                or _find_command_block(full_text, "模式")
                or _find_command_block(full_text, "定时任务")
                or _find_command_block(full_text, "世界书")
            )
            pure_switch = not has_other
            switch_call = {"target_id": agent_id, "pure": pure_switch}
            agent.set_default_agent(agent_id)

    # 切换到xxx智能体：也支持内联在段落中
    switch2_re = re.compile(r"切换到(\w+)智能体")
    match_switch2 = switch2_re.search(full_text)
    if match_switch2:
        agent_id = match_switch2.group(1).strip()
        if agent_id and not switch_target:
            switch_target = agent_id
            has_other = bool(
                _find_command_block(full_text, "对话")
                or _find_command_block(full_text, "工具调用")
                or _find_command_block(full_text, "模式")
                or _find_command_block(full_text, "定时任务")
                or _find_command_block(full_text, "世界书")
            )
            pure_switch = not has_other
            switch_call = {"target_id": agent_id, "pure": pure_switch}
            agent.set_default_agent(agent_id)

    # 模式切换：`模式:special` / `模式:`（空 = 回到 default）。
    # 与 `切换:` 的区别：模式不动 agent_id，会话 key 不变 → 上下文共用。
    mode_switch_name = ""
    mode_line = _find_command_block(full_text, "模式", allow_multiline=False)
    if mode_line is not None:
        mode_switch_name = (mode_line or "").strip() or "default"
    elif re.search(r"^\s*(?:[-*•`]\s*)?模式\s*:\s*$", full_text, re.MULTILINE):
        # `_find_command_block` 对空内容返回 None，但 `模式:`（空）应表示回到 default
        mode_switch_name = "default"

    if (
        switch_target
        and pure_switch
        and not agent_call
        and not tool_call
        and switch_target != getattr(agent, "id", "")
    ):
        # 纯切换不转交目标智能体，保持原始回复内容（reply 仍为 full_text）
        pass

    # 定时任务在询问之前判断，避免同时出现时被询问分支抢走。
    timer_line = _find_command_block(full_text, "定时任务", allow_multiline=False)
    if timer_line:
        # 统一格式（**严格按位置，不允许省略字段**）：
        #   定时任务:任务类别|智能体id|任务内容|开始时间|重复计划
        #
        # - 空字段就"留空"（提示词里约定），这里把每个字段两端空白一律 strip 掉
        #   （含全角空格 　 / NBSP），所以"打几个空格占位"等同"什么都不写"。
        # - 位置固定 → 不存在"省了 agent 还是省了 repeat"的猜测。
        # - 缺字段 / 内容为空 / 未知类别 → invalid（显式回执，不静默、不瞎猜）。
        parts = [p.strip() for p in timer_line.split("|")]
        task_type = (parts[0] if parts else "").strip()
        rest = parts[1:]
        timer_task = None

        def _invalid_timer_task(reason: str) -> dict:
            return {
                "task_type": "invalid",
                "content": reason,
                "agent_id": "",
                "time_str": "",
                "repeat_str": "",
                "trigger_timestamp": 0.0,
                "window_str": "",
                "raw": timer_line,
            }

        if task_type in ("delete", "query"):
            # query / delete 没有时间语义：`类型|<id>` 或 `类型|<agent_id>|<id>`
            if len(rest) >= 2:
                agent_id, content = rest[0], rest[1]
            elif len(rest) == 1:
                agent_id, content = "", rest[0]
            else:
                agent_id, content = "", ""
            if content:
                timer_task = {
                    "task_type": task_type,
                    "content": content,
                    "agent_id": agent_id,
                    "time_str": "",
                    "repeat_str": "",
                    "trigger_timestamp": 0.0,
                    "raw": timer_line,
                }
            else:
                timer_task = _invalid_timer_task(timer_line)

        elif task_type in ("submit_task", "send_message"):
            # 严格位置：类型|agent|内容[|时间[|重复]]
            if len(rest) < 2:
                timer_task = _invalid_timer_task(timer_line)
            else:
                agent_id, content = rest[0], rest[1]
                start_time = rest[2] if len(rest) > 2 else ""
                repeat_str = rest[3] if len(rest) > 3 else ""
                # 第 6 参（可选）：执行时段，如 09:00-22:00；到点不在时段内则跳过不执行
                window_str = rest[4] if len(rest) > 4 else ""
                if content:
                    timer_task = {
                        "task_type": task_type,
                        "time_str": start_time,
                        "repeat_str": repeat_str,
                        "window_str": window_str,
                        "trigger_timestamp": 0.0,
                        "content": content,
                        "agent_id": agent_id,
                        "raw": timer_line,
                    }
                else:
                    timer_task = _invalid_timer_task(timer_line)

        else:
            # 未知类别：显式报错，别静默吞掉（否则用户完全没反馈）
            timer_task = _invalid_timer_task(timer_line)

    # 世界书（World Info）管理命令：与定时任务同级，先于询问判断。
    # 格式：
    #   世界书:add|关键词1,关键词2|内容|优先级|scope    （scope 省略=当前 agent；群组用 group:群组id）
    #   世界书:list
    #   世界书:update|条目id|新内容
    #   世界书:delete|条目id
    #   世界书:enable|条目id|true|false
    world_line = _find_command_block(full_text, "世界书", allow_multiline=False)
    world_info_task = None
    if world_line:
        parts = [p.strip() for p in world_line.split("|")]
        action = parts[0] if parts else ""
        if action == "list":
            world_info_task = {"action": "list", "args": []}
        elif action in ("add", "update", "delete", "enable") and len(parts) >= 2:
            world_info_task = {"action": action, "args": parts[1:]}
        else:
            world_info_task = {"action": "unknown", "args": parts[1:]}

    # 最后才判断询问：只有没有工具、智能体调用、定时任务、世界书命令时，才把
    # `询问:` 之后的全部内容作为最终用户可见问题。
    question_tail = _find_question_tail(full_text)
    if question_tail is not None and not tool_call and not agent_call and not timer_task and not world_info_task:
        question = question_tail
        reply = question

    reply = strip_stray_emphasis(reply)
    prefix = strip_stray_emphasis(prefix)
    if question:
        question = strip_stray_emphasis(question)

    task.set_temp_dialog_output({
        "final_reply": reply,
        "reply": full_text,
        "prefix": prefix,
        "tool_call": tool_call,
        "agent_call": agent_call,
        "mode_switch": mode_switch_name,
        "question": question,
        "timer_task": timer_task,
        "world_info_task": world_info_task,
        "switch_call": switch_call,
    })
