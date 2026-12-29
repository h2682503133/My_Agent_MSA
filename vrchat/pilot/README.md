# vrc-pilot（Windows 执行端）

> 依赖 Windows 宿主：窗口捕获（Win32 `PrintWindow`）、OSC（VRChat 只监听本机）、本地 OCR。
> 归类见 `docs/VRChat视觉闭环方案.md` 的「组件分类：`vrchat/` 目录」。

## 职责

| 能力 | 说明 |
|---|---|
| 捕获 | `PrintWindow` 抓 AI 那只 VRChat 的客户区，DPI 感知，严格绑 pid |
| 抽帧推送 | 抓帧 10 fps；每 N 帧压 JPEG 推给 `vrchat-service`（供 AI `image-view`） |
| OSC | `POST /osc` 转发动作到 `127.0.0.1:9000` |
| chatbox | 拉集群 `/replies` → 剥 `⟦vrc:…⟧` → `/chatbox/input`（宿主侧唯一发送方） |
| 视觉 | 光流→TTC/横向偏差、地平线→pitch、底部自由空间→可走性（全部无需训练） |
| 体感 | GlassVR UdpSink：HMD + 8 tracker + 双手，60 Hz 常驻 |
| HTTP | `127.0.0.1:5401`，跨机可改监听地址 + token |

## 快速开始

```powershell
cd vrchat\pilot
python -m pip install -r requirements.txt
python main.py --config pilot.json
```

默认行为：

- `capture.pid = 0` → 自动识别**持有 OSC 9000 的那只** VRChat（多开时即 AI 实例）；
- 推帧到 `http://127.0.0.1:5301`（`vrchat-service`），每 2 帧推一次；
- HTTP 监听 `127.0.0.1:5401`；
- chatbox 拉取 `http://127.0.0.1:5301/replies`，每 2 s 一轮。

离线校准（只打印指标，不推帧、不发指令、不启 chatbox）：

```powershell
python main.py --print-perception --duration 20 --no-push
```

输出示例：

```
ts=1796000000.12 ttc=3.42 bias=+0.08 pitch=-4.0 free={'left':0.9,'center':0.75,'right':0.86} timings={'flow':3.1,'freespace':0.4,'horizon':1.8}
```

## chatbox 输出

**为什么在 pilot**：VRChat 只监听回环，而集群服务在 pod 内（`VRC_HOST` 默认
`127.0.0.1`）发不到宿主。P4 之后面板的 OSC 实现也已删除，所以宿主侧只能由
pilot 发。

```
集群 /replies?after=<seq>  →  pilot 拉取（游标持久化，重启不重播）
                           →  blocks.parse_reply() 剥掉 ⟦vrc:动作|参数⟧
                           →  144 字拆分 + 1.5 s 限流
                           →  OSC /chatbox/typing + /chatbox/input → 127.0.0.1:9000
```

手动发一条（调试用）：

```powershell
curl -X POST http://127.0.0.1:5401/chatbox -H "Content-Type: application/json" `
     -d '{"text":"测试一下 chatbox","typing":false}'
curl http://127.0.0.1:5401/chatbox      # 看队列 / 已发 / 游标 / last_error
```

`/replies` 的三条硬约束（踩过就知道）：

1. **必须带 `?after=<seq>`**：不带游标是「取走即消费」模式，会推进服务端游标并删条目；
2. 服务端是 `deque(maxlen=200)`，**取走即删**，轮询间隔不能太长；
3. `/replies` 里的 `text` 是**原始正文、帧块没剥**，pilot 必须自己剥，
   否则用户会在聊天框里看到 `⟦vrc:慢慢坐起来|1.8⟧`。

游标写在 `pilot.json` 同目录的 `.pilot-chatbox-cursor.json`（已 gitignore）。
首次启动默认**只登记游标、不重播历史**（`chatbox.send_backlog=false`）。

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 抓帧状态、窗口尺寸、vision provider 与耗时 |
| GET | `/capture` | 最新一帧 JPEG |
| GET | `/actions` | ⟦vrc:…⟧ 动作执行器状态（队列 / 当前姿态 / 规则表） |
| POST | `/actions/run` | `{"action":"挥手","degrees":90}` 手动执行一个动作 |
| GET | `/chat` | OCR 读聊天输入框（默认主人那只，`?source=ai` 切到 AI 那只） |
| GET | `/owner-chat` | 主人输入框轮询状态（`pid` / `bind_reason` / `last_read` / `submitted`） |
| POST | `/owner-chat` | 手动跑一轮 OCR → `/submit`（调试，不等到轮询周期） |
| GET | `/chatbox` | chatbox 队列 + 拉取状态（游标、polls、last_error） |
| POST | `/chatbox` | `{"text","immediate","notify","typing","typing_ms"}` |
| POST | `/osc` | `{"addr":"/input/MoveForward","args":[1.0]}` |
| POST | `/axis` | `{"axis":"input/MoveForward","value":1.0,"seconds":0.3}` |
| GET | `/vision` | 当前 `Perception`（ttc / lateral_bias / pitch_deg / free / detections） |
| GET/POST | `/pose`、`/pose/hmd`、`/pose/nudge`、`/pose/trackers`、`/pose/jitter` | GlassVR 姿态 |
| GET/POST | `/controller`、`/controller/pose`、`/controller/press`、`/controller/trigger` | 手柄模拟 |
| POST | `/look/measure`、`/look/target`、`/look/calibrate` | 视觉测距与焦距标定 |
| POST | `/motion/play`、`/motion/stop` | 骨骼动作播放 |
| POST | `/emote` | VRChat 内置 emote（默认关闭，返回 409） |

跨机部署（形态 B）时需要：

```powershell
$env:VRC_PILOT_HOST = "0.0.0.0"
$env:VRC_PILOT_TOKEN = "换成一串随机值"
python main.py --config pilot.json
```

面板里「执行端地址」填 `http://<这台机器IP>:5401`，「执行端目录」填本目录（可选）。

## 主人输入框（OCR → `/submit`）

按 `docs/VRChat渠道设计.md` §3.1 / §7.2，**截图与文字识别不覆盖**：

```
AI 那只（持有 UDP 9000）  →  本进程的 capture：截图 / vision / 推帧 / OSC 输出
主人那只（没有 OSC）       →  只做 OCR：读他在输入框（Y）里正在打的字
```

绑定（`win32.resolve_owner_pid`）：

```
AI   = find_osc_owner_pid(9000)          先启 AI，它才抢得到 9000
主人 = 所有 VRChat.exe 窗口的 pid − AI     候选 ≠ 1 → 返回 0 并说明原因，绝不猜
```

**判定依据是进程可执行名 `VRChat.exe`，不是窗口标题。** 标题匹配会把浏览器算进来
（实测：Edge 标签页「限制查看 vrchat 文件夹内容」被当成了 VRChat 实例）。

`pid=0` 时 `/owner-chat` 会给出 `bind_reason: owner_not_running(...)`，pilot 每 3s
重试一次（只做窗口枚举，很便宜），主人那只起来后自动接上，不用重启 pilot。

**OCR 实测踩坑**（都在真机双实例上遇到，已修）：

```
· 标题「聊天内容」被认成「鹽 天 内 容」  → 字符命中 ≥2 即算命中，别用严格匹配
· 输入框光标闪烁 → 每帧末尾多一个「丨」  → 归一化剥掉 丨|¦│┃；等长差一个字算抖动
· 计数器「5 / 144」认不出 → 文字带没有上界 → 用 0.28×crop 兜底，横向裁掉两侧画面
· 窗口被最大化后仍按旧尺寸抓           → 每帧比对 hwnd/尺寸，变了就刷新
```

触发规则（避免把半句话发出去）：

```
文字变化             → 重新计时（settling）
文字不变 ≥3s 且 ≥2 字 → 视为说完 → POST /submit
命中已投递历史（默认最近 5 条）→ 跳过，同一句不会投第二次
```

调试：

```powershell
curl http://127.0.0.1:5401/owner-chat           # 绑定原因 / 上次读到 / 已提交数
curl -X POST http://127.0.0.1:5401/owner-chat   # 立刻跑一轮，不等 1.5s 周期
curl "http://127.0.0.1:5401/chat?source=owner"  # 只读；读到 chat_box_closed 说明输入框没按 Y
```

## 邀请自动同意（VR 里不开菜单也能进房）

AI 那只跑 VR 时，开菜单要动手柄/射线（`B` 键还映射不上），所以「同意邀请」走 **Web API**：
同意之后 VRChat 客户端会自己加入实例，完全不用碰 UI。

凭据**不进仓库**，用环境变量或本地文件：

```powershell
$env:VRC_API_USER = "ai_account@example.com"
$env:VRC_API_PASS = "..."
$env:VRC_API_TOTP = "BASE32SECRET"     # 开了 2FA 就必须给
```

或者放 `vrchat\pilot\.vrc_secret.json`（已 gitignore）：

```json
{ "user": "...", "password": "...", "totp": "..." }
```

打开：

```jsonc
"invites": {
  "enabled": true,
  "interval": 10.0,
  "accept_friend_request": false   // 加好友默认交给人，不自动同意
}
```

接口：

```
GET  :5401/invites        登录态 / 轮询次数 / 已同意 / 最近通知
POST :5401/invites/login  {"code":"123456"} 用 App 的 30 秒码完成 2FA
POST :5401/invites/poll   手动跑一轮（调试）
```

**2FA 怎么处理**（VRChat 只给 App 里的 30 秒动态码，拿不到 TOTP 密钥）：

```
1. 第一次启动 → 返回 need_2fa_code
2. POST /invites/login {"code":"<App 里的 6 位>"}
3. 成功 → auth cookie 缓存到 .vrc_session.json（gitignore）
4. 之后每次启动**自动用缓存 session 登录**，不再要码，直到 session 过期
```

注意 2FA 端点路径是 `/auth/twofactorauth/totp/verify`（少了 `/auth` 会 404，踩过）。

行为：只同意 `invite` 与 `requestInvite`；**好友申请默认不动**；同一个通知 id 只同意一次；
`POST /notifications/{id}/accept` 失败时自动回退 `PUT`（VRChat 新旧接口不一致）。

## 账号快照（省掉每次换登录）

VRChat 把"上次登录的账号 + 加密凭据"放在同一个注册表键
`HKCU\Software\VRChat\VRChat`（里面有 `UserId_*` 明文短 id，和 6 个 base64 加密块）。
整键导出/导入就等于切换账号，不用解任何二进制。

```powershell
# 以 AI 号登录成功后存一份（VRChat 在跑也能存）
pwsh -File tools\account_snapshot.ps1 -Save ai
# 以主人号登录成功后存一份
pwsh -File tools\account_snapshot.ps1 -Save owner
# 下次启动前切换（必须先关掉所有 VRChat）
pwsh -File tools\account_snapshot.ps1 -Use ai
pwsh -File tools\account_snapshot.ps1 -List
```

安全约定：

- `-Use` 在 VRChat 运行时**直接拒绝**（`-Force` 可强制，但不建议）；
- 每次 `-Use` 前自动把当前状态备份成 `accounts/_backup-<时间>.reg`，导错能退回；
- 快照等同登录票据，`accounts/` 已 gitignore，不要提交、不要外传；
- 快照是"那一刻的登录态"，令牌过期就重新登录再 `-Save` 一次。

## 双端口方案（推荐：启动顺序不再重要）

UDP 9000 是全局单例，谁先起谁占。给 AI 实例单独一个 OSC 口就不用抢：

```powershell
launch.exe                                    # 主人端，占默认 9000
launch.exe --vr --osc=9010:127.0.0.1:9011     # AI 端，占 9010；在这里登录 AI 号
```

pilot 侧对应：

```jsonc
"osc": { "port": 9010, "owner_port": 9000 }
```

· `port` = 往 AI 那只发（chatbox / 动作 / tracker 全用它）
· `owner_port` > 0 时**按端口精确认主人**，不用再靠排除法

## 身高保持（VRChat 每次启动会回到模型原生高度）

AI 侧自动启动 VR、没人能拉滑杆，所以身高必须程序控制。**实测可以纯 OSC 做到**
（2026-12-13）：

```
OSCQuery /avatar/eyeheight   ACCESS=3（可读写） TYPE=f   DESCRIPTION="The current eye height of the avatar in meters."
写 /avatar/eyeheight 1.70  → 读回 1.7     画面确实变大（目视确认）
写 /avatar/eyeheight 1.27  → 读回 1.27
写 /avatar/eyeheight 1.68  → 读回 1.68
```

做法是**周期性校验 + 自愈**：

```jsonc
"avatar": { "height": 1.68, "interval": 5.0, "tolerance": 0.02 }
```

启动后每 5 秒读一次当前身高，偏差超过 0.02 就写回目标值。所以：

- VRChat 启动被重置成 1.27 → 5 秒内自动补回 1.68；
- 换 avatar（原生高度不同）→ 自动补回；
- 有人手动改了 → 自动补回。

接口：

```
GET  :5401/avatar             身高保持器状态 + 当前 avatar 名 / 实际 eyeheight
GET  :5401/avatar/height      只读当前身高
POST :5401/avatar/height      {"m": 1.68} 手动设（会立即写 + 回读）
```

> 前置：OSCQuery 必须在这个实例上可用 —— 也就是**抢到 OSC 端口的那只**才有完整树。
> 双端口方案下 AI 独占 9010，所以它总有。

## 动作执行（⟦vrc:…⟧ → 姿态）

回复里出现的 `⟦vrc:动作|参数⟧` 由 `pilot/actions.py` 执行，**全部走 PoseSink（GlassVR UDP）**，
不走 VRChat 的 `/tracking/trackers/*` OSC —— 后者在桌面模式会被静默忽略（文档 §14 实测）。

| 类别 | 例子 | 实现 |
|---|---|---|
| `posture` | 坐 / 坐椅子 / 蹲 / 跪 / 躺 / 站 | `poses/states.json` 的 6 个固定状态（HMD + 8 tracker + 双手） |
| `motion` | 挥手 / 招手 / 摇摆 | `motions/*.npz` 逐帧喂 PoseSink，播完回到当前姿态 |
| `head` | 点头 / 摇头 / 抬头 / 低头 / 歪头 / 转身 | `PoseSink.nudge_hmd`（度）；除转身外做完回正 |

串行队列，认不出的动作**不执行**只记日志（宁可不动也不要乱动）。

```powershell
curl http://127.0.0.1:5401/actions                        # 队列 / 当前姿态 / 规则表
curl -X POST http://127.0.0.1:5401/actions/run -H "Content-Type: application/json; charset=utf-8" `
     -d '{"action":"坐下"}'                                # 手动执行（body 必须是 UTF-8）
```

> ⚠ **必须 VR 模式**：桌面模式下 VRChat 不跑全身 IK，tracker 一个都不生效，
> 接口会全部返回 ok 但画面不动。要看到动作，AI 实例必须 `--vr` 启动
> （SteamVR + GlassVR 驱动）。

## 骨骼动画播放（S1）

把骨骼轨迹重定向成 VRChat 的 OSC tracker（髋/胸/双脚/双膝/双肘）并按时序推送：

```powershell
# 1) 造一段测试动作（站立轻微摇摆）
python tools\make_test_motion.py            # → motions/sway.npz（120 帧）
python tools\make_test_motion.py --walk     # → motions/walk.npz

# 2) 直接播放（CLI）
python main.py --config pilot.json --play-motion motions/sway.npz --motion-fps 60

# 3) 或者通过 HTTP 让别的程序触发
curl -X POST http://127.0.0.1:5401/motion/play -H "Content-Type: application/json" `
     -d '{"file":"motions/sway.npz","fps":60,"loop":false}'
```

数据格式（`.npz` / `.json`）：

| 字段 | 形状 | 说明 |
|---|---|---|
| `positions` | `(T, J, 3)` | 世界坐标，单位米 |
| `rotations` | `(T, J, 3)` | 可选，欧拉角（度） |
| `joints` | `(J,)` | 关节名，按 `hip/chest/left_foot/...` 或常见别名匹配 |

tracker 编号默认按 `1=hip 2=chest 3=lf 4=rf 5=lk 6=rk 7=le 8=re`；
如果 VRChat 里角色分配不同，用 `motion.DEFAULT_MAP` 覆盖。

> 注意：**只在 VR（全身 IK）模式下生效**，桌面模式推 tracker 不会让 avatar 动。

## 配置项（`pilot.json`）

| 键 | 默认 | 说明 |
|---|---|---|
| `http.host` / `http.port` | `127.0.0.1` / `5401` | 监听地址（跨机改 `0.0.0.0`） |
| `http.token` | 空 | 非空则要求 `X-Pilot-Token` 头 |
| `capture.pid` | `0` | 0 = 按 OSC 端口自动识别 |
| `capture.fps` | `10` | 抓帧频率（vision 用） |
| `capture.push_every_n` | `2` | 每 N 帧推一次给渠道 |
| `capture.push_width` / `push_quality` | `1280` / `75` | 推给 AI 的画面规格 |
| `osc.host` / `osc.port` | `127.0.0.1` / `9000` | VRChat OSC 目标 |
| `osc.query_host` / `query_port` | `127.0.0.1` / `0`（自动发现） | OSCQuery（读 `AngularY`） |
| `channel.base` | `http://127.0.0.1:5301` | `vrchat-service` 地址 |
| `channel.push_enabled` | `true` | 是否推帧 |
| `vision.enabled` / `vision.fps` | `true` / `15` | 感知开关与频率 |
| `vision.vfov_deg` | `60` | 垂直 FOV（地平线→pitch、测距用） |
| `autopilot.enabled` | `false` | 保守闭环总开关；也可 POST `/autopilot {"enabled":true}` 临时开 |
| `autopilot.ttc_stop` / `lateral_turn` / `free_forward` | `1.2` / `0.3` / `0.45` | 停 / 转向 / 前进阈值（free 阈值按干净主世界实测校准） |
| `autopilot.forward_speed` / `turn_speed` / `turn_sign` | `0.6` / `0.5` / `1.0` | `/input/Vertical`、`/input/LookHorizontal` 与方向 |
| `autopilot.stale_seconds` / `max_turn_seconds` | `0.8` / `2.5` | 感知过期停 / 连续转向超时自动锁停 |
| `actions.transition_seconds` | `0.35` | 姿态切换平滑过渡时长（0=瞬切） |
| `actions.walk_enabled` / `walk_cycle_hz` / `walk_stride` / `walk_speed` | `true` / `1.4` / `0.12` / `0.6` | 程序化走路步态与显式走路动作速度 |
| `kimodo.enabled` | `true` | Kimodo 动态动作；懒加载 worker（首次未命中缓存才拉模型，连续失败 3 次停用）；CPU 文本编码约需 ~16GB 内存 |
| `glassvr.enabled` | `true` | 是否开 GlassVR 姿态输出（9100 / 9201-9208 / 9001-9002） |
| `glassvr.tracker_ports` | 8 个端口 | 索引 i ↔ 第 i 个端口 |
| `chatbox.enabled` | `true` | 是否开 chatbox 出口（`--no-chatbox` 可关） |
| `chatbox.max_chars` / `min_interval` | `144` / `1.5` | VRChat 单条上限与两条间隔 |
| `chatbox.merge_lines` | `true` | 合并相邻短行，减少条数 |
| `chatbox.typing` / `typing_max_ms` | `true` / `1200` | 先发 `/chatbox/typing` |
| `chatbox.strip_blocks` | `true` | 剥掉 `⟦vrc:…⟧`（`/replies` 里没剥） |
| `chatbox.pull_enabled` | `true` | 是否拉取 `/replies` |
| `chatbox.replies_path` / `poll_interval` | `/replies` / `2.0` | 拉取路径与间隔 |
| `chatbox.types` | `["assistant_message"]` | 只把这些类型发进 chatbox |
| `chatbox.send_backlog` | `false` | 首次启动是否重播历史回复 |
| `chatbox.cursor_path` | 空 = 配置同目录 | 游标文件位置 |
| `chat_input.enabled` | `true` | 主人输入框 OCR → `/submit`（另一只无 OSC 的实例） |
| `chat_input.pid` | `0` | 0 = 排除法（所有 `VRChat.exe` 窗口 − AI）；候选 ≠ 1 时不给 pid |
| `chat_input.poll_interval` / `stable_seconds` | `1.5` / `3.0` | OCR 周期 / 文字停顿多久算"说完" |
| `chat_input.dedupe_history` | `5` | 已投递历史长度；命中就不投 |
| `chat_input.min_chars` | `2` | 太短不提交 |
| `chat_input.submit_enabled` | `true` | false = 只读不提交（调 OCR 用） |
| `emote.enabled` | `false` | VRChat 内置 emote 降级通道 |
| 环境变量 `VRC_PILOT_OSC_HOST/PORT` | — | 覆盖 OSC 目标（测试时对准假接收端） |
| 环境变量 `VRC_PILOT_CHANNEL_BASE` | — | 覆盖渠道地址 |
| 环境变量 `VRC_PILOT_CHATBOX` / `_PULL` / `_MIN_INTERVAL` | — | 覆盖 chatbox 开关与限流 |

## 自测

```powershell
python tools\chatbox_selftest.py    # 拆分规则 / OSC 包序 / 游标去重（34 项，无需 VRChat）
python tools\chatbox_e2e.py         # 真 pilot 进程 + 假 OSC + 假 /replies（20 项）
python tools\selftest.py            # 感知合成场景（TTC / pitch 方向性）
python tools\vision_loop_selftest.py # 后台视觉循环 + autopilot 规则（19 项）
python tools\walk_selftest.py       # 走路步态 + autopilot→walk 联动（14 项）
python tools\actions_selftest.py    # 动作队列 / 姿态（31 项）
python tools\motion_selftest.py     # 骨骼动作数据链（需 VRC_PILOT_ALLOW_TRACKING=1）
python tools\invites_selftest.py    # 邀请 API（23 项）
python tools\owner_chat_selftest.py # 主人输入框 OCR（39 项）
```

真机视觉校准（pilot 运行中、VRChat 世界已加载；可选 `--drive turn|forward|all` 驱动一下）：

```powershell
python tools\vision_calibrate.py --seconds 6 --drive turn     # 看 lateral_bias 响应
python tools\vision_calibrate.py --seconds 8 --drive forward  # 看 TTC / free
```

## 启动

```powershell
python -X utf8 main.py --config pilot.json      # 只起 pilot（VRChat 需要已启动）
.\start_ai_vr.bat                                # 起 VRChat VR + pilot + 自动 FBT 校准
.\start_ai_vr.bat --no-proxy                     # 本机系统代理 HTTPS 不通时，给 VRChat 绕过代理
```

## 当前状态

- ✅ 骨架：捕获、抽帧推送、OSC、HTTP、健康检查
- ✅ 感知：光流 / 地平线 / 自由空间（provider 可插拔，`detections` 字段已预留）
- ✅ 感知后台循环：`VisionWorker` 按 `vision.fps` 跑；抓帧/推送/视觉三者解耦，推送线程丢弃过期帧
- ✅ 聊天输入 OCR（`/chat`，`Windows.Media.Ocr`，需要 `winsdk`）
- ✅ chatbox 出口（`/chatbox` + `/replies` 拉取 + 拆分/限流/游标）
- ✅ 动作执行：`⟦vrc:⟧` 姿态/动作/头部 + Kimodo 生产者队列 + 姿态平滑过渡（`actions.transition_seconds`）
- ✅ 体感：8 点 tracker（lie 待 VR+FBT 真机复验）
- ✅ 保守闭环：`pilot/autopilot.py`（默认关闭；`POST /autopilot {"enabled":true}` 才发轴）
- ✅ 状态转移表预生成：启动时按 6 个姿态预生成 30 段固定帧（`actions.transition_seconds` 控制帧数），播放零计算
- ✅ 视觉采样校准工具：`tools/vision_calibrate.py`（采样 ttc/bias/pitch/free 统计与抖动，可 `--drive` 制造转向/前进）
- ✅ 自动前进时走路步态：`pilot/walk_cycle.py`（左右脚反相/抬脚/手臂反摆，`actions.walk_*` 可调）
- ✅ 显式「走路」动作：`⟦vrc:走路|秒⟧` → 走路步态 + `/input/Vertical` 前进（默认 2s，结束归零回姿态）
- ✅ FBT 真机（2026-12-29）：`vr_calibrate.py` 自动校准成功（TrackingType=6）；站/坐/蹲/跪/躺切换均无报错，
  `lie` 的 HMD 已贴地（完整外观待观察端确认）
- ✅ 真机（2026-12-29 离线主世界，avatar/HUD 已加载）：`/axis Vertical` 2s 时
  `VelocityMagnitude≈3.5~4.0`、截图 diff≈45.7、TTC 1.0~1.3；autopilot 中央被弹窗挡住时正确停，
  侧边可走时原地转向（截图确认视角变化）；转向超时 2.5s 自动锁停
- ⏳ 在线主世界：系统代理 `127.0.0.1:7897` HTTPS 不通；进程环境 `NO_PROXY=*` 启动 `launch.exe`
  后可登录并 `Finished entering world`（avatar 加载、前进/TTC 正常），但 `assets.vrchat.com` 直连超时
  → home 内容仍是错误弹窗 fallback；走廊 10 米验收待网络/资源恢复；走路全身外观需第二观察端/镜子，
  状态过渡已改为内存预生成表（线性插值，未做动作风格化）

## 已知坑

| 现象 | 原因 | 处理 |
|---|---|---|
| 抓图尺寸偏小（如 1706×996） | 进程未声明 DPI 感知 | 入口与 `win32.ensure_dpi_aware()` 已处理 |
| 截到别的窗口 | 多开时 pid 混用 | `pick_window` 严格绑 pid，找不到就报 `pid_not_found` |
| 画面全黑 | `PrintWindow` 对 D3D 偶发失败 | 检测全黑 → 重新解析窗口，不做屏幕抓取兜底 |
| 浏览器被当成 VRChat | 旧实现按窗口标题含 `vrc` 判定，Edge 标签页也命中 | 已改为按进程名 `VRChat.exe` 判定 |
| 主人帧源抓到了 AI 的窗口 | `pick_window(0)` 的语义是"随便取第一个窗口" | `pid=0` 时不调用它，直接判定未绑定 |
| `/chat` 报 ImportError | 没装 `winsdk` | `pip install winsdk`（已进 requirements） |
| chatbox 一条都不出 | 渠道 `:5301` 不可达 | 看 `GET /chatbox` 的 `replies.last_error`，补 port-forward |
| 聊天框里出现 `⟦vrc:…⟧` | `strip_blocks` 被关掉 | 保持 `chatbox.strip_blocks=true` |
| 抓帧 fps 掉到个位数 | `_push()` 同步跑在抓帧线程里（`timeout=3`） | 已知未修，见 P5 |
