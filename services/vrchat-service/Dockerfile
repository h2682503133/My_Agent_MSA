# 说明：离线环境没有 pypi 网络，所以不 pip install，直接复用仓库里已构建好的
# python + gRPC 基础镜像（含 grpcio / protobuf / grpcio-tools），构建期本地生成 proto。
FROM agent/timer-task-service:v1.3

WORKDIR /service

COPY . .

RUN find /service -type f \( -name "*.sh" -o -name "*.proto" -o -name "*.py" -o -name "Dockerfile" \) \
      -exec sed -i 's/\r$//' {} \; && \
    bash scripts/gen_proto.sh && \
    test -f app/generated/vrchat_pb2.py && \
    test -f app/generated/task_scheduler_pb2.py

ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/service
ENV VRCHAT_GRPC_LISTEN=0.0.0.0:5300
ENV VRCHAT_HTTP_LISTEN=0.0.0.0:5301
ENV VRCHAT_POSES_PATH=/service/config/vrc/poses.json
ENV SCHEDULER_TARGET=task-scheduler-service.agent.svc.cluster.local:5100
ENV VRCHAT_CHANNEL=vrchat
ENV VRCHAT_SESSION_MODE=independent
ENV VRCHAT_USER_ID=owner
ENV VRCHAT_SUBSCRIBER_ID=vrchat-1
ENV VRCHAT_SUBSCRIBER_PRIORITY=80

EXPOSE 5300 5301

CMD ["python", "-m", "app.main"]
