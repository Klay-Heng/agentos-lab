"""Capture public metadata only; no model invocation or Task creation."""

import argparse
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode

from agentos.models import PaperResearchInput, ResearchSourceSnapshot
from agentos.research.http import request_bytes
from agentos.research.sources import ArxivPaperSource, ArxivRateLimiter


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Capture bounded arXiv metadata for explicit offline replay"
    )
    parser.add_argument("--category", default="cs.CR")
    parser.add_argument("--max-results", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        PaperResearchInput(
            subscription_id="capture",
            recipient="capture@example.org",
            keywords=["capture"],
            categories=[args.category],
        )
        if (
            not 5 <= args.max_results <= 50
            or not math.isfinite(args.timeout)
            or args.timeout <= 0
        ):
            raise ValueError
        output = args.output.expanduser().resolve()
        if output.exists():
            raise ValueError
    except ValueError:
        print("Invalid category, limits, or output already exists.", file=sys.stderr)
        return 2
    try:
        query = "cat:" + args.category
        url = "https://export.arxiv.org/api/query?" + urlencode(
            {
                "search_query": query,
                "start": 0,
                "max_results": args.max_results,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            }
        )
        body = ArxivRateLimiter().get(
            url, deadline=monotonic() + args.timeout, transport=request_bytes
        )
        papers, total = ArxivPaperSource.parse(body, limit=args.max_results)
        snapshot = ResearchSourceSnapshot(
            query=query,
            captured_at=datetime.now(UTC),
            total_results=total,
            papers=papers,
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            stream.write(snapshot.model_dump_json(indent=2) + "\n")
        print(
            json.dumps(
                {
                    "ok": True,
                    "source": "arxiv",
                    "papers": len(papers),
                    "snapshot_file": str(output),
                },
                ensure_ascii=True,
            )
        )
        return 0
    except Exception:
        print(json.dumps({"ok": False, "error": "SOURCE_CAPTURE_FAILED"}))
        return 1
