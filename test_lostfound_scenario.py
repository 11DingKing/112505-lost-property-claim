"""端到端：黄金剧本分别在 (a) 真实 FixtureGateway 丢回复桩、(b) 离线回执 下通过。"""

import unittest
from threading import Thread

from fixture_gateway import FixtureGateway
from lostfound.golden import execute_golden
from lostfound.receipts import GatewayOrchestrator, ReceiptClient
from lostfound.service import LostFoundService


class GoldenScenarioTest(unittest.TestCase):
    def test_golden_offline_with_direct_receipts(self):
        result = execute_golden(LostFoundService())
        self.assertIn("trace", result)
        self.assertEqual(
            result["responsibility_thing12"]["responsible_now"]["party"],
            "courier-a")

    def test_golden_with_fixture_gateway_lost_reply(self):
        gateway = FixtureGateway(0)
        self.addCleanup(gateway.server_close)
        thread = Thread(target=gateway.serve_forever,
                        kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(gateway.shutdown)

        url = f"http://127.0.0.1:{gateway.server_port}"
        client = ReceiptClient(url, timeout=2)
        orch = GatewayOrchestrator(LostFoundService(), client)
        result = execute_golden(orch.service, orchestrator=orch)

        # collect-parcel 的 lost_reply 首次断连后，reference 必须已在网关留痕，
        # 且只能有一条 reference 记录（没有因重试产生第二个编号）。
        recorded = gateway.requests
        collect_refs = [k for k in recorded if k.endswith("-collect")]
        self.assertEqual(len(collect_refs), 1, list(recorded))
        signature, receipt = recorded[collect_refs[0]]
        self.assertEqual(signature, ("collect-parcel", "courier-a"))
        self.assertTrue(receipt["picked"])

        # stop-parcel 走正常 applied 回执。
        stop_refs = [k for k in recorded if k.endswith("-stop")]
        self.assertEqual(len(stop_refs), 1)
        self.assertFalse(recorded[stop_refs[0]][1]["intercepted"])

        self.assertGreaterEqual(result["trace"]["actual_item_count"], 2)


class ReceiptClientRetryTest(unittest.TestCase):
    def test_repeated_post_with_same_reference_is_idempotent(self):
        gateway = FixtureGateway(0)
        self.addCleanup(gateway.server_close)
        thread = Thread(target=gateway.serve_forever,
                        kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(gateway.shutdown)
        client = ReceiptClient(f"http://127.0.0.1:{gateway.server_port}")
        r1 = client.post_receipt("ref-abc", "stop-parcel", "courier-a")
        r2 = client.post_receipt("ref-abc", "stop-parcel", "courier-a")
        self.assertEqual(r1, r2)
        self.assertFalse(r1["intercepted"])
        # 同 reference 换 operation -> 409 reference_reused -> ReceiptError。
        from lostfound.receipts import ReceiptError
        with self.assertRaises(ReceiptError) as ctx:
            client.post_receipt("ref-abc", "collect-parcel", "courier-a")
        self.assertEqual(ctx.exception.status, 409)


if __name__ == "__main__":
    unittest.main()
