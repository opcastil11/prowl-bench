"""Base benchmark template — decoupled from Prowl's database."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from prowl_bench.core.scoring import has_scored_dimension
from prowl_bench.core.types import (
    ServiceAnalysis,
    BenchmarkPlan,
    BenchmarkExecutionResult,
    NormalizedScore,
)


@dataclass
class TemplateConfig:
    slug: str
    name: str
    description: str
    requires_credentials: bool
    category_hints: list[str]


@dataclass
class TemplateRunResult:
    score: NormalizedScore
    analysis: ServiceAnalysis
    execution_results: list[BenchmarkExecutionResult]


class BaseBenchmarkTemplate(ABC):
    config: TemplateConfig

    @abstractmethod
    async def analyze(self, url: str, name: str, spec_content: str, docs_content: str | None) -> ServiceAnalysis: ...

    @abstractmethod
    async def plan(self, analysis: ServiceAnalysis) -> BenchmarkPlan: ...

    @abstractmethod
    async def execute(
        self, plan: BenchmarkPlan, analysis: ServiceAnalysis, raw_credential: str | None
    ) -> list[BenchmarkExecutionResult]: ...

    @abstractmethod
    async def interpret(
        self, analysis: ServiceAnalysis, results: list[BenchmarkExecutionResult]
    ) -> NormalizedScore: ...

    async def run_full(
        self,
        url: str,
        name: str,
        spec_content: str,
        credential: str | None = None,
        docs_content: str | None = None,
    ) -> TemplateRunResult:
        """Full pipeline: ANALYZE -> PLAN -> EXECUTE -> INTERPRET, keeping the analysis and the
        HTTP evidence (submissions and the bot's WAF check need them). Templates are shared
        singletons, so nothing is stored on self."""
        analysis = await self.analyze(url, name, spec_content, docs_content)
        analysis.service_id = ""
        if not analysis.base_url:
            analysis.base_url = url

        plan = await self.plan(analysis)
        exec_results = await self.execute(plan, analysis, credential)
        # A call our own sandbox refused says nothing about the service.
        measured = [
            r
            for r in exec_results or []
            if r.status_code is not None or not (r.error or "").startswith("SANDBOX_BLOCKED")
        ]
        if exec_results and not measured:
            raise RuntimeError(
                f"prowl-bench refused every request ({exec_results[0].error}); nothing was measured, so there is no score"
            )
        score = await self.interpret(analysis, measured)
        if not has_scored_dimension(score.dimensions):
            raise RuntimeError("the model returned no scored dimension, so there is no score; run it again")
        return TemplateRunResult(score=score, analysis=analysis, execution_results=measured)

    async def run(
        self,
        url: str,
        name: str,
        spec_content: str,
        credential: str | None = None,
        docs_content: str | None = None,
    ) -> NormalizedScore:
        """Score only (kept for callers that do not need the evidence)."""
        return (await self.run_full(url, name, spec_content, credential, docs_content)).score
