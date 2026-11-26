"""LostFoundService 核心不变量与并发测试。"""

import threading
import unittest

from lostfound.service import (
    CLAIM_APPROVED, CLAIM_CONFLICT_REVIEW, CLAIM_INFO_REQUESTED,
    CLAIM_SUBMITTED, MODE_COURIER, MODE_COUNTER,
    LostFoundService, ServiceError,
)


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.svc = LostFoundService()
        self.svc.create_batch("b1", name="第一场")
        self.svc.register_item(item_id="a", public="灰包", secret="竹扣",
                               site="site-east", tag="tag-a", batch_id="b1")
        self.svc.register_item(item_id="b", public="灰包", secret="绿签",
                               site="hub-west", tag="tag-b", batch_id="b1")

    def assert_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(ServiceError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, ctx.exception)
        return ctx.exception


class RegistrationVisibilityTest(ServiceTestBase):
    def test_public_view_has_no_secret_and_holder_is_known(self):
        view = self.svc.get_item("a")
        self.assertEqual(view["holder"], "site-east")
        self.assertNotIn("secret", view)
        blob = repr(self.svc.list_items())
        self.assertNotIn("竹扣", blob)
        internal = self.svc.get_item("a", internal=True)
        self.assertEqual(internal["secret"], "竹扣")

    def test_duplicate_registration_conflicts(self):
        self.assert_error("item_exists", self.svc.register_item,
                          item_id="a", public="x", secret="y", site="site-east")

    def test_can_keep_registering_next_batch_during_dispute(self):
        self.svc.create_claim(claim_id="c1", actor="u1", candidates=["a"],
                              evidence="竹扣")
        self.svc.approve_claim("c1", item_id="a")
        self.svc.create_claim(claim_id="c2", actor="u2", candidates=["a"],
                              evidence="另一个说法")
        self.assert_error("item_already_has_approved_claim",
                          self.svc.approve_claim, "c2", item_id="a")
        # 争议不影响下一批登记。
        self.svc.create_batch("b2")
        item = self.svc.register_item(item_id="n1", public="手套", secret="红线",
                                      site="site-south", batch_id="b2")
        self.assertEqual(item["batch_id"], "b2")
        batches = {b["id"] for b in self.svc.list_batches()}
        self.assertIn("b2", batches)


class ClaimVerificationTest(ServiceTestBase):
    def test_comparison_ranks_matching_secret_first(self):
        self.svc.create_claim(claim_id="c1", actor="u", candidates=["a", "b"],
                              evidence="竹扣")
        cmp_view = self.svc.compare_candidates("c1")
        self.assertEqual(cmp_view["candidates"][0]["item_id"], "a")
        self.assertTrue(cmp_view["candidates"][0]["all_marks_mentioned"])
        # 比较视图是核验视角，包含 secret。
        self.assertIn("secret", cmp_view["candidates"][0])

    def test_request_info_then_supplement_reopens_review(self):
        self.svc.create_claim(claim_id="c1", actor="u", candidates=["a"],
                              evidence="大概是灰包")
        self.svc.request_info("c1", questions="扣具数量？")
        self.assertEqual(self.svc.state["claims"]["c1"]["status"],
                         CLAIM_INFO_REQUESTED)
        self.svc.add_supplement("c1", text="竹扣两枚")
        self.assertEqual(self.svc.state["claims"]["c1"]["status"], "supplemented")
        receipt = self.svc.lookup_receipt(self.svc.state["claims"]["c1"]["receipt_code"])
        self.assertEqual(receipt["bucket"], "pending_review")
        self.assertEqual(receipt["bucket_zh"], "待复核")

    def test_conflict_review_links_other_claim(self):
        self.svc.create_claim(claim_id="c1", actor="u1", candidates=["a", "b"],
                              evidence="竹扣")
        self.svc.create_claim(claim_id="c2", actor="u2", candidates=["a", "b"],
                              evidence="绿签")
        self.svc.flag_conflict_review("c1", reason="两人描述指向相似灰包",
                                      conflicting_claim_id="c2")
        self.assertEqual(self.svc.state["claims"]["c1"]["status"],
                         CLAIM_CONFLICT_REVIEW)
        self.assertEqual(self.svc.state["claims"]["c2"]["status"],
                         CLAIM_CONFLICT_REVIEW)

    def test_approval_must_pick_candidate(self):
        self.svc.create_claim(claim_id="c1", actor="u", candidates=["a"],
                              evidence="竹扣")
        self.assert_error("item_not_candidate",
                          self.svc.approve_claim, "c1", item_id="b")

    def test_one_approved_claim_per_item_sequential(self):
        self.svc.create_claim(claim_id="c1", actor="u1", candidates=["a"],
                              evidence="竹扣")
        self.svc.create_claim(claim_id="c2", actor="u2", candidates=["a"],
                              evidence="我也知道暗记")
        self.svc.approve_claim("c1", item_id="a")
        err = self.assert_error("item_already_has_approved_claim",
                                self.svc.approve_claim, "c2", item_id="a")
        self.assertEqual(err.details["approved_claim_id"], "c1")
        # 批准幂等：同一申领重复批准不报错。
        again = self.svc.approve_claim("c1", item_id="a")
        self.assertEqual(again["status"], CLAIM_APPROVED)

    def test_concurrent_approvals_exactly_one_wins(self):
        svc = self.svc
        for i in range(8):
            svc.create_claim(claim_id=f"cc{i}", actor=f"u{i}",
                             candidates=["a"], evidence=f"e{i}")
        barrier = threading.Barrier(8)
        results = {"ok": [], "conflict": []}
        lock = threading.Lock()

        def worker(i):
            barrier.wait()
            try:
                svc.approve_claim(f"cc{i}", item_id="a")
                with lock:
                    results["ok"].append(i)
            except ServiceError as exc:
                with lock:
                    if exc.code == "item_already_has_approved_claim":
                        results["conflict"].append(i)
                    else:
                        raise

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results["ok"]), 1, results)
        self.assertEqual(len(results["conflict"]), 7, results)
        self.assertEqual(svc.state["items"]["a"]["approved_claim_id"],
                         f"cc{results['ok'][0]}")


class HandoverCustodyTest(ServiceTestBase):
    def _approved_counter(self, cid="c1", item="b", site="hub-west", actor="u"):
        self.svc.create_claim(claim_id=cid, actor=actor, candidates=[item],
                              evidence="绿签",
                              fulfillment={"mode": "counter", "at": site})
        self.svc.approve_claim(cid, item_id=item)
        return self.svc.state["claims"][cid]["confirmation_ids"][-1]

    def test_happy_counter_handover(self):
        code = self._approved_counter()
        out = self.svc.collect_confirmation(code, site="hub-west", collector="u")
        self.assertEqual(out["item"]["holder"], "u")
        self.assertEqual(self.svc.state["claims"]["c1"]["status"], "completed")
        # 确认码一次性。
        self.assert_error("confirmation_not_usable",
                          self.svc.collect_confirmation, code,
                          site="hub-west", collector="u")

    def test_cannot_collect_at_wrong_site(self):
        code = self._approved_counter()
        self.assert_error("wrong_pickup_point",
                          self.svc.collect_confirmation, code,
                          site="site-east", collector="u")

    def test_in_transit_item_cannot_be_handed_over_even_with_changed_auth(self):
        # a 在 site-east 登记，批准后确认到 hub-west，但东西还在 shuttle 上。
        self.svc.move_item("a", "shuttle-7", from_holder="site-east")
        self.svc.create_claim(claim_id="cx", actor="u", candidates=["a"],
                              evidence="竹扣",
                              fulfillment={"mode": "counter", "at": "hub-west"})
        self.svc.approve_claim("cx", item_id="a", pickup_point="hub-west")
        code = self.svc.state["claims"]["cx"]["confirmation_ids"][-1]
        self.assert_error("item_not_at_pickup_point",
                          self.svc.collect_confirmation, code,
                          site="hub-west", collector="u")
        # 即使新建 / 修改授权增加 hub-west 或任意点，custody 检查仍然拦截。
        auth = self.svc.create_authorization(
            grantor="u", delegate="runner", item_ids=["a"],
            modes=["counter"], pickup_point="hub-west")
        self.assert_error("item_not_at_pickup_point",
                          self.svc.collect_confirmation, code, site="hub-west",
                          collector="runner", authorization_id=auth["id"])

    def test_site_view_is_limited_to_handover_fields(self):
        code = self._approved_counter()
        rows = self.svc.site_confirmations("hub-west")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["code"], code)
        self.assertNotIn("secret", row)
        self.assertNotIn("evidence", row)
        self.assertIn("ready_here_now", row)

    def test_delegate_authorization_scope_item_mode_identity(self):
        code = self._approved_counter(cid="cd", item="b", actor="owner-d")
        # 未给授权编号 -> 拒绝。
        self.assert_error("authorization_required",
                          self.svc.collect_confirmation, code,
                          site="hub-west", collector="mom")
        # 授权限定到另一件物品 -> 拒绝。
        auth_wrong_item = self.svc.create_authorization(
            grantor="owner-d", delegate="mom", item_ids=["a"], modes=["counter"])
        self.assert_error("authorization_item_scope_denied",
                          self.svc.collect_confirmation, code, site="hub-west",
                          collector="mom", authorization_id=auth_wrong_item["id"])
        # 授权只允许 courier -> 方式不符。
        auth_wrong_mode = self.svc.create_authorization(
            grantor="owner-d", delegate="mom", item_ids=["b"], modes=["courier"])
        self.assert_error("authorization_mode_denied",
                          self.svc.collect_confirmation, code, site="hub-west",
                          collector="mom", authorization_id=auth_wrong_mode["id"])
        # 授权指定了别的被托付人 -> 身份不符。
        auth_identity = self.svc.create_authorization(
            grantor="owner-d", delegate="dad", item_ids=["b"], modes=["counter"])
        self.assert_error("delegate_identity_mismatch",
                          self.svc.collect_confirmation, code, site="hub-west",
                          collector="mom", authorization_id=auth_identity["id"])
        # 正确授权 -> 成功。
        auth_ok = self.svc.create_authorization(
            grantor="owner-d", delegate="mom", item_ids=["b"], modes=["counter"])
        out = self.svc.collect_confirmation(code, site="hub-west",
                                             collector="mom",
                                             authorization_id=auth_ok["id"])
        self.assertEqual(out["confirmation"]["used_by"], "mom")
        # 授权吊销后确认码已使用，不能重复使用（先撞码状态）。
        self.svc.revoke_authorization(auth_ok["id"])


class FulfillmentSwitchTest(ServiceTestBase):
    def test_switch_counter_to_courier_supersedes_counter_code(self):
        self.svc.create_claim(claim_id="c1", actor="u", candidates=["b"],
                              evidence="绿签",
                              fulfillment={"mode": "counter", "at": "hub-west"})
        self.svc.approve_claim("c1", item_id="b")
        code = self.svc.state["claims"]["c1"]["confirmation_ids"][-1]
        self.assertEqual(self.svc.state["confirmations"][code]["status"], "ready")
        self.svc.set_fulfillment("c1", MODE_COURIER, destination="addr-1")
        self.assertEqual(self.svc.state["confirmations"][code]["status"],
                         "superseded")
        self.assert_error("confirmation_not_usable",
                          self.svc.collect_confirmation, code, site="hub-west")

    def test_mode_switch_locked_after_carrier_collect(self):
        self.svc.create_claim(claim_id="c1", actor="u", candidates=["b"],
                              evidence="绿签",
                              fulfillment={"mode": MODE_COURIER,
                                           "destination": "addr"})
        self.svc.approve_claim("c1", item_id="b")
        shp = self.svc.create_shipment(claim_id="c1", carrier="courier-a")
        self.svc.apply_collect_receipt(shp["id"], {"picked": True,
                                                    "holder": "courier-a"})
        self.assert_error("fulfillment_locked_in_transit",
                          self.svc.set_fulfillment, "c1", MODE_COUNTER)


class ShippingGateTest(ServiceTestBase):
    def _shipped_parcel(self, pid="p1"):
        self.svc.create_claim(claim_id="c1", actor="u", candidates=["b"],
                              evidence="绿签",
                              fulfillment={"mode": MODE_COURIER,
                                           "destination": "addr"})
        self.svc.approve_claim("c1", item_id="b")
        shp = self.svc.create_shipment(shipment_id=pid, claim_id="c1",
                                       carrier="courier-a")
        self.svc.apply_collect_receipt(pid, {"picked": True, "holder": "courier-a"})
        self.svc.report_wrong_item(pid, reporter="u", minute=25)
        return shp

    def test_stop_received_but_not_intercepted_keeps_gate_closed(self):
        self._shipped_parcel()
        shp = self.svc.apply_stop_receipt(
            "p1", {"received": True, "intercepted": False})
        self.assertFalse(shp["genuine_interception"])
        self.assert_error("redispatch_blocked", self.svc.allow_redispatch, "p1")
        # 直接尝试新建包裹同样被闸门挡住（claim 已有 active 单也可能先报这个，
        # 因此这里显式校验 item 级 dispatch_blocked 原因）。
        item = self.svc.state["items"]["b"]
        self.assertTrue(item["dispatch_blocked"])

    def test_in_transit_and_arrived_facts_are_preserved(self):
        self._shipped_parcel()
        self.svc.apply_stop_receipt("p1", {"received": True,
                                           "intercepted": False})
        self.svc.record_carrier_fact("p1", "in_transit", minute=26)
        self.svc.record_carrier_fact("p1", "arrived", minute=30)
        kinds = [f["kind"] for f in self.svc.state["shipments"]["p1"]["facts"]]
        self.assertIn("in_transit", kinds)
        self.assertIn("arrived", kinds)
        # 未发生退回，闸门仍关闭。
        self.assert_error("redispatch_blocked", self.svc.allow_redispatch, "p1")

    def test_genuine_intercept_confirmation_opens_gate(self):
        self._shipped_parcel()
        self.svc.apply_stop_receipt("p1", {"received": True,
                                           "intercepted": True,
                                           "holder": "courier-a"})
        shp = self.svc.allow_redispatch("p1", note="承运商已拦下，可改寄")
        self.assertTrue(shp["redispatch_allowed"])
        self.assertFalse(self.svc.state["items"]["b"]["dispatch_blocked"])

    def test_return_confirmation_closes_old_parcel_and_allows_new_one(self):
        self._shipped_parcel()
        self.svc.record_carrier_fact("p1", "returned", returned=True,
                                     received_by="hub-west")
        shp = self.svc.allow_redispatch("p1")
        self.assertTrue(shp["redispatch_allowed"])
        replacement = self.svc.create_shipment(shipment_id="p2",
                                               claim_id="c1",
                                               carrier="courier-a")
        self.assertEqual(replacement["id"], "p2")
        self.assertEqual(self.svc.state["items"]["b"]["holder"], "hub-west")

    def test_return_confirmation_auto_releases_gate_without_extra_call(self):
        self._shipped_parcel(pid="p-auto")
        self.svc.record_carrier_fact("p-auto", "returned", returned=True,
                                     received_by="hub-west")
        # 没有显式调 allow_redispatch：真正的退回确认本身已解除闸门，
        # 且旧单已 closed(returned)，因此可以直接建 replacement。
        replacement = self.svc.create_shipment(shipment_id="p-auto2",
                                               claim_id="c1",
                                               carrier="courier-a")
        self.assertEqual(replacement["id"], "p-auto2")

    def test_wrong_item_requires_collected_shipment(self):
        self.svc.create_claim(claim_id="c1", actor="u", candidates=["b"],
                              evidence="绿签",
                              fulfillment={"mode": MODE_COURIER})
        self.svc.approve_claim("c1", item_id="b")
        self.svc.create_shipment(shipment_id="p", claim_id="c1")
        self.assert_error("wrong_item_too_early",
                          self.svc.report_wrong_item, "p", reporter="u")

    def test_no_parallel_active_shipments(self):
        self.svc.create_claim(claim_id="c1", actor="u", candidates=["b"],
                              evidence="绿签",
                              fulfillment={"mode": MODE_COURIER})
        self.svc.approve_claim("c1", item_id="b")
        self.svc.create_shipment(shipment_id="p1", claim_id="c1")
        self.assert_error("shipment_already_active",
                          self.svc.create_shipment,
                          shipment_id="p2", claim_id="c1")

    def test_receipt_application_is_idempotent_per_reference(self):
        shp = self._shipped_parcel(pid="p-idem")
        # _shipped_parcel already applied one collect receipt; replay same ref.
        self.svc.apply_collect_receipt(
            "p-idem", {"picked": True, "holder": "courier-a"},
            reference=shp["collect_reference"])
        collect_facts = [f for f in self.svc.state["shipments"]["p-idem"]["facts"]
                         if f["kind"] == "collect_receipt"]
        self.assertEqual(len(collect_facts), 1)
        custody_collect = [e for e in self.svc.state["items"]["b"]["custody"]
                           if e["kind"] == "carrier_collect"]
        self.assertEqual(len(custody_collect), 1)
        self.svc.apply_stop_receipt(
            "p-idem", {"received": True, "intercepted": False},
            reference=shp["stop_reference"])
        self.svc.apply_stop_receipt(
            "p-idem", {"received": True, "intercepted": False},
            reference=shp["stop_reference"])
        stop_facts = [f for f in self.svc.state["shipments"]["p-idem"]["facts"]
                      if f["kind"] == "stop_receipt"]
        self.assertEqual(len(stop_facts), 1)


class CorrectionSplitTraceTest(ServiceTestBase):
    def test_tag_correction_keeps_history_and_traces_two_items(self):
        self.svc.record_tag_movement("tag-a", "shuttle-7",
                                     from_holder="site-east", minute=8)
        self.svc.record_tag_correction(
            "tag-a", correction="attached_to_other_package",
            actual_item_id="b", minute=27)
        trace = self.svc.trace(tag="tag-a")
        ids = {i["item_id"] for i in trace["actual_items"]}
        self.assertEqual(ids, {"a", "b"})
        self.assertTrue(trace["corrections"])
        # 原移送事实仍在 a 的链上，没有被就地抹掉。
        kinds = [e["kind"] for e in self.svc.state["items"]["a"]["custody"]]
        self.assertIn("movement", kinds)

    def test_split_merged_record_creates_lineage_and_independent_paths(self):
        merged = self.svc.register_item(item_id="m", public="深色袋",
                                        secret="混在一起的记录", site="site-x")
        out = self.svc.split_merged_record(
            "m", actual_items=[
                {"item_id": "a", "whereabouts": "hub-west"},
                {"public": "深色袋", "secret": "另一枚铜扣", "site": "site-y",
                 "whereabouts": "shuttle-9"},
            ], reason="捡拾卡证明两件被登记成一件")
        corr = out["correction"]
        self.assertEqual(len(corr["actual_item_ids"]), 2)
        m = self.svc.state["items"]["m"]
        self.assertEqual(m["record_status"], "corrected_merged")
        self.assertEqual(len(m["split_into"]), 2)
        trace = self.svc.trace(item_id="m")
        self.assertGreaterEqual(len(trace["actual_items"]), 2)
        # 新建的实际件有独立 id 与链。
        new_id = corr["created_item_ids"][0]
        self.assertIn("lineage", self.svc.state["items"][new_id])

    def test_responsibility_reports_current_party_and_related(self):
        self.svc.record_tag_correction("tag-a", correction="x",
                                       actual_item_id="b")
        resp = self.svc.responsibility("a")
        self.assertIn("responsible_now", resp)
        related = {r["item_id"] for r in resp["related_items"]}
        self.assertIn("b", related)


class SearchAndBoardTest(ServiceTestBase):
    def test_public_search_uses_public_and_location_only(self):
        self.svc.register_item(item_id="loc1", public="蓝色水壶",
                               secret="壶底刻字SECRET", site="site-west",
                               approx_location="三号展厅门口")
        hits = self.svc.search_public_items(query="水壶", location="三号展厅")
        ids = [i["id"] for i in hits]
        self.assertIn("loc1", ids)
        self.assertNotIn("secret", hits[0])
        blob = repr(hits)
        self.assertNotIn("SECRET", blob)
        # 暗记词不能被公开检索命中。
        hidden_hits = self.svc.search_public_items(query="壶底刻字SECRET")
        self.assertNotIn("loc1", [i["id"] for i in hidden_hits])

    def test_verification_board_lists_conflicting_claims(self):
        self.svc.create_claim(claim_id="c1", actor="u1", candidates=["a", "b"],
                              evidence="竹扣")
        self.svc.create_claim(claim_id="c2", actor="u2", candidates=["a", "b"],
                              evidence="绿签")
        board = self.svc.verification_board(item_id="a")
        ids = {c["claim_id"] for c in board["claims"]}
        self.assertEqual(ids, {"c1", "c2"})
        self.assertEqual(board["item"]["secret"], "竹扣")
        self.assertTrue(all("candidate_matches" in c for c in board["claims"]))


class PersistenceTest(unittest.TestCase):
    def test_state_roundtrip_atomic_file(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.json")
            svc = LostFoundService(state_path=path)
            svc.register_item(item_id="x", public="p", secret="s", site="site-1")
            self.assertTrue(Path(path).exists())
            svc2 = LostFoundService(state_path=path)
            self.assertEqual(svc2.state["items"]["x"]["secret"], "s")


if __name__ == "__main__":
    unittest.main()
