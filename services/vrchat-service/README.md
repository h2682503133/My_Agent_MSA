# vrchat-service（VRChat 渠道 · 解析侧）

只做一件事：**把模型正文里的 `⟦vrc:…⟧` 解析成动作列表**。
不碰 OSC、不开 UDP、不需要 VRChat —— 因此可以容器化。

Windows 侧（admin-panel）拿到 `actions` 后自己发 OSC 给本机 VRChat。

## gRPC 接口

```proto
service VrchatService {
  rpc Ping(PingRequest) returns (PingResponse);
  rpc Parse(ParseRequest) returns (ParseResponse);         // 文本 → 动作
  rpc ListPoses(ListPosesRequest) returns (ListPosesResponse);
}
```

`ParseResponse.actions[].args_json` 是 JSON 字符串，按动作类型变化：

| name | args_json 示例 |
|---|---|
| `move` | `{"direction":"forward","seconds":2.0}` |
| `turn` | `{"degrees":90.0}` |
| `jump` | `{}` |
| `stop` | `{}` |
| `emote` | `{"index":3}`（`0` = 停止） |
| `pose` | `{"id":253,"name":"坐椅子开腿","radial":0.8}` |
| `stand` | `{"id":254}` |

## 正文语法

```
⟦vrc:前进|2⟧          走 2 秒
⟦vrc:转|90⟧           转 90 度
⟦vrc:跳⟧  ⟦vrc:停⟧
⟦vrc:动作|3⟧          表情 3（坐椅子时 Windows 侧自动 +8）
⟦vrc:动作|停⟧         停止表情
⟦vrc:椅子 开腿⟧       姿态（关键词匹配 config/vrc/poses.json）
⟦vrc:半躺 张腿|0.8⟧   姿态 + 幅度（仅 radial=true 的姿势有效）
⟦vrc:站立⟧            回站立
```

## 姿态表

`config/vrc/poses.json`（仓库根，按 avatar 分组）：

```json
{
  "avatars": {
    "avtr_xxx": {
      "name": "Lumina［Eclipse Outfit］",
      "poses": {
        "253": { "name": "坐椅子开腿", "keywords": ["椅子", "开腿"], "radial": true }
      },
      "stand": [254, 255]
    }
  }
}
```

- `keywords[0]` 是**组意词**，用于判断“这段文字像不像姿态”；
- 所有关键词都命中才算匹配（顺序无关）；
- 容器内通过 `VRCHAT_POSES_PATH` 指向挂载的 poses.json。

## 构建 / 运行

```bash
docker build -t vrchat-service services/vrchat-service
docker run --rm -p 5300:5300 \
  -v "$PWD/config/vrc:/service/config/vrc:ro" \
  vrchat-service
```

`scripts/gen_proto.sh` 在镜像构建时执行，生成 `app/generated/vrchat_pb2*.py`。

## 本地自检（不需要 gRPC）

```bash
python -X utf8 services/vrchat-service/tools/parse_test.py
# 期望：20 checks, 0 failed / ALL OK
```

## 与 Windows 侧的分工

| 侧 | 职责 |
|---|---|
| 本服务（容器） | 文本解析、姿态关键词匹配、`poses.json` |
| admin-panel（Windows） | OSC 发送（chatbox / input / parameters）、表情 +8、自动复位、本机 VRChat 端口 |

`app/bridge.py` 是过渡期的 Windows 侧 Python 发送器（含 OSC + HTTP），
等 admin-panel 的 OSC 实现上线后即可退役。
## 调参（Windows 侧 bridge）

| 环境变量 | 默认 | 说明 |
|---|---|---|
| VRC_SIT_ID | 250 | ⟦vrc:坐⟧ 的默认编号 |
| VRC_STAND_ID | 254 | 站立复位编号 |
| VRC_EMOTE_HOLD | 1.5 | 表情自动发 0 的延迟（秒） |
| VRC_LOOK_VERTICAL_SEC | **0.06** | 抬头/低头的默认时长（实测一档的观感合适值） |
| VRC_LOOK_HORIZONTAL_SEC | 0.8 | 左看/右看的默认时长 |

说明：视角**读不到角度**（VRChat 不把相机/头部俯仰暴露成 OSC 参数），所以只能按时长开环标定；
水平方向可以用 AngularY 闭环，俯仰不行。
## 标定值（实测）

| 项 | 值 | 依据 / 备注 |
|---|---|---|
| 步速 | **2.0 m/s** | 行走时 VelocityMagnitude 恒定 2.0；一步 ≈ 1 米 |
| 转身 | **90 °/s** | 标定值；水平方向可读 AngularY 做闭环 |
| 抬头 / 低头 | **0.06 s / 次** | 第一人称观感标定；视角角度无法读取，只能开环 |
| 左看 / 右看 | **0.8 s** | 同上 |
| 表情编号 | **1–8**（椅子坐姿 +8 = 9–16） | GoGoLoco 轮盘；椅子系 = 名称含“椅子” |
| 表情自动停 | **1.5 s** | 表情循环播放，必须显式写 0 |

距离换算在 pp/actionspec.py 里写成常量 SPEED_MPS = 2.0：

`
X 米  → seconds = X / 2.0
X 步  → seconds = 0.5 * X（一步 1 米 == 0.5 秒）
X 厘米 → seconds = (X/100) / 2.0
`

## 渠道投递（提交给 orchestrator）

服务同时是 VRChat 渠道适配器：Windows 侧通过 HTTP 提交消息、拉取回复。

```
POST /submit   {text, images?, session_mode?, user_id?, agent_id?, session_id?}
               → CreateTask(channel=vrchat)
GET  /replies?after=<seq>   → 待发送给 VRChat 的回复（assistant_message）
GET  /config                → 当前会话 key / agent / scheduler 目标
```

**会话 key（重要）**

| session_mode | 生成的 session_id | 效果 |
|---|---|---|
| `shared` | `qq_<user_id>` | 与 QQ 私聊**共用同一份上下文** |
| `independent` | `vrchat_<user_id>` | 独立会话（默认） |

历史在 orchestrator 里按 `{user_id}_{session_id}_{agent_id}` 存，所以三键一致才会共用。

**agent / mode**

- `agent_id` 是 `CreateTaskRequest` 的字段 → 每次投递都能指定；
- `mode` 不是请求字段，是**会话状态**：靠聊天里的 `/mode <name>` 命令切换，持久生效。

**事件订阅**

后台线程订阅 `vrchat` 渠道（`VRCHAT_SUBSCRIBER_ID`，优先级 80），把 assistant 回复推进内存队列，
`/replies` 按 `after=seq` 增量返回；空闲 120 秒自动重连。

环境变量：`SCHEDULER_TARGET`（容器内默认 `task-scheduler-service.agent.svc.cluster.local:5100`）、
`VRCHAT_CHANNEL`、`VRCHAT_SESSION_MODE`、`VRCHAT_USER_ID`、`VRCHAT_AGENT_ID`。
