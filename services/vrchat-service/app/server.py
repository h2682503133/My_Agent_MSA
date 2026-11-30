"""vrchat-service gRPC 入口：只做「文本 → 动作」解析，不碰 OSC。

调用方（Windows 侧的 admin-panel）拿到 actions 后自己发 OSC。
"""

from __future__ import annotations

import json
import sys
from concurrent import futures
from pathlib import Path

import grpc

from app import actionspec, config, http_api, poses

GENERATED_DIR = Path(__file__).parent / "generated"
if str(GENERATED_DIR) not in sys.path:
    sys.path.insert(0, str(GENERATED_DIR))

try:
    import vrchat_pb2
    import vrchat_pb2_grpc
except ImportError as exc:  # pragma: no cover - 构建期就会暴露
    raise RuntimeError(
        "gRPC generated files not found. Run bash services/vrchat-service/scripts/gen_proto.sh first."
    ) from exc


def _resolve_pose_args(args: dict, avatar_id: str) -> dict:
    """把 {name} 解析成 {id, name, radial?}；同时按 poses.json 决定是否支持幅度。"""
    out = dict(args)
    if out.get("name") and not out.get("id"):
        hit = poses.match(str(out["name"]), avatar_id)
        if not hit:
            out["error"] = "unknown_pose_name"
            return out
        pid, spec = hit
        out["id"] = int(pid)
        out["name"] = spec.get("name", pid)
        if out.get("radial") is not None and not spec.get("radial"):
            out.pop("radial", None)
    return out


class VrchatService(vrchat_pb2_grpc.VrchatServiceServicer):
    def Ping(self, request, context):
        return vrchat_pb2.PingResponse(ok=True, version=config.SERVICE_VERSION, error="")

    def Parse(self, request, context):
        avatar_id = (request.avatar_id or "").strip()
        result = actionspec.parse_reply(request.text or "")
        actions = []
        for act in result.get("actions") or []:
            args = dict(act.get("args") or {})
            if act.get("name") in ("pose", "stand"):
                if act.get("name") == "pose":
                    args = _resolve_pose_args(args, avatar_id)
                    if args.get("error"):
                        return vrchat_pb2.ParseResponse(
                            text=result.get("text", ""),
                            actions=actions,
                            unknown=list(result.get("unknown") or []),
                            error=str(args["error"]),
                        )
                else:
                    args = {"id": poses.stand_id(avatar_id)}
            actions.append(
                vrchat_pb2.Action(name=act.get("name", ""),
                                  args_json=json.dumps(args, ensure_ascii=False))
            )
        return vrchat_pb2.ParseResponse(
            text=result.get("text", ""),
            actions=actions,
            unknown=list(result.get("unknown") or []),
            error="",
        )

    def ListPoses(self, request, context):
        avatar_id = (request.avatar_id or "").strip()
        entries = []
        for pid, spec in sorted(poses.poses(avatar_id).items(), key=lambda kv: int(kv[0])):
            entries.append(
                vrchat_pb2.PoseEntry(
                    id=int(pid),
                    name=str(spec.get("name", "")),
                    keywords=[str(k) for k in (spec.get("keywords") or [])],
                    radial=bool(spec.get("radial")),
                )
            )
        return vrchat_pb2.ListPosesResponse(
            poses=entries,
            stand_id=poses.stand_id(avatar_id),
            sit_id=poses.sit_id(avatar_id),
            error="",
        )


def serve() -> None:
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    vrchat_pb2_grpc.add_VrchatServiceServicer_to_server(VrchatService(), server)
    server.add_insecure_port(config.GRPC_LISTEN)
    server.start()
    print(f"vrchat-service grpc listening on {config.GRPC_LISTEN}", flush=True)
    http_api.serve_http(config.HTTP_LISTEN)
    print(f"vrchat-service http listening on {config.HTTP_LISTEN}", flush=True)
    server.wait_for_termination()


if __name__ == "__main__":
    serve()
