"""把 fixtures/registers.json 与 events.ndjson 播种 / 回放到 LostFoundService。

事件游标(cursor)是送达顺序；业务时点使用消息内的 minute。回放按 cursor
幂等：同一 cursor 重复 apply 不会重复生效。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def load_bundle(folder: Path | str | None = FIXTURES):
    folder = FIXTURES if folder is None else Path(folder)
    registers = json.loads((folder / "registers.json").read_text(encoding="utf-8"))
    records = [
        json.loads(line)
        for line in (folder / "events.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return registers, records


def seed_registers(service, registers: dict) -> dict:
    """按台账播种物品与申领。已存在的 id 跳过，保证可重复执行。"""
    seeded = {"items": [], "claims": []}
    path = registers.get("custody_path") or []
    for item_id, row in (registers.get("items") or {}).items():
        if item_id in service.state["items"]:
            continue
        service.register_item(
            item_id=item_id,
            public=row["public"],
            secret=row["secret"],
            site=row.get("holder", "hub-west"),
            tag=row.get("tag"),
            approx_location=row.get("approx_location", ""),
            source="registers-ledger",
        )
        seeded["items"].append(item_id)
        # custody_path 是该类件的常规押运路径，留存为元数据，不伪造已发生事实。
        if path:
            service.state["items"][item_id]["planned_custody_path"] = list(path)

    for row in registers.get("claims") or []:
        cid = row["id"]
        if cid in service.state["claims"]:
            continue
        service.create_claim(
            claim_id=cid,
            actor=row.get("actor", "guest"),
            candidates=row.get("candidates", []),
            evidence=row.get("evidence", ""),
            receipt=row.get("receipt_code") or f"rcpt-{cid}",
        )
        seeded["claims"].append(cid)
    service.save_state()
    return seeded


def apply_event(service, record: dict) -> Optional[dict]:
    """应用一条 ndjson 消息。返回处理摘要；重复 cursor 返回 None。"""
    cursor = record.get("cursor")
    if cursor is not None and str(cursor) in service.state["applied_events"]:
        return None
    source = record.get("source")
    minute = record.get("minute")
    p = record.get("payload") or {}
    result: dict = {"cursor": cursor, "source": source, "minute": minute}

    if source == "custody":
        tag = p["tag"]
        service.record_tag_movement(
            tag, p["to"], from_holder=p.get("from"), minute=minute, source=source)
        result["action"] = "tag_movement"

    elif source == "claims":
        cid = p["id"]
        claim = service.state["claims"].get(cid)
        if claim is None:
            result["action"] = "claim_missing_skip"
        elif "request" in p:
            mode = p["request"]
            auth = p.get("authorization")
            if auth and auth not in service.state["authorizations"]:
                # 事件只给了授权编号：先登记为引用型授权，范围限定该申领候选件
                # 与本次请求的取回方式；被托付人等细节可由申请人后续补全。
                service.create_authorization(
                    authorization_id=auth,
                    claim_id=cid,
                    item_ids=list(claim["candidates"]),
                    modes=[mode] if mode in ("counter", "courier") else ["counter", "courier"],
                    reference_only=True,
                    actor=claim["actor"])
            service.set_fulfillment(
                cid, mode if mode in ("counter", "courier") else "counter",
                at=p.get("at"), authorization_id=auth,
                actor=claim["actor"], minute=minute)
            result["action"] = "fulfillment_request"

    elif source == "claimant":
        cid = p["id"]
        kind = p.get("reported")
        claim = service.state["claims"].get(cid)
        if claim is None:
            result["action"] = "claim_missing_skip"
        elif kind == "different_item":
            # 找到该申领当前 / 最近的包裹；若尚未建包裹，记录为申领级问题，
            # 等包裹建立后再挂错件报告（scenario 中会在建包裹后重放）。
            shp = service._active_shipment_for_claim(cid)
            if shp is None:
                claim.setdefault("pending_reports", []).append(
                    {"reported": kind, "minute": minute})
                result["action"] = "wrong_item_pending_shipment"
            else:
                service.report_wrong_item(shp["id"], reporter=claim["actor"],
                                          minute=minute)
                result["action"] = "wrong_item_reported"

    elif source == "tag":
        tag = p.get("tag")
        if p.get("source") == "pickup-card" or p.get("correction"):
            # 找到该标签原绑定物品最近的包裹，把“贴错标签 / 实际内件”直接挂上去。
            shipment_id = None
            tag_row = service.state["tags"].get(tag) if tag else None
            bound = tag_row.get("bound_item_id") if tag_row else None
            if bound:
                shipments = service._shipments_for_item(bound)
                if shipments:
                    shipment_id = shipments[-1]["id"]
            corr = service.record_tag_correction(
                tag, correction=p.get("correction", "correction"),
                actual_item_id=p.get("actual_item"),
                source=p.get("source", "pickup-card"),
                detail=p.get("detail", ""),
                shipment_id=shipment_id,
                minute=minute, reconcile_content=shipment_id is not None)
            result["action"] = "tag_correction"
            result["correction_id"] = corr["id"]
            result["shipment_id"] = shipment_id
    else:
        result["action"] = "unknown_source_ignored"

    if cursor is not None:
        with service.lock:
            service.state["applied_events"][str(cursor)] = result
            service.save_state()
    return result


def replay(service, folder=FIXTURES) -> list[dict]:
    _, records = load_bundle(folder)
    summaries = []
    for record in sorted(records, key=lambda r: r.get("cursor", 0)):
        summary = apply_event(service, record)
        if summary is not None:
            summaries.append(summary)
    return summaries


def seed_and_replay(service, folder=FIXTURES) -> dict:
    registers, _ = load_bundle(folder)
    seeded = seed_registers(service, registers)
    events = replay(service, folder)
    return {"seeded": seeded, "events": events}
