"""JSON/HTTP 后端（仅标准库）。

启动：
    python3 app.py --port 8000 [--state-file state.json]
                   [--gateway http://127.0.0.1:8765] [--seed-fixtures]

所有业务规则都在 LostFoundService 中；本模块只做路由、JSON 编解码、
角色上下文与承运商编排注入。路由同时支持 /api 前缀与无前缀两种形式。
"""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

from .receipts import GatewayOrchestrator, ReceiptClient
from .service import ServiceError, LostFoundService

MAX_BODY = 1_048_576
STAFF_ROLES = {"verifier", "duty", "admin"}
SECRET_ROLES = STAFF_ROLES | {"shipper"}


class BackendServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port: int = 0, *, host: str = "127.0.0.1",
                 service: Optional[LostFoundService] = None,
                 gateway_url: Optional[str] = None,
                 orchestrator: Optional[GatewayOrchestrator] = None):
        self.service = service or LostFoundService()
        if orchestrator is not None:
            self.orchestrator = orchestrator
        elif gateway_url:
            self.orchestrator = GatewayOrchestrator(self.service, ReceiptClient(gateway_url))
        else:
            self.orchestrator = None
        super().__init__((host, port), BackendHandler)


def create_server(port: int = 0, **kwargs: Any) -> BackendServer:
    return BackendServer(port, **kwargs)


# ---------------------------------------------------------------------------
# 路由表
# ---------------------------------------------------------------------------

ROUTES: list[tuple[str, "re.Pattern[str]", str]] = []


def route(method: str, pattern: str) -> Callable:
    regex = re.compile("^" + pattern + "$")

    def register(fn: Callable) -> Callable:
        ROUTES.append((method, regex, fn.__name__))
        return fn

    return register


class BackendHandler(BaseHTTPRequestHandler):
    server: BackendServer

    # ------------------------------------------------------------ plumbing

    def log_message(self, fmt: str, *args: Any) -> None:  # 静默常规访问日志
        return

    def _send(self, status: int, payload: Any, headers: Optional[dict] = None) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Actor-Id, X-Role")
        self.send_header("Access-Control-Allow-Methods",
                         "GET, POST, PATCH, OPTIONS")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _ok(self, payload: Any, status: int = 200) -> None:
        self._send(status, payload)

    def _read_json(self) -> dict:
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ServiceError("invalid_request", "Content-Length 非法", 400)
        if size <= 0:
            return {}
        if size > MAX_BODY:
            raise ServiceError("body_too_large", "请求体过大", 413)
        raw = self.rfile.read(size)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceError("invalid_json", f"JSON 解析失败: {exc}", 400)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ServiceError("invalid_request", "请求体必须是 JSON 对象", 400)
        return data

    def _context(self, query: dict, body: dict) -> dict:
        actor = (self.headers.get("X-Actor-Id")
                 or query.get("actor", [None])[0]
                 or body.get("actor") or body.get("by"))
        role = (self.headers.get("X-Role")
                or query.get("as", [None])[0]
                or body.get("role"))
        return {"actor": actor or "anonymous", "role": role}

    def _require_secret_role(self, ctx: dict) -> None:
        """显式以 site/owner 身份访问核验内容时拒绝；未声明身份时按演练模式放行。"""
        role = ctx.get("role")
        if role and role not in SECRET_ROLES:
            raise ServiceError("forbidden_role",
                               f"角色 {role} 不能查看内部辨识 / 比较证据", 403)

    def do_OPTIONS(self) -> None:  # 便于浏览器 / 探针
        self._send(204, {})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def _dispatch(self, method: str) -> None:
        parts = urlsplit(self.path)
        path = parts.path
        # 同时兼容 /api、联调资料使用的 /v1 前缀以及无前缀路径。
        prefix_match = re.match(r"^/(?:api|v1)(?=/|$)", path)
        if prefix_match:
            path = path[prefix_match.end():] or "/"
        query = parse_qs(parts.query)
        try:
            body = self._read_json() if method in ("POST", "PATCH") else {}
            if path == "/healthz":
                self._ok({"ok": True, "service": "laigu-lostfound"})
                return
            if path == "/" and method == "GET":
                self._ok(self.endpoint_directory())
                return
            for mth, regex, fn_name in ROUTES:
                if mth != method:
                    continue
                match = regex.match(path)
                if not match:
                    continue
                kwargs = match.groupdict()
                ctx = self._context(query, body)
                result = getattr(self, fn_name)(query=query, body=body, ctx=ctx, **kwargs)
                if result is None:
                    result = {"ok": True}
                self._ok(result)
                return
            raise ServiceError("not_found", f"没有该接口: {method} {parts.path}", 404,
                               {"hint": "GET /api 查看接口目录"})
        except ServiceError as exc:
            self._send(exc.status, exc.to_payload())
        except Exception as exc:  # noqa: BLE001 - 后端不能因单请求崩线程
            self._send(500, {"error": "internal_error", "message": str(exc)})

    # ---------------------------------------------------------- directory

    @staticmethod
    def endpoint_directory() -> dict:
        return {
            "service": "laigu-lostfound",
            "docs": "README.md",
            "endpoints": [
                "GET  /healthz",
                "GET  /api/batches", "POST /api/batches",
                "GET  /api/items", "POST /api/items", "GET /api/items/{id}",
                "GET  /api/match?q=&location=",
                "POST /api/items/{id}/move", "POST /api/tags/{tag}/move",
                "GET  /api/items/{id}/responsibility",
                "GET  /api/items/{id}/whereabouts", "GET /api/items/{id}/trace",
                "POST /api/items/{id}/split",
                "POST /api/claims", "GET /api/claims", "GET /api/claims/{id}",
                "GET  /api/claims/{id}/comparison",
                "GET  /api/claims/{id}/receipt",
                "GET  /api/verification/board?item_id=...",
                "POST /api/claims/{id}/approve",
                "POST /api/claims/{id}/request-info",
                "POST /api/claims/{id}/conflict",
                "POST /api/claims/{id}/reject",
                "POST /api/claims/{id}/supplement",
                "POST /api/claims/{id}/fulfillment",
                "POST /api/authorizations", "GET /api/authorizations/{id}",
                "POST /api/authorizations/{id}/revoke",
                "GET  /api/sites/{site}/confirmations",
                "GET  /api/handovers/{code}",
                "POST /api/handovers/{code}/collect",
                "POST /api/shipments", "GET /api/shipments/{id}",
                "POST /api/shipments/{id}/collect",
                "POST /api/shipments/{id}/stop",
                "POST /api/shipments/{id}/wrong-item",
                "POST /api/shipments/{id}/facts",
                "POST /api/shipments/{id}/allow-redispatch",
                "POST /api/corrections/tag",
                "GET  /api/trace?tag=...&item_id=...",
                "GET  /api/duty/cases",
                "GET  /api/duty/items/{id}/responsibility",
                "GET  /api/receipts/{code}",
                "POST /api/admin/seed-fixtures", "POST /api/admin/replay",
                "POST /api/admin/reset", "GET /api/admin/state",
            ],
        }

    def _s(self) -> LostFoundService:
        return self.server.service

    def _actor(self, ctx: dict, body: dict, default: str) -> str:
        return body.get("verifier") or body.get("operator") or body.get("actor") \
            or ctx.get("actor") or default

    # ------------------------------------------------------------ batches

    @route("GET", r"/batches")
    def list_batches(self, query, body, ctx):
        return {"batches": self._s().list_batches()}

    @route("POST", r"/batches")
    def create_batch(self, query, body, ctx):
        return self._s().create_batch(
            body.get("id") or body.get("batch_id"), name=body.get("name", ""),
            activity=body.get("activity", ""), actor=ctx["actor"])

    # -------------------------------------------------------------- items

    @route("GET", r"/items")
    def list_items(self, query, body, ctx):
        batch_id = query.get("batch_id", [None])[0]
        return {"items": self._s().list_items(batch_id=batch_id)}

    @route("GET", r"/match")
    def match_items(self, query, body, ctx):
        return {"items": self._s().search_public_items(
            query=query.get("q", [""])[0],
            location=query.get("location", [""])[0],
            batch_id=query.get("batch_id", [None])[0])}

    @route("GET", r"/verification/board")
    def verification_board(self, query, body, ctx):
        self._require_secret_role(ctx)
        ids = None
        if query.get("claim_ids"):
            ids = [x for x in query["claim_ids"][0].split(",") if x]
        return self._s().verification_board(
            item_id=query.get("item_id", [None])[0], claim_ids=ids)

    @route("POST", r"/items")
    def register_item(self, query, body, ctx):
        return self._s().register_item(
            item_id=body.get("id") or body.get("item_id"),
            public=body.get("public", ""), secret=body.get("secret", ""),
            site=body.get("site") or body.get("holder", ""),
            tag=body.get("tag"), batch_id=body.get("batch_id"),
            approx_location=body.get("approx_location", ""),
            actor=self._actor(ctx, body, "site"), minute=body.get("minute"))

    @route("GET", r"/items/(?P<item_id>[^/]+)")
    def get_item(self, query, body, ctx, item_id):
        internal = query.get("view", [""])[0] == "internal" \
            or query.get("internal", ["0"])[0] in ("1", "true", "yes") \
            or (ctx.get("role") in SECRET_ROLES)
        if internal:
            self._require_secret_role(ctx)
            return self._s().get_item(item_id, internal=True)
        view = self._s().get_item(item_id, internal=False)
        view["internal"] = None
        view["internal_hint"] = "核验角色(X-Role: verifier)或 ?view=internal 可查看内部辨识内容"
        return view

    @route("POST", r"/items/(?P<item_id>[^/]+)/move")
    def move_item(self, query, body, ctx, item_id):
        return self._s().move_item(
            item_id, body.get("to"), from_holder=body.get("from"),
            to_kind=body.get("to_kind"), source=body.get("source", "custody"),
            actor=self._actor(ctx, body, "custody"), minute=body.get("minute"),
            note=body.get("note", ""), tag=body.get("tag"))

    @route("POST", r"/tags/(?P<tag>[^/]+)/move")
    def tag_move(self, query, body, ctx, tag):
        return self._s().record_tag_movement(
            tag, body.get("to"), from_holder=body.get("from"),
            minute=body.get("minute"), source=body.get("source", "custody"),
            actor=self._actor(ctx, body, "custody"))

    # ------------------------------------------------------------- claims

    @route("GET", r"/claims")
    def list_claims(self, query, body, ctx):
        self._require_secret_role(ctx)
        status = query.get("status", [None])[0]
        item_id = query.get("item_id", [None])[0]
        return {"claims": self._s().list_claims(status=status, item_id=item_id)}

    @route("POST", r"/claims")
    def create_claim(self, query, body, ctx):
        return self._s().create_claim(
            claim_id=body.get("id") or body.get("claim_id"),
            actor=body.get("actor") or ctx["actor"],
            candidates=body.get("candidates", []),
            evidence=body.get("evidence", ""),
            approx_location=body.get("approx_location", ""),
            receipt=body.get("receipt"), minute=body.get("minute"),
            fulfillment=body.get("fulfillment"))

    @route("GET", r"/claims/(?P<claim_id>[^/]+)/comparison")
    def comparison(self, query, body, ctx, claim_id):
        self._require_secret_role(ctx)
        return self._s().compare_candidates(claim_id)

    @route("POST", r"/claims/(?P<claim_id>[^/]+)/approve")
    def approve(self, query, body, ctx, claim_id):
        self._require_secret_role(ctx)
        return self._s().approve_claim(
            claim_id, item_id=body.get("item_id"),
            verifier=self._actor(ctx, body, "verifier"),
            reason=body.get("reason", ""), minute=body.get("minute"),
            pickup_point=body.get("pickup_point"))

    @route("POST", r"/claims/(?P<claim_id>[^/]+)/request-info")
    def request_info(self, query, body, ctx, claim_id):
        self._require_secret_role(ctx)
        return self._s().request_info(
            claim_id, questions=body.get("questions", ""),
            verifier=self._actor(ctx, body, "verifier"), minute=body.get("minute"))

    @route("POST", r"/claims/(?P<claim_id>[^/]+)/conflict")
    def conflict(self, query, body, ctx, claim_id):
        self._require_secret_role(ctx)
        return self._s().flag_conflict_review(
            claim_id, reason=body.get("reason", ""),
            verifier=self._actor(ctx, body, "verifier"),
            conflicting_claim_id=body.get("conflicting_claim_id"),
            minute=body.get("minute"))

    @route("POST", r"/claims/(?P<claim_id>[^/]+)/reject")
    def reject(self, query, body, ctx, claim_id):
        self._require_secret_role(ctx)
        return self._s().reject_claim(
            claim_id, reason=body.get("reason", ""),
            verifier=self._actor(ctx, body, "verifier"), minute=body.get("minute"))

    @route("POST", r"/claims/(?P<claim_id>[^/]+)/supplement")
    def supplement(self, query, body, ctx, claim_id):
        return self._s().add_supplement(
            claim_id, text=body.get("text", ""),
            actor=body.get("actor") or ctx["actor"], minute=body.get("minute"))

    @route("POST", r"/claims/(?P<claim_id>[^/]+)/fulfillment")
    def fulfillment(self, query, body, ctx, claim_id):
        return self._s().set_fulfillment(
            claim_id, body.get("mode", "counter"), at=body.get("at"),
            address=body.get("address"), destination=body.get("destination"),
            authorization_id=body.get("authorization_id"),
            actor=body.get("actor") or ctx["actor"], minute=body.get("minute"))

    @route("GET", r"/claims/(?P<claim_id>[^/]+)")
    def get_claim(self, query, body, ctx, claim_id):
        self._require_secret_role(ctx)
        return self._s()._get("claims", claim_id)

    # ----------------------------------------------------- authorizations

    @route("POST", r"/authorizations")
    def create_authorization(self, query, body, ctx):
        return self._s().create_authorization(
            authorization_id=body.get("id") or body.get("authorization_id"),
            grantor=body.get("grantor"), claim_id=body.get("claim_id"),
            delegate=body.get("delegate"), delegate_name=body.get("delegate_name", ""),
            item_ids=body.get("item_ids", []), modes=body.get("modes", []),
            pickup_point=body.get("pickup_point"),
            reference_only=bool(body.get("reference_only", False)),
            actor=ctx["actor"])

    @route("GET", r"/authorizations/(?P<auth_id>[^/]+)")
    def get_authorization(self, query, body, ctx, auth_id):
        return self._s()._get("authorizations", auth_id)

    @route("POST", r"/authorizations/(?P<auth_id>[^/]+)/revoke")
    def revoke_authorization(self, query, body, ctx, auth_id):
        return self._s().revoke_authorization(auth_id, actor=ctx["actor"])

    # ---------------------------------------------------------- handovers

    @route("GET", r"/sites/(?P<site>[^/]+)/confirmations")
    def site_confirmations(self, query, body, ctx, site):
        return {"site": site, "confirmations": self._s().site_confirmations(site)}

    @route("GET", r"/handovers/(?P<code>[^/]+)")
    def get_handover(self, query, body, ctx, code):
        return self._s().site_confirmation_view(code)

    @route("POST", r"/handovers/(?P<code>[^/]+)/collect")
    def collect(self, query, body, ctx, code):
        return self._s().collect_confirmation(
            code, site=body.get("site") or ctx.get("actor"),
            collector=body.get("collector"),
            authorization_id=body.get("authorization_id"),
            actor=ctx["actor"], minute=body.get("minute"))

    # ---------------------------------------------------------- shipments

    @route("POST", r"/shipments")
    def create_shipment(self, query, body, ctx):
        return self._s().create_shipment(
            shipment_id=body.get("id") or body.get("shipment_id") or body.get("parcel"),
            claim_id=body.get("claim_id"), item_id=body.get("item_id"),
            carrier=body.get("carrier", "courier-a"),
            destination=body.get("destination"),
            reference_prefix=body.get("reference_prefix"),
            actor=self._actor(ctx, body, "shipper"), minute=body.get("minute"))

    @route("GET", r"/shipments/(?P<shipment_id>[^/]+)")
    def get_shipment(self, query, body, ctx, shipment_id):
        return self._s()._get("shipments", shipment_id)

    def _carrier_call(self, shipment_id, action: str, body: dict):
        # 测试 / 无网关时可直接贴回执：{"receipt": {...}}
        if isinstance(body.get("receipt"), dict):
            if action == "collect":
                return self._s().apply_collect_receipt(shipment_id, body["receipt"])
            return self._s().apply_stop_receipt(shipment_id, body["receipt"])
        orch = self.server.orchestrator
        if orch is None:
            raise ServiceError(
                "gateway_not_configured",
                "未配置承运回执网关；可用 --gateway 指定，或在 body 中直接给 receipt",
                503)
        if action == "collect":
            return orch.collect(shipment_id)
        return orch.request_stop(shipment_id)

    @route("POST", r"/shipments/(?P<shipment_id>[^/]+)/collect")
    def collect_shipment(self, query, body, ctx, shipment_id):
        return self._carrier_call(shipment_id, "collect", body)

    @route("POST", r"/shipments/(?P<shipment_id>[^/]+)/stop")
    def stop_shipment(self, query, body, ctx, shipment_id):
        return self._carrier_call(shipment_id, "stop", body)

    @route("POST", r"/shipments/(?P<shipment_id>[^/]+)/wrong-item")
    def wrong_item(self, query, body, ctx, shipment_id):
        return self._s().report_wrong_item(
            shipment_id, reporter=body.get("reporter") or ctx["actor"],
            note=body.get("note", ""), minute=body.get("minute"))

    @route("POST", r"/shipments/(?P<shipment_id>[^/]+)/facts")
    def carrier_fact(self, query, body, ctx, shipment_id):
        fact_body = {k: v for k, v in body.items()
                     if k not in ("kind", "minute", "by", "actor", "role")}
        return self._s().record_carrier_fact(
            shipment_id, body.get("kind", "location_update"),
            minute=body.get("minute"), by=self._actor(ctx, body, "shipper"),
            **fact_body)

    @route("POST", r"/shipments/(?P<shipment_id>[^/]+)/allow-redispatch")
    def allow_redispatch(self, query, body, ctx, shipment_id):
        return self._s().allow_redispatch(
            shipment_id, actor=self._actor(ctx, body, "shipper"),
            note=body.get("note", ""))

    # -------------------------------------------------------- corrections

    @route("POST", r"/corrections/tag")
    def tag_correction(self, query, body, ctx):
        return self._s().record_tag_correction(
            body["tag"], correction=body.get("correction", "correction"),
            actual_item_id=body.get("actual_item_id") or body.get("actual_item"),
            source=body.get("source", "pickup-card"),
            detail=body.get("detail", ""),
            shipment_id=body.get("shipment_id"),
            operator=self._actor(ctx, body, "duty"), minute=body.get("minute"),
            reconcile_content=bool(body.get("reconcile_content", True)))

    @route("POST", r"/items/(?P<item_id>[^/]+)/split")
    def split(self, query, body, ctx, item_id):
        return self._s().split_merged_record(
            item_id, actual_items=body.get("actual_items", []),
            source=body.get("source", "pickup-card"), reason=body.get("reason", ""),
            operator=self._actor(ctx, body, "duty"), minute=body.get("minute"))

    # ------------------------------------------------------------- queries

    @route("GET", r"/trace")
    def trace(self, query, body, ctx):
        self._require_secret_role(ctx)
        return self._s().trace(tag=query.get("tag", [None])[0],
                               item_id=query.get("item_id", [None])[0])

    @route("GET", r"/duty/items/(?P<item_id>[^/]+)/responsibility")
    def responsibility(self, query, body, ctx, item_id):
        return self._s().responsibility(item_id)

    # 直觉路径别名
    @route("GET", r"/items/(?P<item_id>[^/]+)/responsibility")
    def responsibility_alias(self, query, body, ctx, item_id):
        return self._s().responsibility(item_id)

    @route("GET", r"/items/(?P<item_id>[^/]+)/whereabouts")
    def whereabouts_alias(self, query, body, ctx, item_id):
        self._require_secret_role(ctx)
        return self._s().whereabouts(item_id)

    @route("GET", r"/items/(?P<item_id>[^/]+)/trace")
    def trace_item_alias(self, query, body, ctx, item_id):
        self._require_secret_role(ctx)
        return self._s().trace(item_id=item_id)

    @route("GET", r"/claims/(?P<claim_id>[^/]+)/receipt")
    def claim_receipt_alias(self, query, body, ctx, claim_id):
        return self._s().owner_receipt_view(claim_id)

    @route("GET", r"/duty/cases")
    def duty_cases(self, query, body, ctx):
        return {"cases": self._s().list_cases(
            open_only=query.get("open", ["0"])[0] in ("1", "true"))}

    @route("GET", r"/receipts/(?P<code>[^/]+)")
    def owner_receipt(self, query, body, ctx, code):
        return self._s().lookup_receipt(code)

    # --------------------------------------------------------------- admin

    @route("GET", r"/registers")
    def registers(self, query, body, ctx):
        from .replay import load_bundle
        try:
            registers, _ = load_bundle(query.get("fixtures", [None])[0])
        except Exception as exc:  # noqa: BLE001
            raise ServiceError("fixtures_unavailable", str(exc), 404)
        return registers

    @route("POST", r"/admin/seed-fixtures")
    def seed_fixtures(self, query, body, ctx):
        from .replay import load_bundle, seed_registers
        folder = body.get("fixtures")
        registers, _ = load_bundle(folder) if folder else load_bundle()
        return seed_registers(self._s(), registers)

    @route("POST", r"/admin/reset")
    def admin_reset(self, query, body, ctx):
        return self._s().reset()

    @route("GET", r"/admin/state")
    def admin_state(self, query, body, ctx):
        self._require_secret_role(ctx)
        return self._s().snapshot()

    @route("POST", r"/admin/replay")
    def replay_fixtures(self, query, body, ctx):
        from .replay import seed_and_replay
        folder = body.get("fixtures")
        return seed_and_replay(self._s(), folder) if folder \
            else seed_and_replay(self._s())


def run(port: int = 8000, **kwargs: Any) -> None:
    server = create_server(port, **kwargs)
    print(f"来古失物认领后端 http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
