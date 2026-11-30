# MyAgent Admin Panel

Windows 桌面管理控制面板，用于 My_Agent_MSA 微服务集群的日常运维管理。

## 功能

| 页面 | 功能 |
|------|------|
| 🔌 端口转发 | 一键启停 `dashboard`、`gateway`、`istio` 三个端口转发 |
| 🚀 一键部署 | 读 `deploy/features.json` 按**功能**勾选 → 预览计划 → 构建镜像并部署到 k8s |
| 🧩 单体模式 | 无 Docker 路线：图形界面调 `deploy/launcher/`（初始化 / 装依赖 / 探测 / 启停），与命令行等价 |
| 🤖 LLBot | 选择并启动本地 LLBot 启动器 exe，实时日志查看，二维码同步推送至 Dashboard（WebUI API 优先，文件兜底） |
| 🌐 浏览器环境 | 托管/连接浏览器（MCP、CDP 中继），给工具链的浏览器能力用 |
| 📊 Dashboard | WebView2 内嵌 `http://localhost:5700`，直接访问管理后台（首次登录密码 `123456`，登录后可改） |

## 环境要求

- Windows 10 / 11
- [.NET 8 Runtime](https://dotnet.microsoft.com/download/dotnet/8.0)（仅运行）
- [.NET 8 SDK](https://dotnet.microsoft.com/download/dotnet/8.0)（如需编译）
- **用「一键部署」（k8s 路线）时**：Docker Desktop（已启用 Kubernetes）+ `kubectl` 在 `PATH` 里
- **用「单体模式」时**：只要 Python 3.11（不装 Docker 也行）

## 快速开始

### 方式一：直接运行编译好的 exe

```
publish\MyAgentAdminPanel.exe
```

### 方式二：从源码编译

```bat
build.bat
```

编译产物在 `publish\MyAgentAdminPanel.exe`。

## 使用说明

### 🚀 一键部署（k8s 路线）

页面三块：左边功能清单、右边必填项 + 计划预览、底部部署日志。

1. 「↻ 读取功能清单」：读仓库 `deploy/features.json`，按环境档位把不可用的实现方式标成"（本环境不支持）"；
2. 左栏勾**功能**（`core` 必选）+ 选实现方式；右栏只出现**部署期必须定**的参数
   （端口、数据目录、SearXNG/MCP 地址、SSH、宿主根目录…），能在 dashboard 改的不在这里问；
3. 「🧾 预览计划」看会起哪些服务、要下载什么、缺哪些必填；
4. 「🚀 构建并部署」：建 namespace/RBAC → 同步配置到 PVC + 写 `capability.json` → `docker build`
   （tag 用当前时间 `MMddHHmm`，随后 `kubectl set image` 指过去）→ `kubectl apply`
   → `tool-runtime-service` 走 WSL 脚本 `deploy/tool-runtime-apply.sh` → 勾了 openviking 则初始化账号。

必填项留空会被拦下（日志区提示"不想填就取消勾选该功能"）；部署完要去 dashboard 填模型才算能聊天。
细节见 [../部署指南.md](../部署指南.md) 的 §2.2。

### 🧩 单体模式（无 Docker）

本页是 `deploy/launcher/` 的图形前端，**不是第二套实现**：

| 界面 | 背后命令 |
|---|---|
| 仓库根目录、数据目录 | `--data-dir`（仓库根用来找 `features.json` 和 `run.py`） |
| 功能勾选、记忆模式、QQ 协议 | `--features`、`--modes` |
| 初始化数据目录 | `deps.py --init` |
| 安装依赖（共享 venv） | `deps.py --install` |
| 只导出依赖清单 | `deps.py --export`（不安装，只写 `<数据目录>/deps/requirements.txt`，自己 pip/conda 装） |
| 启动时不动依赖（勾选框） | 给 `run.py` 加 `--no-deps`（自己装了依赖就别让它在启动时体检/补装） |
| 探测环境 | `probe_env.py` → `capability.json` |
| 启动 / 停止 | `run.py` / `run.py --stop` |

顺序：初始化 → 装依赖 → 探测 → 启动。细节：

- 面板不在仓库里也能用（默认从 exe 往上找仓库根，找不到就手填）；
- 长操作在后台线程跑，界面不卡死，按钮期间变灰，完成后日志补 `✔ …完成（耗时）`；
- 「启动」后 launcher 要十几秒才起完，面板自动盯 `pids.json` 刷新状态区（服务后带 ✔ = 端口已通）；
- 「日志」区下拉选服务名（服务在跑也能读），`launcher` 是启动器日志；
- openviking：地址留空=本地文件记忆；填 `http://ip:1933` 保存=用外部；勾「本机自建」则用独立 venv 起服务
  （安装 → 启动 → 初始化建账号 + key）。

细节见 [../部署指南.md](../部署指南.md) 的 §4.1.2。

### 其它页面

1. **端口转发**：先启动需要的端口转发，Dashboard 页面依赖此功能
2. **LLBot**：点「浏览…」**直接选中 LLBot 启动器 exe**（不是文件夹），再点启动；二维码出现后可点"推送到 Dashboard"。
   注意 **LLBot 本体要你自己装**，QQ 登录/扫码也是 LLBot 自己做的，面板只负责帮你把它起来、把二维码转出去
3. **Dashboard**：WebView2 内嵌，右上角可刷新或用外部浏览器打开

## LLBot 版本兼容（新旧版都支持）

LLBot 新版（LuckyLillia，8.x）把运行时塞进了 `bin\llbot\`，与旧版布局不同；
而且**新版的启动器名字还不统一**（桌面端 `LuckyLillia.exe`，CLI 版仍叫 `llbot.exe`）。
所以面板改成**直接选 exe**，再按目录结构自动识别版本——不再靠 exe 名字猜：

| | 旧版 | 新版（LuckyLillia 8.x） |
|---|---|---|
| 启动器 | `<根目录>\llbot.exe` | `<根目录>\LuckyLillia.exe`（桌面端）或 `llbot.exe`（CLI 版） |
| 运行时 | 与 exe 同级 | `bin\llbot\`（`llbot.js`、`node.exe`） |
| 数据目录 | `<根目录>\` | `bin\llbot\data\` |
| 二维码文件 | `qrcode.png` | `data\temp\login-qrcode.png` |
| 日志 | 只有 stdout | `data\logs\llbot-*.log`（面板会跟随最新日志文件） |
| 启动参数 | `--qq-path "<QQ.exe>"` | 同样支持 `--qq-path "<QQ.exe>"` |

识别的判据只有一个：`<exe 目录>\bin\llbot\llbot.js` 是否存在（存在 = 新版）。
面板顶部会显示识别结果：布局、运行时版本（读 `bin\llbot\package.json`）、数据目录、二维码文件路径。

**旧设置自动迁移**：`settings.json` 里只有旧字段 `LlbotFolder` 时，面板会在该目录里
按常见名字（`llbot.exe` / `LuckyLillia.exe` / 名字含 llbot、lillia 的 exe）找出启动器，
自动换成 exe 路径，不需要重新选；保存时同时写 `LlbotExe` 和 `LlbotFolder` 两个字段，
新旧面板互相都能读。

## 停止 / 清理残留（为什么以前「点了停止还在跑」）

面板只握有**自己启动的那个子进程**的句柄。只要出现下面任一情况，停止就会失灵、留下残留：

- 启动器是手动双击 / 命令行 / 旧版面板拉起来的 → 面板根本没有句柄，「停止」是空操作；
- 旧代码硬编码 `<文件夹>\llbot.exe`，新版没有这个文件 → 启动直接抛异常，
  用户只能自己在外面启动，面板全程不知情；
- 启动器被结束，但它拉起的 `pmhq.exe` / 内嵌 `node.exe` / QQ 变成孤儿进程。

现在的处理：

1. **停止** = 结束子进程树 → 按 PID 精确结束 QQ（旧版日志能给出 PID 时）→
   再扫一遍**安装目录**下仍在运行的 `LuckyLillia.exe` / `llbot.exe` / `pmhq.exe` / 内嵌 `node.exe` 并结束；
2. 页面信息栏会显示 `⚠ 检测到 N 个残留进程`，旁边的 **🧹 清理残留** 按钮可以
   在不重启面板的情况下一次清掉（会先列出 PID 让你确认）；
3. 认领范围**只限安装目录内的可执行文件**：你自己装的 Node.js、你自己的 QQ 都不会被误杀；
   QQ 进程任何时候都不主动结束。

> 提醒：QQ 账号互踢多半来自历史上多开的 QQ 实例，需要手动关掉多余的 QQ。

## LLBot 二维码的取源

启动 LLBot 后，面板主路径是**跟随日志里的「二维码网址」**（零副作用，就是实例当前在等的那张码）：

| 取源 | 条件 | 特点 |
|------|------|------|
| **日志网址**（主路径，自动推送） | llbot 日志里出现「二维码网址: …」 | 新旧版都支持；新版从 `data\logs\llbot-*.log` 跟随，旧版从 stdout 读取 |
| **WebUI API**（手动推送优先） | 配置了 WebUI 地址（默认 `http://127.0.0.1:3080`）且调用成功 | 调 `/api/login-qrcode`，**自带精确过期时间**；按实例端口取码，多实例不会互相混淆 |
| **二维码文件**（兜底） | API 不可用/未配置 token，且开启文件回落 | 新版读 `bin\llbot\data\temp\login-qrcode.png`，旧版读 `<根目录>\qrcode.png` |

在「LLBot」页面右侧二维码卡片里展开 **「WebUI 取码设置」** 可填写：

- **WebUI 地址** —— 该实例的 WebUI 端口（多实例时各自不同，如 `http://127.0.0.1:3081`）
- **WebUI token** —— 浏览器登录 WebUI 后 cookie `webui_token` 的值

> 为什么需要 API 方式：多个 llbot 实例若共用同一个文件夹，二维码文件会互相覆盖，
> 此时文件方式可能显示到别的实例的码；API 按端口取码，归属明确且带过期时间。
> token 留空时自动只用文件方式，行为与旧版一致。

设置与 WebUI 地址/token 一并保存在 `%LocalAppData%\MyAgentAdminPanel\settings.json`。

## 项目结构

```
admin-panel/
├── MyAgentAdminPanel.csproj   # .NET 8 WPF 项目文件
├── App.xaml / .cs             # 应用入口
├── MainWindow.xaml / .cs      # 主窗口（左侧导航 + 右侧 Frame）
├── Pages/
│   ├── PortForwardPage.xaml / .cs
│   ├── DeployPage.xaml / .cs
│   ├── LLBotPage.xaml / .cs
│   └── DashboardPage.xaml / .cs
├── Services/
│   ├── KubectlService.cs      # kubectl 子进程管理
│   ├── DockerService.cs       # docker 子进程管理
│   └── LlBotService.cs        # 启动器 exe 解析 + 新旧版布局识别 + 二维码取源 + 日志跟随
├── Models/
│   ├── PortForwardItem.cs
│   └── ServiceInfo.cs
├── build.bat                  # 编译脚本
└── README.md
```

## 版本管理

服务镜像版本号**只维护在 `deploy/services/*.yaml` 的 `image` 字段**（`tool-runtime` 没有 YAML，看
`deploy/tool-runtime-apply.sh` 的 `TOOL_RUNTIME_IMAGE`）。`deploy-all.ps1` 构建时从那里解析 tag，
admin-panel 启动时也自动解析，**改版本号不用重新编译面板**。当前统一为 `v1.0`。

## 设置持久化

LLBot 启动器 exe 路径（`LlbotExe`，兼容旧字段 `LlbotFolder`）、QQ 路径、WebUI 地址与 token
保存在 `%LocalAppData%\MyAgentAdminPanel\settings.json`。

## VRChat OSC（VrchatOscService）

- 解析在容器里（services/vrchat-service，HTTP 127.0.0.1:5301/parse），本机只负责发 OSC；
- **姿态 / 站立 / 表情一律连发**（姿态 8 次、表情 6 次，间隔 50ms）：
  VRChat 把参数当"状态"采样，单包丢了就没有下一次机会；
- 表情是循环播放的，必须显式发 0 才停（解析服务 1.5 秒后自动补 0）；
- 移动/转向/视野用"按住 + 到期归零"的轴模型；
- 标定：步速 2 m/s、转身 90°/s、抬头 0.06 s/次、左右看 0.8 s。

## 屏幕读取（VrchatScreenService）

OSC 拿不到聊天内容、VRChat 日志里也没有，只能看屏幕：

- `ReadChatInputAsync(pid)`：自动定位 Y 聊天框并读输入内容；
  先全窗 OCR 找标题「聊天内容」+ 计数器「N / 144」，再对中间区域裁剪 + 3 倍放大精识别；
- 中/英两个 OCR 引擎各跑一次，按“干净字符比例 + 是否与计数器字数吻合”择优；
- `SaveCapture(path)` 存截图便于排查；抓取优先 `PrintWindow`（遮挡也能拿到），
  黑帧时自动退回屏幕抓取（此时要求窗口可见）。

已知限制：

- 游戏内字体有描边/发光，混合中英文（如 `hello你好`）会退化成 `he № 你好`；
  纯中文或纯英文识别率尚可；
- 计数器偶尔漏识别（`ExpectedChars` 返回 -1），此时仅靠字符比例择优；
- 不是实时方案：单次读取约 100–300ms，建议只在聊天框打开时按 1–2Hz 轮询。
