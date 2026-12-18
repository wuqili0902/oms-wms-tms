"""生产路径冒烟测试(非 pytest 用例,独立运行):

    python tests/smoke_production_path.py

覆盖单元测试不可见的三件事(2026-12-18 生产部署事故 trio):

1. lifespan 真的会跑 —— TestClient 必须用 ``with`` 进入才触发 lifespan。
   starlette 的 ``Request.__init__`` 断言 ``scope["type"] == "http"``,而应用把
   **所有** scope(含 lifespan)都送进中间件栈;自定义中间件若对 lifespan scope
   构造 Request 就会炸链,uvicorn(lifespan="auto")把异常吞成
   "ASGI 'lifespan' protocol appears unsupported",ws_fanout/rate_limiter
   静默不启动。
2. TrustedHost 裸 host 推导 —— ``cors_origins_list`` 是带 scheme 的 origin,
   必须剥离 scheme/port 后再交给 TrustedHostMiddleware;否则连站点自己的域名
   都被 400 "Invalid host header" 拒绝。localhost/127.0.0.1(健康检查)与
   app(outbox 直连)恒放行。
3. WebSocket 穿过中间件栈 —— Request 断言对 ws scope 同样生效;端点必须能
   收到连接。注意 TestClient.websocket_connect 硬编码 host=testserver
   (testclient.py ``urljoin("ws://testserver", url)``),host 头要显式传。

以生产等价配置(DEBUG=false)运行。本地无 redis/DB 也可以跑:health 返回
200(DB 可达)或 503(DB 不可达),断言两者都接受;lifespan 的 redis 分支
由 REDIS_URL="" 跳过,生产里用 ``redis-cli PUBSUB CHANNELS`` 验证。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["DEBUG"] = "false"
os.environ["TESTING"] = "false"
os.environ["CORS_ORIGINS"] = '["https://wms.example.com"]'
os.environ["SECRET_KEY"] = "smoke-test-secret-key-0123456789abcdef"
os.environ["REDIS_URL"] = ""  # 跳过依赖 redis 的启动分支
os.environ.setdefault(
    "DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/oms_wms_tms"
)

from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from src.config import settings  # noqa: E402
from src.main import app  # noqa: E402


def main() -> None:
    print("cors_origins_list:", settings.cors_origins_list)
    print("debug:", settings.debug, "testing:", settings.testing)

    client = TestClient(app, base_url="http://localhost")

    # `with` 才会跑 lifespan —— 之前生产坏的就是这条路径
    with client:
        print("[OK] lifespan ran through the middleware stack")

        for host, expect in [
            ("localhost", (200, 503)),
            ("127.0.0.1", (200, 503)),
            ("app", (200, 503)),  # outbox 直连 app:8000 的 Host
            ("wms.example.com", (200, 503)),  # 域名裸 host
            ("evil.com", (400,)),  # 不在白名单 -> 400
        ]:
            r = client.get("/api/v1/health", headers={"host": host})
            print(f"  /api/v1/health Host={host}: {r.status_code} {r.text[:70]}")
            assert r.status_code in expect, (
                f"Host={host}: expected {expect}, got {r.status_code}"
            )

        r = client.get("/health")
        print(f"  /health (root): {r.status_code}")
        assert r.status_code in (200, 503)

        # WebSocket 穿过中间件栈:无 token -> 端点 accept 后 close(4001)。
        # 若栈还在 ws scope 上断言,这里会抛 AssertionError/WebSocketDenialResponse
        # 而不是到达端点。
        with client.websocket_connect(
            "/pda/ws?client_id=smoke-device", headers={"host": "localhost"}
        ) as ws:
            reached = False
            try:
                m = ws.receive()
                if m.get("type") == "websocket.close" and m.get("code") == 4001:
                    reached = True
            except WebSocketDisconnect as e:
                if e.code == 4001:
                    reached = True
            print(f"[OK] websocket reached endpoint, closed 4001: {reached}")
            assert reached

    print("ALL SMOKE CHECKS PASSED")


if __name__ == "__main__":
    main()
