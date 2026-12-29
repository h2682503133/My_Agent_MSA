# GlassVR → SteamVR → VRChat 接入方案

> 目标：让程序（pilot / Kimodo）生成的动作数据，通过 GlassVR 模拟成 SteamVR 设备，
> 被 VRChat 当作真实的 HMD / 追踪器 / 手柄使用。
>
> 环境：Windows 10/11 · SteamVR 2.18.4 · GlassVR v2.4 · VRChat（Steam 版）

---

## 1. 总体链路

```
┌─────────────┐   UDP(pos/rot/input)   ┌──────────────────────┐
│   pilot     │ ─────────────────────▶ │  GlassVR 驱动 (DLL)   │
│ (Python)    │  127.0.0.1:9100/92xx   │  SteamVR\drivers\...  │
└─────────────┘                        └──────────┬───────────┘
                                                  │ 注册虚拟设备
                                                  ▼
                                       ┌──────────────────────┐
                                       │      SteamVR         │
                                       │ vrserver / compositor│
                                       └──────────┬───────────┘
                                                  │ OpenVR 设备与姿态
                                                  ▼
                                       ┌──────────────────────┐
                                       │       VRChat         │
                                       │  HMD→视角  tracker→FBT│
                                       └──────────────────────┘
```

关键认知：

1. **UDP 端口是驱动（vrserver）在监听，不是 GlassVR 应用**。
   因此 GlassVR 应用可以关掉，数据链路照样工作。
2. **设备的创建与端口绑定发生在 SteamVR 启动时**，配置改了必须重启 SteamVR 才生效。
3. GlassVR 应用只负责「界面 + 配置读写 + 可视化」，不是数据通道。

---

## 2. 组件一览

| 组件 | 位置 | 作用 |
|---|---|---|
| GlassVR 应用 | `D:\DuanKou\tools\GlassVR\GlassVR.exe` | 配置界面 / 3D 可视化 / 驱动安装 |
| GlassVR 驱动 | `SteamVR\drivers\glassvrdriver\bin\win64\driver_glassvr.dll` | 真正的设备实现，监听 UDP |
| 驱动 manifest | `SteamVR\drivers\glassvrdriver\driver.vrdrivermanifest` | 声明 `hmd_presence` 等 |
| 应用配置 | `%APPDATA%\GlassVR\settings.json` | 设备数量 / 模式 / 端口 / 手柄型号 |
| SteamVR 配置 | `Steam\config\steamvr.vrsettings` | tracker 角色（`trackers` 段） |

---

## 3. 配置：`settings.json` 关键字段

```jsonc
{
  "enable hmd": true,
  "hmdpos mode": "UDP",        // 姿态来源：UDP / copy / xr glasses / gyro
  "hmdrot mode": "UDP",
  "hmd port": 9100,            // 注意：默认 9000 会和 VRChat OSC 冲突

  "trackers num": 3,
  "0trackerpos mode": "UDP",   // 每个 tracker 独立配置
  "0trackerrot mode": "UDP",
  "0tracker port": 9201,
  "1tracker port": 9202,
  "2tracker port": 9203,

  "enable cr": true,           // 右手柄
  "enable cl": true,           // 左手柄
  "cr port": 9001,
  "cl port": 9002,
  "con type": "index",         // vive / touch / index（决定 VRChat 能用哪些键）
  "crinput mode": "UDP",
  "clinput mode": "UDP",
  "crpos mode": "UDP",
  "crrot mode": "UDP"
}
```

### 修改顺序（务必遵守）

```
① 关闭 GlassVR 应用（它退出时会把内存状态写回文件）
② 编辑 settings.json
③ 关闭 SteamVR（vrserver 才能释放/重建端口）
④ 启动 SteamVR → 驱动读取配置、创建设备、绑定端口
⑤ （可选）再启动 GlassVR 应用看可视化
```

> 反例：应用运行中改文件 → 应用退出时回写，配置丢失；
> 或者改了 tracker 数量但没重启 SteamVR → 端口没绑定，数据石沉大海。

---

## 4. 设备与协议

### 4.1 通用姿态包

```python
POS = struct.Struct('<3s3d')   # b'pos' + x,y,z
ROT = struct.Struct('<3s4d')   # b'rot' + w,x,y,z（四元数）
```

坐标系（OpenVR 右手系）：

```
+x 右    +y 上    -z 前        ← z 取负才是「身前」
```

### 4.2 手柄输入包（按 `con type` 选）

| 型号 | tag | 结构 | 字段 |
|---|---|---|---|
| vive | `ive` | `<3s6?3d>` | system, grip, select, trigger_btn, touch_btn, touch_cap, trigger, touch_x, touch_y |
| touch | `itc` | `<3s8?4d>` | system, a_x, a_x_cap, b_y, b_y_cap, trigger_cap, joy_btn, joy_cap, trigger, grip, joy_x, joy_y |
| index | `idx` | `<3s12?8d>` | a, b, system, joy_btn, trigger_btn, a_cap, b_cap, system_cap, joy_cap, trigger_cap, touch_cap, grip_cap, joy_x, joy_y, touch_x, touch_y, trigger, touch_force, grip_pull, grip_force |

### 4.3 型号对 VRChat 的影响（实测）

| 型号 | controller_type | VRChat 的菜单键 | 扳机 click |
|---|---|---|---|
| vive | `vive_controller` | `/input/application_menu`（GlassVR **不提供** ❌） | 有 |
| touch | `oculus_touch` | `B` / `Y` ✅ | **无**（profile 里没有 click）❌ |
| index | `knuckles` | `B` ✅ | 有 ✅ |

> 想「既能让菜单打开、又能点击」，理论最优是 index（knuckles）。
> 但实测 VRChat 侧仍收不到 action，见 §8。

---

## 5. Tracker 角色（让 VRChat 认成腰/脚）

GlassVR 创建的追踪器默认是「无角色」的通用 tracker，VRChat 不会用于 FBT。
必须在 SteamVR 里指定角色，配置写在 `steamvr.vrsettings`（**SteamVR 关闭时**写）：

```json
"trackers": {
  "/devices/glassvr/GlassVRTrk0": "TrackerRole_Waist",
  "/devices/glassvr/GlassVRTrk1": "TrackerRole_LeftFoot",
  "/devices/glassvr/GlassVRTrk2": "TrackerRole_RightFoot"
}
```

启动后可用 OpenVR 验证：

```
GlassVRTrk0 → vive_tracker_waist
GlassVRTrk1 → vive_tracker_left_foot
GlassVRTrk2 → vive_tracker_right_foot
```

注意：

- 值必须是**字符串**（嵌套对象会被 SteamVR 启动时整段删掉）；
- 设备路径格式 `/devices/<driver>/<serial>`；
- 也可以在 SteamVR 界面「管理 Vive 追踪器」里点，效果等同。

---

## 6. VRChat 侧：FBT 校准

同时具备「3 个已分配角色的 tracker + HMD」后，VRChat 才会建立全身体 IK 链。
但还需要一次校准：

```
主菜单（Esc）→ 底部按钮行「校准」→ 按提示摆 T-pose → 完成
```

校准成功判据：

- 日志 `%USERPROFILE%\AppData\LocalLow\VRChat\VRChat\output_log_*.txt`
  不再出现 `FBIK chain length is 0, can't initiate solver.`
- 移动 tracker 时角色身体跟随。

T-pose 参考参数见 `vrchat/pilot/poses/tpose.json`：

```
HMD      (0, 1.60, 0)
髋       (0, 0.95, 0)
双脚     (±0.12, 0.08, 0)
左手柄   (-0.85, 1.38, -0.02)  yaw +90  roll -90
右手柄   (+0.85, 1.38, -0.02)  yaw -90  roll +90
```

---

## 7. 运行期注意事项

### 7.1 SteamVR 待机

HMD 姿态长时间不动 → `entering standby`。对策：给姿态加微动
（实测 ±1.2cm / ±0.5°、60Hz 可稳定压制，65 秒不进待机）。
调试需要完全静止时，把微动关掉（`jitter_scale = 0`）。

### 7.2 端口冲突

- **9000** 被 VRChat 的 OSC 占用 → GlassVR 的 `hmd port` 必须改（用 9100）。
- 改了端口必须重启 SteamVR 才生效。

### 7.3 不要杀 `vrwebhelper`

SteamVR 的所有设置面板 / 绑定编辑器 / 仪表盘都是 Web UI，靠 `vrwebhelper` 渲染。
杀掉后设置面板打不开，只能重启 SteamVR 恢复。

### 7.4 GlassVR 应用会回写配置

应用退出时会把内存里的状态写回 `settings.json`（可能把 `hmd port` 改回 9000、
`trackers num` 改回 0）。所以：

- 改配置只在应用关闭时改；
- 每次启动 SteamVR 前核对一次配置；
- 日常运行可以干脆不启动 GlassVR 应用。


### 7.5 刷新率可以调低

GlassVR 的 settings.json 里有 "refresh rate": 120、"resolution x/y": 1920x1080。
VRChat 在虚拟 HMD 下并不需要 120Hz —— 调到 **60Hz 甚至 30Hz** 可以明显降低 CPU/GPU 负载，
而 pilot 的姿态是 60Hz 持续发送的，多出来的帧会被丢弃，动作不会受影响。

调试/长时间挂机时建议："refresh rate": 60（必要时 30）。

---

## 8. 手柄 action 收不到：根因与结论（已解决）

### 8.1 根因

VRChat 设置里的 **「手势输入独占模式」**（注册表 `VRC_FINGERTRACKING_USE_EXCLUSIVE`）默认开启。
它的说明写着：开启后会**自动删除来自 SteamVR 驱动发送的输入信息**，以避免双击冲突。

我们的模拟手柄正是"来自 SteamVR 驱动的输入"，于是被整段丢弃：

```
SteamVR 层一切正常（B 亮 0x2、扳机 1.0 判 click、hover/tooltip 都有）
VRChat 层完全收不到 → 菜单不开、按钮不响应
```

**关掉这个开关后，扳机点击立刻可用**（FBT 校准就是靠它点完成的）。

> 桌面端和 VR 端共用同一份设置，所以可以切到桌面模式轻松关掉它。

### 8.2 验证过的结论

| 输入 | 关闭独占模式后 | 说明 |
|---|---|---|
| 右扳机 | ✅ 可用（能点按钮） | `Interact ← /input/trigger`，阈值 0.7 |
| 右手 A | ✅ 可用（触发跳跃） | 映射到 jump |
| 右手 B | ❌ 无反应 | GlassVR 的 index 包把 `b` 发成了 `ApplicationMenu`(0x2)，而 VRChat 等的是 `/input/b`，两者对不上 |
| 双手扳机同时按 | ✅ 用作校准确认 | VRChat 的 T-pose 确认手势 |

### 8.3 实用替代

菜单不需要 B：**Esc 可以直接打开主菜单**（`tools/send_key.py --key esc --pid <VRChat pid>`），
主菜单里有「校准」「设置」以及全部功能，配合扳机点击即可完成全套操作。

若一定要修 B，两条路线（未验证）：

1. 改 VRChat 的 knuckles 绑定：把 `menu` 从 `/input/b` 改到我们实际会发的组件；
2. 自写手柄驱动，用 `IVRDriverInput` 创建真正的 click 组件
   （`vrchat/hmd` 驱动骨架已在，只需改成 controller-only）。

---

## 9. 启动 / 关闭 检查清单

### 启动

```
□ SteamVR 未运行时编辑 settings.json（端口、tracker 数、con type）
□ 确认 steamvr.vrsettings 的 trackers 角色正确
□ 启动 SteamVR（vrmonitor.exe）
□ 验证端口：9100 / 9201-9203 / 9001-9002 属于 vrserver
□ 启动 pilot（python main.py --config pilot.json --no-push）
□ 启动 VRChat：launch.exe --vr
□ 验证 OSC 9000 属于 VRChat 进程
□ （首次）主菜单 → 校准 → T-pose
```

### 关闭

```
□ 先关 VRChat（避免僵尸 UDP 9000）
□ 再关 pilot
□ 最后关 SteamVR（不要强杀 vrwebhelper）
```

---

## 10. 快速验证脚本片段

```python
import openvr
vr = openvr.init(openvr.VRApplication_Background)
try:
    poses = vr.getDeviceToAbsoluteTrackingPose(
        openvr.TrackingUniverseStanding, 0, openvr.k_unMaxTrackedDeviceCount)
    for i in range(openvr.k_unMaxTrackedDeviceCount):
        cls = vr.getTrackedDeviceClass(i)
        if cls == 0:
            continue
        m = poses[i].mDeviceToAbsoluteTracking
        serial = vr.getStringTrackedDeviceProperty(i, openvr.Prop_SerialNumber_String)
        ctype = vr.getStringTrackedDeviceProperty(i, openvr.Prop_ControllerType_String)
        print(cls, serial, ctype, (m[0][3], m[1][3], m[2][3]))
finally:
    openvr.shutdown()
```

期望输出（6 个设备）：

```
HMD        GlassVRHmd            glassvr_hmd
Controller GlassVRIndexConLeft   knuckles
Controller GlassVRIndexConRight  knuckles
Tracker    GlassVRTrk0           vive_tracker_waist
Tracker    GlassVRTrk1           vive_tracker_left_foot
Tracker    GlassVRTrk2           vive_tracker_right_foot
```

---

## 11. Kimodo 文本生成动作（2026-12-01 打通）

### 11.1 组件与路径

```
动作模型    D:\DuanKou\tools\kimodo\models\Kimodo-SOMA-RP-v1.2   (1.08 GB, repo nvidia/Kimodo-SOMA-RP-v1.2)
文本编码器  D:\DuanKou\tools\kimodo\text_encoders                  (16.2 GB: LLM2Vec = Llama-3-8B + LoRA)
HF 缓存     D:\DuanKou\tools\kimodo\hf_cache                       (动作模型，硬链接到本地权重)
venv        D:\DuanKou\tools\kimodo\.venv
```

### 11.2 下载要点（都是踩过的坑）

1. hf-mirror 不给 gated 仓库匿名下载（`meta-llama/Meta-Llama-3-8B-Instruct` 直接拒），
   改用 **ModelScope**：`LLM-Research/Meta-Llama-3-8B-Instruct`。
2. ModelScope 对**无 Range** 请求限速 ~300 KB/s，带 Range 能到 **28 MB/s**。
   必须分块（300MB）+ 并发（6）再按序拼接，16GB 约 15 分钟。
   脚本 `D:\DuanKou\tools\kimodo\download_llama.py`（支持断点续传）。
3. LLM2Vec 的 `adapter_model.safetensors` 真实大小 **167 MB**；
   用 `curl --max-time` 会截断，报 `incomplete metadata, file not fully covered`。
4. **base 目录里不能有 `adapter_config.json`**：它声明
   `base_model_name_or_path = meta-llama/...`（gated），transformers 会把目录当适配器仓库，
   转而去拉那个受限仓库。适配器只放 `...-mntp-supervised/`。
5. `config.json` 的 `auto_map` 改成 `modeling_llama_encoder.LlamaEncoderModel`（本地模块），
   否则会联网找远程代码。

### 11.3 目录布局

```
text_encoders/McGill-NLP/
  LLM2Vec-Meta-Llama-3-8B-Instruct-mntp/             ← Llama-3-8B 权重(硬链接) + config + modeling 代码
  LLM2Vec-Meta-Llama-3-8B-Instruct-mntp-supervised/  ← adapter_config.json + adapter_model.safetensors(167MB)

hf_cache/hub/models--nvidia--Kimodo-SOMA-RP-v1.2/
  refs/main = local
  snapshots/local/  ← 硬链接 model.safetensors + config.yaml + stats/
```

### 11.4 运行环境变量

```powershell
$env:HF_HOME             = 'D:\DuanKou\tools\kimodo\hf_cache'
$env:HF_HUB_OFFLINE      = '1'
$env:LOCAL_CACHE         = 'true'      # 动作模型只读本地缓存
$env:TEXT_ENCODER_MODE   = 'local'     # 不走 9550 服务
$env:TEXT_ENCODERS_DIR   = 'D:\DuanKou\tools\kimodo\text_encoders'
$env:TEXT_ENCODER_DEVICE = 'cpu'       # 8B/bf16 要 16GB，8GB 显存放不下
```

CPU 前向实测：加载 4.9 s，编码一条提示 **7.3 s**（可接受）。
扩散生成：150 帧 / 100 步，约 **5 秒**（RTX 4070）。

### 11.5 生成 → 转换 → 播放

```powershell
cd D:\DuanKou\tools\kimodo\kimodo-main
python -m kimodo.scripts.generate "a person waves hello with the right hand" --output D:\DuanKou\tools\kimodo\out\wave

cd E:\github\My_Agent_MSA\windows\vrc-pilot
python tools\kimodo_to_pilot.py D:\DuanKou\tools\kimodo\out\wave.npz -o motions\kimodo_wave.npz --ground
python tools\motion_to_pilot.py motions\kimodo_wave.npz --fps 30 --loops 3
```

- 输出 npz 里 `posed_joints` 是 **77 关节**（SOMA77），单位米、世界坐标。
- `kimodo_to_pilot.py` 取 8 点：Hips / Chest / LeftFoot / RightFoot / LeftShin / RightShin / LeftForeArm / RightForeArm。
- **坐标系镜像**：Kimodo 的 +x 是角色**左侧**，OpenVR 的 +x 是右侧 → 转换默认翻转 x。
  若播出来动作朝后，加 `--flip-z`。
---

## 12. 2026-12-02 状态更新：状态库 / 帧块协议 / 视觉测距

> 本节记录 12-01 夜到 12-02 的实现进展。实测数字与踩坑见
> `docs/VRChat体感接入实测参数.md` 的「2026-12-02 状态更新」一节。

### 12.1 新增模块

```
vrchat/pilot/pilot/
  blocks.py                 帧块解析（⟦vrc:动作|参数⟧ → Segment）+ 状态推演
  vision/measure.py         像素 → 地平面世界坐标（单目几何，无需深度相机）
  vision/detect.py          HOG 人形检测（离线，无需下载模型）
  vision/calibrate.py       焦距标定（两点法 / 已知距离法，支持 mirror 模式）
  poses/states.json         6 个固定状态（stand/sit/sit_chair/crouch/kneel/lie）
vrchat/pilot/tools/
  kimodo_states_to_tracker.py   Kimodo 30 关节姿势 → 8 点 tracker + 双手 + HMD
  kimodo_to_pilot.py            Kimodo 输出 npz → pilot 播放格式
  motion_to_pilot.py            动作轨迹 → /pose/trackers 连续推送
```

### 12.2 帧块协议（AI 输出侧）

AI 在回复里写：

```
⟦vrc:慢慢坐起来|1.8⟧      ← 第二字段 = 秒
⟦vrc:转|90⟧               ← 含"转/面向/朝向" = 角度
【vrc:点头|0.9】          ← 也支持全角括号
```

解析规则（`pilot/blocks.py`）：

```
参数类型   显式单位优先（° / 度 / s / 秒）
           动作含位移词（走/跑/迈/退/前进/靠近/离开）→ 一律按"秒"
           动作含"转/面向/朝向/转向" → 按"角度"
通道分派   KIMODO_HINTS（走跑跳坐站躺蹲爬舞鞠躬伸懒腰…）→ kimodo
           DIRECT_HINTS（抬头低头看点头摇头歪头挥手招手蹭摸拍…）→ direct
           其余 → direct（默认零延迟）
时长       clamp 0.8 ~ 8.0 秒；帧数 = 秒 × 30
```

状态推演（`assign_states`）：

```
只声明"终态"：STATE_RULES 是 (关键词, 目标状态)，按长短语优先匹配
初态永远取引擎内部缓存的当前状态（AI 不需要也不能指定初态）
Kimodo 段按出现顺序编号 K0/K1/K2…
禁止直接切换：('sit','sit_chair') 与 ('sit_chair','sit') —— 触发时忽略并告警
```

### 12.3 状态库

`vrchat/pilot/poses/states.json`，6 个状态：

| 状态 | 含义 | 髋高（Kimodo 空间） |
|---|---|---|
| stand | 站立 | 1.00 |
| sit | 坐地（盘腿） | 0.12 |
| sit_chair | 坐椅子 | 0.59 |
| crouch | 深蹲 | 0.42 |
| kneel | 跪坐 | 0.23 |
| lie | 躺平 | 0.05 |

生成方式：用 Kimodo 对每个状态出一道提示词生成 150 帧，取**末帧**的 30 关节姿势
（`kimodo_states30.npz`），再由 `kimodo_states_to_tracker.py` 转成 tracker/手柄/HMD 参数。

> 末帧而不是中间帧：中间帧常常还在动作过程中（"躺下"的中间帧髋高 0.47，末帧才是 0.05）。

### 12.4 Kimodo 关节 → tracker 映射

```
0 髋   = Hips          3 胸   = Chest
1 左脚 = LeftFoot      2 右脚 = RightFoot
4 左膝 = LeftShin      5 右膝 = RightShin      ← SOMA 里 Shin 就是膝关节
6 左肘 = LeftForeArm   7 右肘 = RightForeArm   ← SOMA 里 ForeArm 就是肘关节
双手 = LeftHand/RightHand（pos + pitch -80°，无掌心朝向信息）
HMD  = Head 位置，pitch 固定 -8°
```

坐标变换（Kimodo → OpenVR）：

```
Kimodo 的 +x 是角色左侧 → 取反
Kimodo 朝 +z，OpenVR 朝 -z → z 取反
```

### 12.5 视觉测距（新增）

原理：从相机中心过目标像素发一条射线，与地面平面 y=0 求交。不需要深度相机。

```
f  = (H/2) / tan(vfov/2)          ← 焦距（像素），1600×900 + 60° → 779 px
射线 = 相机坐标系 (u-cx)/f, (cy-v)/f, -1
       → 按 yaw/pitch/roll 旋到世界
       → 与 y=0 求交，得到距离/前向/横向/世界坐标
```

接口：

```
POST /look/measure   {"u": 960, "v": 900}
     → {distance_m, forward_m, lateral_m, world:[x,y,z], camera:{focal_px,pos,yaw,pitch}}

POST /look/target    {"kind":"person"}
     → 先 HOG 找人形框（最大框优先），再用框底边中点测距
     → {bbox, bboxes, measure:{...}}；框底在地平线以上时 measure=null

POST /look/calibrate {"u","v1","v2","delta_m","mode":"plane"|"mirror"}
     → 两点法反解焦距；mirror 模式下目标位移按 2× 计算（镜面反射）
```

**未标定的隐患**：`vfov=60°` 是 pilot 配置里的假设值，而抓的是 VRChat 窗口镜像，
实际 FOV 未必是 60°。所以测距的**绝对尺度**需要先用 `/look/calibrate` 标一次。

### 12.6 emote 降级开关

```
pilot.json → "emote": {"enabled": false, "address": "/avatar/parameters/VRCEmote"}
POST /emote {"id": 3}
关闭时返回 409 emote_disabled
```

开着 FBT 时 VRChat 的内置 emote 身体动画会被 tracker 覆盖（基本看不见），
所以 emote 只作为降级路线（关掉 tracker 时才用）。

### 12.7 已做 / 还没做

已实现（2026-12-15）：
```
✅ 生产者-消费者队列：Kimodo 线程写队列，播放线程按序读（direct 段先播，Kimodo 段追）
   pilot/kimodo_gen.py   KimodoGenerator：后台线程跑生成+转换，结果回调塞回 ActionRunner 队列
   actions.py            submit() 里 channel=='kimodo' 且无现成规则的段 → 交给生成器
   main.py               构造生成器并挂到 ActionRunner；pilot.json 的 kimodo 段可关
   缓存                   motions/kimodo_<sha1>.npz，同一句 prompts+duration 直接复用
```

还没做：
```
□ 状态转移表预生成（6 状态 → 30 段固定片段，0 延迟播放）
□ 接缝约束验证（末帧钉住后仍有约 26 cm 平均误差，四肢钉不牢）
□ 走路：视觉闭环（freespace 判"能不能走" + 步幅推算位移 + 动髋）
□ 世界位移归属：已确认由髋（waist tracker）驱动，HMD 只是"头"
□ 焦距标定（用木桩或镜子走一次 /look/calibrate）
```

2026-12-29 补记：
```
✅ 姿态切换平滑过渡：actions.transition_seconds（默认 0.35s，线性插值，非预生成表）
✅ 保守自动行走：pilot/autopilot.py（TTC→停 / 横向→小转 / freespace→前进，默认关）
✅ 视觉后台循环 + 抓帧/推送解耦：pilot/vision_worker.py + frames.py push 线程丢过期帧
✅ Kimodo worker 改懒加载：首次未命中缓存才启动；连续启动失败 3 次后停用（不再每次启动 pilot 都拉 16GB 文本编码器）
✅ 自动前进时程序化走路步态（pilot/walk_cycle.py：双脚反相/抬脚/手臂反摆）
✅ 显式「走路」动作（⟦vrc:走路|秒⟧ → 步态 + /input/Vertical）
✅ 真机（2026-12-29 23:40）：vr_calibrate 自动校准成功，TrackingType=6；
   站/坐/蹲/跪/躺依次切换无报错，lie 的 HMD 高度降到贴地（完整外观仍需观察端确认）
✅ 真机（2026-12-29 离线主世界）：/axis Vertical 2s → VelocityMagnitude≈3.5~4.0、
   截图 diff≈45.7、TTC 1.0~1.3；autopilot 遇中央弹窗正确停车/侧边可走时转向，
   连续转向 2.5s 超时自动锁停
✅ 在线启动链路：系统代理 127.0.0.1:7897 HTTPS 不通；进程环境 `NO_PROXY=*` 启动 launch.exe
   可登录并 Finished entering world（avatar 加载、前进/TTC 正常）；但 assets.vrchat.com 直连超时，
   home 世界内容仍错误弹窗 fallback
⏳ 干净在线世界 / 走廊 10m 验收待网络与资源恢复
⏳ 走路全身外观：VR 第一人称低头看不到本地 avatar 身体（实测低头 -55° 只见地面），
   仍需第二观察端/镜子；姿态过渡四元数长度/归一化已加单测（walk_selftest 22 项）
✅ 状态转移表：启动时预生成 6×5=30 段固定帧缓存（actions.transition_cache=30），播放零计算；
   过渡仍为线性插值（未做动作风格化）
⏳ 走路的世界位移目前走 /input/Vertical（非髋轨迹推算）、真实走廊视觉闭环验收待做
```

> 建议保留：状态库只是"锚点"，任意片段的**实际首帧**可登记成"动态状态"
> （walk_cycle 等），有效期 3 段 / 30 秒，超期回锚点，避免误差累积。

---

## 13. 2026-12-03 状态验证结果（含旋转通道结论）

### 13.1 六个固定状态的实测结果

| 状态 | 结论 | 说明 |
|---|---|---|
| stand | ✅ | 正常站立 |
| sit | ✅ | 盘腿坐地（略有悬空） |
| sit_chair | ✅ | 悬空坐、双腿自然下垂（进椅子世界会贴合） |
| crouch | ✅ 手写几何 | Kimodo 生成的两版都被 IK 解成"悬空盘腿"，改用手写坐标（髋 0.45、膝前伸 z=-0.30、脚收回髋下）后正常 |
| kneel | ✅ 重新生成 | prompt 改为"正坐/跪坐"后得到正确姿态（髋 0.236、膝着地） |
| lie | ❌ 未完成 | 位置布局正确（身体跨度 1.5 m 平铺），但 VRChat 把躯干当竖直，腿被 IK 折起来 → 蜷成一团 |

### 13.2 关键结论：tracker 旋转没有生效

验证方法（固定 lie 位置，只换腰的旋转）：

```
腰绕 X +90° / -90° / 180°、绕 Z ±90°、绕 Y 90°  共 6 种
→ 桌面观察端画面完全一致
```

也就是说：`pose_sink` 确实把 `rot` 包发到了 9201~9208，GlassVR 配置里 8 个 tracker 的
`Ntrackerrot mode` 也都是 `UDP`，但 **VRChat 侧的 tracker 姿态里没有应用这个旋转**。

后果：只要躯干拿不到"躺下"信号，脚放在地面高度时 IK 只能把腿折起来 —— 躺姿在当前方案下做不出来。

之前误判过"脚转了"：那次同时发送了位置，是位置变化造成的错觉。

> **2026-12-14 更正**：旋转并非"不生效"，而是**当时 FBT 没校准**（`TrackingType=3`）。
> 校准成功后（`TrackingType=6`）tracker 旋转是会被采信的——胸 tracker 的扭转能带动躯干，
> 但受 `FBT Spine Mode`（默认 Lock Hip）限制，脊柱前倾（鞠躬）幅度有限。
> 详情见 `docs/VRChat菜单瞄准与FBT启用实测.md`。

### 13.3 新增工具

```
tools/apply_state.py           一行命令把 states.json 的某个状态推给 pilot（每 100 ms 重发，防 SteamVR 待机）
tools/kimodo_state_update.py   从 Kimodo 生成结果挑帧（按脚贴地/膝高于脚/髋高打分）并更新单状态
tools/kimodo_state_rot.py      同上，但额外把 global_rot_mats 转成 tracker 四元数一并写入
tools/restart_vrchat.ps1       新增 -NoVr 参数（--no-vr 桌面模式）
```

### 13.4 双端观察环境（验证姿势的标准做法）

VRChat 同一账号多开会互相踢，不同账号可同时在线。搭建顺序：

```
1. 先起「观察端」客户端（launch.exe --no-vr）—— 它会继承"最后登录账号"
2. 再起一个窗口客户端，登出并登录「表演账号」，然后关掉
3. launch.exe --vr 起 VR 端 —— 继承"最后登录账号" = 表演账号
4. 用表演账号的 API 给观察号发邀请（instanceId 必须用完整 location 串），观察端点接受
5. 观察端站在侧面即可实时看到表演端的身体
```

API 发邀请注意：`instanceId` 必须是 `wrld_xxx:instance~private(usr_xxx)~region(xx)` 整串，
只给 instance 段会返回 `Invalid location`（400）。

### 13.5 待办

- [x] ~~lie~~：2026-12-15 复查，需要先解决 tracker 旋转不通；现已确认**校准后旋转可用**（TrackingType 3→6），lie 可以重新验证
- [x] ~~Kimodo 队列/多段流水线~~：2026-12-15 已实现（`pilot/kimodo_gen.py` 生产者线程 + `actions.py` 回调入队）
- [ ] 走路位移闭环（步幅推 hip + freespace 检测）
- [ ] 状态过渡表（6 状态两两过渡预生成）
