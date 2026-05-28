"""Live CUDA harness for ResidentManager diagnostics.

This package is intentionally diagnostic: it contains scaled provider
substitutes and a direct runner, but it does not alter manager production logic.
"""

from __future__ import annotations

from .catalog import (
    LIVE_PROVIDER_CLASSES,
    LIVE_PROVIDER_IDS,
    LiveProviderDemandCalculator,
    LiveScaledHunyuan3DProvider,
    LiveScaledStep1X3DProvider,
    LiveScaledTrellis2Provider,
)
from .provider_support import LiveProviderProfile
from .providers import LiveScaledProviderBase

__all__ = (
    "LIVE_PROVIDER_CLASSES",
    "LIVE_PROVIDER_IDS",
    "LiveProviderDemandCalculator",
    "LiveProviderProfile",
    "LiveScaledHunyuan3DProvider",
    "LiveScaledProviderBase",
    "LiveScaledStep1X3DProvider",
    "LiveScaledTrellis2Provider",
)
