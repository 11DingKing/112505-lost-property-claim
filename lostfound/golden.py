"""与 fixtures 故事线一致的端到端验收剧本（可被 scenario.py / unittest 复用）。

人物与事实：
- thing-11 灰色布包，暗记“竹片扣两枚”，登记于 site-east，tag-11
- thing-12 灰色布包，暗记“木扣与绿布签”，在 hub-west，tag-12
- claim-1 guest-u 证据“竹片扣两枚”；claim-2 guest-v 证据“木扣与绿布签”
- tag-11 随班车 site-east -> shuttle-7
- claim-1 先要求 hub-west 自取，后改邮寄并给授权 a-8
- parcel-7 / courier-a 揽收（回执首次丢回复），guest-u 报告 different_item
- stop-parcel 回执只说 received=true, intercepted=false（未拦下）
- 迟补捡拾卡：tag-11 attached_to_other_package, actual_item=thing-12
  => parcel-7 实际内件是 thing-12；thing-11 经实物核对仍在 hub-west
"""

from __future__ import annotations

from .receipts import GatewayOrchestrator, ReceiptClient
from .replay import seed_and_replay
from .service import ServiceError


def execute_golden(service, *, orchestrator: GatewayOrchestrator | None = None,
                   gateway_url: str | None = None) -> dict:
    if orchestrator is None and gateway_url:
        orchestrator = GatewayOrchestrator(service, ReceiptClient(gateway_url))

    summary = seed_and_replay(service)

    # 1) 核验员比较证据：claim-1 的最佳候选应是 thing-11（竹片扣两枚）。
    cmp1 = service.compare_candidates("claim-1")
    top = cmp1["candidates"][0]
    assert top["item_id"] == "thing-11", top
    assert top["all_marks_mentioned"] is True

    # 2) 核验员分别批准 claim-1->thing-11、claim-2->thing-12（不同物品，不冲突）。
    service.approve_claim("claim-1", item_id="thing-11", verifier="desk-li",
                           reason="暗记吻合", minute=15)
    service.approve_claim("claim-2", item_id="thing-12", verifier="desk-li",
                           reason="木扣绿布签吻合", minute=16)
    assert service.state["items"]["thing-11"]["approved_claim_id"] == "claim-1"
    assert service.state["items"]["thing-12"]["approved_claim_id"] == "claim-2"

    # 3) 同一件物品不允许第二个获准申领。
    service.create_claim(claim_id="claim-3", actor="guest-w",
                         candidates=["thing-11"], evidence="我也有竹片扣",
                         minute=17)
    blocked = False
    try:
        service.approve_claim("claim-3", item_id="thing-11", verifier="desk-li")
    except ServiceError as exc:
        blocked = exc.code == "item_already_has_approved_claim"
        assert exc.status == 409
    assert blocked, "thing-11 不应被批准给第二个申领"

    # 4) 闭馆班车抵达：thing-11 随路径到 hub-west（入库确认）。
    service.move_item("thing-11", "hub-west", from_holder="shuttle-7",
                      source="hub-intake", minute=20, note="班车卸包核对")

    # claim-2 已有 hub-west 自取确认码。
    c2 = service.state["claims"]["claim-2"]
    code2 = c2["confirmation_ids"][-1]
    site_view = service.site_confirmation_view(code2)
    assert site_view["pickup_point"] == "hub-west"
    assert "secret" not in site_view and "evidence" not in site_view

    # 5) 下一批活动的拾获登记不受争议影响，并完成一次正常自取交割。
    service.create_batch("batch-next-am", name="次日上午场")
    service.register_item(item_id="thing-21", public="藏青围巾",
                          secret="角落绣小雪花", site="site-north",
                          tag="tag-21", batch_id="batch-next-am", minute=31)
    service.move_item("thing-21", "hub-west", from_holder="site-north", minute=40)
    service.create_claim(claim_id="claim-9", actor="guest-z",
                         candidates=["thing-21"], evidence="角落绣小雪花", minute=41)
    service.approve_claim("claim-9", item_id="thing-21", minute=42)
    code9 = service.state["claims"]["claim-9"]["confirmation_ids"][-1]
    done = service.collect_confirmation(code9, site="hub-west",
                                        collector="guest-z", minute=45)
    assert done["item"]["holder"] == "guest-z"

    # 6) claim-1 已由事件切到 courier + 授权 a-8；建立 parcel-7。
    assert service.state["claims"]["claim-1"]["fulfillment"]["mode"] == "courier"
    shp = service.create_shipment(shipment_id="parcel-7", claim_id="claim-1",
                                  carrier="courier-a",
                                  destination="guest-u@village-mail", minute=19)
    # 全量回放时 event5 的更正已先存在，建单应自动关联并指出实际内件 thing-12。
    assert shp["actual_content_item_id"] == "thing-12"

    # 7) 承运商揽收：orchestrator 穿透 lost_reply（断连后用同 reference 找回执）。
    if orchestrator is not None:
        shp = orchestrator.collect("parcel-7")
        collect_fact = next(f for f in shp["facts"] if f["kind"] == "collect_receipt")
        assert collect_fact["receipt"]["picked"] is True
        # event4 的 different_item 报告在揽收成功后按 minute=25 自动补放。
        assert shp["wrong_item_reported"] is True
        assert service.state["items"]["thing-11"]["dispatch_blocked"] is True

        # 8) 拦截请求：回执只表明收到且未拦下 —— 不得解除重发闸门。
        shp = orchestrator.request_stop("parcel-7")
        assert shp["stop"]["carrier_received"] is True
        assert shp["stop"]["intercepted"] is False
    else:
        # 无网关时直接贴 fixture 中的两份回执，保证剧本可离线自检。
        shp = service.apply_collect_receipt(
            "parcel-7", {"parcel": "parcel-7", "picked": True,
                         "holder": "courier-a"})
        assert shp["wrong_item_reported"] is True
        shp = service.apply_stop_receipt(
            "parcel-7", {"parcel": "parcel-7", "received": True,
                         "intercepted": False})
        assert shp["stop"]["intercepted"] is False

    still_blocked = False
    try:
        service.allow_redispatch("parcel-7")
    except ServiceError as exc:
        still_blocked = exc.code == "redispatch_blocked"
    assert still_blocked, "intercepted=false 时绝不能允许重新发出"

    # 保留在途、已到事实（只追加）。
    service.record_carrier_fact("parcel-7", "in_transit", minute=26,
                                location="gorge-road")
    service.record_carrier_fact("parcel-7", "arrived", minute=30,
                                location="destination-station")
    kinds = [f["kind"] for f in service.state["shipments"]["parcel-7"]["facts"]]
    assert "in_transit" in kinds and "arrived" in kinds

    # 9) 失主回执：claim-1 应落在“托运去向”，带错件处理警示与完整事实。
    receipt1 = service.lookup_receipt("rcpt-claim-1")
    assert receipt1["bucket"] == "shipping", receipt1["bucket"]
    assert receipt1["detail"]["alert"] == "wrong_item_handling"
    assert receipt1["shipments"][0]["destination"] == "guest-u@village-mail"

    # 10) 迟补捡拾卡的更正（回放已登记 corr-1）+ 经办人实物核对 thing-11。
    assert service.state["tags"]["tag-11"]["physical_item_id"] == "thing-12"
    service.move_item(
        "thing-11", "hub-west", source="physical-reconciliation-pickup-card",
        minute=28, note="依迟补捡拾卡排查：tag-11 在另一件上，本件在中心架找到")

    trace = service.trace(tag="tag-11")
    trace_ids = {i["item_id"] for i in trace["actual_items"]}
    assert {"thing-11", "thing-12"} <= trace_ids
    assert trace["corrections"], "trace 必须包含更正记录而非只改标签"

    # 11) 值班查责任：thing-12 在 courier-a 的问题包裹上；thing-11 在 hub-west。
    resp12 = service.responsibility("thing-12")
    assert resp12["responsible_now"]["party"] == "courier-a", \
        resp12["responsible_now"]
    resp11 = service.responsibility("thing-11")
    assert resp11["responsible_now"]["party"] == "hub-west", \
        resp11["responsible_now"]

    # 12) 授权变化 / 补授权都不能让 hub-west 把在 courier 处的 thing-12 交割。
    service.create_authorization(
        authorization_id="auth-v-mom", grantor="guest-v",
        delegate="guest-v-mom", item_ids=["thing-12"], modes=["counter"],
        pickup_point="hub-west")
    denied = False
    try:
        service.collect_confirmation(code2, site="hub-west",
                                      collector="guest-v-mom",
                                      authorization_id="auth-v-mom")
    except ServiceError as exc:
        denied = exc.code == "item_not_at_pickup_point"
        assert exc.status == 409
    assert denied, "转运 / 承运中的物品不能被交割"

    # 13) 公开清单与站点视图不得泄漏 secret / evidence。
    public_items = service.list_items()
    blob = repr(public_items)
    assert "竹片扣两枚" not in blob and "木扣与绿布签" not in blob
    hub_view = service.site_confirmations("hub-west")
    assert all("secret" not in row for row in hub_view)
    assert all("evidence" not in row for row in hub_view)

    # 14) 真正的退回确认到达后，才能解除重发闸门并新建 replacement 包裹。
    service.record_carrier_fact("parcel-7", "returned", minute=50,
                                received_by="hub-west", returned=True)
    shp = service.allow_redispatch("parcel-7", note="实物回柜，可重新发出")
    assert shp["redispatch_allowed"] is True
    replacement = service.create_shipment(shipment_id="parcel-7b",
                                          claim_id="claim-1",
                                          carrier="courier-a",
                                          destination="guest-u@village-mail",
                                          reference_prefix="ref-parcel7b")
    assert replacement["id"] == "parcel-7b"

    return {
        "summary": summary,
        "comparison_top": top,
        "code_claim2": code2,
        "code_claim9": code9,
        "receipt_claim1": receipt1,
        "trace": trace,
        "responsibility_thing11": resp11,
        "responsibility_thing12": resp12,
        "replacement_shipment": replacement,
    }
