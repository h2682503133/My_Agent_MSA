# vrc-pilot（Windows 执行端）

> 依赖 Windows 宿主：窗口捕获（Win32 `PrintWindow`）、OSC（VRChat 只监听本机）、本地 OCR。
> 归类见 `docs/VRChat视觉闭环方案.md` 的「组件分类：`vrchat/` 目录」。

## 职责

| 能力 | 说明 |
|---|---|
| 捕获 | `PrintWindow` 抓 AI 那只 VRChat 的客户区，DPI 感知，严格绑 pid |
| 抽帧推送 | 抓帧 15 fps；每 N 帧压 1280 JPEG 推给 `vrchat-service`（供 AI `image-view`） |
| OSC | `POST /osc` 转发动作到 `127.0.0.1:9000` |
| 视觉 | 光流→TTC/横向偏差、地平线→pitch、底部自由空间→可走性（全部无需训练） |
| HTTP | `127.0.0.1:5401`，跨机可改监听地址 + token |

## 快速开始

```powershell
cd windows\vrc-pilot
python -m pip install -r requirements.txt
python main.py --config pilot.json
```

默认行为：

- `capture.pid = 0` → 自动识别**持有 OSC 9000 的那只** VRChat（多开时即 AI 实例）；
- 推帧到 `http://127.0.0.1:5301`（`vrchat-service`），每 3 帧推一次；
- HTTP 监听 `127.0.0.1:5401`。

离线校准（只打印指标，不推帧、不发指令）：

```powershell
python main.py --print-perception --duration 20 --no-push
```

输出示例：

```
ts=1796000000.12 ttc=3.42 bias=+0.08 pitch=-4.0 free={'left':0.9,'center':0.75,'right':0.86} timings={'flow':3.1,'freespace':0.4,'horizon':1.8}
```

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 抓帧状态、窗口尺寸、vision provider 与耗时 |
| GET | `/capture` | 最新一帧 JPEG |
| POST | `/osc` | `{"addr":"/input/MoveForward","args":[1.0]}` |
| GET | `/vision` | 当前 `Perception`（ttc / lateral_bias / pitch_deg / free / detections） |

跨机部署（形态 B）时需要：

```powershell
$env:VRC_PILOT_HOST = "0.0.0.0"
$env:VRC_PILOT_TOKEN = "换成一串随机值"
python main.py --config pilot.json
```

面板里「执行端地址」填 `http://<这台机器IP>:5401`，「执行端目录」填本目录（可选）。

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
| `capture.fps` | `15` | 抓帧频率（vision 用） |
| `capture.push_every_n` | `3` | 每 N 帧推一次给渠道（→ 5 fps） |
| `capture.push_width` / `push_quality` | `1280` / `75` | 推给 AI 的画面规格 |
| `osc.host` / `osc.port` | `127.0.0.1` / `9000` | VRChat OSC 目标 |
| `osc.query_host` / `query_port` | `127.0.0.1` / `63931` | OSCQuery（读 `AngularY`） |
| `channel.base` | `http://127.0.0.1:5301` | `vrchat-service` 地址 |
| `channel.push_enabled` | `true` | 是否推帧 |
| `vision.enabled` / `vision.fps` | `true` / `15` | 感知开关与频率 |
| `vision.vfov_deg` | `60` | 垂直 FOV（地平线→pitch 用） |
| 环境变量 `VRC_PILOT_OSC_HOST/PORT` | — | 覆盖 OSC 目标（测试时对准假接收端） |

## 当前状态

- ✅ 骨架：捕获、抽帧推送、OSC、HTTP、健康检查
- ✅ 感知：光流 / 地平线 / 自由空间（provider 可插拔，`detections` 字段已预留）
- ⏳ 未做：聊天 OCR、闭环决策（自动行走默认关闭，先只输出指标）

## 已知坑

| 现象 | 原因 | 处理 |
|---|---|---|
| 抓图尺寸偏小（如 1706×996） | 进程未声明 DPI 感知 | 入口与 `win32.ensure_dpi_aware()` 已处理 |
| 截到别的窗口 | 多开时 pid 混用 | `pick_window` 严格绑 pid，找不到就报 `pid_not_found` |
| 画面全黑 | `PrintWindow` 对 D3D 偶发失败 | 检测全黑 → 重新解析窗口，不做屏幕抓取兜底 |
