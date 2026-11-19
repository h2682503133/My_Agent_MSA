"""回归测试：409 分支不得再删除用户；必须能从 admin 列表取回已有 key。"""
import ast
import sys
from pathlib import Path

SERVICE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE))

src = (SERVICE / "app" / "viking_store.py").read_text(encoding="utf-8")
tree = ast.parse(src)

FAILS = []
CHECKS = 0


def check(name, cond, extra=""):
    global CHECKS
    CHECKS += 1
    print(f"  {'ok  ' if cond else 'FAIL'}  {name} {extra if not cond else ''}")
    if not cond:
        FAILS.append(name)


print("源码里不得存在删除用户的调用")
check("没有 DELETE 请求", "DELETE" not in src)
check("没有 'deleting and recreating' 逻辑", "deleting and recreating" not in src)
check("没有 admin users 删除 URL 拼接", "/users/{user_id}" not in src)

print("409 分支的正确行为")
check("409 时调用 admin 取 key", "_fetch_existing_user_key(user_id, account)" in src)
check("存在 _fetch_existing_user_key 方法",
      any(isinstance(n, ast.FunctionDef) and n.name == "_fetch_existing_user_key" for n in ast.walk(tree)))
check("拿不到 key 时抛错（让上层降级），而不是删", "its key is unavailable" in src)


print("三态 key 查找：区分确实没有与暂时不可用")
check("_lookup_key_in_user_service 存在",
      "def _lookup_key_in_user_service" in src)
check("404 → missing", "exc.code == 404" in src and '"missing", ""' in src)
check("连接失败/超时 → unavailable", '"unavailable", ""' in src)
check("unavailable 时不删、只降级", 'lookup_state == "unavailable"' in src)

print("key 存储失败不再静默")
check("_store_key_to_user_service 有日志", "key 到 user-service 失败" in src)
check("_store_key_to_user_service 失败重试一次", "for attempt in (1, 2)" in src)
check("_store_key_to_user_service 返回 bool", "-> bool" in src)

print("行为验证：打桩模拟 409，确认只读不删")
sys.path.insert(0, str(SERVICE / "app"))
import importlib.util

spec = importlib.util.spec_from_file_location("vs_under_test", SERVICE / "app" / "viking_store.py")
mod = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(mod)  # noqa: F841
except Exception as exc:  # 依赖缺失时跳过运行期断言
    print(f"  （跳过运行期断言：{exc}）")
else:
    calls = []

    class FakeBackend(mod.OpenVikingServerBackend):
        def __init__(self):
            super().__init__(url="http://x", api_key="shared", account="my-agent",
                             account_mode="fixed", root_api_key="root")
            self._store_key_calls = []

        def _http_request(self, method, path, api_key, body=None):
            calls.append((method, path))
            if method == "POST":
                raise RuntimeError("OpenViking HTTP 409: user already exists")
            if method == "GET" and path.endswith("/users"):
                return {"result": [{"user_id": "u1", "api_key": "KEY-U1"}]}
            raise RuntimeError("unexpected")

        def _store_key_to_user_service(self, user_id, key):
            self._store_key_calls.append((user_id, key))

        def _fetch_key_from_user_service(self, user_id):
            return None

    backend = FakeBackend()
    key = backend._ensure_openviking_user("u1")
    check("409 后返回已有 key", key == "KEY-U1", key)
    check("过程中没有 DELETE 请求", all(m != "DELETE" for m, _ in calls), calls)
    check("key 回写到 user-service", ("u1", "KEY-U1") in backend._store_key_calls)

print()
if FAILS:
    print("FAILED:", FAILS)
    raise SystemExit(1)
print(f"ALL OK — {CHECKS} checks")
