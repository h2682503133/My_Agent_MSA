# VRChat 渠道设计（近期计划）

> 定位：把「AI 输出 → VRChat 动作/文字」做成一条独立渠道（与 QQ / Web 并列），
> 让 AI 拥有一个**独立账号的 VRChat 化身**，与主人在同一实例里互动。
> 本文是实现依据：范围、能力边界、选型、接口契约、里程碑与验收。
> 配套阅读：`docs/长期计划.md` §6.6（VTube Studio 路线，暂不实施）。

---

## 0. 结论先行

| 结论 | 依据 |
|---|---|
| VRChat **没有**操纵 avatar 的官方 API，只有 OSC | 官方文档；OSC 只有"输入方向"（我们发指令给 VRChat） |
| OSC 驱动**不需要窗口前台/焦点** | `/input/*`、`/chatbox/*` 是游戏内输入层，非系统键鼠 |
| 房间内的**语音/文字拿不到结构化数据** | chatbox 只发不收；Vivox 无对外 API |
| 「AI 听见 / 看见」只能靠**本机旁路** | 抓自己客户端的音频 / 截自己客户端的窗口 |
| 「AI 进你的房间」有现成方案 | 好友事件 + 邀请/请求加入（第三方的 VRChat API 封装） |
| 双开是**环境问题**，与协议无关 | 两个 Steam 账号 → 两个 Windows 会话 |

**主线决策**：A 层（事件/入房/社交）用现成开源项目；B 层（AI 输出 → OSC）自研；
C 层（感知）后置，且**不走"网络捕获"**那条高风险路线。

---

## 1. 范围

### 做

- **B 层**：一个宿主侧 bridge，把"文本 / 动作意图"翻译成 OSC 发给 AI 的 VRChat 客户端；
- **B 层的安全边界**：动作白名单、时长上限、强制释放、`stop`；
- **A 层接入**：消费 VRChat 好友/进房事件作为触发，必要时让 AI 请求加入/接受邀请；
- **多开**：第二个 Steam 账号 + 第二个 Windows 会话，AI 客户端常驻后台；
- **渠道抽象**：把它做成 `channel=vrc`，与 QQ/Web 同级的入参/出参协议；
- **边界**：进房由主人手动完成（操作 AI 账号进入房间）；本渠道从「已在同一实例」开始，不实现自动进房 / 事件触发 / OCR 触发。

### 不做（明确排除）

- 改客户端、读内存、注入键盘鼠标（ToS + EAC）；
- VRChat "网络捕获"读 chatbox / 分玩家音轨（要管理员 + 关内存压缩 + 账号风险，官方实现自己都标注"account-risk"）；
- 让 AI 精确摆骨骼姿势（OSC 不接受外部骨骼输入，除非用 OSC Trackers，且需 avatar 开 FBT）；
- 公共世界乱走、无人值守挂机与真人互动（骚扰风险）；
- 直接抄 AGPL 项目的代码进本仓库（见 §11）。

---

## 2. 物理前提

1. **VRChat 只监听回环**：默认发往 `127.0.0.1:9000`、从 `127.0.0.1:9001` 接收指令 → bridge **必须跑在宿主**（与 `browser-cdp-relay` 同理）；集群侧只能通过宿主 HTTP 端口访问。
2. **两个客户端必须同实例**：AI 账号需要与主人是好友（或主人发邀请/给实例链接），并"请求加入"。
3. **双开 = 同会话两个实例**（已实测）：直接启动两个 `VRChat.exe`、各登一个 VRChat 账号；**OSC 端口必须用 `--osc=` 分开**（默认端口是全局单例）。
4. **显存**：桌面模式每实例约 2–4 GB；≤8 GB 卡建议改用第二台机器。
5. **窗口不可最小化**：`Windows.Graphics.Capture` 抓不到最小化窗口 → AI 客户端放**第二个虚拟桌面**，保持非最小化。

---

## 3. 能力矩阵

### 3.1 主人 → AI（AI 能感知什么）

| 交互 | 官方 | 旁路 | 备注 |
|---|---|---|---|
| 语音 | ❌ | 抓 AI 客户端音频 → VAD → ASR | 主通道；只听得到"附近"的人，多人重叠会糊 |
| chatbox 文字 | ❌（只发不收） | ①同机 OCR **主人窗口的输入框 HUD**（稳）②OCR AI 窗口里的 3D 气泡（脆） | 见 §7.3 |
| 进出房间 / 换 avatar / 换世界 | ❌ | 解析 VRChat 本地 `output_log` | 纯文本，适合做触发 |
| 好友上线 / 进房 | ❌ | 第三方 API 封装（A 层） | 文本事件，见 §5 |
| 走近 / 走远 | ❌ | 语音音量（近似距离）+ 画面 | 弱信号，够做"靠近了" |
| 手势 / 表情 | ❌ | 抓帧 → 动作识别 | 不建议做触发 |
| 点你 avatar / 摸头 | ❌ | 无 | 放弃 |

### 3.2 AI → 主人（主人能看到/听到什么）

| 输出 | 官方 | 备注 |
|---|---|---|
| chatbox 文字 | ✅ `/chatbox/input (text, sendImmediately, notification)` | 先 `/chatbox/typing true` 显示"正在输入" |
| 走路 / 转向 / 跳 | ✅ `/input/*`（轴 + 按钮） | **按住语义**，必须显式发 0 |
| 语音说话 | ❌ | TTS → 虚拟声卡 → VRChat 麦克风（常开）；注意降噪/门限 |
| 表情 / 歪头 / 身体 | ⚠️ | 仅限 avatar 作者做了 animator 参数；现有模型无头/身动作 |
| VRChat 内置 emote | ❓ | OSC 输入表里没有独立 emote 地址，需实测 |
| 换 avatar / 换世界 | ❌ | 无 OSC 入口 |

---

## 4. 生态盘点与选型

| 项目 | 星 | 许可 | 用途 | 结论 |
|---|---|---|---|---|
| [ggg123124/vrchat-assistant](https://github.com/ggg123124/vrchat-assistant) | 30★ | MIT | 好友/进房事件、邀请/请求加入、开房、世界检索，MCP 暴露；OTP/TOTP 自动重登、限流防封 | **A 层直接采用** |
| [HoppouAI/ProjectGabriel-Remastered](https://github.com/HoppouAI/ProjectGabriel-Remastered) | 32★ | AGPL-3.0 | 完整 agent：Gemini Live 实时语音 + 屏幕视觉 + OSC + 记忆 + 建图导航 + 动作生成 | 只作**参考实现**，不引入代码 |
| [gamio-22/vrchat-ai-agent](https://github.com/gamio-22/vrchat-ai-agent) | 19★ | 代码不公开 | 设计文档：OBS 虚拟摄像头取画面、Voicemeeter、OSCQuery、VMT 全身、单目深度辅助移动 | 架构参照 |
| [Dreaminko/VRCS](https://github.com/Dreaminko/VRCS) | 70★ | AGPL-3.0 | 字幕/翻译；实验性"VRChat 网络捕获"可读 chatbox、分玩家音轨 | **不采用**（账号风险） |
| [Sharrnah/whispering](https://github.com/Sharrnah/whispering) | 553★ | MIT | Whisper/faster-whisper 实时转写 + OSC + WebSocket | C 层 STT 首选 |
| [glorpette/vrchat-background-bot](https://github.com/glorpette/vrchat-background-bot) | 1★ | 待查 | VRChat 掉线自动重启（托盘） | 24/7 常驻参考 |
| [Krekun/vrchat-mcp-osc](https://github.com/Krekun/vrchat-mcp-osc) | 33★ | 双许可 | 唯一现成 OSC MCP，但停更、有 bug（`LookLeft` 当轴、工具内 sleep） | 只参考分层 |

---

## 5. 范围边界：进房不在本渠道内

**主人先手动操作 AI 账号进入房间**（同会话双开、双前台，两个窗口都可见），
本渠道只负责「已进入同一实例之后」的交互。因此：

- **不实现** `vrchat://launch`、不做实例链接输入、不接好友/进房事件；
- 不判断「AI 是否在房间 / 在哪个世界」——那是主人的操作范畴；
- bridge 启动时只做一件事：**探测 OSC 端口是否通**（`/vrc/state`），通即视为可交互。

### 5.1 将来若要恢复（判断依据）

只有同时满足以下两条才值得做自动进房：
1. 主人经常换世界，且不想每次手动带 AI；
2. 手动进房确实影响体验（比如频繁切窗口）。

届时再引入 [vrchat-assistant](https://github.com/ggg123124/vrchat-assistant)（MIT）：
好友上线/进房事件、请求加入/接受邀请、世界信息查询。

---

## 6. B 层：OSC bridge 设计

### 6.1 部署形态（复用现有中继链路）

```
k8s tool-runtime（集群）
  → 172.18.0.1:9351        （socat 容器发布端口，仿 mcp-relay）
  → host.docker.internal:9350（宿主 bridge，HTTP）
  → 127.0.0.1:9000         （VRChat 接收指令；bridge 发这里）
  ← 127.0.0.1:9001         （VRChat 回传参数；bridge 监听）

> 端口方向实测（2026-11-26）：VRChat 自己绑定 9000 接收指令，并把参数/avatar 变更发到 9001。
> 部分资料与此相反，以实测为准。
```

- 宿主 bridge：Python（`python-osc`）+ 标准库 HTTP，单进程、无状态、可选持久化动作队列；
- 集群侧：`tool-runtime` 加一个薄客户端 + `TOOL.json` 条目（不新建服务，避免多一个部署单元）；
- 可选：`gateway-lan` 暴露给 Web 面板手动测试。

### 6.2 HTTP 接口

| 方法 | 路径 | body | 说明 |
|---|---|---|---|
| POST | `/vrc/chat` | `{"text": str, "immediate": bool=true, "notify": bool=false, "typing_ms": int=0}` | 先发 typing，再发 chatbox；内部截断 + 限流队列 |
| POST | `/vrc/action` | `{"name": str, "args": {...}}` | 白名单动作（见 6.3） |
| POST | `/vrc/stop` | `{}` | 释放所有轴 + 清队列 |
| GET | `/vrc/state` | – | `{osc_ok, avatar, params_count, last_error}`（供健康检查与调试） |

### 6.3 动作白名单与 OSC 映射

| 动作 | 参数 | OSC | 说明 |
|---|---|---|---|
| `jump` | – | `/input/Jump` 1 → 0 | 脉冲，立刻释放 |
| `move` | `dir: forward/back/left/right`, `seconds: 0.2–3` | `/input/Vertical` 或 `/input/Horizontal` = ±1 | 定时发 0 |
| `turn` | `deg: -180..180` | `/input/LookHorizontal` = ±1，按标定换算时长 | 定时发 0 |
| `look` | `yaw: -1..1`, `pitch: -1..1`, `hold_ms` | `/input/LookHorizontal` + `/input/LookVertical` | 到点释放 |
| `use` / `grab` | `value: 0..1` | `/input/UseAxisRight` / `/input/GrabAxisRight` | 未核实是否够用 |
| `param` | `name`, `value` | `/avatar/parameters/<name>` | 严格按 avatar 参数表校验，类型/clamp |
| `emote_menu` | `side: left/right` | `/input/QuickMenuToggleLeft|Right` | 仅用于打开菜单，不保证能点到 emote |

> 待实测：`MoveHoldFB` / `SpinHold*` / `Comfort*` 等"hold 类"地址在当前版本的行为；`emote` 是否有独立地址。

### 6.4 安全规则（硬性）

1. 任何轴值动作都带 `max_duration`（默认 3s）与**到期自动发 0**；
2. `/vrc/stop` 必须能在 1 个 tick 内清空所有轴；
3. 连续移动总时长上限（默认 10s），超出需重新请求；
4. 参数写入前做**类型/值域校验**（bool 只发 0/1；float clamp；未知参数名拒绝）；
5. 所有失败返回 `{ok:false, error, hint}`，不静默成功；
6. 日志脱敏（不打印凭据、不打印完整音频/画面路径）。

### 6.5 chatbox 规则

- 字符上限（约 144，按当前版本核）→ 超长**截断并标记**；
- 限流（数秒级）→ bridge 内置队列，串行发送，最小间隔可配；
- `typing_ms` 用于"AI 正在想"的反馈，结束后必须发 `typing false`；
- 发送失败（VRChat 未开 OSC / 未登录）→ 明确报错，不当作成功。

### 6.6 动作协议行（沿用现有指令风格）

模型输出里允许附加动作行，与 `工具调用:` / `对话:` 并列：

```
动作:vrc|jump
动作:vrc|turn|90
动作:vrc|move|forward|1.5
动作:vrc|param|GestureLeft|1
```

解析规则：行首 `动作:`，`|` 分隔，第一个字段是渠道名（`vrc`）；未知渠道/未知动作 → 忽略并记录日志（不阻断本轮回复）。

---

## 7. C 层：感知（后置，按需启用）

### 7.1 音频 → 文本

- 捕获 AI 客户端的音频：**进程回环**（Win10 2004+）或虚拟声卡（VB-Cable / Voicemeeter）；
- 保留**双声道**：`pan=(R-L)/(R+L)` 做"转头对准"，`level` 做"距离/靠近"判断；
- ASR：本地 `faster-whisper`，或直接复用 `whispering`（MIT）；
- VAD + Smart Turn 判定说话结束；多人重叠时只取"最响的一路"，不追求分离。

### 7.2 窗口 OCR（读主人输入）

- 抓**主人自己的 VRChat 窗口**（同机），OCR 底部 **输入框 HUD**：位置固定、字号大、对比高；
- `Windows.Graphics.Capture` 可在窗口**非前台但非最小化**时抓；
- 限制：仅桌面模式；需固定 UI 缩放/分辨率；只读"正在输入"的内容。

### 7.3 视觉语义（低频）

- 进场 1 次、找人失败 1 次、需要判断"对方在做什么"时 1 次；
- 预算：≤ 0.2–1 次/秒 且每天几十次量级；
- **不做**逐 tick 截图丢 VLM。

### 7.4 廉价感知（控制环用，不依赖 VLM）

| 信号 | 实现 | 用途 |
|---|---|---|
| 画面差分 | 160×90 灰度 absdiff | 前进中画面静止 0.5s → 判定被挡 |
| 模板跟踪 | 320×180 `matchTemplate`（头部 32×64） | 目标方向 `dx` 与距离（框高） |
| 立体声定位 | 双声道 RMS | 转向对准、判断靠近 |
| 日志事件 | 解析 `output_log` | 谁进来了 / 谁走了 |

---

## 8. 多开（已实测：同会话原生多开，无需 Steam 双账号）

### 8.1 结论

VRChat **不需要**两个 Steam 账号、也不需要第二个 Windows 会话：**同一个 Windows 会话里
直接启动两个 VRChat 实例，各自登录不同的 VRChat 账号** 即可（主人在 `Asus` 会话里已实测通过）。

- Steam 只在**安装/更新**时用；日常启动 `VRChat.exe` 即可，两个实例互不影响；
- 账号是 **VRChat 账号**，与 Steam 账号解耦（AI 需要自己注册一个 VRChat 账号，并加主人为好友）；
- 之前设计的"第二 Windows 用户 + 快速用户切换 / 第二台机器"方案**作废**（保留在本节末尾仅作历史备选）。

### 8.2 必须处理的三件事（简化后真正的约束）

| # | 问题 | 处置 |
|---|---|---|
| 1 | **OSC 端口是全局单例**：VRChat 默认**绑定 9000 收**、**发到 9001**（实测），两个实例会撞 | 只给一个实例开 OSC；若要给 AI 实例换端口：`--osc=9010:127.0.0.1:9011`（VRChat 收 9010、发 9011），bridge 相应 `VRC_OSC_SEND_PORT=9010`、`VRC_OSC_RECV_PORT=9011` |
| 2 | **音频设备互相串**（两个实例都想用默认麦克风/扬声器） | 每个实例在 VRChat 设置里各选不同的输入/输出设备：<br>AI 输出 → 虚拟声卡 A（供 ASR 捕获）<br>AI 输入 → 虚拟声卡 B（供 TTS，接口先留空） |
| 3 | **显存/帧率**，两个实例共享一块 GPU | AI 实例 `-screen-width 960 -screen-height 540 -screen-fullscreen 0`、画质最低、30fps；必要时绑核显（Intel UHD） |

### 8.3 落地步骤

1. 用 AI 的 **VRChat 账号**登录一次，加主人为好友（VRChat 内好友，不是 Steam 好友）；
2. 建一个启动脚本（或快捷方式），给 AI 实例带上独立 OSC 端口与窗口参数：
   ```bat
   start "" "C:\Program Files (x86)\Steam\steamapps\common\VRChat\VRChat.exe" ^
     -screen-width 960 -screen-height 540 -screen-fullscreen 0 ^
     --osc=9010:127.0.0.1:9011
   ```
3. 在 AI 实例的 VRChat 设置里选好**独立的输入/输出音频设备**；
4. 主人正常启动自己的实例（默认端口 9000/9001）；
5. bridge 按 `VRC_OSC_SEND_PORT=9010` / `VRC_OSC_RECV_PORT=9011` 指向 AI 实例；默认端口则是 `9000` / `9001`；
6. 验证见 8.4。

### 8.4 验收

| 检查 | 判定 |
|---|---|
| 两个实例同时在同一个世界 | 互相看得到 avatar、听得到语音 |
| OSC 端口隔离 | 主人实例收不到 AI 的指令；bridge 发的 chatbox 只出现在 AI 实例 |
| 音频隔离 | AI 实例的输出只进虚拟声卡 A，主人听不到双份回声 |
| 显存 | 两实例 + 桌面应用后 `nvidia-smi` 剩余 ≥ 1 GB |
| 主人在前台操作主人实例时 | AI 实例照常执行 OSC（无需焦点） |
| 稳定性 | 连续 30 分钟不崩、不掉帧到个位数 |

### 8.5 历史备选（不采用，仅留档）

- 两个 Windows 用户 + 快速用户切换（FUS）：仅在"VRChat 账号无法同会话多开"时才需要；
- 第二台机器：仅在显存/性能不足时才需要。
- 注意：VM / Sandboxie 因 EAC 不可行。

---

## 9. 与现有服务的集成点

| 位置 | 改动 |
|---|---|
| `tool-runtime` | 新增 `vrc_client.py`（HTTP → bridge）+ `TOOL.json` 条目：`vrc-chat` / `vrc-do` / `vrc-stop`（权限档 L1） |
| 渠道抽象 | 新增 `channel=vrc`：入向 = **A 层空壳（预留）/ 可选感知**；出向 = chatbox + 动作 |
| 配置 | `config/vrc/bridge.json`（实例路径 / 启动参数 / 端口 / bridge 地址）；环境变量可覆盖：`VRC_BRIDGE_URL`、`VRC_OSC_SEND_PORT`（默认 9000）、`VRC_OSC_RECV_PORT`（默认 9001）、`VRC_CHATBOX_MAX_CHARS`、`VRC_ACTION_MAX_SECONDS`、`VRC_DRY_RUN` |
| 部署 | `deploy/vrc/`：`bridge.py`（宿主进程）+ `start-ai-instance.ps1`（带 `--osc` 的实例启动器）；**不放进容器** |
| 管理面板 | `admin-panel` 新增 `Pages/VRChatPage.xaml(.cs)` + `Services/VRChatService.cs`：两个实例的启停与进程状态、OSC 端口、音频设备选择、bridge 健康/日志、测试发送（chatbox / 走两步 / 跳 / 停）、**实例链接输入 + 加入**（替代 A 层） |
| 日志 | `chat_log` 记动作与 chatbox 文本；`debug_log` 记 OSC 发送/回包；面板另存 `logs/vrc-bridge.log` |

> **归属边界（已定）**：本渠道是「本项目的宿主侧运行时 + 核心渠道」，所以 **代码进本仓库、管理进 `admin-panel`**。
> 不放 `E:\github\My_Agent_Extension\Tools`：那里是「与核心无关的独立小工具」（LLBot群聊监控 / VoiceWakeBridge / ToolsHub 等），放过去会造成配置双份、版本漂移，且它仍需要 `TOOL.json` 与 `tool-runtime` 才能被模型调用。
> 只有将来要做「与 MSA 无关的通用 VRChat 工具」时，才拆到 Extension。

---

## 10. 里程碑

> 前置：主人手动双开 AI 账号并进入同一实例（不在本渠道范围内）。
>
> **M0 已落地（2026-11-26）**：`deploy/vrc/bridge.py` + `start-ai-instance.ps1` + `README.md`；自检与假 VRChat 联调通过，待真机（开启 OSC 后）验收。

| 阶段 | 内容 | 验收 |
|---|---|---|
| **M0**（1 天） | `deploy/vrc/bridge.py`：`/vrc/chat`、`/vrc/action`、`/vrc/stop`、`/vrc/state`；直连 AI 实例的 9010/9011 | 主人在自己窗口操作时，AI 实例仍能收到 chatbox、走两步、跳、停 |
| **M1**（2–3 天） | tool-runtime 工具（`vrc-chat` / `vrc-do` / `vrc-stop`）+ `动作:vrc|...` 协议行 + 权限档 | 模型能通过工具驱动 AI 实例；异常时 1s 内停 |
| **M2**（1–2 天） | `admin-panel` 的 `VRChatPage`：实例启停/端口/音频设备/bridge 健康/测试按钮 | 面板能替代命令行完成全部操作与自检 |
| **M3**（可选） | 感知：STT（或 OCR）+ 廉价感知闭环 | AI 能朝声音/目标转身、走到主人附近停下 |
| **M4**（可选） | 低频视觉语义 | 能回答「房间里有什么 / 对方在做什么」 |

---

## 11. 风险与边界

| 风险 | 处置 |
|---|---|
| 账号风控 | 只用 AI 账号；不刷屏、不批量加好友；A 层不使用 |
| 网络捕获读 chatbox（VRCS 路线） | **不采用** |
| 隐私（录音/画面） | 本地处理、不外传；房间内说明"这是 AI 账号、会转写语音" |
| 无人值守骚扰 | 仅在私人/好友+ 房间；主人在场才开；禁止自动跟随他人 |
| AGPL 传染 | Gabriel / VRCS 只读不抄；A 层选 MIT |
| EAC | 不做任何注入/内存/改客户端 |

---

## 12. 决策记录与剩余开放项

### 12.1 已定（2026-11-26）

| 问题 | 结论 |
|---|---|
| 进房 | **不在本渠道内**：主人手动操作 AI 账号进房；不实现 `vrchat://launch`、不接事件 |
| 主人运行模式 | **桌面模式**（VR 暂不考虑） |
| AI 账号 | 独立 VRChat 账号；好友关系已可添加（但进房不走邀请，手动即可） |
| TTS 语音 | **只保留接口，不实现**（虚拟麦克风通路见 §8.2-5） |
| 显存 | 同机双开已实测可行；按 §8.4 复核余量 |
| 多开方式 | **同会话原生多开**（两个 VRChat.exe，各登一个 VRChat 账号），无需 Steam 双账号/第二会话 |
| A 层 | **不做**：进房已移出范围，空壳接口也不留 |
| 触发 | 不做 OCR / 事件触发；交互从「已在同一实例」开始 |

### 12.2 剩余开放项

1. 双开 + 端口隔离 + 音频设备的实测复核（§8.4）；
2. AI 实例的看门狗：VRChat 崩溃/掉线后的自动重启策略（参考 `vrchat-background-bot`）；
3. chatbox 字符上限与限流的当前版本实测值（影响 §6.5 的截断与队列参数）；
4. M0 完成后是否先做一次端到端演示（chatbox + 走两步 + 停），再进 M1。

---

## 13. 参考

- VRChat OSC（官方，当前环境抓取超时，实现前请核对）：<https://docs.vrchat.com/docs/osc-overview>
- 输入控制：<https://docs.vrchat.com/docs/osc-as-input-controller>
- avatar 参数：<https://docs.vrchat.com/docs/osc-avatar-parameters>
- OSCQuery：<https://github.com/vrchat-community/oscquery>
- 生态项目见 §4。

---

## 14. 桌面模式身体追踪排查记录（2026-11-26）

目标：让 AI 的 avatar 在不改模型、桌面模式的前提下做出肢体动作（蹲、抬手、转身）。

### 14.1 试过的通道与结果

| 通道 | 做法 | 结果 |
|---|---|---|
| `/tracking/trackers/{1,2,3}/{position,rotation}` | 腰/左脚/右脚，位置+欧拉角，20/60/90Hz，含 head position 每帧 | **VRChat 收到（OSC Debug Console 可见），avatar 不动** |
| `/tracking/trackers/head/{position,rotation}` | 持续发头位置 + 旋转（yaw 摆动） | 不动 |
| `/tracking/vrsystem/{head,leftwrist,rightwrist}/pose` | 6 float（位置+旋转），ACCESS=1 | 不动 |
| `GestureLeft/GestureRight` 1..7 | 标准手势参数 | 不动（且会被真实输入覆盖） |
| `VRCEmote` 1..4 | 表情触发 | 不动 |
| `VF73_TC_current_tracking*` 强制置 1 | avatar 自己的追踪开关 | 被动画层覆盖回 0 |
| `/avatar/parameters/*`（Miku 的 OSCm 开关） | 115 个菜单开关 | 未逐个验证（名字被 VRCFury 编码） |

### 14.2 判定依据（为什么结论是"桌面模式不启动 IK"）

1. OSCQuery（`http://127.0.0.1:<port>`）列出 `/tracking/trackers/...` 节点 → 地址存在，`ACCESS=2` 可写；
2. VRChat 调试菜单（`2026.4.2`）**没有 Tracking / IK / Trackers 任何一页**；
3. `output_log` 全文搜 `tracker` / `IK` / `FullBody`：**0 命中**（追踪系统根本没启动）；
4. 追踪流运行时，`/input/Vertical` 仍能移动角色（若 IK 生效会与绝对坐标冲突）；
5. avatar 的 Tracking Control 在调试页显示全部 `Tracking`（模型侧允许），所以不是模型挡住；
6. 该 avatar 为 Legacy 面部（`Face tracking enabled: False`），`FT/v2/*` 参数无效。

### 14.3 已知可用的渠道（不受影响）

- `/chatbox/input`（说话，三参数 text/immediate/notification）
- `/input/Vertical|Horizontal|LookHorizontal|LookVertical|Jump|ToggleSitStand|QuickMenuToggle*|Use*/Grab*/Drop*` 等
- `/avatar/parameters/<name>`：仅作者暴露且未被 VRChat 覆盖的参数（如部分表情/道具开关）

### 14.4 若将来还要肢体动作，只剩两条

| 路线 | 要点 | 代价 |
|---|---|---|
| **VR 模式（SteamVR null driver）** | 装 SteamVR → 启用 null driver 假头显 → VRChat 以 VR 启动 → FBT 设置与 IK 出现 → `/tracking/trackers/*` 生效 | 装 SteamVR（~2 GB）+ 配置；逆向工程风险低 |
| **改 avatar（DesktopFBT 方案）** | 用 Unity 工具给 avatar 加同步参数与动画层（`P{档位}/{肌肉}_{bit}` 等），OSC 只发这些参数 | 需要 avatar 的 Unity 工程与上传权限；一次性配置，之后参数统一 |

参考实现：
- [IROHAuwu/DesktopFBT](https://github.com/IROHAuwu/DesktopFBT)（Apache-2.0）：`sync.py` 说明其同步参数编码；
- [Hotakacchi/WebcamFbt](https://github.com/Hotakacchi/WebcamFbt)：纯 OSC Trackers 发送端（要求 VRChat 处于 FBT 可用状态）。

### 14.5 结论

桌面模式下 VRChat 不运行 IK/追踪系统，`/tracking/trackers/*` 只是"收到了但没人用"。
因此**桌面模式 + 不改 avatar** 的组合无法实现肢体动作；先把说话与移动类动作做完整，
肢体动作作为独立议题，等 VR 或 avatar 改造。

---

## 15. 预设动作（VRCEmote）实测记录（2026-11-26）

### 15.1 结论

- **VRCEmote 是 VRChat 的标准表情槽位**（1..8），落在 avatar 的 animator 上；**槽位编号固定，动画内容由模型作者决定**；
- **不是所有模型都有**：有的模型根本没有 emote 参数，预设动作通道对它不存在；
- **参数路径不固定**：见过 `/avatar/parameters/VRCEmote` 与 `/avatar/parameters/Go/VRCEmote` 两种，必须动态发现；
- **它是开关式**：写入后一直保持，必须显式写 `0` 才关闭（不是一次性播放）。

### 15.2 三个模型的现象

| avatar | emote 参数路径 | 实测现象 |
|---|---|---|
| Miku 4 QUEST（`avtr_6845af21`） | `/avatar/parameters/VRCEmote` | 1 = 挥手；2 = 跪下鼓掌；写入后持续，需写 0 关闭 |
| Lumina［Eclipse Outfit］（`avtr_84607870`） | `/avatar/parameters/Go/VRCEmote` | 1 = 挥手；2 = 跪下鼓掌（与上面一致，印证“标准槽位”） |
| Unarmed KittysanOS（`avtr_e509512d`） | **无** | 没有 emote 参数；`Emoji` 是“周围漂浮表情”，作用有限 |

### 15.3 其它可写参数不等于可行动作

同一批测试里，以下参数**写入并被读回，但画面无变化**（或作用极小）：

- `Go/Crouch`、`Go/Prone`（Miku/Lumina）：读回 `true`，未观察到蹲/趴；
- `PreviewPose`、`Weapon`、`Shield`、`Poi`、`HUD`、`Osc`（KittysanOS）：读回成功，未见动作；
- `GestureLeft/Right`、`AFK`、`/tracking/vrsystem/*/pose`：OSCQuery 标为只读或写入无效果。

**教训：OSCQuery 的 `ACCESS` 只说明节点权限；“读回值改变”不等于“视觉生效”，必须画面确认。**

### 15.4 实现约定

- `bridge` 的 `emote` 动作**动态解析路径**（查 OSCQuery，找名字以 `VRCEmote` 结尾的 int 参数，结果缓存）；
- 模型没有该参数时返回 `this_avatar_has_no_emote_param`，不做猜测；
- 正文解析只接受**显式编号**：`⟦vrc:动作|3⟧`、`⟦vrc:动作|停⟧`；不写死中文动作名（每个模型不同）；
- 每条回复最多 1 个 emote，且播完由上层决定是否发 `0` 关闭（开关式）。

---

## 16. GoGoLoco 姿态系统实测：~~不可驱动~~（**已被 §17/§18 推翻，仅作踩坑记录**）

### 16.1 结论

`Go/*` 这一组参数是 **菜单状态的镜像（输出）**，用 OSC 写入虽然能改值、能读回，
但**动画层不会跟着切换姿态**。因此 Go 姿态系统**不纳入自动控制**。

### 16.2 证据

| 实验 | 结果 |
|---|---|
| 菜单“坐下”前后的全参数快照 diff | 只有 7–8 处变化：`Go/Pose False→True`、`Go/Float 0.25→0.13`、`Go/Mirror`、`TC 双脚 0→1` 等 |
| 按上述 diff 值用 OSC 复刻 | 第一次“像是坐下了”，后再复刻 **3 次全部无变化**（含 8 秒长保持），说明首次是菜单态的巧合 |
| 站立 ↔ 坐姿 三段循环（4s/8s/4s） | 全程无变化 |
| `Go/PoseRadial` 0→1 慢扫（`Pose=True` 前提） | 无变化 |
| `Go/PuppetX/Y` ±1.0（含 `Go/Action` / `Go/Pose` 激活） | 手部无变化 |
| `Go/Prone`、`Go/Crouch`、`Go/Station/Chair`、`Go/StandType` | 写入读回成功，画面无变化 |
| 手动用中键动手期间的全参数轮询 | 43 个参数**零变化** → 手部是本地输入，不经过 OSC |
| 手动走动期间轮询 | `VelocityX/Z/Magnitude`、`AngularY` 正常变化 → 移动是可观测的 |

### 16.3 顺带的关键认知

- **OSCQuery 的 `ACCESS` 只说明节点权限**，不代表写入会被动画层消费；
- **“读回值变了”≠“画面变了”**，本机有大量反例（Go 系、Gesture、AFK、PreviewPose、Weapon…）；
- 手/身体姿态属于**动画层内部状态**，参数快照里看不到，也无法复位；
- 唯一稳定的姿态类通道是 **`VRCEmote`**（且仅当模型实现了它）。

### 16.4 方法论（可复用）

- 想确认某个菜单动作对应哪些参数：**动作前后各拍一次全参数快照做 diff**
  （`deploy/vrc/snapshot.py save` / `diff`）；
- 想验证参数能否驱动：**必须肉眼确认**，只用读回会误判；
- 想验证某个操作是否经过 OSC：**操作期间全参数轮询**（`deploy/vrc/param_watch.py`），
  并与已知可控动作（如走动）做阳性对照。

### 16.5 追加实验：`VRCEmote` 高位编号（2026-11-26 晚）

录制“菜单反复坐下/站起”时的参数流，得到成对翻转：

```
VRCEmote: 0 ↔ 245（16 次）   Pose: True/False（15 次）
Mirror: True/False（15 次）   Float: 0.13/0.25（15 次）
TC 双脚: 1/0（15 次）
```

后续验证：

| 实验 | 结果 |
|---|---|
| `VRCEmote=245` 单发（6 秒） | **坐下成功**（唯一一次可靠成功） |
| `VRCEmote=245` 重复两次（各 8 秒） | 坐下成功，但之后**站不起来**（写 0 无效） |
| `VRCEmote=0 + Pose=False + Mirror=False + Float=0.25`（8 秒） | 未站起，手臂姿态仍然错乱 |
| `VRCEmote` 230–250 逐个 2 秒（21 档） | **全部无变化**，无法复现 245 的效果，也没有找到“站起”编号 |

**判定**：`VRCEmote` 高位值能偶发触发姿态（245 = 坐），但**不可复现、不可逆**，
会留下“手臂错乱、只能手动用菜单收拾”的坏状态。因此：

- **不在自动控制里使用 GoGoLoco 姿态或 VRCEmote 高位编号**；
- 若将来要用，前提是能稳定找到“进入/退出”成对编号，并确认退出后手臂正常。

### 16.6 最终结论：Go 系写入会造成不可恢复的姿态错乱

多轮实验后确认：

1. **写入会被动画层“部分接受”**：`VRCEmote=245` 成功坐下一次；但随后的复位尝试让**手臂、双脚依次错乱**；
2. **参数回到站立默认值，画面仍错乱**——把当前 256 个参数与“站起”时的参数逐项对比，
   只有物理抖动和缓存值不同（`BangsPull_Angle`、`Go/FloatSave`），
   但视觉状态与参数已脱钩；
3. **OSC 无法复位**：`VRCEmote=0`、`Pose=False`、`Float=0.25`、`PoseRadial=0`、
   `StandType=0`、`StandIdle=0`、触发挥手强制 idle —— 全部试过，均不能恢复；
4. **唯一可靠复位**：游戏内菜单点一次 Stand，或切换一次 avatar（动画层重建）。

**结论（生产约束）**：

- **禁止写入 `Go/*` 以及 `VRCEmote > 8`**——会造成“参数正常、动画错乱、无法自愈”的状态；
- 允许的写入仅限：`VRCEmote 0..8`（预设动作，开关式，用完写 0）、以及 `/input/*` 移动类；
- 任何“试参数”的实验都应先确认能**用菜单复位**，再在非主用 avatar 上做。

### 16.7 最终判定（含坐姿编号）

在“宏重放脉冲链”和“只发编号”两轮验证后：

| 编号 | 结果 |
|---|---|
| `VRCEmote=245` | 进入坐姿（手部正确），可复现 |
| `VRCEmote=246` / `247` | **无反应**（此前看似有效，是叠加了 `Pose/Mirror/Float` 写入的假象） |
| `VRCEmote=0` | **不能站起**，姿态保持 |
| 只发编号、不写 `Pose/Mirror/Float` | 与上面一致 |

结论：

1. GoGoLoco 的坐姿编号只能**进入**，**无法退出或切换**；
2. 混写 `Go/Pose`、`Go/Float`、`Go/Mirror` 会让动画层进入“参数正常但姿态错乱”的状态，
   且 OSC 无法复位（`VRCEmote=0`、全量站立参数、触发其他 emote 均无效）；
3. 复位只能靠 **菜单 Stand** 或 **切换 avatar**。

**运维约定**：

- 生产环境禁止写 `Go/*` 与 `VRCEmote > 8`；
- 需要“坐”这类姿态时，交给用户在游戏内操作，不由 AI 自动触发；
- 若必须实验，先在非主用 avatar 上做，并确认菜单能复位。

---

## 17. 姿态轮换的正确方式（2026-11-26 夜间，覆盖 §16 的旧结论）

### 17.1 结论

**姿态（坐姿）切换 = 往 `Go/VRCEmote` 发“编号”，一次一个整数。**

- 编号是 **GoGoLoco 的动作编号**，每个编号对应一种姿势；
- 发过去之后编号会**回到 0**（脉冲式），姿势由动画层锁住；
- `Go/Float` 是“无碰撞漂浮高度”（坐非交互椅子时调 Z），**不要去写它**；
- `Go/PoseRadial` **只有部分动作才有**（用于腿张开程度这类连续量），大多数坐姿动作没有这个参数；
- `Go/Pose` 表示“处于姿态模式”，由动画层维护，**不要手动写**。

### 17.2 实测数据：三个坐姿轮换（菜单操作，5Hz 采样）

用户手动在菜单里轮换三个坐姿，记录到的参数流：

```
Pose=True 恒定
Float  0.19 / 0.21（随动作变，是不同坐高的结果，不是输入）
PoseRadial 恒 0.0（这几个动作没有该参数）
VRCEmote 脉冲：252 → 249 → 251 → …（随后归 0）
```

**因此三个坐姿分别对应编号 252 / 249 / 251。**

### 17.3 与 §16 旧结论的关系

§16 曾判定“Go 系不可驱动”，原因是当时把 `Go/Pose`、`Go/Float`、`Go/Mirror`、`Go/PoseRadial`
一起写，覆盖了动画层维护的值，导致姿态错乱、无法复位。

**正确做法是只发 `Go/VRCEmote` 编号，其它 `Go/*` 参数一律不写。**

### 17.4 使用约定

| 操作 | 做法 |
|---|---|
| 进入某个姿态 | `Go/VRCEmote = <编号>`（单整数，重复几条即可） |
| 换姿势 | 发另一个编号 |
| 站立复位 | `Go/VRCEmote = 254 或 255`（实测两者都回到站立） |
| 腿张开程度（仅当该动作有 `PoseRadial`） | `Go/PoseRadial = 0..1` |
| 绝对不要写 | `Go/Pose`、`Go/Float`、`Go/Mirror` |

**编号表按 avatar 记录**（不同模型编号可能不同），已知（Lumina［Eclipse Outfit］）：

| 编号 | 姿势 |
|---|---|
| 236 | 坐地屈膝 |
| 237 | 后仰伸腿坐 |
| 249 / 251 / 252 | 三种坐姿（待逐个命名） |
| 254 / 255 | 站立 |

---

## 18. 姿态与动作的完整规则（2026-11-26 定稿）

### 18.1 姿态（坐/躺/趴）

**只发 `Go/VRCEmote = <编号>`（单整数），不要写 `Go/Pose`、`Go/Float`、`Go/Mirror`。**

- 编号发过去后 `VRCEmote` 会回到 0（脉冲式），姿势由动画层锁住；
- 编号 **不是连续的，也不跟随菜单顺序**，必须逐项记录；
- 不同 avatar 编号不同，表存在 `config/vrc/poses.json`（按 avatar id 分组）。

Lumina［Eclipse Outfit］已记录：

| 编号 | 名称 | 可调幅度 |
|---|---|---|
| 227 | 瘫坐椅子 | ✅ |
| 229 | 侧坐撑地 | — |
| 233 | 坐地顶胯撑地 | ✅ |
| 234 | 趴下翘腿 | ✅ |
| 235 / 243 | 侧卧 | — |
| 236 | 半躺张腿 | ✅ |
| 240 | 趴下撑地 | ✅ |
| 244 | 坐地张腿撑地 | ✅ |
| 245 | 鸭子坐 | — |
| 246 | 盘腿坐 | — |
| 247 | 蹲下 | — |
| 249 | 侧坐椅子 | — |
| 251 | 坐椅子并腿 | — |
| 252 | 坐椅子交叉腿 | — |
| 253 | 坐椅子开腿 | ✅ |
| 254 / 255 | 站立 | — |

**可调幅度**的姿势：发完编号后再发 `Go/PoseRadial = 0..1`（实测 0 并拢 → 1 最开）。
没有该参数的姿势不要发，发了也无效（不要因此去写 `Go/Pose`）。

### 18.2 表情（1–8 / 9–16）

- `1–8` = 站立版表情（1 挥手、2 鼓掌 …）；
- `9–16` = **椅子坐姿版**（= 站立版 + 8）；
- **仅“椅子系”姿势**（名称含“椅子”：227/249/251/252/253）才用 +8，其它坐姿不用；
- 判断是否椅子坐姿：优先用最近一次发送的姿势编号；bridge 重启后用
  `Go/Pose=True` 且 `Go/Float ∈ [0.175, 0.230]` 兜底（地面坐姿约 0.13，站立 0.25）。

### 18.3 表情不会自动结束

表情是**循环播放**的，必须显式写 `Go/VRCEmote = 0` 才停。

因此 bridge 的 `emote` 动作在发送后 **1.5 秒**自动补发 0（配置 `VRC_EMOTE_HOLD`）。
实测 1.5 秒最合适：太短会把动作掐断，太长会一直重复。

### 18.4 接口

| 正文 | 行为 |
|---|---|
| `⟦vrc:坐⟧` / `⟦vrc:坐\|0.8⟧` | 常用坐姿（默认编号见配置，可带幅度） |
| `⟦vrc:侧卧⟧` 等 | 按 `poses.json` 的关键词匹配（所有关键词出现即可，顺序无关；同名随机） |
| `⟦vrc:站立⟧` | 发 254 |
| `⟦vrc:动作\|3⟧` | 表情 3（坐着且是椅子系时自动 11），1.5 秒后自动停 |
| `⟦vrc:动作\|停⟧` | 立即发 0 |

### 18.5 配置项

```
VRC_SIT_ID       默认 250   常用坐姿编号
VRC_STAND_ID     默认 254   站立编号
VRC_EMOTE_HOLD   默认 1.5   表情自动停止延迟（秒）
config/vrc/poses.json       姿态对照表（按 avatar 分组，含 keywords / radial）
```

---

## 19. 服务拆分：解析容器化，OSC 留在 Windows（2026-11-26 定稿）

### 19.1 分工

| 侧 | 职责 | 形态 |
|---|---|---|
| services/vrchat-service（容器） | 正文 ⟦vrc:…⟧ → 动作列表；姿态关键词匹配；poses.json | gRPC（Parse / ListPoses / Ping） |
| dmin-panel（Windows） | OSC 发送：chatbox / input/* / 参数；表情 +8；自动复位；本机端口 | C# 本地服务 |

理由：解析是纯函数、可容器化；OSC 必须直连本机 VRChat（UDP 9000/9001），只能在 Windows 侧。

### 19.2 目录

`
services/vrchat-service/
├─ proto/vrchat.proto
├─ app/{main,server,config,poses,actionspec}.py
├─ app/generated/          （镜像构建时 gen_proto.sh 生成）
├─ scripts/gen_proto.sh
├─ scripts/start-ai-instance.ps1
├─ tools/{parse_test,actionspec_test}.py
├─ Dockerfile / requirements.txt
└─ README.md
`

pp/bridge.py 为过渡期 Windows 侧 Python 发送器（OSC + HTTP），admin-panel 的 OSC 上线后退役。

### 19.3 自检

`ash
python -X utf8 services/vrchat-service/tools/parse_test.py     # 20 checks
python -X utf8 services/vrchat-service/tools/actionspec_test.py
`

> 视觉闭环（本地适配器、光流/地平线/自由空间、后续识别接入）见 [VRChat视觉闭环方案.md](./VRChat视觉闭环方案.md)。
