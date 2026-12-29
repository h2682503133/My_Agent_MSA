"""Kimodo 在线动作生成（生产者线程）。

按 docs/GlassVR接入VRChat方案.md §12.7 的设计：
    Kimodo 线程写队列，播放线程按序读；direct 段先播，Kimodo 段追。

流程：
    VRChat 的 ⟦vrc:动作|秒⟧ → blocks.classify() 判成 channel='kimodo'
    → ActionRunner.submit() 里没有现成规则命中的，交给这里生成
    → 后台线程跑 Kimodo（文本编码 ~7s + 扩散 ~5s） → 转成 pilot 解码格式
    → 回调把「播放」的 spec 塞回 ActionRunner 的队列（direct 段早已播完）

为什么不阻塞：生成一次约 12~15 秒，期间 direct 段（点头、转身）仍要能立即响应。

配置（pilot.json 的 kimodo 段）：
    enabled / python / workdir / out_dir / hf_home / text_encoders
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

DEFAULT_PYTHON = r"D:\DuanKou\tools\kimodo\.venv\Scripts\python.exe"
DEFAULT_WORKDIR = r"D:\DuanKou\tools\kimodo\kimodo-main"
DEFAULT_OUT = r"D:\DuanKou\tools\kimodo\out"
DEFAULT_HF = r"D:\DuanKou\tools\kimodo\hf_cache"
DEFAULT_ENCODERS = r"D:\DuanKou\tools\kimodo\text_encoders"

# 中文动作词 → Kimodo 会认的英文描述（模型是英文训练的）
# 用第三人称：拼接成 "a young woman <verb>s ..."
PROMPT_HINTS: list[tuple[tuple[str, ...], str]] = [
    (("鞠躬", "弯腰", "弯腰鞠躬"), "bows deeply from the waist, keeping the head level"),
    (("伸懒腰", "伸展"), "stretches both arms up overhead"),
    (("挥手", "招手", "打招呼", "拜拜", "再见"), "waves hello with the right hand"),
    (("转身走开", "走开", "离开"), "turns around and walks away"),
    (("跑",), "runs forward"),
    (("走", "迈步", "前进", "后退"), "walks forward"),
    (("跳",), "jumps in place"),
    (("爬",), "crawls on hands and knees"),
    (("舞",), "dances gracefully"),
    (("坐",), "sits down on the ground"),
    (("站", "起身", "起立"), "stands up"),
    (("蹲",), "squats down with knees bent, hips above the knees"),
    (("跪",), "kneels on the floor"),
    (("躺", "趴", "卧"), "lies down on her back"),
    (("点头",), "nods her head once"),
    (("摇头",), "shakes her head slowly"),
    (("转", "面向", "朝向"), "turns her body to the side"),
]

PREFIX = "a young woman"


def to_prompt(action: str) -> str:
    """中文动作 → 英文提示词。不认识的直接用原文。"""
    text = (action or "").strip()
    if not text:
        return f"{PREFIX} stands still"
    for keywords, english in PROMPT_HINTS:
        if any(k in text for k in keywords):
            return f"{PREFIX} {english}"
    # 已经是英文就原样
    if all(ord(c) < 128 for c in text):
        return f"{PREFIX} {text}"
    return f"{PREFIX} performs: {text}"


class KimodoGenerator:
    """Kimodo 生产者：后台线程生成动作，完成后回调。"""

    def __init__(self, *, python: str = "", workdir: str = "", out_dir: str = "",
                 hf_home: str = "", text_encoders: str = "",
                 motions_dir: Path | str = "", timeout: float = 240.0,
                 on_ready=None, on_log=None) -> None:
        self.python = python or DEFAULT_PYTHON
        self.workdir = workdir or DEFAULT_WORKDIR
        self.out_dir = Path(out_dir or DEFAULT_OUT)
        self.hf_home = hf_home or DEFAULT_HF
        self.text_encoders = text_encoders or DEFAULT_ENCODERS
        # 默认写到 pilot 自己的 motions 目录（和 actions.py 的 MOTIONS_DIR 一致），
        # 否则动作生成完会落在 out_dir 里，播放端找不到
        self.motions_dir = Path(motions_dir) if motions_dir else (Path(__file__).resolve().parent.parent / "motions")
        self.timeout = timeout
        self._on_ready = on_ready
        self._log = on_log

        self._q: queue.Queue = queue.Queue(maxsize=16)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.pending: list[str] = []
        self.done = 0
        self.failed = 0
        self.last_error = ""
        self.running = False
        # 常驻 worker（模型只加载一次）
        self._proc: subprocess.Popen | None = None
        self._worker_ready = False
        self._worker_dead = False
        self.worker_state = "stopped"

    # ── 生命周期 ─────────────────────────────────────────────

    def _available(self) -> tuple[bool, str]:
        if not Path(self.python).is_file():
            return False, f"kimodo_python_missing: {self.python}"
        if not Path(self.workdir).is_dir():
            return False, f"kimodo_workdir_missing: {self.workdir}"
        return True, ""

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return True
        self._worker_dead = False
        ok, err = self._available()
        if not ok:
            self.last_error = err
            self._say(f"[kimodo] 不可用：{err}")
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="kimodo-gen", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self._kill_worker()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ── 对外 ─────────────────────────────────────────────────

    def request(self, action: str, seconds: float = 5.0) -> dict:
        """请求生成一段动作。缓存命中直接返回 ready，否则排队。"""
        prompt = to_prompt(action)
        dur = max(1.5, min(8.0, float(seconds or 5.0)))
        key = hashlib.sha1(f"{prompt}|{dur:.1f}".encode()).hexdigest()[:12]
        filename = f"kimodo_{key}.npz"
        cached = self.motions_dir / filename if self.motions_dir else None

        if cached and cached.is_file():
            self._say(f"[kimodo] 命中缓存 {filename}")
            return {"ok": True, "cached": True, "filename": filename, "prompt": prompt}

        # 兜底：以前生成过、但产物落在 out_dir 的，搬过来直接用
        stale = self.out_dir / filename
        if cached and stale.is_file() and not cached.is_file():
            try:
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(stale.read_bytes())
                self._say(f"[kimodo] 命中 out 缓存并搬回 motions：{filename}")
                return {"ok": True, "cached": True, "filename": filename, "prompt": prompt}
            except OSError:
                pass

        ok, err = self._available()
        if not ok:
            self.last_error = err
            return {"ok": False, "error": err}
        if self._worker_dead:
            return {"ok": False, "error": self.last_error or "kimodo_worker_failed"}

        job = {"action": action, "prompt": prompt, "seconds": dur,
               "key": key, "filename": filename}
        try:
            self._q.put_nowait(job)
        except queue.Full:
            self.last_error = "kimodo_queue_full"
            return {"ok": False, "error": self.last_error}
        with self._lock:
            self.pending.append(filename)
        self._say(f"[kimodo] 排队生成：{action} → {prompt}（{dur:.1f}s）")
        return {"ok": True, "cached": False, "filename": filename, "prompt": prompt}

    def status(self) -> dict:
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "pending": len(list(self.pending)),
            "done": self.done,
            "failed": self.failed,
            "last_error": self.last_error,
            "available": self._available()[0],
            "worker": self.worker_state,
            "worker_failed": self._worker_dead,
            "python": self.python,
        }

    # ── 内部 ─────────────────────────────────────────────────

    def _worker_path(self) -> Path:
        return Path(__file__).resolve().parent.parent / "tools" / "kimodo_worker.py"

    def _kill_worker(self) -> None:
        proc = self._proc
        self._proc = None
        self._worker_ready = False
        self.worker_state = "stopped"
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.stdin.write('{"cmd": "quit"}\n')
                proc.stdin.flush()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _ensure_worker(self) -> bool:
        """拉起常驻 worker 并等它把模型加载完（就绪行）。"""
        if self._proc is not None and self._proc.poll() is None and self._worker_ready:
            return True
        self._kill_worker()
        worker = self._worker_path()
        if not worker.is_file():
            self.last_error = f"kimodo_worker_missing: {worker}"
            return False
        try:
            self.worker_state = "loading"
            self._say("[kimodo] 启动常驻 worker，加载模型（首次约 30~90 秒）…")
            self._proc = subprocess.Popen(
                [self.python, str(worker)],
                cwd=self.workdir, env=self._env(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                bufsize=1,
            )
            line = self._proc.stdout.readline()
            data = json.loads(line) if line else {}
            if not data.get("ready"):
                raise RuntimeError(f"worker_not_ready: {line.strip()[:200]}")
            self._worker_ready = True
            self.worker_state = "ready"
            self._say(f"[kimodo] 常驻 worker 就绪：{data.get('model')} fps={data.get('fps')}")
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"worker_start_failed: {type(exc).__name__}: {exc}"
            self._say(f"[kimodo] {self.last_error}")
            self._kill_worker()
            return False

    def _loop(self) -> None:
        # 懒加载：只有真的收到「未命中缓存」的 Kimodo 请求时才拉 worker。
        # 这样 pilot 启动不会因为 Kimodo 模型（LLM2Vec ~16GB 内存）把整机拖垮；
        # 连续启动失败 3 次后置 failed，不再重试（已有缓存动作仍可命中）。
        failures = 0
        while not self._stop.is_set():
            try:
                job = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self._worker_dead:
                    raise RuntimeError(self.last_error or "worker_failed")
                if not self._ensure_worker():
                    failures += 1
                    if failures >= 3:
                        self._worker_dead = True
                        self.worker_state = "failed"
                        self._say("[kimodo] worker 连续启动失败，停止重试"
                                  "（保留已有缓存动作；检查内存后重启 pilot）")
                    raise RuntimeError(self.last_error or "worker_start_failed")
                failures = 0
                self._generate(job)
            except Exception as exc:  # noqa: BLE001
                self.failed += 1
                msg = f"{type(exc).__name__}: {exc}"
                if self.last_error and "worker" in self.last_error:
                    msg = self.last_error
                self.last_error = msg
                self._say(f"[kimodo] 失败：{self.last_error}")
            finally:
                with self._lock:
                    if job["filename"] in self.pending:
                        self.pending.remove(job["filename"])
                self._q.task_done()

    def _env(self) -> dict:
        env = dict(os.environ)
        env.update({
            "HF_HOME": self.hf_home,
            "HF_HUB_OFFLINE": "1",
            "LOCAL_CACHE": "true",
            "TEXT_ENCODER_MODE": "local",
            "TEXT_ENCODERS_DIR": self.text_encoders,
            "TEXT_ENCODER_DEVICE": "cpu",
            "PYTHONIOENCODING": "utf-8",
        })
        return env

    def _generate(self, job: dict) -> None:
        out_base = self.out_dir / job["key"]
        out_base.parent.mkdir(parents=True, exist_ok=True)
        raw_npz = out_base.with_suffix(".npz")
        target = (self.motions_dir or self.out_dir) / job["filename"]

        self._say(f"[kimodo] 生成中：{job['prompt']}")
        self.running = True
        try:
            if self._worker_ready and self._proc is not None and self._proc.poll() is None:
                payload = {"prompt": job["prompt"], "duration": float(job["seconds"]),
                           "output": str(out_base)}
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
                line = self._proc.stdout.readline()
                data = json.loads(line) if line else {}
                if not data.get("ok"):
                    raise RuntimeError(f"worker_failed: {str(data.get('error'))[:300]}")
            else:
                # 兜底：worker 不可用时退回冷启动 CLI
                cmd = [self.python, "-m", "kimodo.scripts.generate", job["prompt"],
                       "--duration", f"{job['seconds']:.1f}", "--output", str(out_base)]
                r = subprocess.run(cmd, cwd=self.workdir, env=self._env(),
                                   capture_output=True, text=True, timeout=self.timeout)
                if r.returncode != 0 or not raw_npz.is_file():
                    tail = (r.stderr or r.stdout or "")[-500:]
                    raise RuntimeError(f"generate_failed rc={r.returncode}: {tail}")
            if not raw_npz.is_file():
                # 有的版本输出在 out_base/ 下
                for cand in out_base.rglob("*.npz"):
                    raw_npz = cand
                    break

            tools_dir = Path(__file__).resolve().parent.parent / "tools"
            conv = tools_dir / "kimodo_to_pilot.py"
            r2 = subprocess.run([sys.executable, str(conv), str(raw_npz), "-o", str(target), "--ground"],
                                cwd=str(tools_dir.parent), env=self._env(),
                                capture_output=True, text=True, timeout=120)
            if r2.returncode != 0 or not target.is_file():
                tail = (r2.stderr or r2.stdout or "")[-500:]
                raise RuntimeError(f"convert_failed rc={r2.returncode}: {tail}")
        finally:
            self.running = False

        self.done += 1
        self._say(f"[kimodo] 生成完成：{job['filename']}")
        if self._on_ready:
            try:
                self._on_ready(job)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"ready_callback_failed: {exc}"

    def _say(self, line: str) -> None:
        if self._log:
            self._log(line)
