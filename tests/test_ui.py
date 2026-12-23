import json
import threading
import urllib.error
import urllib.request

import pytest

from prowl_bench import __version__
from prowl_bench.ui import badge_svg, make_server
from prowl_bench.ui import server as ui_server


@pytest.fixture
def base_url():
    httpd = make_server(0, 5.0, ["https://example.com/mcp"])
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


def get(url, host=None):
    req = urllib.request.Request(url, headers={"Host": host} if host else {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers.get("Content-Type"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type"), e.read()


def test_page_is_served_with_the_version(base_url):
    status, ctype, body = get(base_url + "/")
    assert status == 200 and ctype.startswith("text/html")
    assert f"v{__version__}".encode() in body and b"{{VERSION}}" not in body


def test_a_foreign_host_header_is_refused(base_url):
    # DNS rebinding: a web page that resolves its own name to 127.0.0.1.
    status, _, _ = get(base_url + "/api/demo", host="evil.example")
    assert status == 403


def test_demo_lists_the_configured_servers(base_url):
    status, _, body = get(base_url + "/api/demo")
    assert status == 200 and json.loads(body)["servers"] == ["https://example.com/mcp"]


@pytest.mark.parametrize("url", ["", "file:///etc/passwd", "gopher://x"])
def test_score_rejects_non_http_urls(base_url, url):
    status, _, body = get(base_url + "/api/score?url=" + url)
    assert status == 400 and "error" in json.loads(body)


def test_score_returns_the_report(base_url, monkeypatch):
    monkeypatch.setattr(ui_server, "score_url", lambda url, timeout: {"overall": 91, "input_url": url})
    status, _, body = get(base_url + "/api/score?url=https%3A%2F%2Fexample.com%2Fmcp")
    assert status == 200 and json.loads(body) == {"overall": 91, "input_url": "https://example.com/mcp"}


def test_a_scoring_crash_is_a_json_error_not_a_dead_page(base_url, monkeypatch):
    def boom(url, timeout):
        raise RuntimeError("kaput")

    monkeypatch.setattr(ui_server, "score_url", boom)
    status, _, body = get(base_url + "/api/score?url=https://example.com")
    assert status == 502 and "kaput" in json.loads(body)["error"]


def test_badge_colors_and_clamps():
    assert "#2da44e" in badge_svg(97) and "97/100" in badge_svg(97)
    assert "#bf8700" in badge_svg(70)
    assert "#cf222e" in badge_svg(10)
    assert "100/100" in badge_svg(250) and "0/100" in badge_svg(-3)
    assert "&lt;x&gt;" in badge_svg(50, label="<x>")


@pytest.mark.parametrize("host", ["[::1]", "[::1]:8080", "localhost", "LOCALHOST:1", "127.0.0.1:80"])
def test_every_loopback_host_form_is_accepted(base_url, host):
    assert get(base_url + "/api/demo", host=host)[0] == 200


@pytest.mark.parametrize("host", ["[::2]", "::1", "localhost.evil.example", "127.0.0.1:80@evil.example", "[::1]x"])
def test_lookalike_hosts_are_refused(base_url, host):
    assert get(base_url + "/api/demo", host=host)[0] == 403


def test_malformed_tool_schemas_are_scored_not_a_502(monkeypatch):
    from prowl_bench import mcp
    from prowl_bench.mcp.client import McpProbe, parse_tools

    schemas = [
        {"properties": ["a"]},
        {"properties": "a"},
        {"properties": 5},
        {"properties": {"b": {"description": 7}, "a": {"description": "ok"}, "c": None}},
    ]
    tools = parse_tools({"tools": [{"name": f"t{i}", "inputSchema": s} for i, s in enumerate(schemas)]})
    probe = McpProbe(endpoint="https://x.example/mcp", ok=True, tools=tools)

    async def resolve(url, timeout):
        return probe, [probe]

    monkeypatch.setattr(mcp, "resolve_endpoint", resolve)
    listed = ui_server.score_url("https://x.example/mcp", 1.0)["tool_list"]
    assert [t["args"] for t in listed] == [[], [], [], ["a", "b", "c"]]
    assert listed[3]["undocumented_args"] == ["b", "c"]
