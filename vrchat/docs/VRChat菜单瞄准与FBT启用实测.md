# VRChat 菜单瞄准与 FBT 启用实测（2026-12-13）

这篇记录两件事：

1. **怎么让 GlassVR 的虚拟手柄真的射出菜单激光**（今晚摸索出来的，代价不小）
2. **为什么所有姿势参数都作用不到 avatar 上**（根因，以及为什么它不属于"参数问题"）

---

## 1. 结论摘要

| 问题 | 结论 |
|---|---|
| 追踪器个数不够？ | **不是**。FBT 最低 3 个（腰+双脚），我们有 8 个，OpenVR 里 8 个全部 `connected=1 / valid=1` |
| tracker 旋转格式不对？ | **不是**。发出的四元数在 OpenVR 读回逐位一致（+45°→`[0.924,0.383,0,0]`，+90°→`[0.707,0.707,0,0]`） |
| 手势独占模式关错了？ | **不是**。`VRC_FINGERTRACKING_USE_EXCLUSIVE=0` 只是让扳机可用，和菜单激光无关 |
| 姿势参数为什么全无效？ | **当前头像没启用 FBT**：`TrackingType = 3`，日志有 `FBIK chain length is 0`，注册表无校准数据 |
| 菜单为什么点不到？ | 手离菜单**太远**。VRChat 的手柄激光只在手靠近 UI 时才出现并交互 |

核心一句：**VRChat 每次启动都默认 3 点追踪（头+手），必须手动点一次「Calibrate FBT」才会启用全身追踪**。这是 VRChat 官方 IK 2.0 的既定行为，不是配置错误：

> To enable full body, users must manually press the calibrate button in the quick menu to start the calibration processes
> Full body users will now start up in 3pt (head and hands) IK rather than stuck in a TPose

---

## 2. 可用参数（实测能看见激光的构型）

存盘位置：`vrchat/pilot/poses/aim_ui.json`

```text
HMD     pos (0.00, 1.60, 0.00)   yaw   0.0    pitch -23.0   roll  0.0
右手    pos (0.07, 1.28, -0.38)  yaw 144.3    pitch -12.3   roll +90
左手    pos (-0.25, 1.00, 0.00)  yaw   0.0    pitch -70.0   roll -90
jitter  0.0（静止，方便观察）
```

要点：

- **手到菜单约 0.4~0.5 m**。更远时激光不出现、也不触发 hover
- `pitch -23` 是为了把主菜单底部按钮行（家/回出生点/校准/安全）带进视野；菜单是**世界锚定**的，低头会把它整体抬高
- `roll +90` = 右手掌心朝下。roll 绕射线自身轴旋转，**不改变落点**，但影响 VRChat 推导 aim pose

---

## 3. 复现步骤

```powershell
# 1) 摆姿态（pilot 在 127.0.0.1:5401）
Invoke-RestMethod http://127.0.0.1:5401/pose/jitter -Method POST -Body '{"scale":0}' -ContentType application/json
Invoke-RestMethod http://127.0.0.1:5401/pose/hmd    -Method POST -Body '{"pos":[0,1.6,0],"yaw":0,"pitch":-23,"roll":0}' -ContentType application/json
Invoke-RestMethod http://127.0.0.1:5401/controller/pose -Method POST `
  -Body '{"hand":"right","pos":[0.07,1.28,-0.38],"yaw":144.3,"pitch":-12.3,"roll":90}' -ContentType application/json
```

```python
# 2) 用 OSC 打开主菜单（不需要鼠标）
from pilot import osc
osc.send('/input/QuickMenuToggleRight', 1, host='127.0.0.1', port=9010)
time.sleep(0.4)
osc.send('/input/QuickMenuToggleRight', 0, host='127.0.0.1', port=9010)
```

```python
# 3) 点按钮 + 用 TrackingType 当判据
post('/controller/trigger', {'hand': 'right', 'value': 1.0})
# ... 读 OSCQuery /avatar/parameters/TrackingType，命中校准则从 3 跳到 6
```

`TrackingType` 是最可靠的判据（不依赖看图）：

- `3` = 只有头手（当前状态）
- `4` = 有腰/胸 tracker 参与
- `6` = 双脚也被追踪（FBT 真正生效）

---

## 4. 踩过的坑（别再重复）

### 4.1 激光在低分辨率截图里会消失

激光是**青绿色细线**，采样到的颜色 `BGR≈(186, 242, 39)`。我们的 `/capture` 是 1123×649，经过缩放 + JPEG 压缩后这条 1~2 像素的线基本被抹掉，肉眼看不出、阈值检测也抓不到。

→ **要判断激光落点，用 1920×1080 的高分辨率截图**，或者直接让人看头显。

### 4.2 自动检测会被菜单自身的绿色元素干扰

掩码 `(b>150)&(g>200)&(r<95)` 会同时命中菜单里的绿色图标（活动/世界/探索→按钮），连通域里约 1000 个像素，全部是静态 UI。

→ 不要用"青色像素最大值"当端点，要用**细长连通域**（对角线 >100px 且填充率 <0.3）。

### 4.3 用整帧差分判断 hover 一定失败

主菜单顶部的活动横幅是**自动轮播**的，跨帧差分基线噪声就有 20+，任何"按钮高亮"都会淹没在里面。

→ 判据要用 `TrackingType`（状态量），不要用画面差。

### 4.4 VR 镜像窗不吃鼠标点击

坐标、前台窗口都验证过：`SetForegroundWindow` 能成功，`mouse_event` 也发出去了，但 Unity 不处理窗口消息，菜单毫无反应。

唯一能吃鼠标的是**桌面模式**（`--no-vr`），而桌面模式没有 FBT，所以对校准没用。

### 4.5 不加 `--no-vr` 会自己进 VR

SteamVR 在跑时，`launch.exe --osc=9010` 会**自动进 VR 模式**，看起来像"桌面模式点了没反应"，实际是 VR 镜像窗。要真桌面模式必须显式 `--no-vr`。

---

## 5. 虚拟手柄（ViGEmBus）的定位

`vrchat/pilot/tools/vpad.py` 可以创建虚拟 Xbox 手柄（UDP `127.0.0.1:5410` 控制摇杆/按键）。实测：

- 重启 `ViGEmBus` 服务后可用（**不需要管理员权限**），否则报 `VIGEM_ERROR_TARGET_NOT_PLUGGED_IN`
- VRChat **必须在手柄存在之后启动**才会识别：`Connected controller: (Controller (XBOX 360 For Windows))`
- 但在 **VR 模式**下，手柄驱动的是**移动/动作**，不是桌面模式那种"摇杆虚拟光标"：
  - `A` 键有响应，左摇杆横向能让 Quick Menu 图标高亮移动一格
  - **无法**把光标精确定位到某个按钮上

→ 手柄方案对"点菜单按钮"帮助有限，真正可行的是**手柄激光 + 近距离**（见第 2 节）。

---

## 6. 待办

- [ ] 在能点菜单时执行一次 **Calibrate FBT**，确认 `TrackingType` 从 `3` → `6`
- [ ] 校准成功后再验证鞠躬/蹲/跪/躺（此前这些动作"失败"很可能只是因为 FBT 没启用）
- [ ] 校准后复核 tracker 旋转是否被采纳（当前无法验证，因为 tracker 根本没参与 IK）
- [ ] 把 `aim_ui.json` 的瞄准姿态接进 `tools/`，做成 `aim_ui.py`：一键摆好 + 开菜单 + 报告 `TrackingType`
- [ ] **动作生成提示词里加一句"角色是女孩"这类描述即可**，不要写膝间距/手位置之类的数值范围约束：
      实测 Kimodo 生成的 `crouch`/`sit` 默认双膝外张，加一句性别/气质描述让其自行把握分寸即可；
      已手工把 `crouch` 改成并膝、`sit` 改成正坐，但生成端靠描述约束更省事。

---

## 7. 相关工具

| 文件 | 用途 |
|---|---|
| `pilot/poses/aim_ui.json` | 本文档第 2 节的瞄准姿态（存盘版） |
| `pilot/tools/vpad.py` | 虚拟 Xbox 手柄（UDP 5410 控制） |
| `pilot/tools/vr_login.py` | 两步式登录（桌面模式填表 → 验证码 → 切回 VR） |
| `pilot/tools/tune_perf.ps1` | 性能调优（FPS/抗锯齿/阴影/GlassVR 刷新率） |
| `pilot/tools/aim_nudge.py` | 右手朝向/位置微调 |
