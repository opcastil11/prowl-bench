"""prowl-bench — measure whether an AI agent can actually use your API or MCP server.

Run standardized, multi-LLM benchmarks against any API and submit results to Prowl.

Usage:
    prowl-bench demo
    prowl-bench run https://api.example.com
    prowl-bench run https://api.example.com --template api_benchmark --submit
"""

__version__ = "0.4.0"

from prowl_bench.core.types import (
    ServiceAnalysis,
    BenchmarkPlan,
    BenchmarkExecutionResult,
    NormalizedScore,
    BenchmarkReport,
)
from prowl_bench.core.scoring import WEIGHTS, compute_score

__all__ = [
    "ServiceAnalysis",
    "BenchmarkPlan",
    "BenchmarkExecutionResult",
    "NormalizedScore",
    "BenchmarkReport",
    "WEIGHTS",
    "compute_score",
]
