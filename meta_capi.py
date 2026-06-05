"""meta_capi.py — shared Meta Conversions API client.

Backends import `send_lead(...)` after a successful email signup.
Fire-and-forget: never raises, never blocks signup on a CAPI failure.

Config: reads META_PIXEL_ID + META_CAPI_TOKEN from environment
(typically loaded via EnvironmentFile=%h/.config/mikee/meta-capi.env in systemd).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

log = logging.getLogger("meta_capi")

_PIXEL_ID = os.environ.get("META_PIXEL_ID", "").strip()
_TOKEN = os.environ.get("META_CAPI_TOKEN", "").strip()
_TEST_CODE = os.environ.get("META_TEST_EVENT_CODE", "").strip()
_API_URL = f"https://graph.facebook.com/v21.0/{_PIXEL_ID}/events"


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _post(payload: dict) -> None:
    """Synchronous POST to Meta. Called from a background thread."""
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        _API_URL,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            resp = json.loads(r.read())
            if resp.get("events_received", 0) != len(payload["data"]):
                log.warning("meta capi partial accept: %s", resp)
    except urllib.error.HTTPError as e:
        log.warning("meta capi http error: %s body=%s", e.code, e.read()[:300])
    except Exception as e:  # noqa: BLE001
        log.warning("meta capi error: %s", e)


def send_lead(
    *,
    email: str,
    ip: Optional[str] = None,
    user_agent: Optional[str] = None,
    fbp: Optional[str] = None,
    fbc: Optional[str] = None,
    source_url: Optional[str] = None,
    event_id: Optional[str] = None,
) -> None:
    """Send a Lead event to Meta CAPI. Returns immediately (background-threaded).

    Pass fbp/fbc from the form's hidden __fbp / __fbc inputs (set by
    mikee-tracking.js). event_id should match the client-side Pixel event_id
    if available, for deduplication.
    """
    if not _PIXEL_ID or not _TOKEN:
        return  # not configured

    user_data: dict = {"em": [_sha256(email.strip().lower())]}
    if ip:
        user_data["client_ip_address"] = ip
    if user_agent:
        user_data["client_user_agent"] = user_agent
    if fbp:
        user_data["fbp"] = fbp
    if fbc:
        user_data["fbc"] = fbc

    event: dict = {
        "event_name": "Lead",
        "event_time": int(time.time()),
        "action_source": "website",
        "user_data": user_data,
    }
    if source_url:
        event["event_source_url"] = source_url
    if event_id:
        event["event_id"] = event_id

    payload: dict = {"access_token": _TOKEN, "data": [event]}
    if _TEST_CODE:
        payload["test_event_code"] = _TEST_CODE

    threading.Thread(target=_post, args=(payload,), daemon=True).start()
