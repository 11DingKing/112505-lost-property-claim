#!/usr/bin/env python3
"""来古村失物认领协同后端启动入口。

示例：
    python3 app.py --port 8000 --seed-fixtures
    python3 app.py --port 8000 --gateway http://127.0.0.1:8765 --replay

仅使用 Python 3.11 标准库。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lostfound.receipts import GatewayOrchestrator, ReceiptClient  # noqa: E402
from lostfound.replay import seed_and_replay  # noqa: E402
from lostfound.server import create_server  # noqa: E402
from lostfound.service import LostFoundService  # noqa: E402


def build_service(options) -> LostFoundService:
    service = LostFoundService(state_path=options.state_file)
    if options.seed_fixtures or options.replay:
        summary = seed_and_replay(service, options.fixtures)
        print("fixtures 回放完成:", summary, flush=True)
    return service


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="来古村失物认领协同后端")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--state-file", default=os.environ.get("STATE_FILE"),
                        help="JSON 状态持久化路径；不给定则仅内存")
    parser.add_argument("--gateway", default=os.environ.get("RECEIPT_GATEWAY_URL"),
                        help="合作方回执网关地址，如 http://127.0.0.1:8765")
    parser.add_argument("--fixtures", type=Path, default=None)
    parser.add_argument("--seed-fixtures", action="store_true",
                        help="启动时播种台账并回放 events.ndjson")
    parser.add_argument("--replay", action="store_true",
                        help="--seed-fixtures 的别名")
    options = parser.parse_args(argv)

    service = build_service(options)
    orchestrator = None
    if options.gateway:
        orchestrator = GatewayOrchestrator(service, ReceiptClient(options.gateway))
    httpd = create_server(options.port, host=options.host,
                          service=service, orchestrator=orchestrator)
    print(f"来古失物认领后端监听 http://{options.host}:{httpd.server_port}", flush=True)
    print("接口目录 GET /api ；自检脚本 python3 scenario.py", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n停止中…", flush=True)
    finally:
        if options.state_file:
            service.save_state(options.state_file)
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
