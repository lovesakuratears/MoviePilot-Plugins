"""
WorkBuddy 每日福利签到（国内版 / 国际版同构）。

- 国内版：https://www.workbuddy.cn/v2/billing/meter/daily-checkin
- 国际版：https://www.workbuddy.ai/v2/billing/meter/daily-checkin

已签到识别：HTTP 400 + code 10001，或消息含「已签到 / already」；
成功：code 0/200 并提取赠送额度；活动未开启单独分类。
收到 401 时可通过 on_unauthorized 强制续期令牌并重试一次。
"""

import time
from typing import Any, Dict, Optional

from . import protocol
from .variants import CHECKIN_PATH, CHECKIN_TIMEOUT_MS, variant_for_region

try:
    import httpx2 as _httpx
except ImportError:
    import httpx as _httpx  # type: ignore


class WorkBuddyCheckInService:
    """每日签到执行器。"""

    def __init__(self, http_client: Optional[Any] = None):
        self._client = http_client

    @staticmethod
    def _headers(credential: Any) -> Dict[str, str]:
        region = protocol.realm_of(credential)
        variant = variant_for_region(region)
        access_token = getattr(credential, "access_token", None) or getattr(credential, "accessToken", "")
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Origin": variant.checkin_base(),
            "Referer": f"{variant.checkin_base()}/profile/growth-center",
            "User-Agent": "CLI/2.63.2 CodeBuddy/2.63.2",
            "X-CodeBuddy-Request": "1",
            "Accept-Language": variant.accept_language(),
        }
        uid = getattr(credential, "uid", "") or ""
        headers.update(protocol.account_stable_headers(uid))
        if uid:
            headers["X-User-Id"] = uid
        enterprise_id = (
            getattr(credential, "enterprise_id", None)
            or getattr(credential, "enterpriseId", None) or ""
        )
        if region == "global":
            headers["X-Domain"] = "www.workbuddy.ai"
            headers["X-No-Enterprise-Id"] = "1"
        else:
            if enterprise_id:
                headers["X-Enterprise-Id"] = enterprise_id
                headers["X-Tenant-Id"] = enterprise_id
            else:
                headers["X-No-Enterprise-Id"] = "1"
            domain = getattr(credential, "domain", "") or ""
            if domain:
                headers["X-Domain"] = domain
        return headers

    async def _send_once(self, credential: Any) -> Dict[str, Any]:
        """发送一次签到请求；返回 {status, text, error}。"""
        region = protocol.realm_of(credential)
        variant = variant_for_region(region)
        url = f"{variant.checkin_base()}{CHECKIN_PATH}"
        headers = self._headers(credential)
        try:
            if self._client is not None:
                request = self._client.build_request(
                    "POST", url, headers=headers, content="{}",
                    timeout=CHECKIN_TIMEOUT_MS / 1000,
                )
                response = await self._client.send(request)
                body_text = response.text or ""
                try:
                    await response.aclose()
                except Exception:  # noqa: BLE001
                    pass
                return {"status": response.status_code, "text": body_text, "error": None}
            async with _httpx.AsyncClient(timeout=CHECKIN_TIMEOUT_MS / 1000) as client:
                response = await client.post(url, headers=headers, content="{}")
                return {"status": response.status_code, "text": response.text or "", "error": None}
        except Exception as error:  # noqa: BLE001
            return {"status": 0, "text": "", "error": error}

    async def check_in(self, credential: Any, on_unauthorized=None) -> Dict[str, Any]:
        """
        执行一次签到，返回
        {date, timestamp, status, amount?, message}。
        status ∈ claimed / already-claimed / no-campaign / error。
        """
        now_ms = time.time() * 1000
        today = protocol.utc8_date_string(now_ms)
        current = credential
        if not (getattr(current, "access_token", None) or getattr(current, "accessToken", "")):
            return {"date": today, "timestamp": now_ms, "status": "error",
                    "message": "No access token available", "amount": None}

        for attempt in (0, 1):
            outcome = await self._send_once(current)
            if outcome["error"] is not None:
                return {"date": today, "timestamp": now_ms, "status": "error",
                        "message": str(outcome["error"]), "amount": None}
            status = int(outcome["status"] or 0)
            body_text = outcome["text"] or ""
            if status == 401 and attempt == 0 and on_unauthorized is not None:
                previous_token = getattr(current, "access_token", "") or ""
                try:
                    current = await on_unauthorized(current)
                except Exception as error:  # noqa: BLE001 - 续期/吊销错误直接给用户
                    return {"date": today, "timestamp": now_ms, "status": "error",
                            "message": str(error), "amount": None}
                if (getattr(current, "access_token", "") or "") == previous_token:
                    return {"date": today, "timestamp": now_ms, "status": "error",
                            "message": "WorkBuddy 上游 401 且未能取得新令牌，请重新登录", "amount": None}
                continue
            result = self._classify(status, body_text, today, now_ms)
            if status == 401 and result.get("status") == "error":
                result["message"] = f"{result['message']}；请重新登录 WorkBuddy"
            return result
        return {"date": today, "timestamp": now_ms, "status": "error",
                "message": "WorkBuddy 登录会话已失效，请重新登录", "amount": None}

    @staticmethod
    def _classify(status: int, body_text: str, today: str, now_ms: float) -> Dict[str, Any]:
        result = protocol.classify_checkin_response(status, body_text)
        return {
            "date": today,
            "timestamp": now_ms,
            "status": result["status"],
            "message": result["message"],
            "amount": result["amount"],
        }
