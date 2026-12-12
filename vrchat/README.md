# VRChat 接入（Windows 侧）

> 这个目录放所有「依赖 Windows 宿主」的 VRChat 相关组件。
> 集群里的渠道服务 `services/vrchat-service` 不在这里，它只负责收发数据。

## 架构（2026-12 起）

```
┌──────────────────────────── Windows 本机 ────────────────────────────┐
│                                                                       │
│  admin-panel（WPF）──── 只负责启动/停止/看状态 ────┐                    │
│                                                   ↓                   │
│  vrchat/pilot（Python 控制程序）                                   │
│    ├─ 抓帧（PrintWindow）──► POST http://<channel>:5301/shot        │
│    ├─ 视觉（光流/地平线/自由空间）                                  │
│    ├─ OSC 控制（转向/行走/姿势/骨骼动作）→ 127.0.0.1:9000           │
│    └─ 文字输入 ──► POST http://<channel>:5301/submit                │
│                                                                       │
└───────────────────────────────────────────────────────────────────────┘
                              │ 网络（HTTP）
                              ▼
             集群 vrchat-service（渠道，5301）
                ├─ /submit   文本入 → scheduler → AI
                ├─ /shot     图片入 → 资产
                └─ 订阅 assistant_message → OSC chatbox → VRChat
```

分工原则：

```
admin-panel   只负责启动/停止 pilot 进程、显示健康状态；不再直接抓帧/发 OSC
pilot         所有控制逻辑（抓帧、视觉、OSC、chatbox、动作序列）
渠道服务      只做「文本进出 + 图片落地」，不关心 VRChat 怎么控制
```

## 目录

| 目录 | 说明 |
|---|---|
| `pilot/` | vrc-pilot：抓帧、视觉、OSC、动作/骨骼播放、HTTP 服务（默认 `127.0.0.1:5401`） |
| `hmd/` | OpenVR 驱动骨架（SteamVR + null HMD 方案） |
| `vrspace/` | OpenVR 小工具（早期实验） |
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
push 图片           → http://127.0.0.1:5301/shot，每 3 帧推一次
HTTP 监听           → 127.0.0.1:5401（可改监听地址 + token）
```

面板启动时只是 `Start-Process python vrchat\pilot\main.py --config pilot.json`，并轮询
`http://127.0.0.1:5401/health` 显示状态。

## 关键接口

```
# pilot（本机控制）
GET  :5401/health             健康 + 抓帧 + vision 状态
GET  :5401/capture            最新一帧 JPEG
POST :5401/osc                {"addr": "...", "args": [...]}
GET  :5401/vision             当前 Perception（flow/horizon/freespace）
POST :5401/vision/step
POST :5401/motion/play        播放骨骼动作
POST :5401/motion/stop

# 渠道（集群）
POST :5301/submit             {"text": "...", "session_mode": "independent", "images": [...]}
POST :5301/shot               原始图片字节（Content-Type: image/png）
GET  :5301/shot/latest.png
GET  :5301/replies
POST :5301/sequence           文本 → 动作序列
```

协议细节与验收清单见 [docs/VRChat交接-接口与现状.md](docs/VRChat交接-接口与现状.md)。

## 进度 / 待办

```
✅ P1  pilot 骨架（/health /capture /osc /vision）
✅ 抓帧推送到渠道（网络）
✅ 动作/骨骼轨迹数据链自检
⏳ P2  离线视觉校准（真实截图跑四指标）
⏳ P3  保守闭环（TTC→停、横向→小转，默认关）
⏳ P4  面板迁移：面板只留启动器（进行中）
⏳ P5  抓图与视觉解耦、丢过期帧
⏸ S1  骨骼动作：需要 SteamVR + null HMD，并实测 tracker 是否被 VRChat 采用
```
