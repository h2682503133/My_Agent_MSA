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

---

## 8. 变更记录（2026-12-13 晚）：chatbox 改由 pilot 发送

原设计（§1.2）是「vrchat-service 订阅调度器事件 → 自己发 OSC」。实际部署里这条走不通：

```
· vrchat-service 在 pod 内，VRC_HOST 默认 127.0.0.1 → UDP 到不了宿主机 VRChat
· P4 迁移后 admin-panel 的 OSC 实现已删除
· 结果：chatbox 三处全断，AI 说不出话
```

新链路（已实现并自测）：

```
pilot 每 2 s 拉 GET <channel>/replies?after=<seq>   （只读查询，不消费）
  → 按 seq 游标去重（游标持久化在 .pilot-chatbox-cursor.json，重启不重播）
  → blocks.parse_reply() 剥掉 ⟦vrc:…⟧（/replies 的 text 是原始正文）
  → 144 字拆分 + 1.5 s 限流
  → OSC /chatbox/typing + /chatbox/input → 127.0.0.1:9000
```

新增接口（pilot 侧）：

```
GET  :5401/chatbox            队列 / 已发 / 游标 / last_error
POST :5401/chatbox            {"text","immediate","notify","typing_ms"}
```

自测：

```powershell
cd vrchat\pilot
python tools\chatbox_selftest.py   # 34 项，无需 VRChat
python tools\chatbox_e2e.py        # 20 项，真进程 + 假 OSC + 假 /replies
```

遗留约束：

```
· /replies 必须带 ?after=，不带是「取走即消费」模式（会推进服务端游标并删条目）
· 服务端 deque(maxlen=200)，取走即删，轮询间隔不能太长
· 集群 → 宿主仍无 push 通路（无 NodePort 直连 pilot），所以只能 pull
· pilot 必须能 HTTP 到 :5301 —— 已由 svc vrchat-lan(NodePort 30531) + 容器 lan-vrchat
  转发到宿主 127.0.0.1:5301，pilot.json 无需改动
```

补充事实（2026-12-13 与集群侧核对）：

```
· vrchat-service 里没有自动 OSC 发送路径：channel._push 只写 /replies 队列，
  http_api 没有 /chat、/reply 路由，bridge.chat 只在内部自测被调用
  → 不会出现「服务与 pilot 各发一条」的重复
· /replies 返回 {"replies":[...]}，每条含 seq / event_id / type / text / images /
  session_id / at；type 只有 assistant_message 与 task_waiting_user
```

### 8.1 2026-12-13 深夜更正：真正的坑是「订阅空窗」，不是会话过滤

**曾经的误判**（我踩过，别重复）：`/replies` 为空时很容易以为服务端按 `session_id`
过滤、只收 `vrchat_*` 会话。**错。** `channel._push` 只做三件事：

```
event_type ∈ {assistant_message, task_waiting_user}
text 非空
event_id 去重（最近 500 个）
→ append 进 deque
```

`_session_accepted()` 这个函数还在但**全仓库没有调用点**（死代码）。
所以 `/submit` 的 body 覆盖 `session_mode` / `user_id` **不影响回收**，两种模式都能进 `/replies`。

真正的故障是两个独立问题叠加：

```
① 订阅空窗
   scheduler 的 SUBSCRIBE_MAX_LIFETIME_SECONDS = 300s，到点主动结束事件流；
   而 vrchat-service 客户端只在 idle 600s 后才重连
   → 中间约 300 秒没有任何订阅者
   → scheduler 日志："no subscriber for channel='vrchat' ... -> buffered"

② 空窗期的两种会话表现不同
   independent(vrchat_owner) → 没有 QQ 兜底 → 事件只进 buffer，/replies 空
   shared(qq_2195239690)     → 调度器跨渠道 fallback 投到 QQ → 用户只在 QQ 看到
```

修复（vrchat-service v2.6 / v2.7，已部署）：

```
· subscribe_events：流结束 1 秒内发现并重连（原来要等 600s idle）
· _push 去掉 "<agent_id>:" 前缀（调度器给 assistant_message 加的前缀不该上屏）
```

**排查顺序**（下次 /replies 空的时候按这个查，别怀疑 session）：

```
1. scheduler 日志有没有 "subscriber vrchat-1 registered channels=['vrchat']"
2. 有没有 "no subscriber for channel='vrchat'"（有 = 空窗期，回复在 buffer 里）
3. 再看 GET /replies?after=0 与 pilot 的 cursor
```

### 8.2 渠道会话配置在哪（P4 之后）

不在 admin-panel 了（面板那块客户端已删），而在**vrchat-service 的 deployment env**：

```
VRCHAT_SESSION_MODE   shared | independent
VRCHAT_USER_ID        shared 时填 QQ 号，例如 2195239690
VRCHAT_AGENT_ID       例如 main
```

自检只看一条：`curl -s localhost:5301/config`，期望

```json
{"channel":"vrchat","session_mode":"shared","user_id":"2195239690",
 "session_id":"qq_2195239690","agent_id":"main", ...}
```

> P4 删面板时这个绑定被漏下，一度回退成默认的 `independent` / `owner`（`vrchat_owner`），
> 表现为「AI 在 VRChat 里没有上下文、回复也收不到」。**换机器/重部署后一定要核对 `/config`。**

### 8.3 主人进程怎么绑（两个实例的分工）

```
AI 那只（持有 UDP 9000）  →  截图 / vision / 推帧 / OSC 输出
主人那只（没有 OSC）       →  只做 OCR：读他在输入框（Y）里打的字 → POST /submit
```

- **为什么主人没有 OSC**：VRChat 每个实例启动时都去抢 9000，先起的拿到；后起的打印
  `Could not Start OSC: Address already in use` 并**没有 OSC**。所以绑定的本质是
  **启动顺序：AI 必须先生**（`restart_vrchat.ps1` 等端口释放就是为这个）。
- **为什么不能用端口反查主人**：他根本没占端口。只能排除法：
  `所有 VRChat.exe 窗口的 pid − find_osc_owner_pid(9000)`。
- **判定必须用进程可执行名 `VRChat.exe`，不能用窗口标题**。踩过：按标题含 `vrc` 匹配
  会把浏览器算进来（实测 Edge 标签页「限制查看 vrchat 文件夹内容」被当成了 VRChat 实例，
  排除法于是把主人 pid 认成了 Edge）。已改为 Toolhelp 进程表 + `VRChat.exe` 比对。
- **候选不唯一就不猜**：`resolve_owner_pid()` 在候选 >1 时返回 0 并给出 `ambiguous(...)`，
  要么配 `chat_input.pid`，要么先把多余的实例关掉。

接口：

```
GET  :5401/owner-chat        pid / bind_reason / last_read / submitted
POST :5401/owner-chat        手动跑一轮（调试）
GET  :5401/chat?source=owner 只读 OCR（Y 没按 → chat_box_closed）
```

触发规则：文字变化就重新计时，**不变 ≥3s 且 ≥2 字**才 POST `/submit`；
去重是**历史式**的（最近 `dedupe_history`=5 条），命中历史就不投 —— 清空重打同一句也不会再投。

> 现状：**已在真机双实例验证通过**（AI 56420 持 9000 / 主人 59572 无 OSC）。
> 主人按 `Y` 打字「看得见吗？」→ OCR 判稳 → `POST /submit` → `task_id` 入队
> `qq_2195239690` → AI 回复进 `/replies` → 剥掉 `⟦vrc:挥手⟧`（动作段记日志）→ chatbox 上屏。
> 自测 32 项：`tools/owner_chat_selftest.py`。

**OCR 的三个坑（都在真机上踩到，已修）**：

```
① 标题"聊天内容"被认成"鹽 天 内 容"（"聊"错 + 字间插空格）→ 严格匹配会把面板判成没打开
   修法：字符命中 ≥2 就算标题；再不行退一步认"内"+"容"
② 输入框光标闪烁 → OCR 每帧末尾多一个"丨" → 文字永远在变 → 永远停在 settling
   修法：归一化时剥掉 丨|¦│┃，并容忍"等长只差一个字"的抖动（不等长一律算真变化）
③ 找不到计数器"5 / 144"时，文字带没有上界 → 把整屏下半部分都 OCR 进去
   修法：给文字带一个 0.28×crop 的上界，横向裁掉两侧 3D 画面，放大倍数按带宽自适应
```


---

## 9. 身高（2026-12-13 实测：可以纯 OSC 控制）

VRChat 每次启动会把 avatar 身高恢复成**模型原生高度**（本例 1.27），而 AI 侧是自动
启动 VR、没人能拉滑杆。实测 OSC 通道可用：

```
OSCQuery  /avatar/eyeheight     ACCESS=3（可读写）  TYPE=f
          /avatar/eyeheightmin  = 0.2
          /avatar/eyeheightmax  = 5.0
          /avatar/eyeheightscalingallowed = true（世界允许缩放）
写 /avatar/eyeheight 1.70 → 读回 1.7    画面目视确认变大
写 /avatar/eyeheight 1.27 → 读回 1.27
写 /avatar/eyeheight 1.68 → 读回 1.68
```

`pilot/avatar.py` 每 5s 校验一次、偏差 >0.02 就写回。实测自愈：人为改成 1.30，
8 秒后自己回到 1.68（`applied: 1`）。

**踩过的坑（很重要）**：

```
· 之前两次"写无效"的测试全是脏数据：读写不是同一个实例。
  抢不到 OSC 端口的那只，OSCQuery 树是空的（0 子节点），读什么都 404。
· OSCQuery 的 VALUE 是**实时**的（手动改完立刻能读到），不是快照。
· 探测 OSCQuery 端口别用 /avatar/parameters/AngularY —— 当前 avatar 上可能没这个
  参数，会让"明明开着却探测失败"。改用 /avatar/eyeheight 或根节点。
· 注册表 PlayerHeight_* 只在运行时是 476 字节二进制，退出后变成整数 1；不用碰它。
```

## 10. 双端口（启动顺序不再重要）

UDP 9000 是全局单例，谁先起谁占。给 AI 单独一个 OSC 口就不用抢：

```
launch.exe                                    # 主人端，占默认 9000
launch.exe --vr --osc=9010:127.0.0.1:9011     # AI 端，占 9010
```

pilot 侧 `"osc": { "port": 9010, "owner_port": 9000 }`：
`port` 往 AI 发（chatbox / 动作 / tracker / 身高）；`owner_port` > 0 时按端口精确认主人。

## 11. 账号快照（省掉换登录）

`tools/account_snapshot.ps1`：整键导出/导入 `HKCU\Software\VRChat\VRChat`。
那个键里有 `UserId_*`（明文短 id，如 `16155104`）和 6 个 base64 加密块，
所以只能整键搬、不能改字段。

```
-Save ai / -Save owner      分别在各账号登录成功后存
-Use ai                     启动前切换（VRChat 运行中会被拒绝，-Force 强制）
-List                       看已有快照 + 每份的 userId
```

每次 `-Use` 前自动备份当前状态到 `accounts/_backup-<时间>.reg`。
快照等同登录票据，`accounts/` 已 gitignore。