"""Loopback HTTP server: the dashboard page and a small JSON API.

GET  /             dashboard
GET  /api/status   saved snapshots and active preferences
GET  /api/advise   ranked runway (?horizon=HOURS)
POST /api/refresh  read providers now (?source=NAME), then return status
"""
import json
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import providers, state
from .advise import advise
from .models import utcnow

DASHBOARD = Path(__file__).with_name("dashboard.html")


class Server(ThreadingHTTPServer):
    allow_reuse_address = True  # a restart must never race the old socket
    daemon_threads = True


def status_payload() -> dict:
    snapshots = providers.saved_snapshots()
    payload = {"sources": {name: snap.to_dict() for name, snap in snapshots.items()}}
    try:
        payload["preferences"] = providers.active_prefs(utcnow())
    except state.PreferenceError as err:
        payload.update(preferences=[], preferences_error=str(err))
    return payload


def parse_horizon(text: str) -> float:
    """Both interfaces must accept only durations advice can represent."""
    try:
        hours = float(text)
        timedelta(hours=hours)
    except (ValueError, OverflowError):
        raise ValueError("horizon must be a finite number of hours within range") from None
    return hours


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == "/":
            self.reply(200, DASHBOARD.read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/status":
            self.reply_json(200, status_payload())
        elif url.path == "/api/advise":
            try:
                horizon = parse_horizon(query.get("horizon", ["48"])[0])
            except ValueError as err:
                return self.reply_json(400, {"error": str(err)})
            now = utcnow()
            try:
                prefs = providers.active_prefs(now)
            except state.PreferenceError as err:
                return self.reply_json(500, {"error": str(err)})
            self.reply_json(200, advise(providers.saved_snapshots(), prefs, now, horizon))
        else:
            self.reply_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        url = urlsplit(self.path)
        if url.path != "/api/refresh":
            return self.reply_json(404, {"error": "not found"})
        source = parse_qs(url.query).get("source", [None])[0]
        if source is not None and source not in providers.SOURCES:
            return self.reply_json(400, {"error": f"source must be one of {', '.join(providers.SOURCES)}"})
        sources = (source,) if source else providers.default_sources()
        state.save_snapshots(providers.refresh(sources, utcnow()))
        self.reply_json(200, status_payload())

    def reply_json(self, code: int, payload: dict) -> None:
        self.reply(code, json.dumps(payload).encode(), "application/json")

    def reply(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


def serve(host: str, port: int) -> None:
    with Server((host, port), Handler) as httpd:
        print(f"Tarmac dashboard at http://{host}:{httpd.server_address[1]}/ (Ctrl-C to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
