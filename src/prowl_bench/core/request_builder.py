"""Turn one planned benchmark test into the request that is actually sent.

Three mistakes used to be made here, all charged to the vendor (reported by
DeepSieve, 2026-12): the saved key was attached to tests about a *missing or
wrong* key, a header the planner wrote badly (``"Bearer "``) failed inside our
HTTP client and was scored as the service's failure, and ``params=`` made httpx
drop the query string the planner had put in the endpoint.

The Prowl backend carries the same module (`src/services/benchmark_request.py`): fix both.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from prowl_bench.sandbox.url_validator import SandboxViolation

_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_HEADER_VALUE = re.compile(r"[\t\x20-\x7e]*")


def expected_status_code(test: dict) -> int | None:
    """The planned status as an int; models also write ``"401"`` or ``[401, 403]``."""
    value: Any = test.get("expected_status")
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_auth_boundary(test: dict) -> bool:
    """True when the test is about a missing or wrong credential."""
    expected = expected_status_code(test)
    intent = test.get("intent")
    if intent == "auth":
        return expected is None or not 200 <= expected < 300
    return not intent and expected in (401, 403)


def test_passed(status: int | None, intent: str | None, expected: int | None) -> bool:
    """Did the service do the right thing? Refusing a bad request is right."""
    if status is None:
        return False
    if expected is None or 200 <= expected < 300:
        if intent == "auth" and expected is None:
            return status in (401, 403)
        return 200 <= status < 300
    if status == expected or (intent == "stress" and 200 <= status < 300):
        return True
    if intent == "auth" or (not intent and expected in (401, 403)):
        return status in (401, 403)
    return intent == "validation" and status in (400, 422)


test_passed.__test__ = False  # type: ignore[attr-defined]  # not a pytest case


def build_headers(test: dict, auth_headers: dict[str, str]) -> dict[str, str]:
    """Headers for one test. Raises SandboxViolation if they cannot be sent.

    The saved key wins over a planned header of the same name, because the
    planner never sees the key and can only write a placeholder. A boundary
    test gets no saved key at all.
    """
    planned = test.get("headers")
    planned = planned if isinstance(planned, dict) else {}
    saved = {} if is_auth_boundary(test) else auth_headers
    saved_names = {name.lower() for name in saved}

    merged = {**saved, **{k: v for k, v in planned.items() if str(k).strip().lower() not in saved_names}}
    # Outer whitespace is illegal on the wire: "Bearer " goes out as "Bearer",
    # which still tests an empty credential.
    headers = {str(k).strip(): str(v).strip() for k, v in merged.items() if v is not None}
    for name, value in headers.items():
        if not _HEADER_NAME.fullmatch(name) or not _HEADER_VALUE.fullmatch(value):
            # Never echo the value: it may be the vendor's key.
            raise SandboxViolation(f"Prowl built a header that cannot be sent: {name!r}")
    return headers


def build_url(url: str, test: dict, auth_params: dict[str, str]) -> str:
    """Add the saved query-string key, keeping the endpoint's own query."""
    if not auth_params or is_auth_boundary(test):
        return url
    try:
        return str(httpx.URL(url).copy_merge_params(auth_params))
    except httpx.InvalidURL:
        raise SandboxViolation("Prowl planned a URL that cannot be sent") from None
