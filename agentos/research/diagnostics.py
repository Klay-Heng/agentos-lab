"""Validate public research facts and return only redacted correlations."""

from uuid import UUID

from agentos.diagnostics.query import require
from agentos.models import (
    PaperResearchResult,
    ResearchAnalysis,
    ResearchModelCall,
    ResearchPreparation,
    RetrievalManifest,
)
from agentos.research.contracts import ResearchFailure, digest
from agentos.research.service import research_id


def inspect_research(read, task, events, previews):
    root = f"/api/v1/tasks/{task.task_id}/research"
    report = read(root)
    require(isinstance(report, dict) and report.get("task_id") == str(task.task_id))
    records, calls, failures = (
        report.get("records"),
        report.get("model_calls"),
        report.get("failures"),
    )
    require(isinstance(records, list) and len(records) <= 8)
    require(isinstance(calls, list) and len(calls) <= task.input.max_papers)
    require(isinstance(failures, list) and len(failures) <= 50)
    by_record = {}
    for record in records:
        require(
            isinstance(record, dict) and set(record) == {"kind", "record_id", "digest"}
        )
        kind, record_id = record.get("kind"), record.get("record_id")
        require(kind in {"manifest", "batch", "analysis", "preparation"})
        require(isinstance(record_id, str) and str(UUID(record_id)) == record_id)
        key = (kind, record_id)
        require(key not in by_record)
        require(isinstance(record.get("digest"), str) and len(record["digest"]) == 64)
        require(all(char in "0123456789abcdef" for char in record["digest"]))
        by_record[key] = record["digest"]
        if task.status in {"WAITING_APPROVAL", "SUCCEEDED", "FAILED"}:
            proof = [
                e
                for e in events
                if e.event_key == f"research:{task.task_id}:{kind}:{record_id}"
            ]
            require(
                len(proof) == 1 and proof[0].details.research_digest == record["digest"]
            )
    parsed_calls = [ResearchModelCall.model_validate(call) for call in calls]
    require(len({call.call_id for call in parsed_calls}) == len(parsed_calls))
    for call in parsed_calls:
        require(call.task_id == task.task_id)
        require(call.call_id == research_id(task.task_id, "analysis:" + call.paper_key))
    manifest_key = ("manifest", str(research_id(task.task_id, "manifest")))
    manifest = None
    if manifest_key in by_record:
        manifest = RetrievalManifest.model_validate(read(root + "/manifest"))
        require(
            manifest.task_id == task.task_id
            and manifest.manifest_id == UUID(manifest_key[1])
        )
        require(
            manifest.request_digest == digest(task.input)
            and digest(manifest) == by_record[manifest_key]
        )
    analyses = {}
    papers = {}
    if manifest:
        for paper in manifest.papers:
            papers.setdefault(paper.paper_key, paper)
    for (kind, record_id), expected_digest in by_record.items():
        if kind != "analysis":
            continue
        analysis = ResearchAnalysis.model_validate(
            read(root + f"/analyses/{record_id}")
        )
        require(
            analysis.task_id == task.task_id and str(analysis.analysis_id) == record_id
        )
        require(digest(analysis) == expected_digest and analysis.paper_key in papers)
        paper = papers[analysis.paper_key]
        require(analysis.content_digest == digest(paper))
        require(
            paper.abstract is not None
            and paper.abstract.startswith(analysis.input_text)
        )
        require(
            analysis.input_truncated == (len(analysis.input_text) < len(paper.abstract))
        )
        analyses[analysis.analysis_id] = analysis
    for call in parsed_calls:
        if call.status == "SUCCEEDED":
            analysis = analyses.get(call.call_id)
            require(
                analysis is not None
                and analysis.provider == call.provider
                and analysis.model == call.model
            )
            require(
                analysis.usage == call.usage
                and digest(analysis.input_text) == call.input_digest
            )
    preparation_key = ("preparation", str(task.task_id))
    if preparation_key in by_record:
        prepared = ResearchPreparation.model_validate(read(root + "/preparation"))
        require(digest(prepared) == by_record[preparation_key] and manifest is not None)
        require(
            prepared.manifest_id == manifest.manifest_id
            and prepared.manifest_digest == digest(manifest)
        )
        require(prepared.subscription_id == task.input.subscription_id)
        require(
            prepared.processing_profile_version == task.input.processing_profile_version
        )
        require(all(analyses.get(a.analysis_id) == a for a in prepared.analyses))
        require(len(prepared.analyses) == len(analyses))
        if prepared.mail:
            require(prepared.mail.recipient == task.input.recipient)
            require(all(preview.arguments == prepared.mail for preview in previews))
        if isinstance(task.result, PaperResearchResult):
            require(task.result.prepared == prepared)
    for failure in failures:
        require(
            isinstance(failure, dict)
            and failure.get("reason_code") in ResearchFailure.CODES
        )
        require(set(failure) == {"paper_digest", "reason_code", "call_id"})
        require(
            isinstance(failure["paper_digest"], str)
            and len(failure["paper_digest"]) == 64
        )
        require(all(char in "0123456789abcdef" for char in failure["paper_digest"]))
        require(
            failure["call_id"] is None
            or str(UUID(failure["call_id"])) == failure["call_id"]
        )
    return {
        "records": records,
        "source": manifest.source if manifest else None,
        "retrieval_mode": manifest.retrieval_mode if manifest else None,
        "source_captured_at": manifest.source_captured_at.isoformat()
        if manifest and manifest.source_captured_at
        else None,
        "content_level": "abstract",
        "papers": len(manifest.papers) if manifest else None,
        "truncated": manifest.truncated if manifest else None,
        "model_calls": [
            call.model_dump(mode="json", exclude={"paper_key"}) for call in parsed_calls
        ],
        "failures": failures,
        "usage_unknown_calls": sum(call.usage is None for call in parsed_calls),
        "uncertain_calls": sum(
            call.status in {"STARTED", "OUTCOME_UNKNOWN"} for call in parsed_calls
        ),
        "meaning": (
            "Saved call facts and located quotes do not prove semantic "
            "correctness or final provider billing."
        ),
    }
