"""vrc-pilot：Windows 侧执行端（依赖 Windows 宿主）。

职责：窗口捕获、OCR（待接）、OSC 发送、视觉闭环（光流/地平线/自由空间）、本地 HTTP 接口。
上游：`vrchat-service`（集群侧，负责 AI 路由与解析）。
"""

__version__ = "0.1.0"
