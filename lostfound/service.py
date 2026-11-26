"""来古村失物认领后端。

模块划分：
- service: 与传输无关的领域服务 / 状态机 / 不变量（本文件）
- receipts: 合作方（承运商）回执客户端，处理丢回复与幂等重试
- replay: 读取并回放 fixtures 中的台账与独立消息
- server: 标准库 ThreadingHTTPServer 的 JSON/HTTP 适配层

角色：
- site      拾获点 / 交割点：登记、移送、凭交割确认码交割
- verifier  核验台：查看内部辨识内容与申领证据的对比，批准 / 请补充 / 冲突复核
- shipper   寄送经办：交寄、揽收、拦截 / 退回 / 在途 / 已到事实
- owner     申请人（失主 / 游客）：申领、补证、改邮寄、托付授权、回执查询
- duty      值班人员：从争议物品查当前责任人与完整去向链路

关键不变量：
1. 公开概况(public) 与内部辨识内容(secret) 分离，清单 / 拾获点视图绝不输出 secret。
2. 一件物品至多有一个获准申领；“检查 + 批准”在同一把锁内完成。
3. 交割必须同时满足：确认码有效、交割点 = 指定点、物品当前保管方就是该点；
   物品在 shuttle / courier 等转运环节时，任何点都不能交割，授权变化也不行。
4. 托付授权精确限定物品 id 与取回方式(counter/courier)，并可限定被托付人。
5. 错件报告后物品进入拦截处理：仅收到 “stop received / intercepted=false”
   不算真正拦截；只有 intercepted=true 或 returned=true 的承运事实才能解除
   “不可重新发出” 闸门；在途 / 已到等事实只追加、不覆盖。
6. 迟补捡拾卡证明两件被并成一件时，用不可变 correction + lineage/split
   保留原记录与全部历史，分别追踪各实物件去向，而不是原地改标签。
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 状态常量
# ---------------------------------------------------------------------------

CLAIM_SUBMITTED = "submitted"                 # 已提交，待核验
CLAIM_INFO_REQUESTED = "info_requested"       # 核验员请补充
CLAIM_SUPPLEMENTED = "supplemented"           # 申请人已补充，待再审
CLAIM_CONFLICT_REVIEW = "conflict_review"     # 相互冲突线索复核中
CLAIM_APPROVED = "approved"
CLAIM_REJECTED = "rejected"
CLAIM_CANCELLED = "cancelled"
CLAIM_COMPLETED = "completed"                 # 已交割 / 已寄出并完成领取环节

OPEN_CLAIM_STATUSES = {
    CLAIM_SUBMITTED, CLAIM_INFO_REQUESTED, CLAIM_SUPPLEMENTED, CLAIM_CONFLICT_REVIEW,
}
DECIDABLE_STATUSES = OPEN_CLAIM_STATUSES | {CLAIM_APPROVED}

MODE_COUNTER = "counter"   # 驿站 / 服务台自取
MODE_COURIER = "courier"   # 邮寄
MODES = (MODE_COUNTER, MODE_COURIER)

# 物品保管形态（holder_kind）
KIND_SITE = "site"
KIND_SHUTTLE = "shuttle"
KIND_HUB = "hub"
KIND_COURIER = "courier"
KIND_OWNER = "owner"
KIND_OTHER = "other"

# 回执对失主展示的三大桶（附中文标签）
BUCKET_PICKUP = "pickup_available"
BUCKET_REVIEW = "pending_review"
BUCKET_SHIPPING = "shipping"
BUCKET_LABELS_ZH = {
    BUCKET_PICKUP: "可取",
    BUCKET_REVIEW: "待复核",
    BUCKET_SHIPPING: "托运去向",
    "pickup_preparing": "已批准·到点中",
    "completed": "已办结",
    "closed": "已关闭",
}

IDENT_RE = re.compile(r"[A-Za-z0-9_.\-:]{1,96}")
_MARK_SPLIT_RE = re.compile(r"[、，,；;。/|\s]+")


class ServiceError(Exception):
    """业务错误。status 是建议的 HTTP 状态码。"""

    def __init__(self, code: str, message: str, status: int = 400,
                 details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}

    def to_payload(self) -> dict:
        data = {"error": self.code, "message": self.message}
        if self.details:
            data["details"] = self.details
        return data


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(IDENT_RE.fullmatch(value))


def _require_id(value: Any, field: str = "id") -> str:
    if not _valid_id(value):
        raise ServiceError("invalid_id", f"{field} 必须是 1-96 位字母数字/_-.：", 400,
                           {"field": field})
    return value


def _nonempty(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ServiceError("invalid_field", f"{field} 必须是非空字符串", 400,
                           {"field": field})
    return value.strip()


def infer_holder_kind(holder: str, explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    h = holder.lower()
    if h.startswith("site") or h.endswith("-point") or "pickup" in h:
        return KIND_SITE
    if h.startswith("shuttle"):
        return KIND_SHUTTLE
    if h.startswith("hub") or "desk" in h or "station" in h:
        return KIND_HUB
    if h.startswith("courier") or "post" in h or "mail" in h:
        return KIND_COURIER
    return KIND_OTHER


def split_secret_marks(secret: str) -> list[str]:
    marks = [m.strip() for m in _MARK_SPLIT_RE.split(secret or "") if m.strip()]
    return marks or ([secret.strip()] if secret and secret.strip() else [])


def _bigrams(text: str) -> set[str]:
    text = re.sub(r"\s+", "", text or "")
    if len(text) <= 1:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def evidence_similarity(evidence: str, secret: str) -> float:
    """二元组 Jaccard，仅作为核验员的排序提示，不作自动裁决。"""
    a, b = _bigrams(evidence), _bigrams(secret)
    if not a or not b:
        return 0.0
    return round(len(a & b) / len(a | b), 3)


class LostFoundService:
    """所有用例的事务边界：单把 RLock + 纯 dict 状态。

    可直接作为 Python API 使用，也可由 server 层调用。
    """

    def __init__(self, state_path: Optional[str] = None):
        self.lock = threading.RLock()
        self.state_path = state_path
        self.state: dict[str, Any] = self._fresh_state()
        if state_path and os.path.exists(state_path):
            self.load_state(state_path)

    # ------------------------------------------------------------------ state

    @staticmethod
    def _fresh_state() -> dict[str, Any]:
        return {
            "version": 1,
            "seq": 0,
            "batches": {},
            "items": {},
            "claims": {},
            "authorizations": {},
            "confirmations": {},
            "shipments": {},
            "cases": {},
            "corrections": {},
            "tags": {},
            "applied_events": {},   # cursor -> 事件摘要，保证回放幂等
            "audit": [],
        }

    def load_state(self, path: Optional[str] = None) -> None:
        path = path or self.state_path
        with self.lock:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            fresh = self._fresh_state()
            fresh.update(data)
            self.state = fresh
            self.state_path = path

    def save_state(self, path: Optional[str] = None) -> None:
        path = path or self.state_path
        if not path:
            return
        with self.lock:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.state, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)

    def _persist(self) -> None:
        if self.state_path:
            self.save_state()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return copy.deepcopy(self.state)

    def reset(self) -> dict:
        """清空并重建内存状态（供测试 / 演练隔离使用），同时落盘空状态。"""
        with self.lock:
            self.state = self._fresh_state()
            self._persist()
            return {"ok": True, "reset": True}

    def _next(self, prefix: str) -> str:
        # 全局递增 + 跳过任何集合中已存在的同形 id，避免与显式编号碰撞。
        while True:
            self.state["seq"] += 1
            candidate = f"{prefix}-{self.state['seq']}"
            exists = any(
                isinstance(coll, dict) and candidate in coll
                for key, coll in self.state.items()
                if key not in {"applied_events"}
            )
            if not exists:
                return candidate

    def _audit(self, action: str, actor: str = "system", **target: Any) -> None:
        entry = {"n": len(self.state["audit"]) + 1, "action": action, "actor": actor}
        entry.update(target)
        self.state["audit"].append(entry)

    def _get(self, collection: str, key: str, what: Optional[str] = None) -> dict:
        record = self.state[collection].get(key)
        if record is None:
            raise ServiceError("not_found", f"{what or collection} 不存在: {key}", 404,
                               {"id": key, "collection": collection})
        return record

    @staticmethod
    def _stamp(minute: Optional[Any] = None, at: Optional[str] = None) -> dict[str, Any]:
        stamp: dict[str, Any] = {}
        if minute is not None:
            try:
                stamp["minute"] = int(minute)
            except (TypeError, ValueError):
                stamp["minute_text"] = str(minute)
        if at:
            stamp["at"] = at
        return stamp

    # --------------------------------------------------------------- batches

    def create_batch(self, batch_id: Optional[str] = None, *, name: str = "",
                     activity: str = "", actor: str = "site") -> dict:
        with self.lock:
            if batch_id is None:
                batch_id = self._next("batch")
            _require_id(batch_id, "batch_id")
            if batch_id in self.state["batches"]:
                return self.state["batches"][batch_id]
            batch = {"id": batch_id, "name": name or batch_id, "activity": activity,
                     "item_ids": [], "created_by": actor}
            self.state["batches"][batch_id] = batch
            self._audit("batch.create", actor, batch_id=batch_id)
            self._persist()
            return copy.deepcopy(batch)

    def list_batches(self) -> list[dict]:
        with self.lock:
            return copy.deepcopy(list(self.state["batches"].values()))

    # ---------------------------------------------------------------- items

    def register_item(self, *, item_id: Optional[str] = None, public: str, secret: str,
                      site: str, tag: Optional[str] = None,
                      batch_id: Optional[str] = None, approx_location: str = "",
                      actor: str = "site", minute: Optional[int] = None,
                      **extra: Any) -> dict:
        """拾获点登记：public 可公开，secret 仅核验可见，site 为初始保管方。"""
        with self.lock:
            public = _nonempty(public, "public")
            secret = _nonempty(secret, "secret")
            site = _require_id(site, "site")
            if item_id is None:
                item_id = self._next("thing")
            _require_id(item_id, "item_id")
            if item_id in self.state["items"]:
                raise ServiceError("item_exists", f"物品已登记: {item_id}", 409,
                                   {"item_id": item_id})
            if batch_id is not None:
                batch_id = _require_id(batch_id, "batch_id")
                if batch_id not in self.state["batches"]:
                    raise ServiceError("batch_not_found", f"活动批次不存在: {batch_id}", 404)
            if tag is not None:
                _require_id(tag, "tag")
                if tag in self.state["tags"] and self.state["tags"][tag].get("bound_item_id") != item_id:
                    raise ServiceError("tag_in_use", f"标签已绑定其他物品: {tag}", 409)
            item = {
                "id": item_id,
                "public": public,
                "secret": secret,
                "approx_location": approx_location,
                "registration_site": site,
                "batch_id": batch_id,
                "tag": tag,
                "record_status": "active",      # active | corrected_merged
                "holder": site,
                "holder_kind": infer_holder_kind(site),
                "approved_claim_id": None,
                "claim_ids": [],
                "shipment_ids": [],
                "confirmation_ids": [],
                "correction_ids": [],
                "split_into": [],
                "lineage": [],
                "dispatch_blocked": False,
                "custody": [{
                    **self._stamp(minute),
                    "kind": "registered",
                    "from": None,
                    "to": site,
                    "to_kind": infer_holder_kind(site),
                    "source": extra.get("source", "pickup-point"),
                }],
            }
            item.update({k: v for k, v in extra.items() if k not in {"source"}})
            self.state["items"][item_id] = item
            if batch_id:
                self.state["batches"][batch_id]["item_ids"].append(item_id)
            if tag:
                self.state["tags"][tag] = {
                    "tag": tag, "bound_item_id": item_id,
                    "physical_item_id": item_id, "corrections": [],
                    "events": [],
                }
            self._audit("item.register", actor, item_id=item_id, site=site, tag=tag)
            self._persist()
            return copy.deepcopy(item)

    def get_item(self, item_id: str, *, internal: bool = False) -> dict:
        with self.lock:
            item = self._get("items", _require_id(item_id, "item_id"))
            return self.item_view(item, internal=internal)

    def item_view(self, item: dict, *, internal: bool = False) -> dict:
        if internal:
            return copy.deepcopy(item)
        return self.public_item(item)

    @staticmethod
    def public_item(item: dict) -> dict:
        """公开清单投影：绝不包含 secret / 证据 / 核验细节。"""
        return {
            "id": item["id"],
            "public": item["public"],
            "approx_location": item.get("approx_location", ""),
            "batch_id": item.get("batch_id"),
            "record_status": item.get("record_status", "active"),
            "holder": item.get("holder"),
            "holder_kind": item.get("holder_kind"),
            "custody_state": LostFoundService._custody_state(item),
            "has_open_claim": bool(item.get("claim_ids")),
        }

    @staticmethod
    def _custody_state(item: dict) -> str:
        kind = item.get("holder_kind")
        if item.get("dispatch_blocked"):
            return "delivery_issue"
        if kind == KIND_COURIER:
            return "with_courier"
        if kind == KIND_OWNER:
            return "handed_over"
        if kind == KIND_SHUTTLE:
            return "in_transit"
        if kind in (KIND_SITE, KIND_HUB):
            return "at_pickup_point"
        return "unknown"

    def list_items(self, *, batch_id: Optional[str] = None,
                   include_corrected: bool = True) -> list[dict]:
        with self.lock:
            rows = list(self.state["items"].values())
            if batch_id:
                rows = [r for r in rows if r.get("batch_id") == batch_id]
            if not include_corrected:
                rows = [r for r in rows if r.get("record_status") == "active"]
            return [self.public_item(r) for r in rows]

    def search_public_items(self, *, query: str = "", location: str = "",
                            batch_id: Optional[str] = None,
                            limit: int = 20) -> list[dict]:
        """失主只能凭概况 / 大概位置找相似件：只检索公开字段，绝不匹配 secret。"""
        with self.lock:
            q = (query or "").strip()
            loc = (location or "").strip()
            rows = list(self.state["items"].values())
            if batch_id:
                rows = [r for r in rows if r.get("batch_id") == batch_id]
            scored = []
            q_grams = _bigrams(q)
            loc_grams = _bigrams(loc)
            for item in rows:
                public_blob = f"{item.get('public', '')} {item.get('approx_location', '')}"
                score = 0
                if q:
                    if q in item.get("public", ""):
                        score += 3
                    overlap = len(q_grams & _bigrams(item.get("public", "")))
                    score += overlap
                if loc:
                    if loc in item.get("approx_location", ""):
                        score += 2
                    score += len(loc_grams & _bigrams(item.get("approx_location", "")))
                if not q and not loc:
                    score = 1
                if score > 0:
                    view = self.public_item(item)
                    view["match_score"] = score
                    scored.append((score, view))
            scored.sort(key=lambda pair: pair[0], reverse=True)
            return [view for _, view in scored[:limit]]

    def verification_board(self, *, item_id: Optional[str] = None,
                           claim_ids: Optional[list[str]] = None) -> dict:
        """核验台的冲突线索比较板：多个申领的证据与其候选内部暗记并排。"""
        with self.lock:
            ids = list(claim_ids or [])
            if item_id:
                item = self._get("items", _require_id(item_id, "item_id"))
                for cid in item.get("claim_ids", []):
                    if cid not in ids:
                        ids.append(cid)
            if not ids:
                ids = list(self.state["claims"].keys())
            boards = []
            for cid in ids:
                claim = self.state["claims"].get(cid)
                if not claim:
                    continue
                cmp_view = self.compare_candidates(cid)
                boards.append({
                    "claim_id": cid,
                    "actor": claim["actor"],
                    "status": claim["status"],
                    "approx_location": claim.get("approx_location"),
                    "evidence": claim["evidence"],
                    "supplements": copy.deepcopy(claim["supplements"]),
                    "confirmed_item_id": claim.get("confirmed_item_id"),
                    "conflicts": copy.deepcopy(claim.get("conflicts", [])),
                    "candidate_matches": cmp_view["candidates"],
                })
            item_info = None
            if item_id:
                item = self.state["items"][item_id]
                item_info = {"item_id": item_id, "public": item["public"],
                             "secret": item["secret"],
                             "approved_claim_id": item.get("approved_claim_id"),
                             "holder": item.get("holder")}
            return {"item": item_info, "claims": boards}

    # --------------------------------------------------------------- custody

    def move_item(self, item_id: str, to: str, *, from_holder: Optional[str] = None,
                  to_kind: Optional[str] = None, source: str = "custody",
                  actor: str = "custody", minute: Optional[int] = None,
                  note: str = "", tag: Optional[str] = None,
                  authoritative: bool = True) -> dict:
        """登记一次保管移送（班车、服务台入库等），追加 custody 链。"""
        with self.lock:
            item = self._get("items", _require_id(item_id, "item_id"))
            to = _require_id(to, "to")
            current = item["holder"]
            if from_holder and from_holder != current:
                # 不覆盖事实：来源与当前保管方不一致时仍记录，但标记 discrepancy。
                discrepancy = f"event from={from_holder} but current holder={current}"
            else:
                discrepancy = ""
            event = {
                **self._stamp(minute),
                "kind": "movement",
                "from": from_holder or current,
                "to": to,
                "to_kind": infer_holder_kind(to, to_kind),
                "source": source,
                "note": note,
            }
            if tag:
                event["tag"] = tag
            if discrepancy:
                event["discrepancy"] = discrepancy
            item["custody"].append(event)
            if authoritative:
                item["holder"] = to
                item["holder_kind"] = infer_holder_kind(to, to_kind)
            if tag and tag in self.state["tags"]:
                self.state["tags"][tag]["events"].append({
                    **self._stamp(minute), "from": event["from"], "to": to,
                    "source": source, "item_id": item_id,
                })
            self._audit("item.move", actor, item_id=item_id, to=to)
            self._persist()
            return copy.deepcopy(item)

    def record_tag_movement(self, tag: str, to: str, *, from_holder: Optional[str] = None,
                            minute: Optional[int] = None, source: str = "custody",
                            actor: str = "custody") -> dict:
        """按标签记录移送（fixture 消息以 tag 为键）。

        会同时写入 tag 台账；若标签当前绑定了物品，也追加到该物品 custody。
        标签可能在迟补捡拾卡后被证明贴错，因此这里只追加事实，不改写历史。
        """
        with self.lock:
            _require_id(tag, "tag")
            if tag not in self.state["tags"]:
                self.state["tags"][tag] = {"tag": tag, "bound_item_id": None,
                                           "physical_item_id": None,
                                           "corrections": [], "events": []}
            tag_row = self.state["tags"][tag]
            frm = from_holder
            if frm is None and tag_row["events"]:
                frm = tag_row["events"][-1].get("to")
            tag_row["events"].append({**self._stamp(minute), "from": frm, "to": to,
                                      "source": source})
            item_id = tag_row.get("bound_item_id")
            if item_id and item_id in self.state["items"]:
                return self.move_item(item_id, to, from_holder=frm, minute=minute,
                                      source=source, actor=actor, tag=tag)
            self._persist()
            return {"tag": tag, "bound_item_id": None, "to": to}

    # ---------------------------------------------------------------- claims

    def create_claim(self, *, claim_id: Optional[str] = None, actor: str,
                     candidates: list[str], evidence: str,
                     approx_location: str = "", receipt: Optional[str] = None,
                     minute: Optional[int] = None,
                     fulfillment: Optional[dict] = None) -> dict:
        with self.lock:
            actor = _require_id(actor, "actor")
            evidence = _nonempty(evidence, "evidence")
            if not isinstance(candidates, list) or not candidates:
                raise ServiceError("invalid_field", "candidates 至少包含一个相似物品", 400)
            candidate_ids = []
            for cid in candidates:
                cid = _require_id(cid, "candidate")
                self._get("items", cid)
                if cid not in candidate_ids:
                    candidate_ids.append(cid)
            if claim_id is None:
                claim_id = self._next("claim")
            _require_id(claim_id, "claim_id")
            if claim_id in self.state["claims"]:
                raise ServiceError("claim_exists", f"申领已存在: {claim_id}", 409)
            receipt_code = receipt or self._next("rcpt")
            claim = {
                "id": claim_id,
                "actor": actor,
                "candidates": candidate_ids,
                "approx_location": approx_location,
                "evidence": evidence,
                "receipt_code": receipt_code,
                "status": CLAIM_SUBMITTED,
                "confirmed_item_id": None,
                "decision": None,
                "supplements": [],
                "conflicts": [],
                "fulfillment": None,
                "authorization_id": None,
                "case_ids": [],
                "created": self._stamp(minute),
            }
            if fulfillment:
                mode = fulfillment.get("mode", MODE_COUNTER)
                if mode not in MODES:
                    raise ServiceError("invalid_mode", f"未知取回方式: {mode}", 400)
                claim["fulfillment"] = {
                    "mode": mode,
                    "at": fulfillment.get("at"),
                    "address": fulfillment.get("address"),
                    "destination": fulfillment.get("destination") or fulfillment.get("at"),
                }
            self.state["claims"][claim_id] = claim
            for cid in candidate_ids:
                self.state["items"][cid]["claim_ids"].append(claim_id)
            self._audit("claim.create", actor, claim_id=claim_id,
                        candidates=candidate_ids)
            self._persist()
            return copy.deepcopy(claim)

    def add_supplement(self, claim_id: str, *, text: str, actor: Optional[str] = None,
                       minute: Optional[int] = None) -> dict:
        with self.lock:
            claim = self._get("claims", _require_id(claim_id, "claim_id"))
            text = _nonempty(text, "text")
            if claim["status"] in (CLAIM_APPROVED, CLAIM_REJECTED, CLAIM_CANCELLED,
                                   CLAIM_COMPLETED):
                raise ServiceError("claim_closed", "已办结的申领不能再补充材料", 409,
                                   {"status": claim["status"]})
            claim["supplements"].append({**self._stamp(minute), "text": text,
                                         "by": actor or claim["actor"]})
            claim["status"] = CLAIM_SUPPLEMENTED
            self._audit("claim.supplement", actor or claim["actor"], claim_id=claim_id)
            self._persist()
            return copy.deepcopy(claim)

    def request_info(self, claim_id: str, *, questions: str, verifier: str = "verifier",
                     minute: Optional[int] = None) -> dict:
        with self.lock:
            claim = self._get("claims", _require_id(claim_id, "claim_id"))
            questions = _nonempty(questions, "questions")
            if claim["status"] in (CLAIM_APPROVED, CLAIM_COMPLETED, CLAIM_REJECTED,
                                   CLAIM_CANCELLED):
                raise ServiceError("claim_closed", "当前状态不能请补充", 409,
                                   {"status": claim["status"]})
            claim["status"] = CLAIM_INFO_REQUESTED
            claim["decision"] = {"result": "request_info", "verifier": verifier,
                                 "questions": questions, **self._stamp(minute)}
            self._audit("claim.request_info", verifier, claim_id=claim_id)
            self._persist()
            return copy.deepcopy(claim)

    def flag_conflict_review(self, claim_id: str, *, reason: str,
                             verifier: str = "verifier",
                             conflicting_claim_id: Optional[str] = None,
                             minute: Optional[int] = None) -> dict:
        """把相互冲突的线索 / 申领挂起，进入冲突复核。"""
        with self.lock:
            claim = self._get("claims", _require_id(claim_id, "claim_id"))
            reason = _nonempty(reason, "reason")
            claim["status"] = CLAIM_CONFLICT_REVIEW
            entry = {"reason": reason, "verifier": verifier,
                     "conflicting_claim_id": conflicting_claim_id,
                     **self._stamp(minute)}
            claim["conflicts"].append(entry)
            claim["decision"] = {"result": "review_conflict", "verifier": verifier,
                                 "reason": reason, **self._stamp(minute)}
            if conflicting_claim_id:
                other = self.state["claims"].get(conflicting_claim_id)
                if other and claim_id not in other["conflicts"]:
                    other["conflicts"].append({
                        "reason": f"与 {claim_id} 线索冲突：{reason}",
                        "verifier": verifier, "conflicting_claim_id": claim_id,
                        **self._stamp(minute)})
                    if other["status"] in OPEN_CLAIM_STATUSES:
                        other["status"] = CLAIM_CONFLICT_REVIEW
            self._audit("claim.conflict", verifier, claim_id=claim_id,
                        other=conflicting_claim_id)
            self._persist()
            return copy.deepcopy(claim)

    def reject_claim(self, claim_id: str, *, reason: str, verifier: str = "verifier",
                     minute: Optional[int] = None) -> dict:
        with self.lock:
            claim = self._get("claims", _require_id(claim_id, "claim_id"))
            if claim["status"] == CLAIM_COMPLETED:
                raise ServiceError("claim_completed", "已办结申领不能驳回", 409)
            claim["status"] = CLAIM_REJECTED
            claim["decision"] = {"result": "reject", "verifier": verifier,
                                 "reason": reason, **self._stamp(minute)}
            self._audit("claim.reject", verifier, claim_id=claim_id)
            self._persist()
            return copy.deepcopy(claim)

    def compare_candidates(self, claim_id: str) -> dict:
        """核验员专属：把各候选的内部辨识内容与申领证据并排比较。"""
        with self.lock:
            claim = self._get("claims", _require_id(claim_id, "claim_id"))
            evidence_blob = "\n".join(
                [claim.get("evidence", "")] + [s["text"] for s in claim["supplements"]])
            rows = []
            for item_id in claim["candidates"]:
                item = self._get("items", item_id)
                marks = split_secret_marks(item["secret"])
                mark_rows = [{
                    "mark": m,
                    "mentioned": m in evidence_blob,
                } for m in marks]
                rows.append({
                    "item_id": item_id,
                    "public": item["public"],
                    "secret": item["secret"],
                    "marks": mark_rows,
                    "all_marks_mentioned": all(m["mentioned"] for m in mark_rows),
                    "match_score": evidence_similarity(evidence_blob, item["secret"]),
                    "holder": item["holder"],
                    "holder_kind": item["holder_kind"],
                    "custody": copy.deepcopy(item["custody"]),
                    "approved_claim_id": item.get("approved_claim_id"),
                    "approved_for_this_claim":
                        item.get("approved_claim_id") == claim_id,
                    "record_status": item.get("record_status"),
                    "correction_ids": list(item.get("correction_ids", [])),
                })
            rows.sort(key=lambda r: (r["all_marks_mentioned"], r["match_score"]),
                      reverse=True)
            return {
                "claim_id": claim_id,
                "actor": claim["actor"],
                "approx_location": claim.get("approx_location"),
                "evidence": claim["evidence"],
                "supplements": copy.deepcopy(claim["supplements"]),
                "status": claim["status"],
                "candidates": rows,
                "note": "匹配结果仅为排序提示，批准必须由核验员明确作出。",
            }

    def approve_claim(self, claim_id: str, *, item_id: str,
                      verifier: str = "verifier", reason: str = "",
                      minute: Optional[int] = None,
                      pickup_point: Optional[str] = None) -> dict:
        """批准申领。关键竞争点：同一物品只允许一个获准申领。"""
        with self.lock:
            claim = self._get("claims", _require_id(claim_id, "claim_id"))
            item_id = _require_id(item_id, "item_id")
            item = self._get("items", item_id)
            if item_id not in claim["candidates"]:
                raise ServiceError("item_not_candidate",
                                   "只能把申领批准给其候选清单中的物品", 422,
                                   {"claim_id": claim_id, "item_id": item_id})
            if claim["status"] == CLAIM_COMPLETED:
                raise ServiceError("claim_completed", "申领已办结", 409)
            if claim["status"] in (CLAIM_REJECTED, CLAIM_CANCELLED):
                raise ServiceError("claim_closed", "申领已关闭，不能批准", 409,
                                   {"status": claim["status"]})
            # 幂等：同一申领重复批准给同一件，直接返回。
            if (claim["status"] == CLAIM_APPROVED
                    and claim.get("confirmed_item_id") == item_id
                    and item.get("approved_claim_id") == claim_id):
                return copy.deepcopy(claim)
            existing = item.get("approved_claim_id")
            if existing and existing != claim_id:
                raise ServiceError(
                    "item_already_has_approved_claim",
                    "该物品已有获准申领，一件已确认物品只能给一个获准申领", 409,
                    {"item_id": item_id, "approved_claim_id": existing,
                     "attempted_claim_id": claim_id})
            if claim["status"] == CLAIM_APPROVED and claim.get("confirmed_item_id") \
                    and claim["confirmed_item_id"] != item_id:
                raise ServiceError(
                    "claim_already_confirmed_other_item",
                    "该申领已确认给另一件物品，不能改批", 409,
                    {"confirmed_item_id": claim["confirmed_item_id"]})

            claim["status"] = CLAIM_APPROVED
            claim["confirmed_item_id"] = item_id
            claim["decision"] = {"result": "approve", "verifier": verifier,
                                 "reason": reason, **self._stamp(minute)}
            item["approved_claim_id"] = claim_id

            # 其余仍在活动状态、又把该物品列为候选的申领：记录冲突线索，
            # 但不替核验员自动驳回。
            for other_id in item["claim_ids"]:
                if other_id == claim_id:
                    continue
                other = self.state["claims"].get(other_id)
                if not other:
                    continue
                marker = {"with_claim": claim_id, "item_id": item_id,
                          "reason": f"物品已获准给 {claim_id}", "verifier": verifier}
                if marker not in other["conflicts"]:
                    other["conflicts"].append(marker)

            self._reconcile_confirmation(claim, item, pickup_point=pickup_point)
            self._audit("claim.approve", verifier, claim_id=claim_id, item_id=item_id)
            self._persist()
            return copy.deepcopy(claim)

    # --------------------------------------------------------- fulfillment

    def set_fulfillment(self, claim_id: str, mode: str, *, at: Optional[str] = None,
                        address: Optional[str] = None,
                        destination: Optional[str] = None,
                        authorization_id: Optional[str] = None,
                        actor: Optional[str] = None,
                        minute: Optional[int] = None) -> dict:
        """申请人选择 / 切换取回方式。允许 counter -> courier；揽收后锁定。"""
        with self.lock:
            claim = self._get("claims", _require_id(claim_id, "claim_id"))
            if mode not in MODES:
                raise ServiceError("invalid_mode", f"mode 必须是 {MODES}", 400)
            if claim["status"] in (CLAIM_COMPLETED, CLAIM_CANCELLED):
                raise ServiceError("claim_closed", "已办结 / 取消的申领不能改取回方式", 409)

            active_shipment = self._active_shipment_for_claim(claim_id)
            in_carrier_hands = active_shipment and (
                active_shipment.get("stage") in ("collect_requested", "active")
                or active_shipment.get("transport_state") in (
                    "collected", "in_transit", "arrived", "out_for_delivery",
                    "delivered", "intercepted", "returning"))
            if in_carrier_hands:
                raise ServiceError(
                    "fulfillment_locked_in_transit",
                    "承运方已揽收 / 揽收请求已发出 / 运送中，不能直接改取回方式；"
                    "请走错件拦截与退回流程",
                    409, {"shipment_id": active_shipment["id"],
                          "stage": active_shipment.get("stage"),
                          "transport_state": active_shipment.get("transport_state")})

            claim["fulfillment"] = {
                "mode": mode,
                "at": at or (claim.get("fulfillment") or {}).get("at"),
                "address": address,
                "destination": destination or address or at,
                "changed": self._stamp(minute),
            }
            if authorization_id:
                auth = self._get("authorizations",
                                 _require_id(authorization_id, "authorization_id"))
                self._authorization_covers_claim(auth, claim, mode)
                claim["authorization_id"] = authorization_id

            # 已批准：同步处理交割确认码（切到邮寄时作废旧自取码）。
            if claim["status"] == CLAIM_APPROVED and claim.get("confirmed_item_id"):
                item = self.state["items"][claim["confirmed_item_id"]]
                self._reconcile_confirmation(claim, item)
            # 若存在 draft 包裹而方式改回 counter，取消 draft，防止两条通道并行。
            if mode == MODE_COUNTER and active_shipment \
                    and active_shipment.get("stage") == "draft":
                active_shipment["stage"] = "cancelled"
                active_shipment["cancelled_reason"] = "switched_to_counter"
            self._audit("fulfillment.set", actor or claim["actor"],
                        claim_id=claim_id, mode=mode)
            self._persist()
            return copy.deepcopy(claim)

    def _reconcile_confirmation(self, claim: dict, item: dict,
                                pickup_point: Optional[str] = None) -> None:
        """按当前 fulfillment 维护唯一有效的自取确认码。"""
        mode = (claim.get("fulfillment") or {}).get("mode", MODE_COUNTER)
        # 作废该 claim 之前所有未使用的 ready 确认，保证同一时刻只有一个有效码。
        for cid in claim.get("confirmation_ids", []):
            conf = self.state["confirmations"].get(cid)
            if conf and conf["status"] == "ready":
                conf["status"] = "superseded"
        if mode != MODE_COUNTER:
            return
        point = pickup_point or (claim.get("fulfillment") or {}).get("at") or item["holder"]
        code = self._next("hand")
        conf = {
            "id": code,
            "code": code,
            "kind": "handover_confirmation",
            "claim_id": claim["id"],
            "item_id": item["id"],
            "pickup_point": point,
            "owner": claim["actor"],
            "authorization_id": claim.get("authorization_id"),
            "status": "ready",
            "created": self._stamp(),
            "used_by": None,
        }
        self.state["confirmations"][code] = conf
        claim.setdefault("confirmation_ids", []).append(code)
        if code not in item.setdefault("confirmation_ids", []):
            item["confirmation_ids"].append(code)

    # ------------------------------------------------------- authorizations

    def create_authorization(self, *, authorization_id: Optional[str] = None,
                             grantor: Optional[str] = None, claim_id: Optional[str] = None,
                             delegate: Optional[str] = None,
                             delegate_name: str = "",
                             item_ids: list[str], modes: list[str],
                             pickup_point: Optional[str] = None,
                             reference_only: bool = False,
                             actor: Optional[str] = None) -> dict:
        """托付授权：精确限定物品与取回方式，可限定被托付人 / 交割点。"""
        with self.lock:
            if not isinstance(item_ids, list) or not item_ids:
                raise ServiceError("invalid_field", "item_ids 不能为空（托付限于指定物品）",
                                   400)
            for iid in item_ids:
                self._get("items", _require_id(iid, "item"))
            if not isinstance(modes, list) or not modes or any(m not in MODES for m in modes):
                raise ServiceError("invalid_mode", f"modes 必须是 {list(MODES)} 的非空子集",
                                   400)
            if not reference_only and not delegate and not delegate_name:
                raise ServiceError("invalid_field",
                                   "托付授权必须给出 delegate 身份，或标记 reference_only",
                                   400)
            claim = None
            if claim_id:
                claim = self._get("claims", _require_id(claim_id, "claim_id"))
                grantor = grantor or claim["actor"]
            grantor = _require_id(grantor or "owner", "grantor")
            if authorization_id is None:
                authorization_id = self._next("auth")
            _require_id(authorization_id, "authorization_id")
            if authorization_id in self.state["authorizations"]:
                raise ServiceError("authorization_exists", "授权编号已存在", 409)
            auth = {
                "id": authorization_id,
                "grantor": grantor,
                "claim_id": claim_id,
                "delegate": delegate,
                "delegate_name": delegate_name,
                "item_ids": list(item_ids),
                "modes": list(modes),
                "pickup_point": pickup_point,
                "active": True,
                "reference_only": reference_only,
            }
            self.state["authorizations"][authorization_id] = auth
            if claim is not None:
                claim["authorization_id"] = authorization_id
            self._audit("authorization.create", actor or grantor,
                        authorization_id=authorization_id, items=item_ids, modes=modes)
            self._persist()
            return copy.deepcopy(auth)

    def revoke_authorization(self, authorization_id: str, *,
                             actor: Optional[str] = None) -> dict:
        with self.lock:
            auth = self._get("authorizations",
                             _require_id(authorization_id, "authorization_id"))
            auth["active"] = False
            auth["revoked_by"] = actor
            self._audit("authorization.revoke", actor or "owner",
                        authorization_id=authorization_id)
            self._persist()
            return copy.deepcopy(auth)

    @staticmethod
    def _authorization_allows(auth: dict, *, item_id: str, mode: str,
                               collector: Optional[str], site: str) -> Optional[str]:
        """返回 None 表示允许，否则返回拒绝原因 code。"""
        if not auth.get("active"):
            return "authorization_revoked"
        if item_id not in auth.get("item_ids", []):
            return "authorization_item_scope_denied"
        if mode not in auth.get("modes", []):
            return "authorization_mode_denied"
        if auth.get("delegate") and collector and collector != auth["delegate"]:
            return "delegate_identity_mismatch"
        if auth.get("pickup_point") and site != auth["pickup_point"]:
            return "authorization_pickup_point_denied"
        return None

    def _authorization_covers_claim(self, auth: dict, claim: dict, mode: str) -> None:
        item_id = claim.get("confirmed_item_id")
        if item_id and item_id not in auth.get("item_ids", []):
            raise ServiceError("authorization_item_scope_denied",
                               "授权未覆盖该申领确认的物品", 403)
        if mode not in auth.get("modes", []):
            raise ServiceError("authorization_mode_denied",
                               "授权不允许该取回方式", 403)

    # ------------------------------------------------------------ handover

    def site_confirmations(self, site: str) -> list[dict]:
        """拾获 / 交割点视图：只含交割所需确认信息，绝无 secret / evidence。"""
        with self.lock:
            site = _require_id(site, "site")
            rows = [c for c in self.state["confirmations"].values()
                    if c.get("pickup_point") == site]
            return [self.site_confirmation_view(c["code"]) for c in rows]

    def site_confirmation_view(self, code: str) -> dict:
        with self.lock:
            conf = self._get("confirmations", _require_id(code, "code"))
            item = self.state["items"].get(conf["item_id"], {})
            return {
                "code": conf["code"],
                "status": conf["status"],
                "pickup_point": conf["pickup_point"],
                "item_id": conf["item_id"],
                "tag": item.get("tag"),
                "public_description": item.get("public"),
                "currently_held_by": item.get("holder"),
                "ready_here_now": item.get("holder") == conf["pickup_point"],
                "owner": conf["owner"],
                "authorization_id": conf.get("authorization_id"),
                "used_by": conf.get("used_by"),
                # 明确不含 secret / evidence / 候选比较。
            }

    def collect_confirmation(self, code: str, *, site: str,
                             collector: Optional[str] = None,
                             authorization_id: Optional[str] = None,
                             actor: Optional[str] = None,
                             minute: Optional[int] = None) -> dict:
        """凭确认码在当前保管点交割。转运中 / 非当前保管方一律 409。"""
        with self.lock:
            conf = self._get("confirmations", _require_id(code, "code"))
            site = _require_id(site, "site")
            if conf["status"] != "ready":
                raise ServiceError("confirmation_not_usable",
                                   f"确认码状态为 {conf['status']}，不能交割", 409,
                                   {"status": conf["status"]})
            if conf["pickup_point"] != site:
                raise ServiceError("wrong_pickup_point",
                                   "确认码指定的交割点与请求点不一致", 403,
                                   {"confirmation_point": conf["pickup_point"],
                                    "request_site": site})
            item = self._get("items", conf["item_id"])
            # 核心 custody 不变量：东西不在这个点，谁来、授权怎么改都不能交割。
            if item["holder"] != site:
                raise ServiceError(
                    "item_not_at_pickup_point",
                    "物品当前不由该点保管（可能在班车 / 承运商 / 其他中心），不能交割",
                    409, {"item_id": item["id"], "request_site": site,
                          "current_holder": item["holder"],
                          "holder_kind": item.get("holder_kind")})

            claim = self._get("claims", conf["claim_id"])
            collector = collector or claim["actor"]
            if collector != claim["actor"]:
                auth_id = authorization_id or conf.get("authorization_id")
                if not auth_id:
                    raise ServiceError("authorization_required",
                                       "被托付人交割必须提供托付授权编号", 403)
                auth = self._get("authorizations",
                                 _require_id(auth_id, "authorization_id"))
                deny = self._authorization_allows(
                    auth, item_id=item["id"], mode=MODE_COUNTER,
                    collector=collector, site=site)
                if deny:
                    raise ServiceError(deny, "托付授权不满足交割条件", 403,
                                       {"authorization_id": auth_id})
                conf["authorization_id"] = auth_id

            conf["status"] = "used"
            conf["used_by"] = collector
            conf["used"] = self._stamp(minute)
            item["custody"].append({
                **self._stamp(minute), "kind": "handover",
                "from": site, "to": collector, "to_kind": KIND_OWNER,
                "source": "handover-confirmation", "code": code,
            })
            item["holder"] = collector
            item["holder_kind"] = KIND_OWNER
            claim["status"] = CLAIM_COMPLETED
            claim["completed"] = {**self._stamp(minute), "collected_by": collector,
                                  "code": code}
            self._audit("handover.collect", actor or site, code=code,
                        item_id=item["id"], collector=collector)
            self._persist()
            return {"confirmation": copy.deepcopy(conf),
                    "item": copy.deepcopy(item)}

    # --------------------------------------------------------------- shipments

    def _active_shipment_for_claim(self, claim_id: str) -> Optional[dict]:
        for shp in self.state["shipments"].values():
            if shp.get("claim_id") != claim_id:
                continue
            if shp.get("stage") in ("draft", "collect_requested", "active"):
                return shp
        return None

    def create_shipment(self, *, shipment_id: Optional[str] = None,
                        claim_id: Optional[str] = None, item_id: Optional[str] = None,
                        carrier: str = "courier-a",
                        destination: Optional[str] = None,
                        reference_prefix: Optional[str] = None,
                        actor: str = "shipper",
                        minute: Optional[int] = None) -> dict:
        """建立交寄单。必须有已批准申领 + courier 方式，且物品未被拦截闸门挡住。"""
        with self.lock:
            if claim_id:
                claim = self._get("claims", _require_id(claim_id, "claim_id"))
                item_id = item_id or claim.get("confirmed_item_id")
            else:
                claim = None
            if not item_id:
                raise ServiceError("invalid_field", "需要 item_id 或已批准的 claim_id", 400)
            item = self._get("items", _require_id(item_id, "item_id"))
            if claim is None:
                if not item.get("approved_claim_id"):
                    raise ServiceError("claim_not_approved",
                                       "物品尚无获准申领，不能寄给申请人", 409)
                claim = self.state["claims"][item["approved_claim_id"]]
            if claim.get("confirmed_item_id") != item_id:
                raise ServiceError("claim_item_mismatch", "申领确认的是另一件物品", 422)
            if claim["status"] not in (CLAIM_APPROVED, CLAIM_COMPLETED):
                raise ServiceError("claim_not_approved",
                                   "申领尚未批准，不能交寄", 409,
                                   {"status": claim["status"]})
            mode = (claim.get("fulfillment") or {}).get("mode")
            if mode != MODE_COURIER:
                raise ServiceError("not_courier_mode",
                                   "申领取回方式不是邮寄；请先切换为 courier", 409)
            if item.get("dispatch_blocked"):
                raise ServiceError(
                    "redispatch_blocked",
                    "错件拦截尚未取得真正的拦截 / 退回确认，物品不能重新变成可发出",
                    409, {"item_id": item_id,
                          "genuine_interception": item.get("genuine_interception", False),
                          "return_confirmed": item.get("return_confirmed", False)})
            existing = self._active_shipment_for_claim(claim["id"])
            if existing:
                raise ServiceError("shipment_already_active",
                                   "该申领已有进行中的交寄单，不能并行再寄", 409,
                                   {"shipment_id": existing["id"]})
            if shipment_id is None:
                shipment_id = self._next("parcel")
            _require_id(shipment_id, "shipment_id")
            if shipment_id in self.state["shipments"]:
                raise ServiceError("shipment_exists", "交寄单已存在", 409)
            destination = destination or (claim.get("fulfillment") or {}).get("destination")
            prefix = reference_prefix or f"ref-{shipment_id}"
            shipment = {
                "id": shipment_id,
                "parcel_id": shipment_id,
                "carrier": _require_id(carrier, "carrier"),
                "claim_id": claim["id"],
                "item_id": item_id,
                "actual_content_item_id": None,
                "linked_item_ids": [],
                "destination": destination,
                "stage": "draft",
                "transport_state": None,
                "facts": [],
                "collect_reference": f"{prefix}-collect",
                "stop_reference": f"{prefix}-stop",
                "stop": None,
                "wrong_item_reported": False,
                "pause_requested": False,
                "genuine_interception": False,
                "return_confirmed": False,
                "redispatch_allowed": False,
                "created": self._stamp(minute),
            }
            self.state["shipments"][shipment_id] = shipment
            item.setdefault("shipment_ids", []).append(shipment_id)
            # 全量回放时更正消息可能先于建单：把此前针对该件 / 标签的未关联更正
            # 自动挂到包裹上，保证“包裹实际内件”可追踪。
            for corr in list(self.state["corrections"].values()):
                if corr.get("shipment_id"):
                    continue
                involves = corr.get("original_bound_item_id") == item_id \
                    or corr.get("actual_item_id") == item_id \
                    or item_id in (corr.get("actual_item_ids") or [])
                tag = corr.get("tag")
                if not involves and tag and item.get("tag") == tag:
                    involves = True
                if involves and corr.get("type") == "tag_correction":
                    self.attach_correction_to_shipment(corr["id"], shipment_id)
            self._audit("shipment.create", actor, shipment_id=shipment_id,
                        item_id=item_id)
            self._persist()
            return copy.deepcopy(shipment)

    def attach_correction_to_shipment(self, correction_id: str,
                                      shipment_id: str) -> dict:
        """把已登记的标签 / 捡拾卡更正关联到具体包裹（双向可查）。"""
        with self.lock:
            corr = self._get("corrections",
                             _require_id(correction_id, "correction_id"))
            shp = self._get("shipments", _require_id(shipment_id, "shipment_id"))
            corr["shipment_id"] = shipment_id
            actual_id = corr.get("actual_item_id")
            if actual_id:
                shp["actual_content_item_id"] = actual_id
                if actual_id not in shp["linked_item_ids"]:
                    shp["linked_item_ids"].append(actual_id)
                actual = self.state["items"].get(actual_id)
                if actual and shipment_id not in actual["shipment_ids"]:
                    actual["shipment_ids"].append(shipment_id)
                if not any(f.get("kind") == "content_reconciled_by_late_card"
                           and f.get("correction_id") == corr["id"]
                           for f in shp["facts"]):
                    shp["facts"].append({
                        "kind": "content_reconciled_by_late_card",
                        "correction_id": corr["id"], "tag": corr.get("tag"),
                        "actual_content_item_id": actual_id})
            self._persist()
            return copy.deepcopy(corr)

    def get_shipment(self, shipment_id: str) -> dict:
        with self.lock:
            return copy.deepcopy(
                self._get("shipments", _require_id(shipment_id, "shipment_id")))

    def begin_carrier_action(self, shipment_id: str, operation: str) -> dict:
        """网络调用前在锁内确定幂等 reference；丢回复后可用同一 reference 重试。"""
        with self.lock:
            shp = self._get("shipments", _require_id(shipment_id, "shipment_id"))
            if operation == "collect-parcel":
                if shp["stage"] not in ("draft", "collect_requested"):
                    raise ServiceError("collect_not_allowed",
                                       f"交寄单状态 {shp['stage']} 不能揽收", 409)
                shp["stage"] = "collect_requested"
                self._persist()
                return {"reference": shp["collect_reference"],
                        "operation": "collect-parcel", "recipient": shp["carrier"]}
            if operation == "stop-parcel":
                if shp["stage"] not in ("collect_requested", "active"):
                    raise ServiceError("stop_not_allowed",
                                       "包裹尚未进入承运环节，无需拦截", 409,
                                       {"stage": shp["stage"]})
                shp["stage"] = "active"
                shp["pause_requested"] = True
                if not shp.get("stop"):
                    shp["stop"] = {"reference": shp["stop_reference"],
                                   "requested": True, "carrier_received": None,
                                   "intercepted": None}
                self._persist()
                return {"reference": shp["stop_reference"],
                        "operation": "stop-parcel", "recipient": shp["carrier"]}
            raise ServiceError("unknown_operation", f"未知承运操作 {operation}", 400)

    def apply_collect_receipt(self, shipment_id: str, receipt: dict, *,
                              reference: Optional[str] = None,
                              minute: Optional[int] = None) -> dict:
        with self.lock:
            shp = self._get("shipments", _require_id(shipment_id, "shipment_id"))
            ref = reference or shp["collect_reference"]
            # 同一 reference 的回执重放：幂等返回，不重复追加保管事件。
            if any(f.get("kind") == "collect_receipt"
                   and f.get("reference") == ref for f in shp["facts"]):
                return copy.deepcopy(shp)
            receipt = receipt if isinstance(receipt, dict) else {}
            shp["facts"].append({"kind": "collect_receipt", **self._stamp(minute),
                                 "reference": ref,
                                 "receipt": copy.deepcopy(receipt)})
            if receipt.get("picked") is False:
                shp["stage"] = "draft"
                self._persist()
                return copy.deepcopy(shp)
            holder = receipt.get("holder") or shp["carrier"]
            shp["stage"] = "active"
            if shp.get("transport_state") is None:
                shp["transport_state"] = "collected"
            item = self._get("items", shp["item_id"])
            item["custody"].append({
                **self._stamp(minute), "kind": "carrier_collect",
                "from": item["holder"], "to": holder, "to_kind": KIND_COURIER,
                "source": "carrier-receipt", "parcel": shp["id"],
            })
            item["holder"] = holder
            item["holder_kind"] = KIND_COURIER
            # 若迟补捡拾卡已指明该包裹实际内件是另一件，实物件保管链同步到承运商，
            # 但旧记录保留（追加 reconciliation，不覆盖）。
            actual_id = shp.get("actual_content_item_id")
            if actual_id and actual_id != item["id"]:
                actual = self.state["items"].get(actual_id)
                if actual:
                    actual["custody"].append({
                        **self._stamp(minute), "kind": "carrier_collect_actual_content",
                        "from": actual["holder"], "to": holder,
                        "to_kind": KIND_COURIER, "source": "carrier-receipt+pickup-card",
                        "parcel": shp["id"]})
                    actual["holder"] = holder
                    actual["holder_kind"] = KIND_COURIER
            self._audit("shipment.collected", "shipper", shipment_id=shipment_id,
                        holder=holder)
            self._persist()
            # 全量回放时，错件报告消息可能先于建单到达：揽收成功后按原时点补放。
            claim = self.state["claims"].get(shp.get("claim_id"))
            if claim and claim.get("pending_reports"):
                pending = list(claim["pending_reports"])
                claim["pending_reports"] = []
                for report in pending:
                    if report.get("reported") == "different_item":
                        self.report_wrong_item(
                            shipment_id, reporter=claim["actor"],
                            note=report.get("note", "失主报告 different_item"),
                            minute=report.get("minute"))
            return copy.deepcopy(shp)

    def report_wrong_item(self, shipment_id: str, *, reporter: str = "owner",
                          note: str = "", minute: Optional[int] = None) -> dict:
        """失主揽收后发现不是同一件：开争议、暂停运送、落下不可重发闸门。"""
        with self.lock:
            shp = self._get("shipments", _require_id(shipment_id, "shipment_id"))
            if shp["stage"] != "active":
                raise ServiceError(
                    "wrong_item_too_early",
                    "承运方尚未揽收；若尚未寄出可直接改回自取 / 更正物品", 409,
                    {"stage": shp["stage"], "transport_state": shp.get("transport_state")})
            shp["wrong_item_reported"] = True
            shp["pause_requested"] = True
            shp["facts"].append({"kind": "wrong_item_reported",
                                 **self._stamp(minute), "by": reporter, "note": note})
            item = self._get("items", shp["item_id"])
            item["dispatch_blocked"] = True
            item["dispatch_block_reason"] = \
                "wrong_item: 等待真正的拦截(intercepted=true)或退回(returned=true)确认"
            case = self._open_or_get_wrong_item_case(shp, reporter, note, minute)
            self._audit("shipment.wrong_item", reporter, shipment_id=shipment_id,
                        case_id=case["id"])
            self._persist()
            return {"shipment": copy.deepcopy(shp), "case": copy.deepcopy(case)}

    def _open_or_get_wrong_item_case(self, shp: dict, reporter: str, note: str,
                                     minute: Optional[int]) -> dict:
        for case_id in shp.get("case_ids", []):
            case = self.state["cases"].get(case_id)
            if case and case["type"] == "wrong_item" and case["status"] == "open":
                return case
        case_id = self._next("case")
        case = {
            "id": case_id, "type": "wrong_item", "status": "open",
            "shipment_id": shp["id"], "item_id": shp["item_id"],
            "claim_id": shp["claim_id"], "reporter": reporter,
            "notes": [{"text": note, "by": reporter, **self._stamp(minute)}] if note else [],
            "opened": self._stamp(minute),
            "responsible": shp["carrier"],
        }
        self.state["cases"][case_id] = case
        shp.setdefault("case_ids", []).append(case_id)
        claim = self.state["claims"].get(shp["claim_id"])
        if claim:
            claim.setdefault("case_ids", []).append(case_id)
        return case

    def apply_stop_receipt(self, shipment_id: str, receipt: dict, *,
                           reference: Optional[str] = None,
                           minute: Optional[int] = None) -> dict:
        """处理 stop-parcel 回执。

        {received:true, intercepted:false} 只证明拦截请求送达且未拦下，
        绝不能解除重发闸门；intercepted:true 才是真正拦截确认。
        """
        with self.lock:
            shp = self._get("shipments", _require_id(shipment_id, "shipment_id"))
            ref = reference or shp["stop_reference"]
            # 同一 stop reference 的回执重放幂等。
            if any(f.get("kind") == "stop_receipt"
                   and f.get("reference") == ref for f in shp["facts"]):
                return copy.deepcopy(shp)
            receipt = receipt if isinstance(receipt, dict) else {}
            shp["facts"].append({"kind": "stop_receipt", **self._stamp(minute),
                                 "reference": ref,
                                 "receipt": copy.deepcopy(receipt)})
            stop = shp.get("stop") or {"reference": shp["stop_reference"]}
            shp["stop"] = stop
            stop["carrier_received"] = bool(receipt.get("received"))
            stop["intercepted"] = receipt.get("intercepted")
            stop["at"] = self._stamp(minute)

            if receipt.get("intercepted") is True:
                shp["genuine_interception"] = True
                shp["transport_state"] = "intercepted"
                item = self._get("items", shp["item_id"])
                item["genuine_interception"] = True
                item["holder"] = receipt.get("holder") or shp["carrier"]
                item["holder_kind"] = KIND_COURIER
                item["custody"].append({
                    **self._stamp(minute), "kind": "intercepted",
                    "to": item["holder"], "source": "carrier-receipt",
                    "parcel": shp["id"]})
                self._release_dispatch_gate(
                    shp, item, basis="genuine_interception_receipt")
            else:
                # 未真正拦下：保留在此之前的在途 / 已到事实，状态不回退、不美化。
                shp["stop_not_intercepted"] = True
            self._audit("shipment.stop_receipt", "shipper",
                        shipment_id=shipment_id,
                        intercepted=receipt.get("intercepted"))
            self._persist()
            return copy.deepcopy(shp)

    def record_carrier_fact(self, shipment_id: str, kind: str, *,
                            minute: Optional[int] = None, by: str = "shipper",
                            **detail: Any) -> dict:
        """追加承运事实：in_transit / arrived / out_for_delivery / delivered /
        intercepted / returning / returned。事实只追加，不删除历史。"""
        allowed = {"in_transit", "arrived", "out_for_delivery", "delivered",
                   "intercepted", "returning", "returned", "location_update"}
        with self.lock:
            shp = self._get("shipments", _require_id(shipment_id, "shipment_id"))
            if kind not in allowed:
                raise ServiceError("invalid_fact_kind",
                                   f"kind 必须是 {sorted(allowed)}", 400)
            fact = {"kind": kind, **self._stamp(minute), "by": by, "detail": detail}
            shp["facts"].append(fact)

            item = self._get("items", shp["item_id"])
            if kind == "intercepted" or detail.get("intercepted") is True:
                shp["genuine_interception"] = True
                shp["transport_state"] = "intercepted"
                item["genuine_interception"] = True
                self._release_dispatch_gate(shp, item,
                                            basis="carrier_interception_fact")
            elif kind == "returned" or detail.get("returned") is True:
                shp["return_confirmed"] = True
                shp["transport_state"] = "returned"
                shp["stage"] = "returned"
                hub = detail.get("received_by") or detail.get("hub") or "hub-west"
                item["return_confirmed"] = True
                item["holder"] = hub
                item["holder_kind"] = infer_holder_kind(hub, KIND_HUB)
                item["custody"].append({
                    **self._stamp(minute), "kind": "returned",
                    "to": hub, "source": "carrier-return-confirmation",
                    "parcel": shp["id"]})
                self._release_dispatch_gate(shp, item,
                                            basis="carrier_return_fact")
                actual_id = shp.get("actual_content_item_id")
                if actual_id and actual_id != item["id"]:
                    actual = self.state["items"].get(actual_id)
                    if actual:
                        actual["return_confirmed"] = True
                        actual["holder"] = hub
                        actual["holder_kind"] = infer_holder_kind(hub, KIND_HUB)
                        actual["custody"].append({
                            **self._stamp(minute), "kind": "returned_actual_content",
                            "to": hub, "source": "carrier-return-confirmation",
                            "parcel": shp["id"]})
            elif kind == "delivered":
                shp["transport_state"] = "delivered"
                item["custody"].append({
                    **self._stamp(minute), "kind": "delivered_to_destination",
                    "to": detail.get("delivered_to") or shp.get("destination"),
                    "source": "carrier-fact", "parcel": shp["id"]})
            elif kind in ("in_transit", "arrived", "out_for_delivery"):
                shp["transport_state"] = kind
            self._audit("shipment.fact", by, shipment_id=shipment_id, kind=kind)
            self._persist()
            return copy.deepcopy(shp)

    @staticmethod
    def _release_dispatch_gate(shp: dict, item: dict, *, basis: str) -> None:
        """收到真正拦截 / 退回确认后，解除“不可重新发出”闸门。

        这是状态层的自动放行；若需要人工审计，仍可再调 allow_redispatch
        记录一次经办确认（幂等）。
        """
        shp["redispatch_allowed"] = True
        shp["gate_released_by"] = basis
        item["dispatch_blocked"] = False
        item["redispatch_allowed"] = True
        item["dispatch_block_reason"] = None

    def allow_redispatch(self, shipment_id: str, *, actor: str = "shipper",
                         note: str = "") -> dict:
        """经办确认重新可发出；必须已有真正拦截或退回确认（确认到达时闸门
        通常已自动解除，这里额外落一条审计确认，重复调用幂等）。"""
        with self.lock:
            shp = self._get("shipments", _require_id(shipment_id, "shipment_id"))
            if not (shp.get("genuine_interception") or shp.get("return_confirmed")):
                raise ServiceError(
                    "redispatch_blocked",
                    "在收到真正的拦截确认(intercepted=true)或退回确认(returned=true)前，"
                    "这件物品不能重新变成可发出", 409,
                    {"shipment_id": shipment_id,
                     "genuine_interception": shp.get("genuine_interception", False),
                     "return_confirmed": shp.get("return_confirmed", False),
                     "latest_transport_state": shp.get("transport_state"),
                     "stop": shp.get("stop")})
            item = self._get("items", shp["item_id"])
            self._release_dispatch_gate(shp, item, basis="operator_confirmation")
            shp["facts"].append({"kind": "redispatch_allowed", "by": actor, "note": note})
            self._audit("shipment.allow_redispatch", actor, shipment_id=shipment_id)
            self._persist()
            return copy.deepcopy(shp)

    # -------------------------------------------------------- corrections

    def record_tag_correction(self, tag: str, *, correction: str,
                              actual_item_id: Optional[str] = None,
                              source: str = "pickup-card",
                              detail: str = "",
                              shipment_id: Optional[str] = None,
                              operator: str = "duty",
                              minute: Optional[int] = None,
                              reconcile_content: bool = True) -> dict:
        """迟补捡拾卡：标签贴到了另一个包裹 / 实物是另一件。

        不改写 tag 事件历史，而是追加不可变 correction，并可把“该包裹实际内件”
        这一核对事实挂到 shipment 与 actual item 上，使各件去向可分别追踪。
        """
        with self.lock:
            _require_id(tag, "tag")
            if tag not in self.state["tags"]:
                self.state["tags"][tag] = {"tag": tag, "bound_item_id": None,
                                           "physical_item_id": actual_item_id,
                                           "corrections": [], "events": []}
            tag_row = self.state["tags"][tag]
            original_item_id = tag_row.get("bound_item_id")
            actual_exists = False
            if actual_item_id:
                _require_id(actual_item_id, "actual_item_id")
                actual_exists = actual_item_id in self.state["items"]
            corr_id = self._next("corr")
            corr = {
                "id": corr_id, "type": "tag_correction", "source": source,
                "tag": tag, "correction": correction, "detail": detail,
                "original_bound_item_id": original_item_id,
                "actual_item_id": actual_item_id,
                "actual_item_resolved": actual_exists,
                "shipment_id": shipment_id,
                "operator": operator, **self._stamp(minute),
            }
            self.state["corrections"][corr_id] = corr
            tag_row["corrections"].append(corr_id)
            if actual_item_id and actual_exists:
                # 注意：保留 bound_item_id 不动，physical_item_id 记录核对结果。
                tag_row["physical_item_id"] = actual_item_id
                actual = self.state["items"][actual_item_id]
                actual.setdefault("correction_ids", []).append(corr_id)
                actual.setdefault("lineage", []).append({
                    "correction_id": corr_id, "relation": "tag_actually_on_this_item",
                    "tag": tag, "minute": minute, "source": source})
            elif actual_item_id:
                corr["warning"] = "actual_item_not_registered_yet"
                tag_row["physical_item_id"] = actual_item_id
            if original_item_id and original_item_id in self.state["items"]:
                orig = self.state["items"][original_item_id]
                orig.setdefault("correction_ids", []).append(corr_id)
                orig.setdefault("lineage", []).append({
                    "correction_id": corr_id,
                    "relation": "tag_declared_for_this_record_but_disputed",
                    "tag": tag, "minute": minute, "source": source})
            if shipment_id and reconcile_content and actual_item_id:
                shp = self._get("shipments", shipment_id)
                shp["actual_content_item_id"] = actual_item_id
                if actual_item_id not in shp["linked_item_ids"]:
                    shp["linked_item_ids"].append(actual_item_id)
                shp["facts"].append({
                    "kind": "content_reconciled_by_late_card",
                    **self._stamp(minute), "correction_id": corr_id,
                    "tag": tag, "actual_content_item_id": actual_item_id,
                    "resolved": actual_exists})
                if actual_exists:
                    actual = self.state["items"][actual_item_id]
                    if shipment_id not in actual["shipment_ids"]:
                        actual["shipment_ids"].append(shipment_id)
                    # 依据捡拾卡这一权威来源，把实际物件的保管链补到承运商，
                    # 但旧的 hub-west 记录保留在 custody 中，不删除、不覆盖。
                    carrier = shp.get("carrier")
                    if carrier and actual["holder"] != shp.get("holder", carrier):
                        actual["custody"].append({
                            **self._stamp(minute),
                            "kind": "custody_reconciliation_from_card",
                            "from": actual["holder"],
                            "to": shp.get("holder") or carrier,
                            "to_kind": KIND_COURIER,
                            "source": source, "correction_id": corr_id,
                            "note": "迟补捡拾卡证明该件才是包裹实际内件"})
                        actual["holder"] = shp.get("holder") or carrier
                        actual["holder_kind"] = KIND_COURIER
            self._audit("correction.tag", operator, correction_id=corr_id, tag=tag,
                         actual_item_id=actual_item_id)
            self._persist()
            return copy.deepcopy(corr)

    def split_merged_record(self, item_id: str, *, actual_items: list[dict],
                            source: str = "pickup-card", reason: str = "",
                            operator: str = "duty",
                            minute: Optional[int] = None) -> dict:
        """证明两件被弄成同一件时的正式拆分。

        original 记录保留全部历史并标记 corrected_merged；actual_items 中
        可引用已存在的物品 id，或提供 public/secret/site 新建实物件。
        返回 {correction, items:[...]}，每件有独立去向链。
        """
        with self.lock:
            original = self._get("items", _require_id(item_id, "item_id"))
            if not isinstance(actual_items, list) or len(actual_items) < 2:
                raise ServiceError("invalid_field",
                                   "拆分至少需要两个实际物品（actual_items）", 400)
            corr_id = self._next("corr")
            resolved_ids = []
            created = []
            for spec in actual_items:
                if not isinstance(spec, dict):
                    raise ServiceError("invalid_field", "actual_items 元素必须是对象", 400)
                existing_id = spec.get("item_id") or spec.get("id")
                if existing_id:
                    iid = _require_id(existing_id, "actual_item")
                    self._get("items", iid)
                else:
                    new_item = self.register_item(
                        public=spec.get("public", original["public"]),
                        secret=spec.get("secret", f"待补辨识内容-{corr_id}"),
                        site=spec.get("site", original["registration_site"]),
                        tag=spec.get("tag"), batch_id=original.get("batch_id"),
                        actor=operator, minute=minute,
                        approx_location=spec.get("approx_location",
                                                 original.get("approx_location", "")))
                    iid = new_item["id"]
                    created.append(iid)
                if iid not in resolved_ids:
                    resolved_ids.append(iid)
                item = self.state["items"][iid]
                item.setdefault("lineage", []).append({
                    "correction_id": corr_id, "relation": "split_from_merged_record",
                    "merged_item_id": item_id, "minute": minute, "source": source})
                item.setdefault("correction_ids", []).append(corr_id)
                disp = spec.get("whereabouts") or spec.get("note")
                if disp:
                    item.setdefault("split_disposition", []).append(
                        {**self._stamp(minute), "note": disp, "source": source})
            corr = {
                "id": corr_id, "type": "split_merged_record", "source": source,
                "merged_item_id": item_id, "reason": reason,
                "actual_item_ids": resolved_ids, "created_item_ids": created,
                "operator": operator, **self._stamp(minute),
            }
            self.state["corrections"][corr_id] = corr
            original["record_status"] = "corrected_merged"
            original["split_into"] = resolved_ids
            original.setdefault("correction_ids", []).append(corr_id)
            original.setdefault("lineage", []).append({
                "correction_id": corr_id, "relation": "declared_merged_of_two",
                "actual_item_ids": resolved_ids, "minute": minute, "source": source})
            self._audit("correction.split", operator, correction_id=corr_id,
                        item_id=item_id, actual=resolved_ids)
            self._persist()
            return {"correction": copy.deepcopy(corr),
                    "items": [copy.deepcopy(self.state["items"][i]) for i in resolved_ids]}

    # ------------------------------------------------------------- queries

    def _shipments_for_item(self, item_id: str) -> list[dict]:
        out = []
        for shp in self.state["shipments"].values():
            if shp.get("item_id") == item_id \
                    or shp.get("actual_content_item_id") == item_id \
                    or item_id in shp.get("linked_item_ids", []):
                out.append(shp)
        return out

    def trace(self, *, tag: Optional[str] = None,
              item_id: Optional[str] = None) -> dict:
        """经办人全链路追踪：标签链 + 更正 / 拆分 + 每个实际件的去向。"""
        with self.lock:
            if not tag and not item_id:
                raise ServiceError("invalid_field", "需要 tag 或 item_id", 400)
            tag_rows = []
            related_ids: list[str] = []
            corrections = []
            if tag:
                _require_id(tag, "tag")
                tag_row = self.state["tags"].get(tag)
                if tag_row is None:
                    raise ServiceError("not_found", f"未知标签 {tag}", 404)
                tag_rows.append(copy.deepcopy(tag_row))
                for iid in (tag_row.get("bound_item_id"),
                            tag_row.get("physical_item_id")):
                    if iid and iid not in related_ids:
                        related_ids.append(iid)
                for cid in tag_row.get("corrections", []):
                    corr = self.state["corrections"][cid]
                    corrections.append(copy.deepcopy(corr))
                    for iid in (corr.get("original_bound_item_id"),
                                corr.get("actual_item_id"),
                                corr.get("merged_item_id")):
                        if iid and iid not in related_ids:
                            related_ids.append(iid)
                    for iid in corr.get("actual_item_ids", []):
                        if iid not in related_ids:
                            related_ids.append(iid)
            if item_id:
                item = self._get("items", _require_id(item_id, "item_id"))
                if item_id not in related_ids:
                    related_ids.append(item_id)
                for cid in item.get("correction_ids", []):
                    corr = self.state["corrections"][cid]
                    if corr not in corrections:
                        corrections.append(copy.deepcopy(corr))
                    for iid in corr.get("actual_item_ids", []):
                        if iid not in related_ids:
                            related_ids.append(iid)
                for iid in item.get("split_into", []):
                    if iid not in related_ids:
                        related_ids.append(iid)

            # 拆分兄弟 / lineage 扩散一层。
            for iid in list(related_ids):
                it = self.state["items"].get(iid)
                if not it:
                    continue
                for sibling in it.get("split_into", []):
                    if sibling not in related_ids:
                        related_ids.append(sibling)

            actual_items = []
            for iid in related_ids:
                it = self.state["items"].get(iid)
                if not it:
                    continue
                actual_items.append(self.whereabouts(iid))
            return {
                "query": {"tag": tag, "item_id": item_id},
                "tag_records": tag_rows,
                "corrections": corrections,
                "actual_item_count": len(actual_items),
                "actual_items": actual_items,
            }

    def whereabouts(self, item_id: str) -> dict:
        with self.lock:
            item = self._get("items", _require_id(item_id, "item_id"))
            shipments = self._shipments_for_item(item_id)
            return {
                "item_id": item_id,
                "public": item["public"],
                "secret": item["secret"],
                "record_status": item.get("record_status"),
                "current_holder": item.get("holder"),
                "holder_kind": item.get("holder_kind"),
                "custody_state": self._custody_state(item),
                "dispatch_blocked": item.get("dispatch_blocked", False),
                "custody_chain": copy.deepcopy(item["custody"]),
                "lineage": copy.deepcopy(item.get("lineage", [])),
                "split_into": list(item.get("split_into", [])),
                "shipments": [{
                    "id": s["id"], "carrier": s["carrier"], "stage": s["stage"],
                    "transport_state": s.get("transport_state"),
                    "destination": s.get("destination"),
                    "actual_content_item_id": s.get("actual_content_item_id"),
                    "wrong_item_reported": s.get("wrong_item_reported"),
                    "genuine_interception": s.get("genuine_interception"),
                    "return_confirmed": s.get("return_confirmed"),
                    "redispatch_allowed": s.get("redispatch_allowed"),
                    "facts": copy.deepcopy(s["facts"]),
                } for s in shipments],
                "claim_ids": list(item.get("claim_ids", [])),
                "approved_claim_id": item.get("approved_claim_id"),
                "correction_ids": list(item.get("correction_ids", [])),
            }

    def responsibility(self, item_id: str) -> dict:
        """值班视角：从一件争议物品查“目前谁负责”，并带出关联各件。"""
        with self.lock:
            item = self._get("items", _require_id(item_id, "item_id"))
            primary = self._responsible_party(item)
            open_cases = [copy.deepcopy(self.state["cases"][c])
                          for c in self.state["cases"]
                          if self.state["cases"][c].get("item_id") == item_id
                          and self.state["cases"][c].get("status") == "open"]
            related_ids = set()
            for cid in item.get("correction_ids", []):
                corr = self.state["corrections"][cid]
                for iid in (corr.get("actual_item_id"),
                            corr.get("original_bound_item_id"),
                            corr.get("merged_item_id")):
                    if iid and iid != item_id:
                        related_ids.add(iid)
                for iid in corr.get("actual_item_ids", []):
                    if iid != item_id:
                        related_ids.add(iid)
            for sid in item.get("split_into", []):
                related_ids.add(sid)
            for shp in self._shipments_for_item(item_id):
                if shp.get("actual_content_item_id") \
                        and shp["actual_content_item_id"] != item_id:
                    related_ids.add(shp["actual_content_item_id"])
                for iid in shp.get("linked_item_ids", []):
                    if iid != item_id:
                        related_ids.add(iid)
            related = []
            for rid in sorted(related_ids):
                rel = self.state["items"].get(rid)
                if rel:
                    related.append({"item_id": rid, "public": rel["public"],
                                   "responsible_now": self._responsible_party(rel)})
            return {
                "item_id": item_id,
                "public": item["public"],
                "record_status": item.get("record_status"),
                "responsible_now": primary,
                "open_cases": open_cases,
                "dispatch_blocked": item.get("dispatch_blocked", False),
                "related_items": related,
            }

    def _responsible_party(self, item: dict) -> dict:
        shipments = [s for s in self._shipments_for_item(item["id"])
                     if s.get("stage") == "active"
                     and s.get("transport_state") != "returned"]
        if shipments and item.get("holder_kind") == KIND_COURIER:
            shp = shipments[-1]
            last_fact = shp["facts"][-1] if shp["facts"] else None
            return {
                "party": item["holder"], "kind": KIND_COURIER,
                "basis": f"包裹 {shp['id']} 承运中，最新状态{shp.get('transport_state')}",
                "shipment_id": shp["id"],
                "transport_state": shp.get("transport_state"),
                "pause_requested": shp.get("pause_requested"),
                "last_fact": copy.deepcopy(last_fact),
            }
        last = item["custody"][-1] if item.get("custody") else None
        return {
            "party": item.get("holder"), "kind": item.get("holder_kind"),
            "basis": "最新保管链记录", "last_custody_event": copy.deepcopy(last),
        }

    # --------------------------------------------------------- owner receipt

    def lookup_receipt(self, code_or_claim: str) -> dict:
        """失主凭回执 / 申领编号查询：可取 / 待复核 / 托运去向。"""
        with self.lock:
            key = _require_id(code_or_claim, "receipt")
            claim = None
            if key in self.state["claims"]:
                claim = self.state["claims"][key]
            else:
                for c in self.state["claims"].values():
                    if c.get("receipt_code") == key:
                        claim = c
                        break
            if claim is None:
                raise ServiceError("receipt_not_found", "回执不存在", 404)
            return self.owner_receipt_view(claim["id"])

    def owner_receipt_view(self, claim_id: str) -> dict:
        with self.lock:
            claim = self._get("claims", _require_id(claim_id, "claim_id"))
            mode = (claim.get("fulfillment") or {}).get("mode", MODE_COUNTER)
            bucket, detail = self._bucket_for_claim(claim)
            item = None
            if claim.get("confirmed_item_id"):
                item = self.state["items"].get(claim["confirmed_item_id"])
            shipments = []
            if item:
                shipments = [s for s in self._shipments_for_item(item["id"])
                             if s.get("claim_id") == claim["id"]]
            payload = {
                "receipt_code": claim["receipt_code"],
                "claim_id": claim["id"],
                "actor": claim["actor"],
                "status": claim["status"],
                "bucket": bucket,
                "bucket_zh": BUCKET_LABELS_ZH.get(bucket, bucket),
                "mode": mode,
                "confirmed_item_id": claim.get("confirmed_item_id"),
                "public_description": item["public"] if item else None,
                "detail": detail,
                "questions": (claim.get("decision") or {}).get("questions")
                if claim["status"] == CLAIM_INFO_REQUESTED else None,
                "shipments": [{
                    "shipment_id": s["id"], "carrier": s["carrier"],
                    "destination": s.get("destination"),
                    "transport_state": s.get("transport_state"),
                    "stage": s.get("stage"),
                    "wrong_item_reported": s.get("wrong_item_reported"),
                    "pause_requested": s.get("pause_requested"),
                    "redispatch_allowed": s.get("redispatch_allowed"),
                    "facts": copy.deepcopy(s["facts"]),
                } for s in shipments],
                "timeline": self._owner_timeline(claim),
            }
            return payload

    @staticmethod
    def _shipping_substatus_zh(shp: Optional[dict]) -> str:
        if not shp:
            return "待交寄"
        if shp.get("return_confirmed") or shp.get("transport_state") == "returned":
            return "已退回"
        if shp.get("genuine_interception"):
            return "承运商已拦截"
        state = shp.get("transport_state")
        state_zh = {
            "collected": "承运商已揽收",
            "in_transit": "在途",
            "arrived": "已到达",
            "out_for_delivery": "派送中",
            "delivered": "已签收",
            "intercepted": "已拦截",
            "returning": "退回中",
        }.get(state, "待发运")
        if shp.get("wrong_item_reported"):
            stop = shp.get("stop") or {}
            if stop.get("intercepted") is False:
                return f"错件处理中：拦截未成功，包裹{state_zh}"
            if shp.get("pause_requested"):
                return f"错件处理中：已请承运商拦截（当前{state_zh}）"
            return f"错件处理中（当前{state_zh}）"
        return state_zh

    def _bucket_for_claim(self, claim: dict) -> tuple[str, dict]:
        status = claim["status"]
        item = self.state["items"].get(claim.get("confirmed_item_id") or "")

        # 邮寄通道优先展示托运去向。
        related_shipments = []
        if item:
            related_shipments = [s for s in self._shipments_for_item(item["id"])
                                 if s.get("claim_id") == claim["id"]]
        if (claim.get("fulfillment") or {}).get("mode") == MODE_COURIER \
                or related_shipments:
            if status == CLAIM_COMPLETED and not related_shipments:
                return "completed", {"text": "已办结"}
            latest = related_shipments[-1] if related_shipments else None
            sub_zh = self._shipping_substatus_zh(latest)
            return BUCKET_SHIPPING, {
                "text": "托运去向",
                "shipment_id": latest["id"] if latest else None,
                "carrier": latest["carrier"] if latest else None,
                "transport_state": latest.get("transport_state") if latest else None,
                "shipping_status_zh": sub_zh,
                "destination": latest.get("destination") if latest else None,
                "alert": "wrong_item_handling"
                if latest and latest.get("wrong_item_reported") else None,
            }

        if status == CLAIM_COMPLETED:
            return "completed", {"text": "已完成自取交割"}
        if status in (CLAIM_REJECTED, CLAIM_CANCELLED):
            return "closed", {"text": "申领已关闭",
                              "reason": (claim.get("decision") or {}).get("reason")}
        if status != CLAIM_APPROVED or not item:
            return BUCKET_REVIEW, {
                "text": "待复核 / 待补充",
                "claim_status": status,
                "questions": (claim.get("decision") or {}).get("questions"),
            }

        # 已批准 + 自取：必须真的在交割点且确认码有效才算“可取”。
        ready_conf = None
        for cid in claim.get("confirmation_ids", []):
            conf = self.state["confirmations"].get(cid)
            if conf and conf["status"] == "ready":
                ready_conf = conf
        if ready_conf and item["holder"] == ready_conf["pickup_point"]:
            return BUCKET_PICKUP, {
                "text": "可取", "pickup_point": ready_conf["pickup_point"],
                "confirmation_code": ready_conf["code"]}
        return "pickup_preparing", {
            "text": "已批准，物品尚未到达交割点",
            "pickup_point": ready_conf["pickup_point"] if ready_conf else
            (claim.get("fulfillment") or {}).get("at"),
            "current_holder": item["holder"] if item else None}

    @staticmethod
    def _owner_timeline(claim: dict) -> list[dict]:
        events = [{"at": claim.get("created"), "event": "claim_submitted"}]
        d = claim.get("decision")
        if d:
            events.append({"event": f"verifier_{d.get('result')}",
                           "verifier": d.get("verifier"),
                           "minute": d.get("minute"), "reason": d.get("reason"),
                           "questions": d.get("questions")})
        for s in claim.get("supplements", []):
            events.append({"event": "supplement", "minute": s.get("minute")})
        if claim.get("completed"):
            events.append({"event": "collected", **claim["completed"]})
        return events

    # ------------------------------------------------------------- listings

    def list_claims(self, *, status: Optional[str] = None,
                    item_id: Optional[str] = None) -> list[dict]:
        with self.lock:
            rows = list(self.state["claims"].values())
            if status:
                rows = [c for c in rows if c["status"] == status]
            if item_id:
                rows = [c for c in rows if item_id in c.get("candidates", [])
                        or c.get("confirmed_item_id") == item_id]
            return copy.deepcopy(rows)

    def list_cases(self, *, open_only: bool = False) -> list[dict]:
        with self.lock:
            rows = list(self.state["cases"].values())
            if open_only:
                rows = [c for c in rows if c.get("status") == "open"]
            return copy.deepcopy(rows)

    def list_corrections(self) -> list[dict]:
        with self.lock:
            return copy.deepcopy(list(self.state["corrections"].values()))
