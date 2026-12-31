from __future__ import annotations

import json
from typing import Any, Optional
from urllib.parse import urlencode, urlparse

import urllib3

from hotel_core.config import HotelMode, Settings
from hotel_core.rate_limiter import MonotonicRateLimiter


class UpstreamError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retry_after: Optional[float] = None,
        uncertain_write: bool = False,
        response_body: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.uncertain_write = uncertain_write
        self.response_body = response_body


def _parse_retry_after(headers: Any) -> Optional[float]:
    raw = headers.get("Retry-After") if headers else None
    if not raw:
        return None
    try:
        val = float(raw)
        return max(0.0, val)
    except ValueError:
        return 2.0


class UpstreamClient:
    """Rate-limited HTTP client for the Hotel API and local simulator."""

    def __init__(
        self,
        settings: Settings,
        rate_limiter: Optional[MonotonicRateLimiter] = None,
        timeout_connect: float = 5.0,
        timeout_read: float = 10.0,
    ) -> None:
        self.settings = settings
        self.base_url = settings.active_upstream_base_url.rstrip("/")
        self._origin = self._extract_origin(self.base_url)
        self.rate_limiter = rate_limiter or MonotonicRateLimiter(
            max_rps=settings.upstream_rate_limit_rps
        )
        self._timeout = urllib3.Timeout(connect=timeout_connect, read=timeout_read)
        self._pool = urllib3.PoolManager(retries=False)

    @staticmethod
    def _extract_origin(url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        return (parsed.scheme.lower(), parsed.netloc.lower())

    def _build_headers(self, url: str, has_body: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if has_body:
            headers["Content-Type"] = "application/json"
        if (
            self.settings.hotel_mode in (HotelMode.PRACTICE, HotelMode.FINAL)
            and self.settings.hotel_api_key is not None
            and self._extract_origin(url) == self._origin
        ):
            headers["Authorization"] = f"Bearer {self.settings.hotel_api_key.get_secret_value()}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, str]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            if filtered:
                url = f"{url}?{urlencode(filtered)}"

        body_bytes = json.dumps(json_body).encode("utf-8") if json_body is not None else None
        headers = self._build_headers(url, has_body=body_bytes is not None)
        is_write = method.upper() == "POST"

        self.rate_limiter.acquire()
        try:
            resp = self._pool.request(
                method.upper(),
                url,
                body=body_bytes,
                headers=headers,
                timeout=self._timeout,
                redirect=False,
            )
        except urllib3.exceptions.HTTPError as exc:
            raise UpstreamError(
                f"Upstream {method} {path} transport error: {type(exc).__name__}",
                uncertain_write=is_write,
            ) from exc

        status = resp.status
        raw_text = resp.data.decode("utf-8", errors="replace") if resp.data else ""

        if 300 <= status < 400:
            raise UpstreamError(
                f"Unexpected redirect ({status}) from upstream {method} {path}; redirects are disabled.",
                status_code=status,
                uncertain_write=False,
            )

        if status == 429 or status == 503:
            retry_after = _parse_retry_after(resp.headers) or 1.5
            self.rate_limiter.set_retry_after(retry_after)
            is_rate_limit_503 = status == 503 and (
                "retry-after" in {k.lower() for k in resp.headers}
                or "rate" in raw_text.lower()
                or "limit" in raw_text.lower()
            )
            raise UpstreamError(
                f"Upstream rate-limited or unavailable ({status}) on {method} {path}",
                status_code=status,
                retry_after=retry_after,
                uncertain_write=False if (status == 429 or is_rate_limit_503) else is_write,
                response_body=raw_text[:500],
            )

        if status >= 500:
            raise UpstreamError(
                f"Upstream server error ({status}) on {method} {path}",
                status_code=status,
                uncertain_write=is_write,
                response_body=raw_text[:500],
            )

        if status >= 400:
            raise UpstreamError(
                f"Upstream rejected {method} {path} ({status}): {raw_text[:200]}",
                status_code=status,
                uncertain_write=False,
                response_body=raw_text[:500],
            )

        try:
            data = json.loads(raw_text) if raw_text else {}
        except json.JSONDecodeError as exc:
            raise UpstreamError(
                f"Invalid JSON from upstream {method} {path}",
                status_code=status,
                uncertain_write=is_write,
                response_body=raw_text[:500],
            ) from exc
        if not isinstance(data, dict):
            return {"data": data}
        return data

    def get_status(self) -> dict[str, Any]:
        return self._request("GET", "/status")

    def get_rooms(self) -> dict[str, Any]:
        return self._request("GET", "/rooms")

    def get_bookings(self, page: Optional[int] = None) -> dict[str, Any]:
        params = {"page": str(page)} if page is not None else None
        return self._request("GET", "/bookings", params=params)

    def get_events(self, after: Optional[str] = None) -> dict[str, Any]:
        params = {"after": after} if after is not None else None
        return self._request("GET", "/events", params=params)

    def post_assign(self, booking_id: str, room: int) -> dict[str, Any]:
        return self._request("POST", "/assign", json_body={"booking_id": booking_id, "room": room})

    def post_clean(self, room: int) -> dict[str, Any]:
        return self._request("POST", "/clean", json_body={"room": room})

    def post_repair(self, room: int) -> dict[str, Any]:
        return self._request("POST", "/repair", json_body={"room": room})

    def post_reply(
        self, message_id: str, text: str, topics: list[str], escalate: bool
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/reply",
            json_body={
                "message_id": message_id,
                "text": text,
                "topics": topics,
                "escalate": escalate,
            },
        )
