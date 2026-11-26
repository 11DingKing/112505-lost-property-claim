"""合作方回执网关客户端（标准库 http.client）。

对应 fixture_gateway.py 的协议：
- POST /v1/receipts {reference, operation, recipient}
- GET  /v1/receipts/<reference>

关键容错：fixtures/receipts.json 中 collect-parcel/courier-a 被配置为
lost_reply —— 服务端先记录请求，再直接断开连接、不返回 HTTP 响应。
因此客户端遇到断连时，先用同一 reference GET 已记录回执；GET 不到再用
同一 reference 幂等重试 POST，绝不更换 reference（换编号会在编号被复用时
触发 409 reference_reused，也可能造成重复揽收）。
"""

from __future__ import annotations

import http.client
import json
import time
from typing import Any, Optional
from urllib.parse import urlsplit


class ReceiptError(RuntimeError):
    def __init__(self, message: str, *, status: Optional[int] = None,
                 payload: Any = None):
        super().__init__(message)
        self.status = status
        self.payload = payload


class ReceiptUncertain(ReceiptError):
    """多次恢复后仍无法确定合作方是否已记录 / 执行。"""


class ReceiptClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8765", *,
                 timeout: float = 3.0, retries: int = 2, backoff: float = 0.05):
        parts = urlsplit(base_url)
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or 80
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff

    def _connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def get_reference(self, reference: str) -> Optional[dict]:
        connection = self._connection()
        try:
            connection.request("GET", f"/v1/receipts/{reference}")
            response = connection.getresponse()
            body = response.read()
            if response.status == 404:
                return None
            if response.status != 200:
                raise ReceiptError(f"GET receipt 失败: {response.status}",
                                   status=response.status)
            payload = json.loads(body.decode("utf-8"))
            return payload.get("receipt")
        except (OSError, http.client.HTTPException) as exc:
            raise ReceiptError(f"查询回执时网络错误: {exc}") from exc
        finally:
            connection.close()

    def _post_once(self, reference: str, operation: str, recipient: str):
        connection = self._connection()
        try:
            body = json.dumps({"reference": reference, "operation": operation,
                               "recipient": recipient}, ensure_ascii=False).encode()
            connection.request(
                "POST", "/v1/receipts", body,
                {"Content-Type": "application/json; charset=utf-8",
                 "Content-Length": str(len(body))})
            response = connection.getresponse()
            data = response.read()
            try:
                payload = json.loads(data.decode("utf-8")) if data else {}
            except json.JSONDecodeError:
                payload = {"raw": data.decode("utf-8", "replace")}
            return response.status, payload
        finally:
            connection.close()

    def post_receipt(self, reference: str, operation: str, recipient: str) -> dict:
        """返回合作方 receipt dict；对 lost_reply / 断连做恢复。"""
        last_exc: Optional[BaseException] = None
        for attempt in range(self.retries + 1):
            try:
                status, payload = self._post_once(reference, operation, recipient)
            except (OSError, http.client.HTTPException) as exc:
                # RemoteDisconnected 通常是 lost_reply：服务端可能已记录。
                last_exc = exc
                receipt = self._safe_get(reference)
                if receipt is not None:
                    return receipt
                if attempt < self.retries:
                    time.sleep(self.backoff * (attempt + 1))
                    continue
                raise ReceiptUncertain(
                    "连接中断且查不到已记录回执，可凭同一 reference 再对账",
                ) from exc

            if status == 200 and isinstance(payload, dict) and "receipt" in payload:
                return payload["receipt"]
            if status == 409:
                raise ReceiptError("reference 被另一个操作复用", status=409,
                                   payload=payload)
            if status == 422:
                raise ReceiptError("合作方没有该 operation/recipient 的模拟样例",
                                   status=422, payload=payload)
            if 400 <= status < 500:
                raise ReceiptError(f"回执请求被拒绝: {status}", status=status,
                                   payload=payload)
            # 5xx 可重试，同时先查引用。
            receipt = self._safe_get(reference)
            if receipt is not None:
                return receipt
            last_exc = ReceiptError(f"合作方服务错误 {status}", status=status,
                                    payload=payload)
            if attempt < self.retries:
                time.sleep(self.backoff * (attempt + 1))

        # 最后兜底：也许 POST 实际成功且记录可读。
        receipt = self._safe_get(reference)
        if receipt is not None:
            return receipt
        raise ReceiptUncertain("回执调用失败且无法恢复") from last_exc

    def _safe_get(self, reference: str) -> Optional[dict]:
        try:
            return self.get_reference(reference)
        except ReceiptError:
            return None


class GatewayOrchestrator:
    """把 service 的幂等事务段与真实承运商调用编排起来（不把网络调用放进锁）。"""

    def __init__(self, service, client: ReceiptClient):
        self.service = service
        self.client = client

    def collect(self, shipment_id: str) -> dict:
        existing = self.service.get_shipment(shipment_id)
        if existing.get("stage") == "active" and any(
                f.get("kind") == "collect_receipt" for f in existing.get("facts", [])):
            return existing  # 已成功揽收，重复 POST /collect 幂等返回
        request = self.service.begin_carrier_action(shipment_id, "collect-parcel")
        receipt = self.client.post_receipt(**request)
        return self.service.apply_collect_receipt(
            shipment_id, receipt, reference=request["reference"])

    def request_stop(self, shipment_id: str) -> dict:
        existing = self.service.get_shipment(shipment_id)
        stop = existing.get("stop") or {}
        if stop.get("carrier_received") is not None and any(
                f.get("kind") == "stop_receipt" for f in existing.get("facts", [])):
            return existing  # 已拿到承运商对拦截请求的答复，幂等返回
        request = self.service.begin_carrier_action(shipment_id, "stop-parcel")
        receipt = self.client.post_receipt(**request)
        return self.service.apply_stop_receipt(
            shipment_id, receipt, reference=request["reference"])
