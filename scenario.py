#!/usr/bin/env python3
"""端到端剧本：启动本地合作方回执桩，跑通完整失物故事线并校验全部规则。

    python3 scenario.py

退出码 0 表示所有关键不变量成立。
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture_gateway import FixtureGateway  # noqa: E402
from lostfound.golden import execute_golden  # noqa: E402
from lostfound.receipts import GatewayOrchestrator, ReceiptClient  # noqa: E402
from lostfound.service import LostFoundService  # noqa: E402


def main() -> int:
    gateway = FixtureGateway(0)
    thread = threading.Thread(target=gateway.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        port = gateway.server_address[1]
        url = f"http://127.0.0.1:{port}"
        print(f"[scenario] 合作方回执桩: {url}")
        service = LostFoundService()
        client = ReceiptClient(url)
        orch = GatewayOrchestrator(service, client)
        result = execute_golden(service, orchestrator=orch)
        print("[scenario] 全部关键规则校验通过 ✔")
        r = result["receipt_claim1"]
        print(f"  - claim-1 回执桶: {r['bucket']} / {r['bucket_zh']}，"
              f"警示={r['detail']['alert']}")
        print(f"  - tag-11 trace 实际件数: {result['trace']['actual_item_count']}")
        print(f"  - thing-11 责任方: "
              f"{result['responsibility_thing11']['responsible_now']['party']}")
        print(f"  - thing-12 责任方: "
              f"{result['responsibility_thing12']['responsible_now']['party']}")
        print(f"  - 退回后补寄单: {result['replacement_shipment']['id']}")
        return 0
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join(2)


if __name__ == "__main__":
    raise SystemExit(main())
