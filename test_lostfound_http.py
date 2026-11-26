"""BackendServer HTTP 接口、角色投影与状态码测试。"""

import json
import unittest
from http.client import HTTPConnection
from threading import Thread

from lostfound.server import create_server
from lostfound.service import LostFoundService


class HttpTestBase(unittest.TestCase):
    def setUp(self):
        self.service = LostFoundService()
        self.server = create_server(0, service=self.service)
        self.addCleanup(self.server.server_close)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port

    def call(self, method, path, payload=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            body = None
            hdrs = {"Content-Type": "application/json; charset=utf-8"}
            if payload is not None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                hdrs["Content-Length"] = str(len(body))
            if headers:
                hdrs.update(headers)
            connection.request(method, path, body, hdrs)
            response = connection.getresponse()
            raw = response.read()
            data = json.loads(raw.decode("utf-8")) if raw else None
            return response.status, data
        finally:
            connection.close()

    def create_item(self, iid="thing-x", site="hub-west", secret="铜扣"):
        status, item = self.call("POST", "/api/items", {
            "id": iid, "public": "灰包", "secret": secret, "site": site,
            "tag": f"tag-{iid}"})
        self.assertEqual(status, 200, item)
        return item


class HealthAndDirectoryTest(HttpTestBase):
    def test_health_and_directory(self):
        self.assertEqual(self.call("GET", "/healthz")[0], 200)
        status, directory = self.call("GET", "/api")
        self.assertEqual(status, 200)
        self.assertIn("endpoints", directory)
        # 无前缀 / 与 /api 都可用。
        self.assertEqual(self.call("GET", "/items")[0], 200)
        # /v1 前缀（联调资料的命名约定）同样映射到本后端资源。
        self.assertEqual(self.call("GET", "/v1/items")[0], 200)
        self.assertEqual(self.call("GET", "/v1/registers")[0], 200)
        self.assertEqual(self.call("GET", "/v1/healthz")[0], 200)

    def test_404_for_unknown_route(self):
        status, payload = self.call("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "not_found")

    def test_invalid_json_returns_400(self):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request("POST", "/api/items", b"{not json",
                               {"Content-Type": "application/json",
                                "Content-Length": "9"})
            resp = connection.getresponse()
            self.assertEqual(resp.status, 400)
            resp.read()
        finally:
            connection.close()


class VisibilityHttpTest(HttpTestBase):
    def test_public_list_and_detail_hide_secret(self):
        self.create_item(secret="私密暗记XYZ")
        status, listing = self.call("GET", "/api/items")
        self.assertEqual(status, 200)
        self.assertNotIn("私密暗记XYZ", json.dumps(listing, ensure_ascii=False))
        status, detail = self.call("GET", "/api/items/thing-x")
        self.assertEqual(status, 200)
        self.assertNotIn("secret", detail)
        self.assertIsNone(detail["internal"])
        # 核验角色可以看内部。
        status, internal = self.call(
            "GET", "/api/items/thing-x",
            headers={"X-Role": "verifier"})
        self.assertEqual(status, 200)
        self.assertEqual(internal["secret"], "私密暗记XYZ")
        # 显式 site 角色不能借 internal 视图看秘密。
        status, denied = self.call(
            "GET", "/api/items/thing-x?view=internal",
            headers={"X-Role": "site"})
        self.assertEqual(status, 403)
        self.assertEqual(denied["error"], "forbidden_role")


class ClaimApprovalHttpTest(HttpTestBase):
    def test_full_claim_compare_approve_handover_flow(self):
        self.create_item("i1", secret="两枚竹扣")
        self.create_item("i2", secret="绿布签")
        status, claim = self.call("POST", "/api/claims", {
            "id": "cl1", "actor": "guest", "candidates": ["i1", "i2"],
            "evidence": "两枚竹扣",
            "fulfillment": {"mode": "counter", "at": "hub-west"}})
        self.assertEqual(status, 200, claim)

        status, cmp_view = self.call(
            "GET", "/api/claims/cl1/comparison",
            headers={"X-Role": "verifier"})
        self.assertEqual(status, 200)
        self.assertEqual(cmp_view["candidates"][0]["item_id"], "i1")

        status, approved = self.call(
            "POST", "/api/claims/cl1/approve", {"item_id": "i1"},
            headers={"X-Role": "verifier"})
        self.assertEqual(status, 200, approved)

        # 第二个申领同件 -> 409。
        self.call("POST", "/api/claims", {
            "id": "cl2", "actor": "guest2", "candidates": ["i1"],
            "evidence": "我也知道"})
        status, err = self.call("POST", "/api/claims/cl2/approve",
                                {"item_id": "i1"},
                                headers={"X-Role": "verifier"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "item_already_has_approved_claim")

        # 站点列表只给交割所需字段。
        status, site_rows = self.call("GET",
                                      "/api/sites/hub-west/confirmations")
        self.assertEqual(status, 200)
        code = site_rows["confirmations"][0]["code"]
        self.assertNotIn("secret", json.dumps(site_rows))

        status, done = self.call("POST", f"/api/handovers/{code}/collect",
                                 {"site": "hub-west", "collector": "guest"})
        self.assertEqual(status, 200, done)

        # 失主回执可查。
        rcpt = claim["receipt_code"]
        status, receipt = self.call("GET", f"/api/receipts/{rcpt}")
        self.assertEqual(status, 200)
        self.assertIn(receipt["bucket"], {"completed", "pickup_available"})

    def test_owner_receipt_shows_three_buckets(self):
        # 待复核桶
        self.create_item("p1", secret="x")
        _, claim = self.call("POST", "/api/claims", {
            "actor": "u", "candidates": ["p1"], "evidence": "x"})
        _, receipt = self.call("GET", f"/api/receipts/{claim['receipt_code']}")
        self.assertEqual(receipt["bucket"], "pending_review")
        self.assertEqual(receipt["bucket_zh"], "待复核")

        # 可取桶
        self.call("POST", "/api/claims/" + claim["id"] + "/approve",
                  {"item_id": "p1"}, headers={"X-Role": "verifier"})
        _, approved_claim = self.call("GET", f"/api/claims/{claim['id']}")
        code = approved_claim["confirmation_ids"][-1]
        _, receipt = self.call("GET", f"/api/receipts/{claim['receipt_code']}")
        self.assertEqual(receipt["bucket"], "pickup_available")
        self.assertEqual(receipt["bucket_zh"], "可取")
        self.assertIn(code, receipt["detail"]["confirmation_code"])

    def test_receipt_404(self):
        status, payload = self.call("GET", "/api/receipts/nope-nope")
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "receipt_not_found")


class ShippingHttpTest(HttpTestBase):
    def _courier_claim_with_parcel(self):
        self.create_item("s1", secret="暗记")
        _, claim = self.call("POST", "/api/claims", {
            "id": "sc1", "actor": "u", "candidates": ["s1"],
            "evidence": "暗记",
            "fulfillment": {"mode": "courier", "destination": "addr"}})
        self.call("POST", "/api/claims/sc1/approve", {"item_id": "s1"},
                  headers={"X-Role": "verifier"})
        _, parcel = self.call("POST", "/api/shipments",
                              {"id": "parcel-x", "claim_id": "sc1"})
        return claim, parcel

    def test_direct_receipts_drive_gate_without_gateway(self):
        self._courier_claim_with_parcel()
        status, _ = self.call("POST", "/api/shipments/parcel-x/collect", {
            "receipt": {"picked": True, "holder": "courier-a"}})
        self.assertEqual(status, 200)
        status, wrong = self.call(
            "POST", "/api/shipments/parcel-x/wrong-item",
            {"reporter": "u"})
        self.assertEqual(status, 200, wrong)
        status, stopped = self.call("POST", "/api/shipments/parcel-x/stop", {
            "receipt": {"received": True, "intercepted": False}})
        self.assertEqual(status, 200)
        status, blocked = self.call(
            "POST", "/api/shipments/parcel-x/allow-redispatch", {})
        self.assertEqual(status, 409)
        self.assertEqual(blocked["error"], "redispatch_blocked")
        # 退回确认后放行。
        self.call("POST", "/api/shipments/parcel-x/facts",
                  {"kind": "returned", "returned": True,
                   "received_by": "hub-west"})
        status, allowed = self.call(
            "POST", "/api/shipments/parcel-x/allow-redispatch", {})
        self.assertEqual(status, 200, allowed)

    def test_collect_without_gateway_or_receipt_is_503(self):
        self._courier_claim_with_parcel()
        status, payload = self.call("POST", "/api/shipments/parcel-x/collect", {})
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "gateway_not_configured")


class DutyTraceHttpTest(HttpTestBase):
    def test_responsibility_and_trace_endpoints(self):
        self.create_item("d1", site="site-east", secret="s1")
        self.create_item("d2", site="hub-west", secret="s2")
        self.call("POST", "/api/tags/tag-d1/move",
                  {"to": "shuttle-7", "from": "site-east", "minute": 8})
        self.call("POST", "/api/corrections/tag", {
            "tag": "tag-d1", "correction": "attached_to_other_package",
            "actual_item_id": "d2"})
        status, trace = self.call("GET", "/api/trace?tag=tag-d1",
                                 headers={"X-Role": "duty"})
        self.assertEqual(status, 200, trace)
        self.assertGreaterEqual(trace["actual_item_count"], 2)
        status, resp = self.call("GET",
                                 "/api/duty/items/d1/responsibility")
        self.assertEqual(status, 200)
        self.assertIn("responsible_now", resp)
        related = {r["item_id"] for r in resp["related_items"]}
        self.assertIn("d2", related)
        status, cases = self.call("GET", "/api/duty/cases")
        self.assertEqual(status, 200)
        self.assertIn("cases", cases)

    def test_split_endpoint(self):
        self.create_item("m1", secret="merged")
        self.create_item("thing-x", secret="already-known")
        status, out = self.call("POST", "/api/items/m1/split", {
            "actual_items": [
                {"item_id": "thing-x"},
                {"public": "袋", "secret": "另一件", "site": "site-z"}]})
        self.assertEqual(status, 200, out)
        self.assertEqual(len(out["correction"]["actual_item_ids"]), 2)


class MatchBoardAliasHttpTest(HttpTestBase):
    def test_match_board_and_aliases(self):
        from urllib.parse import quote
        self.create_item("m1", site="hub-west", secret="内部暗记ZZ")
        status, match = self.call("GET", "/api/match?q=" + quote("灰包"))
        self.assertEqual(status, 200)
        self.assertTrue(any(i["id"] == "m1" for i in match["items"]))
        self.assertNotIn("内部暗记ZZ", json.dumps(match, ensure_ascii=False))

        self.call("POST", "/api/claims", {
            "id": "mc1", "actor": "u", "candidates": ["m1"], "evidence": "x"})
        status, board = self.call("GET", "/api/verification/board?item_id=m1",
                                  headers={"X-Role": "verifier"})
        self.assertEqual(status, 200)
        self.assertEqual(board["claims"][0]["claim_id"], "mc1")
        # 显式 site 角色被拒。
        self.assertEqual(self.call(
            "GET", "/api/verification/board",
            headers={"X-Role": "site"})[0], 403)
        # 别名可达。
        self.assertEqual(self.call("GET", "/api/items/m1/whereabouts",
                                  headers={"X-Role": "duty"})[0], 200)
        self.assertEqual(self.call("GET", "/api/items/m1/responsibility")[0], 200)
        self.assertEqual(self.call("GET", "/api/claims/mc1/receipt")[0], 200)


class AdminReplayHttpTest(HttpTestBase):
    def test_replay_fixtures_endpoint(self):
        status, result = self.call("POST", "/api/admin/replay", {})
        self.assertEqual(status, 200, result)
        self.assertIn("seeded", result)
        self.assertEqual(self.call("GET", "/api/items/thing-11")[0], 200)
        # 再次回放幂等（不重复播种 / 不重复事件）。
        status2, result2 = self.call("POST", "/api/admin/replay", {})
        self.assertEqual(status2, 200)
        self.assertEqual(result2["events"], [])
        # reset 后台账清空。
        self.assertEqual(self.call("POST", "/api/admin/reset", {})[0], 200)
        self.assertEqual(self.call("GET", "/api/items/thing-11")[0], 404)


if __name__ == "__main__":
    unittest.main()
