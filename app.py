#!/usr/bin/env python3
"""Shared lead-capture service for the mikee.ai static sites that don't
have their own signup backend (coldpitch, hypnosis, freelance, ...).

POST /api/leads/<site>   {email, first_name?, source?, hp?}
GET  /api/health
GET  /api/sites

Each lead is appended to /home/$USER/.local/var/lib/leads-relay/<site>.csv
and pushed (best-effort, async) to the site's Resend audience.

Sites are configured via env vars of the form AUDIENCE_<UPPER_SITE>=<uuid>.
Add a new site by adding a new AUDIENCE_ var; no code change needed.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import re
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Optional


def _load_dotenv(path: Path) -> None:
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


_load_dotenv(Path(__file__).resolve().parent / ".env")

LISTEN_HOST    = os.environ.get("LEADS_HOST", "127.0.0.1")
LISTEN_PORT    = int(os.environ.get("LEADS_PORT", "9094"))
DATA_DIR       = Path(os.environ.get("LEADS_DATA_DIR", str(Path.home() / ".local/var/lib/leads-relay")))
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")

# Build the site → audience_id map from AUDIENCE_<SITE> env vars.
SITE_AUDIENCES: dict[str, str] = {
    k[len("AUDIENCE_"):].lower(): v
    for k, v in os.environ.items()
    if k.startswith("AUDIENCE_") and v
}

SITE_RE  = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}$")

DATA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
import meta_capi

log = logging.getLogger("leads-relay")

_csv_locks: dict[str, threading.Lock] = {}
_lock_guard = threading.Lock()


def _site_lock(site: str) -> threading.Lock:
    with _lock_guard:
        lk = _csv_locks.get(site)
        if lk is None:
            lk = threading.Lock()
            _csv_locks[site] = lk
        return lk


def _append_csv(site: str, email: str, first_name: str, source: str, ip: str) -> None:
    path = DATA_DIR / f"{site}.csv"
    new_file = not path.exists()
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with _site_lock(site):
        with path.open("a", newline="") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["timestamp", "email", "first_name", "source", "ip"])
            w.writerow([ts, email, first_name, source, ip])


def _resend_sync_contact(site: str, email: str, first_name: str) -> None:
    """Best-effort POST to the site's Resend audience. Never raises."""
    audience_id = SITE_AUDIENCES.get(site)
    if not (RESEND_API_KEY and audience_id and email):
        return

    def _do() -> None:
        try:
            body: dict = {"email": email, "unsubscribed": False}
            if first_name:
                body["first_name"] = first_name
            req = urllib.request.Request(
                f"https://api.resend.com/audiences/{audience_id}/contacts",
                data=json.dumps(body).encode(),
                headers={
                    "Authorization": f"Bearer {RESEND_API_KEY}",
                    "Content-Type": "application/json",
                    "User-Agent": "mikee-leads-relay/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read()
        except urllib.error.HTTPError as e:
            if e.code != 409:
                log.warning("resend %s add_contact %s %s", site, e.code, e.reason)
        except Exception as e:
            log.warning("resend %s add_contact failed: %s", site, e)

    threading.Thread(target=_do, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server_version = "leads-relay/1.0"

    def log_message(self, fmt: str, *args) -> None:
        log.info("%s %s", self.address_string(), fmt % args)

    # ---- helpers ----
    def _client_ip(self) -> str:
        return (
            self.headers.get("CF-Connecting-IP")
            or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or self.client_address[0]
        )

    def _json(self, status: int, body: dict, *, extra_headers: Optional[dict] = None) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    # ---- routes ----
    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/api/health":
            return self._json(200, {"ok": True, "service": "leads-relay", "sites": list(SITE_AUDIENCES.keys())})
        if self.path == "/api/sites":
            return self._json(200, {"sites": sorted(SITE_AUDIENCES.keys())})
        return self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if not self.path.startswith("/api/leads/"):
            return self._json(404, {"ok": False, "error": "not_found"})

        site = self.path[len("/api/leads/"):].strip("/").lower()
        if not SITE_RE.match(site):
            return self._json(400, {"ok": False, "error": "invalid_site"})
        if site not in SITE_AUDIENCES:
            return self._json(404, {"ok": False, "error": "unknown_site", "site": site})

        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0 or length > 4096:
            return self._json(400, {"ok": False, "error": "bad_request"})

        raw = self.rfile.read(length)
        try:
            data = json.loads(raw)
        except Exception:
            return self._json(400, {"ok": False, "error": "bad_json"})

        # Honeypot — bots fill it, humans don't
        if (data.get("hp") or "").strip():
            return self._json(200, {"ok": True, "is_new": False})

        email = str(data.get("email", "")).strip().lower()
        if not EMAIL_RE.match(email) or len(email) > 254:
            return self._json(400, {"ok": False, "error": "invalid_email"})

        first_name = str(data.get("first_name", ""))[:80]
        source     = str(data.get("source", ""))[:120]
        ip         = self._client_ip()

        try:
            _append_csv(site, email, first_name, source, ip)
        except Exception as e:
            log.error("storage failure for site=%s: %s", site, e)
            return self._json(500, {"ok": False, "error": "storage"})

        _resend_sync_contact(site, email, first_name)

        # Meta CAPI Lead event (fire-and-forget; never blocks signup response)
        cookie_header = self.headers.get('Cookie', '')
        cookies = dict(c.strip().split('=', 1) for c in cookie_header.split(';') if '=' in c)
        meta_capi.send_lead(
            email=email,
            ip=ip,
            user_agent=self.headers.get('User-Agent', ''),
            fbp=cookies.get('_fbp'),
            fbc=cookies.get('_fbc'),
            source_url=self.headers.get('Referer'),
        )

        return self._json(200, {"ok": True, "site": site})


class ThreadedHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    if not SITE_AUDIENCES:
        log.warning("no AUDIENCE_<SITE> env vars set — every /api/leads/* will 404")
    log.info("data dir: %s", DATA_DIR)
    log.info("sites: %s", ", ".join(sorted(SITE_AUDIENCES.keys())) or "(none)")
    log.info("listening: http://%s:%d", LISTEN_HOST, LISTEN_PORT)
    srv = ThreadedHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
