from __future__ import annotations

import argparse
from pathlib import Path

from .runner import ALL_SCENARIOS, LiveRealFlowRunner


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run live ResidentManager CUDA flows with scaled providers.",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        choices=["all", *ALL_SCENARIOS],
        default=None,
        help="Scenario to run. Repeat to select multiple; default: all.",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path(".ai/tmp"),
        help="Directory for .log/.jsonl output.",
    )
    parser.add_argument("--device-id", default="0", help="CUDA device id.")
    parser.add_argument(
        "--reserved-mb",
        type=int,
        default=0,
        help="ResidentManager reserved VRAM budget.",
    )
    parser.add_argument(
        "--backend-sleep-seconds",
        type=float,
        default=0.0,
        help="Optional backend write delay for concurrency diagnostics.",
    )
    args = parser.parse_args()

    runner = LiveRealFlowRunner(
        log_dir=args.log_dir,
        device_id=args.device_id,
        reserved_mb=args.reserved_mb,
        backend_sleep_seconds=args.backend_sleep_seconds,
    )
    runner.run(args.scenario or ["all"])


if __name__ == "__main__":
    main()
