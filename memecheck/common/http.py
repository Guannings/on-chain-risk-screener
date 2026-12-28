"""HTTP client — stdlib urllib for the synchronous scanner path.

Kept deliberately stdlib-only so the scanner lifecycle has no runtime deps.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

UA: dict[str, str] = {"User-Agent": "memecheck/1.0"}


def _server_message(e: urllib.error.HTTPError) -> str:
    """The server's own explanation of an error status, when it sent one as JSON.

    honeypot.is, for one, answers a chain it does not cover with
    {"code": 400, "error": "Invalid chain"}; without the body that is
    indistinguishable from "no pair found".
    """
    try:
        body = json.loads(e.read(4096).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 — no body, not JSON, or the read failed
        return ""
    if not isinstance(body, dict):
        return ""
    message = body.get("error") or body.get("message")
    return f": {str(message)[:160]}" if message else ""


def get_json(url: str, timeout: int = 15) -> Any:
    """GET a URL and return parsed JSON, or {'_error': ...} on failure.

    The result is a dict for every source the scanner reads; a few endpoints
    (BitMEX's instrument list) answer with a list, which is passed through. A
    body of JSON `null` is reported as an error, so callers never receive None.
    """
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"_error": f"HTTP {e.code} for {url}{_server_message(e)}"}
    except Exception as e:  # noqa: BLE001 — network is wild, swallow + report
        return {"_error": f"{type(e).__name__}: {e} ({url})"}
    if data is None:
        return {"_error": f"empty answer (null) from {url}"}
    return data


def as_object(data: Any, what: str) -> dict[str, Any]:
    """`data` if it is a JSON object, otherwise an {'_error': ...} saying it was not."""
    if isinstance(data, dict):
        return data
    return {"_error": f"unexpected answer from {what} (not a JSON object)"}
