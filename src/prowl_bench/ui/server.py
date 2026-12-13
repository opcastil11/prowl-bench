"""Local web UI for `prowl-bench mcp`: paste a URL, get the scorecard.

Standard library only, so `pip install prowl-bench` is still all it takes.
The server binds to loopback and refuses any request whose Host header is not
loopback: it fetches whatever URL it is given, so it must not be reachable
from other machines, nor from a web page through DNS rebinding.
"""

from __future__ import annotations

import asyncio
import json
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, urlparse

from prowl_bench import __version__

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
MAX_TOOLS = 200


def score_url(url: str, timeout: float) -> dict:
    """Run the same deterministic check as `prowl-bench mcp`, plus the tool list."""
    from prowl_bench.mcp import resolve_endpoint, score_probe

    probe, attempts = asyncio.run(resolve_endpoint(url, timeout=timeout))
    report = score_probe(probe, attempts).as_dict()
    report["input_url"] = url
    report["instructions"] = (probe.instructions or "")[:2000] or None
    report["tool_list"] = [
        {
            "name": t.name,
            "description": (t.description or "").strip()[:400],
            "has_schema": bool(t.input_schema),
            "args": sorted(((t.input_schema or {}).get("properties") or {}).keys()),
            "undocumented_args": sorted(
                k
                for k, v in ((t.input_schema or {}).get("properties") or {}).items()
                if not (isinstance(v, dict) and (v.get("description") or "").strip())
            ),
        }
        for t in probe.tools[:MAX_TOOLS]
    ]
    return report


def badge_svg(score: int, label: str = "agent-ready") -> str:
    """A shields-style badge to commit next to a README."""
    score = max(0, min(100, score))
    color = "#2da44e" if score >= 85 else "#bf8700" if score >= 60 else "#cf222e"
    label = escape(label[:24])
    value = f"{score}/100"
    lw, vw = 8 + 7 * len(label), 12 + 7 * len(value)
    w = lw + vw
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="20" role="img" '
        f'aria-label="{label}: {value}"><title>{label}: {value}</title>'
        f'<rect width="{w}" height="20" rx="3" fill="#555"/>'
        f'<rect x="{lw}" width="{vw}" height="20" rx="3" fill="{color}"/>'
        f'<rect x="{lw}" width="4" height="20" fill="{color}"/>'
        '<g fill="#fff" font-family="Verdana,DejaVu Sans,sans-serif" font-size="11">'
        f'<text x="{lw / 2}" y="14" text-anchor="middle">{label}</text>'
        f'<text x="{lw + vw / 2}" y="14" text-anchor="middle">{value}</text></g></svg>'
    )


def _page() -> bytes:
    return (files("prowl_bench.ui") / "index.html").read_bytes().replace(b"{{VERSION}}", __version__.encode())


class Handler(BaseHTTPRequestHandler):
    server_version = f"prowl-bench/{__version__}"
    timeout_s: float = 20.0
    demo_servers: list[str] = []

    def log_message(self, fmt, *args):  # keep the terminal for our own output
        pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        return host in LOOPBACK_HOSTS

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def do_GET(self):  # noqa: N802 (http.server naming)
        if not self._host_ok():
            return self._json(HTTPStatus.FORBIDDEN, {"error": "loopback only"})
        parsed = urlparse(self.path)
        q = parse_qs(parsed.query)
        if parsed.path == "/":
            csp = "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:"
            return self._send(HTTPStatus.OK, _page(), "text/html; charset=utf-8", {"Content-Security-Policy": csp})
        if parsed.path == "/api/demo":
            return self._json(HTTPStatus.OK, {"servers": self.demo_servers, "version": __version__})
        if parsed.path == "/api/score":
            url = (q.get("url") or [""])[0].strip()
            if not url.startswith(("http://", "https://")):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "url must start with http:// or https://"})
            try:
                return self._json(HTTPStatus.OK, score_url(url, self.timeout_s))
            except Exception as exc:  # a crash here should read as a row, not a dead page
                return self._json(HTTPStatus.BAD_GATEWAY, {"error": f"{type(exc).__name__}: {exc}"[:300]})
        if parsed.path == "/badge.svg":
            try:
                score = int((q.get("score") or ["0"])[0])
            except ValueError:
                score = 0
            return self._send(HTTPStatus.OK, badge_svg(score).encode(), "image/svg+xml")
        return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})


def make_server(port: int, timeout: float, demo_servers: list[str]) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"timeout_s": timeout, "demo_servers": list(demo_servers)})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    return httpd
