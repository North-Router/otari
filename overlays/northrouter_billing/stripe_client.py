"""A thin Stripe REST client over httpx: form encoding, a pinned API version, idempotency keys, bounded retries.

The overlay calls a handful of Stripe endpoints, so it speaks HTTP directly, as
``fx_source`` does, rather than adding the Stripe SDK to the gateway image. Errors
carry Stripe's own message, status and code, and never the key.
"""

import asyncio
import json
import logging
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlencode

import httpx

API_BASE = "https://api.stripe.com"
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
# Attempts for a request Stripe can safely see twice: every GET, and a POST with an idempotency key.
MAX_ATTEMPTS = 3
_RETRY_DELAYS = (0.5, 1.5)

logger = logging.getLogger(__name__)


class StripeError(Exception):
    """Stripe refused a request or could not be reached. ``str()`` never includes the key."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.error_type = error_type

    @property
    def is_idempotency_conflict(self) -> bool:
        return self.error_type == "idempotency_error" or self.code == "idempotency_key_in_use"

    @property
    def is_idempotency_key_in_use(self) -> bool:
        """Whether another request under the same key is still in progress.

        Any other idempotency conflict means the key was used before with different parameters.
        """
        return self.code == "idempotency_key_in_use" or (self.error_type == "idempotency_error" and self.status == 409)

    @property
    def is_not_found(self) -> bool:
        return self.status == 404


def encode_form(params: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Flatten nested parameters the way Stripe reads them: ``a[b][0][c]=v``."""
    pairs: list[tuple[str, str]] = []

    def walk(prefix: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, Mapping):
            for key, item in value.items():
                walk(f"{prefix}[{key}]" if prefix else str(key), item)
        elif isinstance(value, list | tuple):
            for index, item in enumerate(value):
                walk(f"{prefix}[{index}]", item)
        elif isinstance(value, bool):
            pairs.append((prefix, "true" if value else "false"))
        elif isinstance(value, int | str | Decimal):
            pairs.append((prefix, str(value)))
        else:
            raise TypeError(f"Stripe parameter {prefix} has an unsupported type {type(value).__name__}")

    walk("", params)
    return pairs


def object_id(value: Any) -> str | None:
    """The id of a Stripe reference, whether it came back as an id or expanded into an object."""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        found = value.get("id")
        return found if isinstance(found, str) else None
    return None


class StripeClient:
    """Calls to Stripe on one key and API version."""

    def __init__(
        self,
        secret_key: str,
        api_version: str,
        *,
        http: httpx.AsyncClient | None = None,
        base_url: str = API_BASE,
    ) -> None:
        self._key = secret_key
        self._version = api_version
        self._http = http
        self._base = base_url.rstrip("/")

    def __repr__(self) -> str:
        return f"StripeClient(api_version={self._version!r}, key=<hidden>)"

    async def get(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return await self._request("GET", path, params or {}, idempotency_key=None)

    async def post(
        self, path: str, params: Mapping[str, Any] | None = None, *, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        return await self._request("POST", path, params or {}, idempotency_key=idempotency_key)

    async def _request(
        self, method: str, path: str, params: Mapping[str, Any], *, idempotency_key: str | None
    ) -> dict[str, Any]:
        url = f"{self._base}{quote(path, safe='/_')}"
        form = urlencode(encode_form(params))
        headers = {"Authorization": f"Bearer {self._key}", "Stripe-Version": self._version}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        retryable = method == "GET" or idempotency_key is not None
        attempts = MAX_ATTEMPTS if retryable else 1
        last: StripeError | None = None
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(_RETRY_DELAYS[min(attempt - 1, len(_RETRY_DELAYS) - 1)])
            try:
                response = await self._send(method, url, form, headers)
            except httpx.HTTPError as exc:
                last = StripeError(f"Stripe could not be reached ({type(exc).__name__})")
                continue
            if response.status_code == 429 or response.status_code >= 500:
                last = _error_from(response)
                continue
            if response.status_code >= 400:
                raise _error_from(response)
            try:
                body = response.json()
            except json.JSONDecodeError as exc:
                raise StripeError("Stripe answered with something other than JSON", status=response.status_code) from (
                    exc
                )
            if not isinstance(body, dict):
                raise StripeError("Stripe answered with something other than an object", status=response.status_code)
            return body
        if last is None:
            raise StripeError("Stripe request was not attempted")
        raise last

    async def _send(self, method: str, url: str, form: str, headers: dict[str, str]) -> httpx.Response:
        if method == "GET":
            target = f"{url}?{form}" if form else url
            if self._http is not None:
                return await self._http.get(target, headers=headers, timeout=TIMEOUT)
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                return await client.get(target, headers=headers)
        post_headers = {**headers, "Content-Type": "application/x-www-form-urlencoded"}
        if self._http is not None:
            return await self._http.post(url, content=form, headers=post_headers, timeout=TIMEOUT)
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            return await client.post(url, content=form, headers=post_headers)


def _error_from(response: httpx.Response) -> StripeError:
    message = f"Stripe answered {response.status_code}"
    code: str | None = None
    error_type: str | None = None
    try:
        body = response.json()
    except json.JSONDecodeError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        error = body["error"]
        message = str(error.get("message") or message)
        code = error.get("code") if isinstance(error.get("code"), str) else None
        error_type = error.get("type") if isinstance(error.get("type"), str) else None
    return StripeError(message, status=response.status_code, code=code, error_type=error_type)
