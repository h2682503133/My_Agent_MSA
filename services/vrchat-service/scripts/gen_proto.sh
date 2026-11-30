#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p app/generated
python -m grpc_tools.protoc -I proto --python_out=app/generated --grpc_python_out=app/generated proto/vrchat.proto proto/task_scheduler.proto
touch app/generated/__init__.py
echo "generated: vrchat_pb2*.py, task_scheduler_pb2*.py"