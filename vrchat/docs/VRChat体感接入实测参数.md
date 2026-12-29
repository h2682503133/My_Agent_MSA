# VRChat 体感接入 · 实测参数与踩坑记录

> 2026-12-01 凌晨实测（Windows + SteamVR 2.18.4 + GlassVR v2.4 + VRChat Steam 版）
> 全部数值都是在这个环境里读回验证过的，改环境后需重新确认。

## 1. 坐标约定（OpenVR 右手系）

```
+x 右    +y 上    -z 前（重要：+z 是身后）
```

GlassVR 的 UDP 输入端口（由 **vrserver 驱动**监听，不是 GlassVR 应用）：

| 设备 | 端口 | 数据包 |
|---|---|---|
| HMD | 9100 | `b'pos'+<3d>`、`b'rot'+<4d>`(w,x,y,z) |
| tracker 0/1/2 | 9201 / 9202 / 9203 | 同上 |
| 右手柄 | 9001 | 见下方手柄协议 |
| 左手柄 | 9002 | 同上 |

注意：`hmd port` 在 GlassVR 应用里默认会写回 **9000**，和 VRChat 的 OSC 端口冲突；
必须在 **GlassVR 应用关闭**时改配置文件，然后再启动 SteamVR。

## 2. 手柄型号与按键映射（关键）

GlassVR 的 `con type` 决定 VRChat 能用的键：

| 型号 | controller_type | VRChat 菜单键 | 扳机 click |
|---|---|---|---|
| vive | `vive_controller` | `/input/application_menu`（GlassVR 不提供 ❌） | 有 |
| touch | `oculus_touch` | `B`（右）/`Y`（左）✅ | **无** ❌ |
| knuckles | `knuckles` | `B` ✅ | 有 ✅ |

实测按键位（knuckles）：

```
a      → 0x4         (Grip)
b      → 0x2         (ApplicationMenu)
trigger → 0x200000000 (Trigger，模拟量 1.0)
```

UDP 输入包格式：

```
Vive   'ive' : <3s6?3d>   system,grip,select,trigger_btn,touch_btn,touch_cap, trigger,touch_x,touch_y
Touch  'itc' : <3s8?4d>   system,a_x,a_x_cap,b_y,b_y_cap,trigger_cap,joy_btn,joy_cap,
                          trigger,grip,joy_x,joy_y
Index  'idx' : <3s12?8d>  a,b,system,joy_btn,trigger_btn,
                          a_cap,b_cap,system_cap,joy_cap,trigger_cap,touch_cap,grip_cap,
                          joy_x,joy_y,touch_x,touch_y,trigger,touch_force,grip_pull,grip_force
```

## 3. Tracker 角色（让 VRChat 认成腰/脚）

写在 `C:\Program Files (x86)\Steam\config\steamvr.vrsettings`，**SteamVR 关闭时**写：

```json
"trackers": {
  "/devices/glassvr/GlassVRTrk0": "TrackerRole_Waist",
  "/devices/glassvr/GlassVRTrk1": "TrackerRole_LeftFoot",
  "/devices/glassvr/GlassVRTrk2": "TrackerRole_RightFoot"
}
```

启动 SteamVR 后 controller_type 会变成 `vive_tracker_waist / _left_foot / _right_foot`。
注意格式必须是**扁平字符串**，写成嵌套对象会被 SteamVR 启动时删掉。

## 4. SteamVR 待机问题

HMD 姿态长时间不动 → SteamVR 判定无人佩戴 → `entering standby`，输入可能不生效。

修法：pilot 的 `PoseSink` 给 HMD 姿态加**微动**（±1.2cm、±0.5° 的正弦抖动），
日志出现 `leaving standby` 后不再进入。

另外 `steamvr.pauseCompositorOnStandby = false`。

## 5. T-pose 校准姿态（已实测通过）

见 `vrchat/pilot/poses/tpose.json`：

```
HMD      (0, 1.60, 0)      yaw 0 / pitch 0
髋       (0, 0.95, 0)
双脚     (±0.12, 0.08, 0)
左手柄   (-0.85, 1.38, -0.02)  yaw +90  roll -90   ← 掌心朝下
右手柄   (+0.85, 1.38, -0.02)  yaw -90  roll +90
```

palm 关键：`yaw ±90` 让手指指向两侧，`roll` 左负右正才是掌心朝下（正负反了会朝上）。

## 6. 界面操作

- **主菜单**：键盘 `Esc`（SendInput 到 VRChat 窗口即可）
- **快捷菜单**：手柄 `B`（touch/knuckles 型号）
- **菜单跟随左手**：把左手控制器放到 `(0.05, 1.05, -0.55)` 附近可让菜单完整出现在视野内
- **头部俯仰**：低头 15°（`pitch=-15`）能让菜单进入视野中央

## 7. 瞄准补偿（射线落点 ≠ 瞄准点）

VRChat 的射线来自手柄 aim pose，和发送的 raw pose 有固定偏移。
实测（手柄放在视线射线 0.55m 处）：`land_x ≈ 1.77 × aim_x − 906`。
更稳的做法是看屏幕上的青色激光落点，按像素差直接迭代。

## 8. 点击问题（未解决）

现象：射线能 hover（出现 tooltip、按钮高亮），但扳机 press 不触发点击。
已确认扳机模拟量（1.0）与按键位都到达 OpenVR。

待验证方案：
1. 用 SteamVR 绑定编辑器把 VRChat 的 `Interact` 改绑到 **A 键**（布尔 click）；
2. 自写手柄驱动（`vrchat/hmd` 已有骨架），用 `IVRDriverInput` 创建带 click 的布尔组件。

## 9. Kimodo（运动生成）部署

```
D:\DuanKou\tools\kimodo\
├── kimodo-main\                 仓库
├── models\Kimodo-SOMA-RP-v1.2\  model.safetensors 1080.7 MB + config + stats
└── .venv\                       torch 2.8.0+cu128（RTX 4070 Laptop，cuda=True）+ 依赖
```

首次运行需下载文本编码器，建议设置 `HF_ENDPOINT=https://hf-mirror.com`。

---

# 2026-12-01 04:57 状态更新（FBT 已打通）

## A. 已确认可用

| 能力 | 证据 |
|---|---|
| HMD 姿态 → 头/视线 | 发 yaw=30 读回 30.4；pitch=15 读回 15.0 |
| 髋 tracker → 身体上下 | 髋 0.95→0.80（下蹲）角色跟随 |
| 双脚 tracker → 腿部 | 左脚 0.08→0.55 角色抬腿；右脚前伸 0.35m 跟随 |
| 右脚外展 | 右脚 → (0.95, 0.92, 0) 侧向张开，位置映射基本准确 |
| T-pose 校准 | 通过（校准后日志不再出现 `FBIK chain length is 0`） |

**tracker 索引对照（与 SteamVR 角色一致）**

```
索引 0 → 端口 9201 → GlassVRTrk0 → TrackerRole_Waist      （髋，y≈0.95）
索引 1 → 端口 9202 → GlassVRTrk1 → TrackerRole_LeftFoot   （左脚，y≈0.08）
索引 2 → 端口 9203 → GlassVRTrk2 → TrackerRole_RightFoot  （右脚）
```

## B. 扳机模拟量的 SteamVR 表现（实测）

SteamVR 输入状态指示灯：

```
1.00 → 白（判定为按下 / click 生效）
0.75 → 白
0.50 → 蓝（软拉，不构成 click）
0.25 → 蓝
0.00 → 不亮
```

结论：VRChat 的 `click_activate_threshold = 0.7` 与这个分界吻合，
发 1.0 就是一次合法 click —— **扳机链路本身没问题**。

## C. 仍未解决：VRChat 收不到手柄动作

现象（knuckles 型号，SteamVR 层全部正常）：

- 右手 B → SteamVR 显示 `0x2`（ApplicationMenu）亮，**VRChat 菜单无反应**
- 左右手 B、长按 0.8s／短按 0.3s 都无反应
- 双手扳机同时按 1.2 秒 → 无反应
- 射线指向按钮时能 hover（tooltip 出现），但点击不生效

即：**SteamVR 收到输入，但 VRChat 的 action 层收不到。**
界面目前只能靠**鼠标**操作（VRChat 窗口接受鼠标点击，实测可点「校准」）。

## D. 待办（明天优先级）

1. **用鼠标完成 FBT 校准流程**（用户点界面 + 我们摆姿态配合），
   之后再用姿态数据驱动角色做动作；
2. 若要恢复手柄可用，二选一：
   - 用 SteamVR 绑定编辑器把 `Interact` / `menu` 改绑到布尔键（A）；
   - 自写手柄驱动（`vrchat/hmd` 骨架已在），用 `IVRDriverInput` 创建真正的 click 组件；
3. 接 `motion.py` / Kimodo 轨迹 → `/pose/trackers` 实时驱动。

## E. 操作教训（重要）

- **不要杀 `vrwebhelper` 进程**：它是 SteamVR 所有设置/绑定/仪表盘界面的 Web 后端，
  杀掉后设置面板打不开，只能重启 SteamVR 恢复（2026-12-01 04:30 踩过）。
- GlassVR 应用退出时会把 `hmd port` 写回 9000（撞 VRChat OSC）、`trackers num` 写回 0；
  改配置请在应用关闭时改，改完启动 SteamVR 前再核对一次。
- SteamVR 待机：HMD/tracker 姿态长时间不动会 `entering standby`；
  微动系数 `jitter_scale = 1.0`（±1.2cm / ±0.5°）可稳定压制（实测 65 秒不进待机）。
  调试校准时可临时 `POST /pose/jitter {"scale": 0}` 保持完全静止。

## F. pilot 接口一览（本地 5401）

```
GET  /pose              读取 HMD + tracker 状态（含 jitter_scale）
POST /pose/hmd          {pos, yaw, pitch, roll}
POST /pose/trackers     {positions:{idx:[x,y,z]}, rotations:{idx:[w,x,y,z]}}
POST /pose/jitter       {scale: 0..1}
GET  /controller        读取双手状态
POST /controller/pose   {hand, pos, yaw, pitch, roll}
POST /controller/press  {hand, button:'trigger'|'b'|'a'|..., seconds}
POST /controller/trigger{hand, value:0..1}   ← 直接写扳机模拟量
```
---

# 2026-12-02 23:20 状态更新

## G. 已验证可用

```
✅ 8 点 tracker（髋/胸/双脚/双膝/双肘）+ 双手 + HMD，VRChat 全身体感正常
✅ FBT 校准持久（换姿势不需要重校准；只有 SteamVR 角色变了才要重来）
✅ 帧块解析：⟦vrc:动作|秒/角度⟧，通道分派 + 状态推演 + Kimodo 编号
✅ 状态库 6 个（stand/sit/sit_chair/crouch/kneel/lie），由 Kimodo 生成
✅ 视觉测距：/look/measure、/look/target（HOG 检测）、/look/calibrate（两点法）
✅ Kimodo 全链路：文本 → 150 帧动作（约 5 秒）→ 8 点轨迹 → /pose/trackers
✅ 手柄：右扳机点击可用、A=jump 可用；B 键映射不上（用 Esc 代替）
```

## H. 实测数字

```
Kimodo 延迟（150 帧 / 100 步，4070）
  冷启动整条命令        26.5 s
  常驻进程（缓存提示词）  ~5.7 s（100 步）/ 3.0 s（50 步）
  文本编码（8B，CPU）     4.4 ~ 6.3 s
  每次调用的固定开销      约 3.3 s（CFG 双前向 + 解码）
  帧数上限建议            ≤ 240 帧（8 秒），再长显存与质量都掉

约束（把末帧钉到 sit 姿势生成"坐下"）
  无约束                 末帧与目标平均误差 36.6 cm
  钉末帧（3 帧）          26.6 cm
  首末都钉                25.9 cm
  → 根/髋钉得住（髋高 0.12 vs 目标 0.12），四肢钉不牢

视觉测距（1600×900 帧，f=779 px）
  v=900（画面下沿）       前方 2.10 m
  v=700                  前方 9.35 m（1080p/60° 时）
  偏右 200 px             横向 1.00 m
  低头 20° 画面中心        前方 4.40 m
```

## I. 已知问题

```
① VRChat 掉线频繁（网络）
   Photon 日志：Failed to connect to network region / ClientTimeout
   Clash 假 IPv6（fdfe:dcba:9876::）会让 VRChat 优先进 IPv6 → UDP 打不通
   → 解法：TUN 开 + IPv6 关；或直连（但不稳）
   验证：解析 gcams1183.exitgames.com 若只有 AAAA 假地址，必然连不上

② HOG 检测不稳
   会把墙、地面纹理当成人（误检框），标定/测距前最好换 YOLO ONNX

③ lie 状态生成不稳
   提示词稍弱就"没躺下去"（髋 0.47 而不是 0.05），必须取末帧 + 校验髋高

④ crouch 容易被理解成"坐下"
   提示词要写 deep squat / knees bent / hips above the knees

⑤ FOV 未标定
   测距的绝对尺度依赖 vfov=60° 这个假设，需要用已知距离标一次

⑥ B 键映射不上
   GlassVR 的 index 包把 b 发成 ApplicationMenu，VRChat 等的是 /input/b
   实用替代：Esc 开主菜单
```

## J. 操作教训（新增）

```
· 不要写"先杀再启"的一行命令：中途被中断就只剩"杀了"这半步
  正确顺序：先判断在不在跑，在跑就只启动/只操作，不无条件 Stop-Process
· 改 model_list.json 走 PVC（/app/config），服务会热加载，不用重启
· 改镜像后记得 release.py sync，否则一键部署会把手工 tag 覆盖回去
· VRChat 网络排查顺序：解析结果 → 代理/TUN → IPv6 → 区域（eu/us）
```

## K. pilot 接口一览（2026-12-02 更新）

```
POST /pose/hmd              {pos,yaw,pitch,roll}
POST /pose/trackers         {positions:{idx:[x,y,z]}}
POST /pose/jitter           {scale}
POST /controller/pose       {hand,pos,yaw,pitch,roll}
POST /controller/press      {hand,button,seconds}
POST /controller/trigger    {hand,value}
POST /look/measure          {u,v}                     ← 新增
POST /look/target           {kind:"person"}            ← 新增
POST /look/calibrate        {u,v1,v2,delta_m,mode}     ← 新增
POST /emote                 {id}（默认关闭，返回 409）  ← 新增
GET  /pose                  读取 HMD + tracker 状态
GET  /capture               JPEG 帧
```

## L. 下一步优先级

```
1. 焦距标定（木桩或镜子，一次即可）
2. 状态姿态验收：sit / sit_chair / crouch / kneel / lie 逐个看，不对就改提示词重生成
3. ~~队列：Kimodo 生产者 + 播放消费者（direct 段先播，Kimodo 段追）~~
   ✅ 2026-12-15 已实现：pilot/kimodo_gen.py
4. 走路闭环：freespace 判可走 + 步幅推位移 + 动髋
```