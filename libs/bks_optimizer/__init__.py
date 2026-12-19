"""vepathos-bks-optimizer: client and configuration.

With BKS_OPTIMIZER_ENABLED=false (default) the lot's BKS routes answer 404 and nothing else changes.
"""
import os

from .client import BksOptimizer, BksOptimizerError

BKS_OPTIMIZER_ENABLED = os.environ.get("BKS_OPTIMIZER_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
BKS_OPTIMIZER_URL = os.environ.get("BKS_OPTIMIZER_URL", "http://localhost:8815")
BKS_OPTIMIZER_API_KEY = os.environ.get("BKS_OPTIMIZER_API_KEY", "")
BKS_OPTIMIZER_TIMEOUT = float(os.environ.get("BKS_OPTIMIZER_TIMEOUT", "30"))
# Cap for the small reads (state, lists, solution cards); never above BKS_OPTIMIZER_TIMEOUT. Routes, preflight and
# the writes carry a whole plan and keep the general timeout.
BKS_OPTIMIZER_READ_TIMEOUT = float(os.environ.get("BKS_OPTIMIZER_READ_TIMEOUT", "15"))


def client() -> BksOptimizer | None:
    """The configured client, or None when the integration is disabled."""
    if not BKS_OPTIMIZER_ENABLED:
        return None
    return BksOptimizer(BKS_OPTIMIZER_URL, BKS_OPTIMIZER_API_KEY, BKS_OPTIMIZER_TIMEOUT,
                        read_timeout=BKS_OPTIMIZER_READ_TIMEOUT)


__all__ = ["BksOptimizer", "BksOptimizerError", "client"]
