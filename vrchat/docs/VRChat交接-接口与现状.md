# VRChat 接入交接：接口与现状

> 目的：把「VRChat 与本项目的耦合」收敛成三条通道，方便另一个对话直接接手实现。
> 日期：2026-12-13
> 接手会话：session-0dc7ed01-c3c2-4ba6-ab02-e6caa0d19878

> 结论先行：**VRChat 侧只需要三类数据 —— 文本传入、图片传入、文本传出**，其余都是实现细节。

---

## 0. 一句话现状

```
网络       api.vrchat.cloud / pipeline.vrchat.cloud 今天可直连（必须带正常 UA，否则 403）
集群       vrchat-service 在跑（HTTP :5301），订阅调度器正常，偶发 idle 重建
客户端     admin-panel（C#，Windows）与 vrc-pilot（Python，Windows）都有 VRChat 能力，二选一/互补
进度       vrc-pilot P1 骨架完成；P2 校准、P3 闭环、P4 面板迁移未做
动作       S1 骨骼动作播放链路已自检通过，卡在「需要 VR 运行时」这一物理前提
```

---

## 1. 三条接口契约（唯一需要对齐的部分）

### 1.1 文本传入（人 → AI）

调用方：面板或 vrc-pilot 把 chatbox/输入框里的文字发给集群。

```
POST http://<vrc host>:5301/submit
Content-Type: application/json

{
  "text": "要对 AI 说的话",
  "session_id": "",              // 可选；空则按 session_mode 推导
  "session_mode": "independent",  // shared=与 QQ 共用会话 / independent=独立
  "user_id": "owner",
  "agent_id": "",                // 空则默认 main
  "images": [],                  // 可选：图片路径/URL 列表
  "client_message_id": "",       // 可选：幂等
  "scheduler_target": ""
}
→ 200 {"ok": true, "session_id": "...", "task_id": "..."}
```

实现：`services/vrchat-service/app/http_api.py` → `channel.submit()` → scheduler.CreateTask。

### 1.2 文本传出（AI → 人）

调用方：vrchat-service 收到调度器事件后推给 VRChat。

```
调度器事件 assistant_message / assistant_intermediate（visible_to_user=true）
  → vrchat-service 订阅 → OSC 发到 VRChat chatbox
  → /chatbox/input (bool: 立即发送, bool: 通知音)
```

限制（`services/vrchat-service/app/bridge.py`）：

```
VRC_CHATBOX_MAX_CHARS   默认 144（超出要拆分）
VRC_CHAT_MIN_INTERVAL   默认 1.5s（两条 chatbox 最小间隔）
VRC_OSC_SEND_PORT       默认 9000（VRChat 监听）
```

拉取类接口（调试用）：

```
GET  http://<vrc host>:5301/replies     最近回复
GET  http://<vrc host>:5301/config      当前配置
GET  http://<vrc host>:5301/poses       姿势表
POST http://<vrc host>:5301/sequence    动作序列（文本 → 姿势/动作）
POST http://<vrc host>:5301/parse       只解析不执行
```

### 1.3 图片传入（画面 → AI）

调用方：抓帧侧（面板 PrintWindow 或 vrc-pilot 抓帧）。

```
POST http://<vrc host>:5301/shot          body = 图片原始字节（image/png 或 jpeg）
→ 200 {"ok": true, "bytes": N, "ctype": "image/png"}

GET  http://<vrc host>:5301/shot/latest.png   取最近一帧
GET  http://<vrc host>:5301/shot/check        帧状态/时间
```

图片另一种用法：随 `/submit` 的 `images` 一起传（作为本轮任务的图片附件）。

vrc-pilot 侧的等价接口（Windows 本机）：

```
GET  http://127.0.0.1:<pilot port>/health      健康 + 抓帧 + vision 状态
GET  http://127.0.0.1:<pilot port>/capture     最新一帧 JPEG
POST http://127.0.0.1:<pilot port>/osc         发一个 OSC {"addr": "...", "args": [...]}
GET  http://127.0.0.1:<pilot port>/vision      Perception（flow/horizon/freespace）
POST http://127.0.0.1:<pilot port>/vision/step 手动推一次
POST http://127.0.0.1:<pilot port>/motion/play 播放骨骼动作
POST http://127.0.0.1:<pilot port>/motion/stop
```

---

## 2. 谁负责哪一段

| 组件 | 位置 | 职责 |
|---|---|---|
| 面板（C#） | dmin-panel/Pages/VrchatPage.xaml(.cs) | **只做启动器**：启动/停止 pilot、显示健康状态 |
| vrc-pilot（Python） | rchat/pilot/ | 抓帧、视觉（光流/地平线/自由空间）、OSC、chatbox、骨骼动作播放 |
| 集群渠道 | `services/vrchat-service/` | 文本进出、图片落地、调度器对接、动作解析 |

---

## 3. 进度与阻塞

| 阶段 | 内容 | 状态 |
|---|---|---|
| P1 | vrc-pilot 骨架（/health /capture /osc /vision） | ✅ 完成 |
| P2 | 离线校准（真实截图跑 flow/horizon/freespace） | ⏳ 未做 |
| P3 | 保守闭环（TTC 小→停、横向偏差→小转，默认关） | ⏳ 未做 |
| P4 | 面板迁移：只保留启动器，控制交给 pilot | ✅ 完成（2026-12-13） |
| P5 | 性能调优（抓图/vision 解耦、丢过期帧） | ⏳ 未做 |
| S1 | 骨骼动作播放（tracker → VRChat 全身 IK） | ⏸ 卡在 VR 运行时 |

S1 的阻塞（不是代码问题）：

```
· 桌面模式推 tracker 无效，需要 VR 模式
· 当前机器未装 SteamVR；方案是 SteamVR + null HMD（仓库 vrchat/hmd 里的驱动）
· tracker 编号→身体部位需要在 VRChat 里实测校准
· FBT 生效后会覆盖 GoGoLoco 姿势，需要分场景
```

---

## 4. 待确认（留给接手的人）

```
1. OCR 实现：面板里是 C# Windows.Media.Ocr；vrc-pilot 要迁的话用 Windows.Media.Ocr 还是 tesseract？
2. vision 帧率与推图帧率是否分离（15 fps vs 5 fps）？
3. 闭环默认关闭，还是给面板加一个「自动行走」开关？
4. rchat/ 目录已作为独立组件入库；后续新增能力都放这里，面板不再承载控制逻辑
```

---

## 5. 目录结构（2026-12-13 迁移后）

`
vrchat/
  pilot/      Windows 控制程序（抓帧/视觉/OSC/chatbox/动作）
  hmd/        OpenVR 驱动骨架（SteamVR + null HMD）
  vrspace/    OpenVR 小工具（早期实验）
  docs/       渠道设计 / 视觉闭环 / 体感参数 / GlassVR / 本交接文档
  README.md   架构与接口总览
`

admin-panel 侧的 VRChat 服务（OSC / 抓屏 / 聊天捕获 / 视觉意图）已删除，
VrchatPage 只剩启动器：启动 python vrchat\\pilot\\main.py --config pilot.json，
并轮询 http://127.0.0.1:5401/health。
---

## 6. 自测命令（最小闭环）

```powershell
# 1. 集群渠道存活
curl http://<vrc host>:5301/health

# 2. 文本入：提交一句，看返回 task_id
curl -X POST http://<vrc host>:5301/submit -H "Content-Type: application/json" `
     -d '{"text":"测试文本","session_mode":"independent","user_id":"owner"}'

# 3. 图片入：把一张截图推上去
curl -X POST --data-binary "@C:\path\shot.png" -H "Content-Type: image/png" `
     http://<vrc host>:5301/shot

# 4. 文本出：触发一次 AI 回复，观察 VRChat chatbox（或 GET /replies）

# 5. vrc-pilot 本机
curl http://127.0.0.1:5401/health
curl -o shot.jpg http://127.0.0.1:5401/capture
```

---

## 7. 设计文档索引

```
docs/VRChat渠道设计.md          渠道整体设计（文本/动作/chatbox 规则）
docs/VRChat视觉闭环方案.md      抓帧、视觉、闭环分阶段、已知坑、S1 骨骼动作
docs/GlassVR接入VRChat方案.md   眼镜/体感硬件方案
docs/VRChat体感接入实测参数.md  实测参数（速度、角速度、FOV 等）
```
