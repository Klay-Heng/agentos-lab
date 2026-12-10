#!/usr/bin/env python3
"""Run the phase 5 offline demo (P5-02).

Examples:
    uv run --locked --offline python scripts/demo_phase5.py --scenario all
    uv run --locked --offline python scripts/demo_phase5.py \\
        --scenario approve --run-dir .runs/phase5/manual-approve
"""

from pathlib import Path

from agentos.demo.runner import main

if __name__ == "__main__":
    raise SystemExit(main(repo_root=Path(__file__).resolve().parents[1]))
