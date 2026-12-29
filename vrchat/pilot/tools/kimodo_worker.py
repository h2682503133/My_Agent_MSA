"""Kimodo 常驻 worker：模型只加载一次，之后用 stdin/stdout 逐条接请求。

为什么要它：
    每次 `python -m kimodo.scripts.generate` 都要重新 import torch + 加载
    Kimodo 模型 + 16GB 的 LLM2Vec 文本编码器，冷启动 ~70-90 秒，而真正
    「编码 + 扩散」只要 ~12 秒。常驻后每次请求只走计算部分。

协议（一行一个 JSON）：
    启动就绪 → 打印 {"ready": true, "model": "...", "fps": 30.0}
    请求     ← {"prompt": "...", "duration": 5.0, "output": "D:/.../out/abc"}
    成功     → {"ok": true, "output": "D:/.../out/abc.npz"}
    失败     → {"ok": false, "error": "..."}
    退出     ← {"cmd": "quit"}

用 Kimodo 自己的 venv 跑：
    D:\\DuanKou\\tools\\kimodo\\.venv\\Scripts\\python.exe tools\\kimodo_worker.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from types import SimpleNamespace

DEFAULTS = dict(
    diffusion_steps=100,
    num_transition_frames=5,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=None)
    ap.add_argument("--diffusion-steps", type=int, default=DEFAULTS["diffusion_steps"])
    args = ap.parse_args()

    import torch
    from kimodo import DEFAULT_MODEL, load_model
    from kimodo.exports.motion_io import save_kimodo_npz
    from kimodo.scripts.generate import get_generation_inputs, resolve_cfg_kwargs

    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    model, resolved_model = load_model(
        args.model or DEFAULT_MODEL,
        device=device,
        default_family="Kimodo",
        return_resolved_name=True,
    )
    print(json.dumps({"ready": True, "model": resolved_model,
                      "fps": float(getattr(model, "fps", 30.0))}), flush=True)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            print(json.dumps({"ok": False, "error": f"bad_json: {exc}"}), flush=True)
            continue
        if req.get("cmd") == "quit":
            break

        try:
            prompt = str(req.get("prompt") or "").strip()
            duration = float(req.get("duration", 5.0))
            output = str(req["output"])
            ns = SimpleNamespace(
                prompt=prompt,
                duration=f"{duration:.1f}",
                num_samples=1,
                diffusion_steps=req.get("diffusion_steps", args.diffusion_steps),
                num_transition_frames=req.get("num_transition_frames", DEFAULTS["num_transition_frames"]),
                seed=req.get("seed"),
                constraints=None,
                input_folder=None,
            )
            gi = get_generation_inputs(ns, model.fps)
            cfg_kwargs = resolve_cfg_kwargs(ns, gi.get("meta"))
            use_postprocess = False if "g1" in resolved_model else True
            out = model(
                gi["texts"],
                gi["num_frames"],
                constraint_lst=[],
                num_denoising_steps=gi["diffusion_steps"],
                num_samples=gi["num_samples"],
                multi_prompt=True,
                num_transition_frames=ns.num_transition_frames,
                post_processing=use_postprocess,
                return_numpy=True,
                **cfg_kwargs,
            )
            n = int(out["posed_joints"].shape[0])
            single = {
                k: (v[0] if hasattr(v, "shape") and len(v.shape) > 0 and v.shape[0] == n else v)
                for k, v in out.items()
            }
            npz_path = output if output.lower().endswith(".npz") else output + ".npz"
            os.makedirs(os.path.dirname(npz_path) or ".", exist_ok=True)
            save_kimodo_npz(npz_path, single)
            print(json.dumps({"ok": True, "output": npz_path, "frames": int(single["posed_joints"].shape[0])}),
                  flush=True)
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
