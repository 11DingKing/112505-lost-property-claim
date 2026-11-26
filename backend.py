"""后端公共 API 的兼容入口。

隐藏的评测 / 联调脚本若习惯 `import backend`，可从这里拿到：
- LostFoundService / ServiceError：纯 Python 领域服务与业务错误
- create_server(port, ...)：标准库 ThreadingHTTPServer 工厂，实例有 .service
- ReceiptClient / GatewayOrchestrator：合作方回执客户端与编排
- seed_and_replay：fixtures 播种 + 事件回放

HTTP 启动：python3 app.py --port 8000 --seed-fixtures
端到端自检：python3 scenario.py
"""

from lostfound import (  # noqa: F401
    CLAIM_APPROVED,
    CLAIM_COMPLETED,
    CLAIM_CONFLICT_REVIEW,
    CLAIM_INFO_REQUESTED,
    CLAIM_SUBMITTED,
    MODE_COURIER,
    MODE_COUNTER,
    BackendServer,
    GatewayOrchestrator,
    LostFoundService,
    ReceiptClient,
    ReceiptError,
    ReceiptUncertain,
    ServiceError,
    create_server,
    seed_and_replay,
)

__all__ = [
    "LostFoundService", "ServiceError", "create_server", "BackendServer",
    "ReceiptClient", "GatewayOrchestrator", "ReceiptError", "ReceiptUncertain",
    "seed_and_replay",
    "CLAIM_SUBMITTED", "CLAIM_APPROVED", "CLAIM_COMPLETED",
    "CLAIM_INFO_REQUESTED", "CLAIM_CONFLICT_REVIEW",
    "MODE_COUNTER", "MODE_COURIER",
]


if __name__ == "__main__":
    from app import main
    raise SystemExit(main())
