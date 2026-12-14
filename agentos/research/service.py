"""Bounded research preparation; approval resume never uses source or model APIs."""

from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import NAMESPACE_URL, UUID, uuid5

from agentos.contracts import (
    BusinessConflictError,
    TaskResumeConflictError,
    TaskStorageError,
    WorkflowConfigurationError,
)
from agentos.models import (
    AbsoluteResearchWindow,
    MockMailArguments,
    PaperResearchInput,
    ResearchAnalysis,
    ResearchBatch,
    ResearchModelCall,
    ResearchPreparation,
    ResearchStats,
    RetrievalManifest,
)
from agentos.research.analyzers import locate_evidence
from agentos.research.contracts import ResearchFailure, digest


def research_id(task_id: UUID, step: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"agentos:v1:research:{task_id}:{step}")


class ResearchService:
    def __init__(self, repository, tasks, triggers, settings, source, analyzer):
        self.repository, self.tasks, self.triggers = repository, tasks, triggers
        self.settings, self.source, self.analyzer = settings, source, analyzer

    def validate_new_task(self):
        if self.settings.research_mode == "disabled":
            raise WorkflowConfigurationError("New research tasks are disabled")
        if self.settings.research_mode == "online" and (
            self.settings.model_api_key is None
            or not self.settings.model_api_key.get_secret_value().strip()
        ):
            raise WorkflowConfigurationError(
                "Research model credentials are unavailable"
            )
        if self.settings.research_mode == "online" and any(
            ord(char) < 32 or ord(char) == 127
            for char in self.settings.model_api_key.get_secret_value()
        ):
            raise WorkflowConfigurationError("Research model credentials are invalid")
        if hasattr(self.source, "validate_new_task"):
            self.source.validate_new_task()

    def _task(self, task_id, request):
        task = self.tasks.get(task_id)
        if task is None or task.task_type != "paper_research" or task.input != request:
            raise TaskResumeConflictError("Research request does not match its task")
        return task

    def _manifest(self, task_id):
        value = self.repository.get("manifest", research_id(task_id, "manifest"))
        if value is None or value.task_id != task_id:
            raise TaskResumeConflictError("Research manifest is missing")
        return value

    def collect(self, task_id: UUID, request: PaperResearchInput) -> RetrievalManifest:
        task = self._task(task_id, request)
        manifest_id = research_id(task_id, "manifest")
        if (saved := self.repository.get("manifest", manifest_id)) is not None:
            if saved.task_id != task_id or saved.request_digest != digest(request):
                raise TaskResumeConflictError("Manifest input changed")
            return saved
        now = datetime.now(UTC)
        deadline_at = now + timedelta(
            seconds=self.settings.research_batch_timeout_seconds
        )
        if isinstance(request.window, AbsoluteResearchWindow):
            start_at, end_at = request.window.start_at, request.window.end_at
        else:
            records = self.triggers.list(task_id=task_id, limit=2)
            if len(records) > 1:
                raise TaskStorageError("Research task has multiple triggers")
            end_at = records[0].scheduled_for if records else task.created_at
            start_at = end_at - timedelta(hours=request.window.hours)
        try:
            query, papers, total = self.source.search(
                request,
                start_at,
                end_at,
                deadline=monotonic() + self.settings.research_batch_timeout_seconds,
            )
            manifest = RetrievalManifest(
                manifest_id=manifest_id,
                task_id=task_id,
                source=self.source.name,
                retrieval_mode=self.source.retrieval_mode,
                source_captured_at=getattr(self.source, "captured_at", None),
                request_digest=digest(request),
                start_at=start_at,
                end_at=end_at,
                retrieved_at=now,
                deadline_at=deadline_at,
                query=query,
                papers=papers,
                total_results=total,
                truncated=total > len(papers),
            )
        except ResearchFailure as exc:
            self.repository.fail(task_id, "source", exc, None)
            raise
        self.repository.save("manifest", manifest_id, task_id, manifest)
        return manifest

    def _deadline(self, manifest):
        left = (manifest.deadline_at - datetime.now(UTC)).total_seconds()
        if left <= 0:
            raise ResearchFailure("DEADLINE_EXCEEDED")
        return monotonic() + min(left, self.settings.research_request_timeout_seconds)

    def analyze(self, task_id: UUID, request: PaperResearchInput) -> ResearchBatch:
        self._task(task_id, request)
        manifest = self._manifest(task_id)
        if (saved := self.repository.get("batch", task_id)) is not None:
            if saved.task_id != task_id or saved.manifest_id != manifest.manifest_id:
                raise TaskResumeConflictError("Research batch binding changed")
            return saved
        ids, seen = [], set()
        duplicates = filtered = 0
        for paper in manifest.papers:
            haystack = (paper.title + " " + (paper.abstract or "")).casefold()
            matched = any(term.casefold() in haystack for term in request.keywords)
            matched = matched and (
                not request.categories
                or bool(set(request.categories) & set(paper.categories))
            )
            matched = (
                matched and manifest.start_at <= paper.published_at <= manifest.end_at
            )
            if not matched or paper.abstract is None:
                filtered += 1
                continue
            if paper.paper_key in seen:
                duplicates += 1
                continue
            seen.add(paper.paper_key)
            if len(ids) >= request.max_papers:
                filtered += 1
                continue
            call_id = research_id(task_id, "analysis:" + paper.paper_key)
            started = False
            acquired = False
            usage = None
            try:
                self._deadline(manifest)
                claim = self.repository.claim(
                    request,
                    paper.paper_key,
                    task_id,
                    simulation=self.analyzer.provider == "fake",
                )
                if claim == "DUPLICATE":
                    duplicates += 1
                    continue
                if claim == "OWN":
                    analysis = self.repository.get("analysis", call_id)
                    self._validate_analysis(analysis, paper, task_id)
                    ids.append(call_id)
                    continue
                acquired = True
                text = paper.abstract[: self.settings.research_max_input_chars].rstrip()
                call = ResearchModelCall(
                    call_id=call_id,
                    task_id=task_id,
                    paper_key=paper.paper_key,
                    input_digest=digest(text),
                    config_digest=digest(
                        {
                            "provider": self.analyzer.provider,
                            "model": self.analyzer.model,
                            "prompt": "v1",
                            "schema": 1,
                            "task_input_digest": digest(request),
                            "paper_digest": digest(paper),
                            "endpoint_digest": digest(self.settings.model_base_url),
                            "max_output_tokens": (
                                self.settings.research_max_output_tokens
                            ),
                        }
                    ),
                    provider=self.analyzer.provider,
                    model=self.analyzer.model,
                    status="STARTED",
                    created_at=datetime.now(UTC),
                )
                self.repository.start_call(
                    call,
                    daily_limit=self.settings.research_daily_call_limit,
                    task_limit=request.max_papers,
                )
                started = True
                draft, usage, reported_model = self.analyzer.analyze(
                    paper, text, request.keywords, deadline=self._deadline(manifest)
                )
                analysis = ResearchAnalysis(
                    analysis_id=call_id,
                    task_id=task_id,
                    paper_key=paper.paper_key,
                    content_digest=digest(paper),
                    provider=self.analyzer.provider,
                    model=self.analyzer.model,
                    reported_model=reported_model,
                    input_text=text,
                    input_truncated=len(text) < len(paper.abstract),
                    draft=draft,
                    evidence=locate_evidence(draft, text),
                    usage=usage,
                    created_at=datetime.now(UTC),
                )
                self.repository.complete(
                    request, analysis, simulation=self.analyzer.provider == "fake"
                )
                ids.append(call_id)
            except (TaskStorageError, BusinessConflictError):
                raise
            except ResearchFailure as exc:
                if exc.usage is None:
                    exc.usage = usage
                if acquired:
                    self.repository.fail(
                        task_id, paper.paper_key, exc, call_id if started else None
                    )
                else:
                    self.repository.fail(
                        task_id, "blocked:" + paper.paper_key, exc, None
                    )
                raise
            except Exception:
                failure = ResearchFailure("MODEL_INVALID")
                if acquired:
                    self.repository.fail(
                        task_id, paper.paper_key, failure, call_id if started else None
                    )
                raise failure from None
        batch = ResearchBatch(
            task_id=task_id,
            manifest_id=manifest.manifest_id,
            analysis_ids=tuple(ids),
            stats=ResearchStats(
                fetched=len(manifest.papers),
                processed=len(ids),
                duplicates=duplicates,
                filtered=filtered,
                truncated=manifest.truncated,
            ),
        )
        self.repository.save("batch", task_id, task_id, batch)
        return batch

    @staticmethod
    def _validate_analysis(analysis, paper, task_id):
        if (
            analysis is None
            or analysis.task_id != task_id
            or analysis.paper_key != paper.paper_key
            or analysis.content_digest != digest(paper)
        ):
            raise TaskResumeConflictError("Research analysis does not match its source")
        analysis = ResearchAnalysis.model_validate(analysis.model_dump())
        if paper.abstract is None or not paper.abstract.startswith(analysis.input_text):
            raise TaskResumeConflictError("Analysis input does not match its snapshot")
        if analysis.input_truncated != (len(analysis.input_text) < len(paper.abstract)):
            raise TaskResumeConflictError("Analysis truncation is inconsistent")

    def prepare(
        self, task_id: UUID, request: PaperResearchInput
    ) -> ResearchPreparation:
        self._task(task_id, request)
        manifest = self._manifest(task_id)
        batch = self.repository.get("batch", task_id)
        if (
            batch is None
            or batch.task_id != task_id
            or batch.manifest_id != manifest.manifest_id
        ):
            raise TaskResumeConflictError("Research batch is missing")
        papers = {}
        for paper in manifest.papers:
            papers.setdefault(paper.paper_key, paper)
        analyses = tuple(
            self.repository.get("analysis", key) for key in batch.analysis_ids
        )
        for analysis in analyses:
            if analysis is None or analysis.paper_key not in papers:
                raise TaskResumeConflictError("Research analysis is missing")
            self._validate_analysis(analysis, papers[analysis.paper_key], task_id)
            self.repository.validate_completed(request, analysis)
        mail = self._render(request, manifest, analyses, papers) if analyses else None
        preparation = ResearchPreparation(
            manifest_id=manifest.manifest_id,
            manifest_digest=digest(manifest),
            subscription_id=request.subscription_id,
            processing_profile_version=request.processing_profile_version,
            stats=batch.stats,
            analyses=analyses,
            mail=mail,
        )
        self.repository.save("preparation", task_id, task_id, preparation)
        return preparation

    @staticmethod
    def _render(request, manifest, analyses, papers):
        mode = (
            "真实模型" if all(a.provider != "fake" for a in analyses) else "Fake 回放"
        )
        lines = [f"AgentOS 研究简报｜{mode}｜仅依据作者摘要", ""]
        lines.append(
            f"论文来源：{manifest.source}；检索方式：{manifest.retrieval_mode}"
        )
        if manifest.source_captured_at is not None:
            lines.append(f"原始快照采集时间：{manifest.source_captured_at.isoformat()}")
        if manifest.truncated:
            lines.append("检索已达到候选上限，本批不代表全部论文。")
        for index, analysis in enumerate(analyses, 1):
            paper = papers[analysis.paper_key]
            lines.extend(
                [
                    f"{index}. {paper.title}",
                    "、".join(paper.authors),
                    paper.url
                    if paper.source == "arxiv"
                    else "离线合成样例（非真实论文）",
                    f"模型：{analysis.model}；依据：作者摘要",
                ]
            )
            for evidence in analysis.evidence:
                lines.extend(
                    [
                        f"{evidence.field}：{evidence.text}",
                        f"依据 [{evidence.start}:{evidence.end}]：{evidence.quote}",
                    ]
                )
            for field, label in (
                ("research_question", "研究问题"),
                ("method", "方法"),
                ("contributions", "贡献"),
                ("limitations", "局限"),
            ):
                if not getattr(analysis.draft, field):
                    lines.append(f"{label}：原摘要未说明。")
            lines.append("引用定位校验不等于事实支持关系已获人工确认。")
            if analysis.input_truncated:
                lines.append("输入摘要已按长度限制截断。")
            lines.append("")
        return MockMailArguments(
            recipient=request.recipient,
            subject=f"研究简报：{len(analyses)} 篇新论文（{mode}）",
            body="\n".join(lines).strip(),
        )

    def validate_preparation(
        self, task_id: UUID, request: PaperResearchInput, prepared: ResearchPreparation
    ):
        self._task(task_id, request)
        prepared = ResearchPreparation.model_validate(prepared.model_dump())
        if self.repository.get("preparation", task_id) != prepared:
            raise TaskResumeConflictError(
                "Research preparation differs from saved facts"
            )
        manifest = self._manifest(task_id)
        if (
            prepared.manifest_id != manifest.manifest_id
            or prepared.manifest_digest != digest(manifest)
            or manifest.request_digest != digest(request)
        ):
            raise TaskResumeConflictError("Research manifest binding changed")
        if (
            prepared.subscription_id != request.subscription_id
            or prepared.processing_profile_version != request.processing_profile_version
        ):
            raise TaskResumeConflictError("Research subscription binding changed")
        if prepared.mail is not None and prepared.mail.recipient != request.recipient:
            raise TaskResumeConflictError("Research recipient changed")
        batch = self.repository.get("batch", task_id)
        if (
            batch is None
            or batch.stats != prepared.stats
            or batch.analysis_ids != tuple(a.analysis_id for a in prepared.analyses)
        ):
            raise TaskResumeConflictError("Research batch binding changed")
        papers = {paper.paper_key: paper for paper in reversed(manifest.papers)}
        for analysis in prepared.analyses:
            if (
                self.repository.get("analysis", analysis.analysis_id) != analysis
                or analysis.paper_key not in papers
            ):
                raise TaskResumeConflictError("Saved research analysis changed")
            self._validate_analysis(analysis, papers[analysis.paper_key], task_id)
            self.repository.validate_completed(request, analysis)
