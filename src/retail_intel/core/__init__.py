"""retail_intel.core package."""

from retail_intel.core.config import ExecutionMode, settings
from retail_intel.core.exceptions import (
    AgentBudgetExceededError,
    AmbiguousMatchError,
    DriftThresholdExceededError,
    HoneypotDetectedError,
    IngestionError,
    MultimodalClashError,
    NormalizationError,
    PhantomStockDetectedError,
    RetailIntelException,
)
from retail_intel.core.logging import configure_logging, correlation_id_var, get_logger

__all__ = [
    "settings",
    "ExecutionMode",
    "get_logger",
    "configure_logging",
    "correlation_id_var",
    "RetailIntelException",
    "IngestionError",
    "NormalizationError",
    "DriftThresholdExceededError",
    "AmbiguousMatchError",
    "PhantomStockDetectedError",
    "HoneypotDetectedError",
    "MultimodalClashError",
    "AgentBudgetExceededError",
]
