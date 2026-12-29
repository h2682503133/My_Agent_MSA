# VRChat 视觉闭环方案（草案）

> 状态：**P1/P5/保守版 P3 已实现（2026-12-29）；P2 仅待真机截图校准**
> 日期：2026-11-30（更新 2026-12-29）
> 关联文档：[VRChat渠道设计.md](./VRChat渠道设计.md)

---

## 1. 目标与非目标

### 目标

让 AI 的 avatar 能"看着画面自己走"：

1. **不撞墙、不掉下去**（前方障碍 → 停或绕）；
2. **沿走廊/通道直行**（横向偏差闭环）；
3. **抬头/低头闭环**（目前 OSC 读不到俯仰角，是开环猜的）；
4. 保持现有链路（对话、动作解析、回复投递）不变。

### 非目标（本阶段明确不做）

- ❌ 物品/语义识别（先不接 YOLO，见 §8）；
- ❌ 寻路/建图（SLAM）；
- ❌ 替换现有 `vrchat-service` 的职责。

---

## 2. 关键约束（决定了架构）

| 约束 | 后果 |
|---|---|
| 只能从 **Windows 本地** 抓 VRChat 窗口（`PrintWindow`） | 视觉组件必须在 Windows |
| OSC 目标是 `127.0.0.1:9000`，OSCQuery 在本机 `63931` | 闭环不能放集群/WSL |
| 高 DPI（150%）下 `GetClientRect` 返回**逻辑像素** | 进程必须声明 `PER_MONITOR_AWARE_V2`（已踩坑） |
| 多开：AI 实例 = 持有 OSC 9000 的那只 | 捕获必须绑定 AI 实例 pid，不能按"最大窗口"猜 |
| 集群是 kind，装依赖困难 | 新组件尽量别进集群 |

---

## 3. 架构

```
┌──────────────── Windows 本地 ─────────────────────────┐
│  vrc-pilot（新，独立进程，Python）                   │
│   ├─ capture    PrintWindow（ctypes，无 pywin32）      │
│   ├─ ocr        聊天输入读取（复用现有逻辑）            │
│   ├─ osc        动作发送 + AngularY 读取               │
│   ├─ vision     flow / horizon / freespace            │
│   └─ HTTP       127.0.0.1:5401                        │
│         /health  /capture  /ocr  /osc  /vision        │
└──────────────┬────────────────────────────────────────┘
               │ 本地 HTTP
┌──────────────┴───────────┐
│ admin_panel（瘦身为 UI） │  界面/配置/日志/人工干预
└──────────────┬───────────┘
               │ HTTP
┌──────────────┴────────────────────────────────────────┐
│ k8s  vrchat-service（AI 路由/解析/帧缓存）             │
│      → task-scheduler → agent-orchestrator            │
└───────────────────────────────────────────────────────┘
```

### 职责划分

| 组件 | 职责 | 不负责 |
|---|---|---|
| `vrc-pilot` | 捕获、OCR、OSC、视觉闭环、本地 HTTP | 对话、AI 逻辑 |
| `admin_panel` | UI、配置、日志、人工触发 | 捕获/OCR/OSC/CV（逐步迁出） |
| `vrchat-service` | 文本解析、任务提交、回复订阅、最新帧缓存（供 `image-view`） | 视觉决策 |

### 组件分类：`vrchat/` 目录

凡是**必须依赖 Windows 宿主机**才能工作的组件，统一放仓库顶层的 `vrchat/` 下（与跑在集群里的 `services/` 明确分开）：

```
My_Agent_MSA/
├── services/            # 容器服务（集群内）
├── vrchat/             # 依赖 Windows 宿主的组件
│   └── vrc-pilot/       # 捕获 / OCR / OSC / 视觉闭环
├── admin-panel/         # WPF 面板（暂时留原处，后续可迁入 vrchat/）
├── config/ deploy/ docs/
```

判定标准：**需要 Win32 窗口句柄、本机输入设备、或本机 127.0.0.1 端口的组件** → 进 `vrchat/`。
典型例子：窗口捕获、全局热键、OSC（VRChat 只监听本机）、本地 OCR。

### 命名与部署形态

| 角色 | 名称 | 职责 |
|---|---|---|
| 集群侧 | `vrchat-service`（保持原名） | 决定做什么：解析、会话、任务路由 |
| Windows 侧组件 | **`vrc-pilot`** | 负责怎么做：捕获、OCR、OSC、视觉闭环 |

两种部署形态，接口必须同时支持：

- **形态 A：同机（已采用）**：`vrc-pilot` 与 `vrchat-service` 都在 Windows 宿主，接口走 `127.0.0.1`，可不鉴权；
  - 但**面板不写死组件位置**：`admin-panel` 的 VRChat 页提供「执行端地址」「执行端目录」两项配置，
    默认 `http://127.0.0.1:5401`，可改成本机其它端口或远端地址；目录留空表示只连不负责启动。
- **形态 B：跨机**（未来）：`vrchat-service` 在 Linux 集群、`vrc-pilot` 在另一台 Windows，经网络访问：
  - 监听地址可配置（不写死 localhost）；
  - **必须 token 鉴权**（否则任何人都能驱动 avatar 的 OSC）；
  - 帧流按带宽抽帧 + 降分辨率；
  - 断线自动重连（`vrc-pilot` 主动重连 + 心跳）。

> 关键：接口从第一天就按“可远程”设计，否则以后要重写。

### 为什么这样拆

- **帧只抓一次**：vrc-pilot 内部 15 fps 供 vision；5–10 fps 压 640×360 推给 `vrchat-service` 供 AI 看图；
- **视觉闭环不依赖集群**：k8s 挂了，本地避障仍然可用；
- **面板可渐进瘦身**：先搬捕获/OCR/OSC，UI 不动，随时可回退。

---

## 4. 接口契约（先定接口，后换实现）

决策层只消费一个结构：

```python
@dataclass
class Perception:
    ts: float                    # 帧时间戳（秒）
    ttc: float | None            # 时间碰撞（光流发散度倒数）
    lateral_bias: float          # 横向偏差 -1(左) … +1(右)
    pitch_deg: float | None      # 由地平线推算的俯仰角
    free: dict                   # {"left":0.8,"center":0.2,"right":0.9}
    detections: list = field(default_factory=list)   # 预留：YOLO 结果
```

provider 按各自频率写字段：

```python
class Provider(Protocol):
    name: str
    rate_hz: float
    def update(self, frame, ts) -> dict: ...   # 返回要合并的字段
```

| provider | 频率 | 输出 | 阶段 |
|---|---|---|---|
| `flow` | 15 Hz | `ttc` `lateral_bias` | 1 |
| `horizon` | 10 Hz | `pitch_deg` | 1 |
| `freespace` | 15 Hz | `free` | 1 |
| `detector` | 3–5 Hz | `detections` | 未来（§8） |

**关键约定**：决策层永远不知道字段是谁算的，所以接 YOLO = 新增一个 provider + 注册一行，决策逻辑零改动。

---

## 5. 感知算法（全部无需训练）

### 5.1 光流（`flow`）

```
灰度 + 缩放到 320×180
→ cv2.DISOpticalFlow（或 Farneback）
→ 稠密位移场
```

派生两个量：

- **TTC**：`TTC ≈ 1 / divergence`，divergence 用位移场的散度（前方放大 = 逼近）；
- **lateral_bias**：左右两半平均水平位移之差，归一化到 -1…1。

用途：TTC 小 → 停；lateral_bias 非零 → 反向小转（走廊居中）。

### 5.2 地平线（`horizon`）

```
160×90 → Canny → Hough → 取最长的近水平线（|斜率| < 0.27）
线的 y 位置 + 垂直 FOV(60°) → pitch_deg
```

用途：解决"俯仰角读不到"，让抬头/低头可以闭环（现在靠 `216°/s` 开环 + 整帧对齐）。

### 5.3 自由空间（`freespace`）

画面下 1/3 分左中右三块，各算梯度密度 / 边缘密度，映射为 0–1 可走性。

用途：比光流更便宜的"能不能往那边走"，作为兜底信号。

### 5.4 决策（示例，保守）

```
if TTC < 1.2s            → Stop（先停，再试转向）
elif lateral_bias > 0.3  → 向右小转 0.1s
elif lateral_bias < -0.3 → 向左小转 0.1s
elif free.center > 0.6   → 前进 0.3s
输出统一做中值滤波 + 死区，避免抖动
```

---

## 6. 已实测的标定数据（继续沿用）

| 量 | 值 | 来源 |
|---|---|---|
| 行走速度 | **2.0 m/s**（1 秒≈2 米，1 步≈1 米） | 实测 |
| 转身速率 | **216 °/s** | `AngularY` 采样中位数 |
| 俯仰速率 | **216 °/s**（与转身同灵敏度） | 顶到上界后 350ms 回平视 |
| 垂直 FOV | **60°** | VRChat 默认（可调） |
| 抬头/低头默认步长 | 50 ms ≈ 11° | 整帧（16.7 ms）对齐 |
| 可读反馈 | 仅 `AngularY`（偏航角速度）；**无 AngularX/Z** | OSCQuery 探测 |

---

## 7. 分阶段落地

| 阶段 | 内容 | 验收 |
|---|---|---|
| **P1 骨架** | `vrc-pilot` `/health` `/capture` `/osc` `/vision` | 本机 curl 通；抓图尺寸与真实窗口一致（DPI 正确） |
| **P2 离线校准** | 真实截图跑 flow/horizon/freespace，输出四指标 | 在暗光/复杂贴图场景下 TTC 与 pitch 稳定（抖动 < 15%） |
| **P3 保守闭环** | 只做"TTC 小→停"和"横向偏差→小转"，默认关闭 | 走廊里能直行 10 米不撞墙 |
| **P4 面板迁移** | 面板改用 vrc-pilot 的 `/capture` `/osc`，删旧代码 | 功能等价，UI 无回归 |
| **P5 性能调优** | 抓图线程与 vision 解耦、丢过期帧 | 端到端延迟 < 80 ms |

> 2026-12-29：P5 已做（`pilot/vision_worker.py` 后台按 `vision.fps` 跑，抓帧线程只存最新帧，
> 推送独立线程丢过期帧）；P3 保守闭环已做（`pilot/autopilot.py`，默认关，
> `POST /autopilot {"enabled":true}` 才发 `/input/Vertical` / `/input/LookHorizontal`，
> 感知过期/异常/关闭时归零）；真机走廊 10 米验收仍待跑。
>
> 2026-12-29 真机采样（VRChat 离线主世界，已加载 avatar/HUD，`TrackingType=3`）：
> - 手动 `/axis Vertical` 2s：OSCQuery `VelocityMagnitude≈3.5~4.0`、前后截图
>   mean_abs_diff≈45.7、TTC 算出 1.0~1.3（朝错误弹窗逼近）——前进/光流闭环数据链真实有效；
> - autopilot 在中央被弹窗挡住时正确 `stop`；`free` 判断可走时原地转向（截图视角确实变化）；
>   新增转向超时锁：连续原地转向 2.5s 自动停并锁住，直到真的能前进或重新开启；
> - 桌面模式主世界无清晰地平线时 `pitch_deg=null`。
>
> 2026-12-29 说明：用 `launch.exe` 在线启动时本轮卡在 EOS/世界下载加载画面（无 avatar、
> 输入不生效），加载画面上的“前后截图差”是传送门动画不是位移；在线主世界/走廊 10 米验收
> 仍待网络恢复后再跑。
>
> 2026-12-30 00:05：本机系统代理 `127.0.0.1:7897` 的 HTTPS 握手失败（curl 报 schannel 错），
> 但直连 `api.vrchat.cloud` / `ns.photonengine.io` 正常。用进程环境 `NO_PROXY=*`
> 启动 `launch.exe` 后：VRChat 成功登录并 `Finished entering world`（avatar“凌伊Lynae”加载、
> 在线 home）；`vision_calibrate --drive forward` 采到 TTC 1.73~1.85、截图/移动正常。
> 但 `assets.vrchat.com` 直连超时，home 世界内容仍显示错误弹窗（fallback），不是干净走廊；
> 10 米走廊验收和干净场景 P2 还缺可用资源/网络。
>
> 走路全身外观：离线 VR+FBT 实测低头 55° 第一人称只看到地面/场景，本地 avatar 身体不渲染；
> 需要第二观察端或镜子才能确认步态外观（数据链/四元数过渡已单测）。

---

## 8. 未来接识别（YOLO）的三种方式

| 方式 | 说明 | 何时用 |
|---|---|---|
| 同进程 provider | `onnxruntime` 跑 `yolov8n.onnx`，3–5 Hz | 默认 |
| 本地子进程 | 单独进程（可绑核/GPU），回传 `detections` | 推理挤占光流 CPU 时 |
| 集群服务 | 帧推到 k8s 推理服务 | 仅当集群有 GPU |

### 关于打标

- **用预训练 COCO 模型**：不需要打标，但它只有 80 类，且**二次元 avatar 的 `person` 召回率需实测**；
- **自定义类别**：需要抓图 + 打标（`labelImg`/CVAT，YOLO 格式），打标成本远大于训练；
- 缓解：半自动打标（先跑预训练，人工修框）；
- **零样本**：YOLO-World / GroundingDINO（不打标，但模型大、CPU 慢）。

### 现阶段结论

**先不做识别。** 几何量对"能不能走过去"已经够用，且识别容易被贴图/海报骗。
优先替代方案：**OCR 名牌定位玩家**（已有能力，零训练）。

---

## 9. 已知坑与对策

| 坑 | 现象 | 对策 |
|---|---|---|
| DPI 未声明 | 抓到 1706×996（真实 2560×1494），聊天框被"切掉" | `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)` |
| 多开 pid 混用 | 截到你自己的窗口/面板 | AI 实例 = OSC 9000 持有者；你的实例 = 另一只 |
| 窗口被遮挡时屏幕抓取 | 抓到上层窗口（浏览器） | 非前台禁止屏幕抓取，直接失败 |
| `PrintWindow` 黑帧 | D3D 窗口偶发全黑 | 重试一次；仍黑且非前台则报错 |
| VRChat 俯仰角不可读 | 抬头低头开环不准 | 阶段 1 用开环整帧；P2 起用地平线闭环 |

---

## 10. 待确认

1. vrc-pilot 的 OCR 用哪个实现（现有 OCR 在 C# 面板里，迁移需重写一版 `Windows.Media.Ocr` 调用或换 `tesseract`）？
2. vision 帧率与 AI 推流帧率是否分开（15 vs 5）？
3. 闭环默认关闭，还是给个"自动行走"开关放面板？
4. 仓库位置：`vrchat/pilot/`（归类到“依赖 Windows 宿主”的组件目录）。

## 11. 骨骼动作播放（S1，进行中）

目标：用生成式动作模型（Kimodo / ARDY）驱动 avatar，替代/补充现在的 GoGoLoco 预设姿势。

链路：

`
文本 + 轨迹约束 → Kimodo/ARDY 生成 SOMA 77 关节轨迹
  → 重定向到 VRChat 的 8 个 OSC tracker（髋/胸/双脚/双膝/双肘）
  → /tracking/trackers/{1..8}/position + /rotation
  → VRChat 全身 IK
`

现状（2026-11-30）：

- ✅ rc-pilot 已有 pilot/motion.py：读 .npz/.json 骨骼轨迹 → 重定向 → 按时序推 OSC；
- ✅ CLI --play-motion 与 HTTP POST /motion/play、/motion/stop；
- ✅ 数据链自检通过（120 帧 @30fps → 1928 个 OSC 包，地址/数值/时序正确）；
- ⏳ **未知**：VRChat 是否采用这些 tracker（需要 VR 模式 + 全身 IK）。

前置条件与风险：

| 项 | 说明 |
|---|---|
| VR 运行时 | 桌面模式推 tracker 无效；当前机器未装 SteamVR，走「SteamVR + null HMD」方案 |
| tracker 角色 | 编号→身体部位由 VRChat 内配置决定，需实测校准 |
| 世界锚定 | timer 是世界坐标，我们读不到 avatar 世界位置，需要积分虚拟根节点并定期校正 |
| 与 GoGoLoco 冲突 | FBT 生效后会用 IK 覆盖 Go/ 姿势，需分场景 |
