# VRChat 接入（Windows 侧）

> 这个目录放所有「依赖 Windows 宿主」的 VRChat 相关组件。
> 集群里的渠道服务 `services/vrchat-service` 不在这里，它只负责收发数据。

## 架构（2026-12 起）

```
┌──────────────────────────── Windows 本机 ────────────────────────────┐
│                                                                       │
│  admin-panel（WPF）──── 只负责启动/停止/看状态 ────┐                    │
│                                                   ↓                   │
│  vrchat/pilot（Python 控制程序，HTTP :5401）                          │
│    ├─ 抓帧（PrintWindow）──► POST http://<channel>:5301/shot           │
│    ├─ 视觉（光流 / 地平线 / 自由空间）                                 │
│    ├─ OSC 控制（转向 / 行走 / 姿势 / 骨骼动作）→ 127.0.0.1:9000        │
│    └─ chatbox 输出 ◄── GET http://<channel>:5301/replies?after=<seq>   │
│           剥掉 ⟦vrc:…⟧ → OSC /chatbox/input → 127.0.0.1:9000          │
│                                                                       │
└───────────────────────────────────────────────────────────────────────┘
                              │ 网络（HTTP）
                              ▼
              集群 vrchat-service（渠道，5301）
                ├─ /submit   文本入 → scheduler → AI
                ├─ /shot     图片入 → 资产（当前无自动消费方）
                └─ /replies  AI 回复原文（含帧块）→ 由 pilot 拉取
```

分工原则：

```
admin-panel   只负责启动/停止 pilot 进程、显示健康状态；不再抓帧/发 OSC
pilot         所有控制逻辑（抓帧、视觉、OSC、chatbox、动作序列）
渠道服务      只做「文本进出 + 图片落地」，不关心 VRChat 怎么控制
```

**为什么 OSC 必须由 pilot 发**：VRChat 只监听回环（`127.0.0.1:9000`）。
P4 迁移后 `admin-panel` 的 OSC 实现已删除，pilot 是宿主上唯一在发 UDP 的进程。
集群 `vrchat-service` 里虽然留了 `bridge.py` 的 `chat`/`reply` 实现，但**没有自动发送路径**：
`channel._push` 只把事件塞进 `/replies` 队列，`http_api` 也没有 `/chat`、`/reply` 路由，
`bridge.chat` 只在内部自测里被调用。所以不存在「服务与 pilot 各发一条」的重复风险。

## 目录

| 目录 | 说明 |
|---|---|
| `pilot/` | vrc-pilot：抓帧、视觉、OSC、chatbox、动作/骨骼播放、HTTP 服务（默认 `127.0.0.1:5401`） |
| `hmd/` | OpenVR 驱动骨架（SteamVR + null HMD 方案） |
| `vrspace/` | OpenVR 小工具（早期实验，无文档） |
| `docs/` | 渠道设计、视觉闭环、体感参数、GlassVR 方案、交接文档 |

## 启动

```powershell
cd vrchat\pilot
python -m pip install -r requirements.txt
python main.py --config pilot.json
```

pilot 默认行为：

```
capture.pid = 0     → 自动识别持有 OSC 9000 的那只 VRChat（多开时即 AI 实例）
push 图片           → http://127.0.0.1:5301/shot，每 2 帧推一次
HTTP 监听           → 127.0.0.1:5401（可改监听地址 + token）
chatbox             → 拉取 :5301/replies，剥帧块后发 127.0.0.1:9000
```

### 前置条件：pilot 必须能访问渠道服务的 `:5301`（已打通）

`channel.base` 就是我们用的 `http://127.0.0.1:5301`，不需要改。集群侧的发布方式：

```
监听命名空间  agent
服务          vrchat-service（ClusterIP，HTTP 5301）
宿主发布      svc vrchat-lan（NodePort 30531）
              + 容器 lan-vrchat（0.0.0.0:5301 → desktop-control-plane:30531，socat）
宿主地址      http://127.0.0.1:5301     ← pilot.json 直接用它
```

> NodePort 30531 是固定值。若以后端口冲突被改动，改 `svc vrchat-lan` + 容器
> `lan-vrchat` 的转发目标即可，pilot 侧不用动。
> 没有这条通路时的临时替代：`kubectl port-forward -n agent svc/vrchat-service 5301:5301`
> （进程一退就断，不适合常驻）。

连不通时 pilot 不会崩：`GET /chatbox` 的 `replies.last_error` 会显示
`URLError` / 超时，通道恢复后自动继续（游标已持久化，不会重播旧回复）。

## 关键接口

```
# pilot（本机控制，端口 5401）
GET  /health                  健康 + 抓帧 + vision 状态
GET  /capture                 最新一帧 JPEG
GET  /chat                    读聊天输入框（OCR；默认主人那只，?source=ai 可切）
GET  /owner-chat              主人输入框轮询状态（pid / 绑定原因 / 上次读到 / 已提交数）
POST /owner-chat              手动跑一轮 OCR → /submit（调试）
GET  /chatbox                 chatbox 队列 + 拉取状态
POST /chatbox                 {"text","immediate","notify","typing_ms"}
POST /osc                     {"addr": "...", "args": [...]}
POST /axis                    按住某个轴 {"axis","value","seconds"}
GET  /vision                  当前 Perception（flow/horizon/freespace）
POST /vision/step             手动推一次
POST /look/measure            像素 → 地平面距离 {"u","v"}
POST /look/target             HOG 找人形并测距 {"kind":"person"}
POST /look/calibrate          两点法标焦距
GET  /pose                    HMD + tracker 当前状态
POST /pose/hmd                 {"pos","yaw","pitch","roll"}
POST /pose/nudge              相对转动
POST /pose/trackers           {"positions":{idx:[x,y,z]},"rotations":{idx:[w,x,y,z]}}
POST /pose/jitter             {"scale": 0..1}（0 = 完全静止）
GET  /controller              双手状态
POST /controller/pose         手柄姿态
POST /controller/press        按键
POST /controller/trigger      扳机模拟量
POST /motion/play             播放骨骼动作
POST /motion/stop
POST /emote                   {"id"}（默认关闭，返回 409）

# 渠道（集群，5301）
POST /submit                  {"text": "...", "session_mode": "independent", "images": [...]}
POST /shot                    原始图片字节（Content-Type: image/jpeg）
GET  /shot/latest.png
GET  /replies?after=<seq>     AI 回复原文（必须带 after，否则是消费模式）
POST /sequence                文本 → 动作序列
POST /parse                   只解析不执行
```

协议细节与验收清单见 [docs/VRChat交接-接口与现状.md](docs/VRChat交接-接口与现状.md)。

## 两个实例的分工（截图与文字识别不覆盖）

```
AI 那只（持有 UDP 9000）  → 截图 / vision / 推帧 / OSC 输出（chatbox、动作、tracker）
主人那只（没有 OSC）       → 只用于 OCR：读他在输入框里打的字 → POST /submit
```

绑定方式：

```
AI   = find_osc_owner_pid(9000)          先启动 AI，它才抢得到 9000（后启的会报
                                         "Could not Start OSC: Address already in use"）
主人 = 所有 VRChat.exe 窗口的 pid − AI    没有 OSC，只能排除法；候选 ≠ 1 就报错，不猜
```

判定依据是**进程可执行名 `VRChat.exe`**，不是窗口标题——标题里带 `vrchat` 的浏览器
会被误判成 VRChat（实测踩过：Edge 标签页「限制查看 vrchat 文件夹内容」被当成了实例）。

## 已经接上 / 还没接上的

```
✓ AI 回复 → chatbox       pilot 拉 /replies → 剥帧块 → OSC /chatbox/input
                          真机验证：/replies 出 "视觉链路OK" → pilot sent=5 → 上屏
✓ 画面 → AI               pilot POST /shot（真机：/shot/check bytes=26787）
✓ 主人打字 → AI           OCR 主人窗口输入框 → 停顿 3s 判定说完 → POST /submit
                          真机验证：读"看得见吗？" → task_id 入队 → 回复回到 chatbox 上屏
                          已投递内容会记进历史（默认最近 5 条），同一句不会投第二次
✓ 身高锁定                VRChat 每次启动会回到模型原生高度（1.27），
                          pilot 每 5s 读 /avatar/eyeheight 并写回目标值（实测自愈成功）
✗ ⟦vrc:…⟧ 动作段执行      已能解析并记日志（实测 `#0 挥手 1.5s direct (45 帧)`），
                          执行器已补（姿态/动作/头部三类，走 PoseSink），
                          **但桌面模式下 tracker 被 VRChat 忽略，要 --vr 才看得见**
```

> 反向通路（集群主动 POST 到 pilot `:5401`）仍然没有，但当前不需要：
> pull 方向够用，也避免在集群侧再开一个入站口。
>
> `/replies` 长期为空时**先查订阅，别怀疑会话**：scheduler 的订阅流每 300s 到期，
> 客户端曾要等 600s 才重连，中间是空窗期（回复进 buffer 或被跨渠道投到 QQ）。
> 详见 `docs/VRChat交接-接口与现状.md` §8.1。

## 进度 / 待办

```
✅ P1  pilot 骨架（/health /capture /osc /vision）
✅ 抓帧推送到渠道（网络）
✅ 动作/骨骼轨迹数据链自检
✅ P4  面板迁移：面板只剩启动器（2026-12-13）
✅ 聊天输入 OCR（/chat，Windows.Media.Ocr）
✅ chatbox 出口搬到 pilot（/chatbox + 拉取 /replies，含 144 字拆分与 1.5s 限流）
✅ P5  视觉后台循环 VisionWorker + push 独立线程丢过期帧（2026-12-29）
✅ P3  保守闭环 autopilot（TTC→停 / 横向→小转 / freespace→前进，默认关，POST /autopilot）
✅ 姿态切换平滑过渡（actions.transition_seconds，默认 0.35s）
✅ Kimodo 生产者队列 + 常驻 worker（失败指数退避；受宿主机内存/显存限制）
⏳ P2  真实场景离线视觉校准（工具已就绪，待真机截图跑指标）
⏳ S1  骨骼动作：lie 姿态待 VR+FBT 真机复验
```

自测：

```powershell
python tools\chatbox_selftest.py    # 拆分 / OSC 包 / 游标去重，34 项
python tools\chatbox_e2e.py         # 真进程 + 假 OSC + 假 /replies，20 项
```
