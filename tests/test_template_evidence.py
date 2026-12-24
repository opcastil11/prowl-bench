"""Issue #3: run_benchmark() must keep the template's analysis and HTTP evidence."""

import asyncio

import pytest

from prowl_bench.core.types import (
    BenchmarkExecutionResult,
    BenchmarkPlan,
    NormalizedScore,
    ServiceAnalysis,
)
from prowl_bench.submission.provider import _report_to_results
from prowl_bench.templates import TEMPLATE_REGISTRY
from prowl_bench.templates.base import BaseBenchmarkTemplate, TemplateConfig


class _Stub(BaseBenchmarkTemplate):
    config = TemplateConfig("stub_evidence", "Stub", "", False, [])

    async def analyze(self, url, name, spec_content, docs_content):
        return ServiceAnalysis(
            service_id="x",
            service_type="rest_api",
            base_url="",
            auth_method="none",
            auth_config={},
            endpoints=[],
            pricing_model={},
            rate_limits={},
            capabilities=[],
            raw_analysis="",
        )

    async def plan(self, analysis):
        return BenchmarkPlan(service_id="", tests=[], pricing_probes=[], stress_profile={})

    async def execute(self, plan, analysis, raw_credential):
        return [BenchmarkExecutionResult(f"t{i}", f"/e{i}", "GET", None, 403, "", {}, 50) for i in range(3)]

    async def interpret(self, analysis, results):
        return NormalizedScore(
            service_id="",
            overall=10,
            dimensions={"latency": 5.0},
            pricing_normalized={},
            issues=[],
            recommendations=[],
            raw_interpretation="",
        )


def test_report_keeps_analysis_and_execution_results(monkeypatch):
    from prowl_bench.core import pipeline

    monkeypatch.setitem(TEMPLATE_REGISTRY, "stub_evidence", _Stub())
    report = asyncio.run(pipeline.run_benchmark("https://api.example.com", "Ex", "", template_slug="stub_evidence"))
    assert len(report.execution_results) == 3
    assert report.analysis.service_type == "rest_api"
    assert report.analysis.base_url == "https://api.example.com"
    ev = _report_to_results(report)["evidence"]
    assert ev["total_tests"] == 3 and len(ev["http_calls"]) == 3 and ev["passed"] == 0


def test_no_scored_dimension_is_an_error_not_a_zero(monkeypatch):
    from prowl_bench.core import pipeline

    class _Empty(_Stub):
        async def interpret(self, analysis, results):
            score = await super().interpret(analysis, results)
            score.dimensions = {"latency": None, "made_up": 9}
            return score

    monkeypatch.setitem(TEMPLATE_REGISTRY, "stub_evidence", _Empty())
    with pytest.raises(RuntimeError, match="no scored dimension"):
        asyncio.run(pipeline.run_benchmark("https://api.example.com", "Ex", "", template_slug="stub_evidence"))
