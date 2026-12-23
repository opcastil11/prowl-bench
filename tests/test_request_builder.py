"""Requests the benchmark builds from a plan: our own mistakes must not cost the vendor."""

import httpx
import pytest

from prowl_bench.core import pipeline
from prowl_bench.core.request_builder import build_headers, build_url
from prowl_bench.core.request_builder import test_passed as passes
from prowl_bench.core.types import BenchmarkExecutionResult, BenchmarkPlan, NormalizedScore, ServiceAnalysis
from prowl_bench.sandbox.url_validator import SandboxViolation
from prowl_bench.submission.provider import _report_to_results
from prowl_bench.templates import TEMPLATE_REGISTRY
from prowl_bench.templates.base import BaseBenchmarkTemplate, TemplateConfig


def _key(test, saved=None):
    return build_headers(test, saved or {"Authorization": "Bearer saved"})


@pytest.mark.parametrize(
    "test",
    [
        {"intent": "auth", "expected_status": 401},
        {"intent": "auth", "expected_status": "403"},
        {"intent": "auth", "expected_status": [401, 403]},
        {"intent": "auth"},
        {"expected_status": 401},
    ],
)
def test_auth_tests_never_carry_the_saved_key(test):
    assert _key(test) == {}
    assert build_url("https://a.test.com/x?q=1", test, {"key": "saved"}) == "https://a.test.com/x?q=1"


def test_a_planned_wrong_key_is_sent_as_written():
    test = {"intent": "auth", "expected_status": 401, "headers": {"authorization": "Bearer wrong"}}
    assert _key(test) == {"authorization": "Bearer wrong"}


def test_a_valid_key_auth_test_keeps_the_saved_key():
    assert _key({"intent": "auth", "expected_status": 200}) == {"Authorization": "Bearer saved"}


def test_saved_key_replaces_a_planned_placeholder_of_any_case():
    test = {"intent": "happy_path", "headers": {"authorization": "Bearer <KEY>", "X-A": 1, "X-B": None}}
    assert _key(test) == {"Authorization": "Bearer saved", "X-A": "1"}


def test_an_empty_bearer_is_sendable():
    """DeepSieve lost points for "Illegal header value b'Bearer '", raised by our client."""
    test = {"intent": "auth", "expected_status": 401, "headers": {"Authorization": "Bearer "}}
    assert _key(test) == {"Authorization": "Bearer"}


@pytest.mark.parametrize("headers", [{"X-A": "a\nb"}, {"X-A": "clavé"}, {"bad name": "x"}])
def test_an_unsendable_header_is_our_refusal_and_hides_the_value(headers):
    with pytest.raises(SandboxViolation) as exc:
        _key({"headers": headers})
    assert repr(next(iter(headers.values()))) not in str(exc.value)


def test_query_key_is_added_to_the_endpoints_own_query():
    url = build_url("https://a.test.com/x?q=1", {"intent": "happy_path"}, {"key": "saved"})
    assert url == "https://a.test.com/x?q=1&key=saved"


@pytest.mark.parametrize(
    "status,intent,expected,ok",
    [
        (200, "happy_path", 200, True),
        (201, None, None, True),
        (401, "happy_path", 200, False),
        (401, "auth", 401, True),
        (403, "auth", 401, True),
        (200, "auth", 401, False),
        (401, "auth", None, True),
        (422, "validation", 400, True),
        (200, "validation", 400, False),
        (500, "validation", 400, False),
        (404, None, 404, True),
        (200, "stress", 429, True),
        (None, "auth", 401, False),
    ],
)
def test_passed_judges_against_the_plan(status, intent, expected, ok):
    assert passes(status, intent, expected) is ok


def _analysis(method="bearer_token", config=None):
    return ServiceAnalysis(
        service_id="s",
        service_type="rest_api",
        base_url="https://api.test.com",
        auth_method=method,
        auth_config=config or {},
        endpoints=[],
        pricing_model={},
        rate_limits={},
        capabilities=[],
        raw_analysis="",
    )


def _plan(*tests):
    return BenchmarkPlan(service_id="s", tests=list(tests), pricing_probes=[], stress_profile={})


TESTS = (
    {"name": "ok", "endpoint": "/v1/x?limit=2", "method": "GET", "intent": "happy_path", "expected_status": 200},
    {"name": "no_key", "endpoint": "/v1/x?limit=2", "method": "GET", "intent": "auth", "expected_status": "401"},
    {"name": "broken", "endpoint": "/v1/x", "method": "GET", "headers": {"X-A": "a\nb"}, "expected_status": 200},
)


@pytest.mark.parametrize("method,config", [("bearer_token", {}), ("query_param", {"param": "key"})])
async def test_execute_sends_the_key_only_where_it_belongs(monkeypatch, method, config):
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(pipeline, "validate_url", lambda url, **kw: url)
    monkeypatch.setattr(pipeline.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
    ok, no_key, broken = await pipeline.execute_benchmark(_plan(*TESTS), _analysis(method, config), "sekret ")

    first, second = sent  # the unsendable request never leaves
    assert first.url.params["limit"] == second.url.params["limit"] == "2"
    assert "sekret" in str(first.url) + str(first.headers.get("authorization"))
    assert "sekret" not in str(second.url) + str(second.headers)
    assert no_key.expected_status == 401 and no_key.test_intent == "auth"
    assert broken.error.startswith("SANDBOX_BLOCKED")


def _res(name, status, intent, expected, error=None):
    return BenchmarkExecutionResult(
        name, "/x", "GET", None, status, {}, {}, 5, error=error, expected_status=expected, test_intent=intent
    )


class _Stub(BaseBenchmarkTemplate):
    config = TemplateConfig("stub_request", "Stub", "", False, [])
    results: list = []

    async def analyze(self, url, name, spec_content, docs_content):
        return _analysis()

    async def plan(self, analysis):
        return _plan()

    async def execute(self, plan, analysis, raw_credential):
        return self.results

    async def interpret(self, analysis, results):
        self.seen = results
        return NormalizedScore("", 10, {"latency": 5.0}, {}, [], [], "")


async def test_a_correct_401_passes_and_our_refusals_are_left_out(monkeypatch):
    stub = _Stub()
    stub.results = [
        _res("no_key", 401, "auth", 401),
        _res("broken", None, "happy_path", 200, "SANDBOX_BLOCKED: x"),
    ]
    monkeypatch.setitem(TEMPLATE_REGISTRY, "stub_request", stub)
    report = await pipeline.run_benchmark("https://api.test.com", "Ex", "", template_slug="stub_request")
    assert [r.test_name for r in stub.seen] == ["no_key"]
    evidence = _report_to_results(report)["evidence"]
    assert evidence["total_tests"] == evidence["passed"] == 1


async def test_a_run_we_refused_entirely_has_no_score(monkeypatch):
    stub = _Stub()
    stub.results = [_res("broken", None, None, 200, "SANDBOX_BLOCKED: x")]
    monkeypatch.setitem(TEMPLATE_REGISTRY, "stub_request", stub)
    with pytest.raises(RuntimeError, match="nothing was measured"):
        await pipeline.run_benchmark("https://api.test.com", "Ex", "", template_slug="stub_request")
