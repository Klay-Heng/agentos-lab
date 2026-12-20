"""Shared validated task, approval, operation, and workflow payloads."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AnyHttpUrl,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from agentos.core.paper_identity import (
    PAPER_ITEM_KEY_MAX_LENGTH,
    normalize_paper_identity,
)
from agentos.core.tool_identity import tool_request_digest

TaskType = Literal[
    "demo_echo", "demo_tool", "demo_memory", "paper_briefing", "paper_research"
]
ToolName = Literal["mock_echo", "mock_notify", "mock_blocked", "mock_send_mail"]
Text = Annotated[
    str,
    StringConstraints(
        strict=True, strip_whitespace=True, min_length=1, max_length=2000
    ),
]
RequestDigest = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")
]
CallKey = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[a-z][a-z0-9_]{0,63}$")
]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TimedRecord(ContractModel):
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def normalize_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_times(self) -> Self:
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot precede created_at")
        return self


class TaskStatus(StrEnum):
    CREATED = "CREATED"
    READY = "READY"
    WAITING_RESOURCE = "WAITING_RESOURCE"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class GovernanceDecision(StrEnum):
    ALLOW = "ALLOW"
    CONFIRM = "CONFIRM"
    DENY = "DENY"


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ApprovalDecision(StrEnum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ToolOperationStatus(StrEnum):
    PENDING = "PENDING"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class TaskInput(ContractModel):
    text: Text


class TaskResult(ContractModel):
    text: Text


class DemoToolInput(ContractModel):
    """Tool selection is public; its policy is server owned."""

    tool_name: Literal["mock_echo", "mock_notify", "mock_blocked"]
    text: Text


class DemoToolResult(ContractModel):
    tool_name: ToolName
    operation_id: UUID
    executed: StrictBool
    text: Text
    reason: Text | None = None

    @model_validator(mode="after")
    def validate_execution(self) -> Self:
        if not self.executed and self.reason is None:
            raise ValueError("A skipped tool requires a reason")
        if self.executed and self.reason is not None:
            raise ValueError("An executed tool cannot contain a rejection reason")
        return self


class PaperInput(ContractModel):
    title: Text
    abstract: Text | None = None
    doi: Text | None = None
    url: AnyHttpUrl | None = None

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        normalize_paper_identity(
            title=self.title,
            abstract=self.abstract,
            doi=self.doi,
            url=str(self.url) if self.url is not None else None,
        )
        return self


class DemoMemoryInput(ContractModel):
    items: Annotated[tuple[PaperInput, ...], Field(min_length=1, max_length=100)]


ItemKey = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=PAPER_ITEM_KEY_MAX_LENGTH),
]
ListLimit = Annotated[int, Field(strict=True, ge=1, le=100)]
MemoryScope = Literal["papers", "paper_briefing:v1"]
MailAddress = Annotated[
    str,
    StringConstraints(
        strict=True,
        strip_whitespace=True,
        max_length=254,
        pattern=r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}$",
    ),
]
MailSubject = Annotated[
    str,
    StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=200),
]
MailBody = Annotated[
    str,
    StringConstraints(
        strict=True, strip_whitespace=True, min_length=1, max_length=100000
    ),
]


class PaperBriefingInput(ContractModel):
    dataset: Literal["security_demo", "security_rejected", "security_empty"] = (
        "security_demo"
    )
    recipient: MailAddress
    keywords: Annotated[tuple[Text, ...], Field(min_length=1, max_length=10)] = (
        "security",
        "cybersecurity",
        "privacy",
    )
    max_papers: Annotated[int, Field(strict=True, ge=1, le=20)] = 10


class PaperSummary(ContractModel):
    item_key: ItemKey
    title: Text
    summary: Annotated[
        str,
        StringConstraints(
            strict=True, strip_whitespace=True, min_length=1, max_length=4000
        ),
    ]


class MockMailArguments(ContractModel):
    recipient: MailAddress
    subject: MailSubject
    body: MailBody

    @field_validator("subject")
    @classmethod
    def single_line_subject(cls, value: str) -> str:
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Mail subject must be a single line")
        return value


class MockMailResult(ContractModel):
    message_id: UUID
    mock: Literal[True] = True


class MailExecutionResult(ContractModel):
    operation_id: UUID
    executed: StrictBool
    result: MockMailResult | None = None
    reason: Text | None = None

    @model_validator(mode="after")
    def validate_execution(self) -> Self:
        if self.executed:
            if self.result is None or self.reason is not None:
                raise ValueError("Executed mail requires only a receipt")
        elif self.result is not None or self.reason is None:
            raise ValueError("Skipped mail requires only a reason")
        return self


class BriefingStats(ContractModel):
    fetched: Annotated[int, Field(strict=True, ge=0, le=100)]
    matched: Annotated[int, Field(strict=True, ge=0, le=100)]
    filtered: Annotated[int, Field(strict=True, ge=0, le=100)]
    processed: Annotated[int, Field(strict=True, ge=0, le=20)]
    duplicates: Annotated[int, Field(strict=True, ge=0, le=100)]
    busy: Annotated[int, Field(strict=True, ge=0, le=100)]

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        if self.fetched != self.matched + self.filtered:
            raise ValueError("Fetched count must equal matched plus filtered")
        if self.matched != self.processed + self.duplicates + self.busy:
            raise ValueError(
                "Matched count must equal processed plus duplicates plus busy"
            )
        return self


class PreparedBriefing(ContractModel):
    stats: BriefingStats
    summaries: Annotated[tuple[PaperSummary, ...], Field(max_length=20)] = ()
    mail: MockMailArguments | None = None

    @model_validator(mode="after")
    def validate_preparation(self) -> Self:
        if len(self.summaries) != self.stats.processed:
            raise ValueError("Prepared summaries must match processed count")
        if len({summary.item_key for summary in self.summaries}) != len(self.summaries):
            raise ValueError("Prepared summaries must have unique identities")
        if bool(self.summaries) != (self.mail is not None):
            raise ValueError("Only a nonempty briefing has mail arguments")
        return self


class PaperBriefingResult(ContractModel):
    status: Literal["MOCK_SENT", "REJECTED", "NO_NEW_ITEMS"]
    prepared: PreparedBriefing
    executed: StrictBool
    approval_id: UUID | None = None
    operation_id: UUID | None = None
    receipt: MockMailResult | None = None
    reason: Text | None = None

    @model_validator(mode="after")
    def validate_delivery(self) -> Self:
        if self.status == "NO_NEW_ITEMS":
            if (
                self.prepared.mail is not None
                or self.executed
                or any(
                    value is not None
                    for value in (self.approval_id, self.operation_id, self.receipt)
                )
            ):
                raise ValueError("No-new-items cannot contain a send operation")
        else:
            if (
                self.prepared.mail is None
                or self.approval_id is None
                or self.operation_id is None
            ):
                raise ValueError("A send outcome requires the frozen mail and binding")
            if self.status == "MOCK_SENT":
                if not self.executed or self.receipt is None or self.reason is not None:
                    raise ValueError("Mock sent requires execution and receipt")
            elif self.executed or self.receipt is not None or self.reason is None:
                raise ValueError("Rejected mail requires a reason and no execution")
        return self


class MemoryItemOutcome(ContractModel):
    item_key: ItemKey
    status: Literal["PROCESSED", "DUPLICATE", "BUSY"]
    task_id: UUID
    result: TaskResult | None = None

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if (self.status == "BUSY") != (self.result is None):
            raise ValueError("Only BUSY has no completed result")
        return self


class DemoMemoryResult(ContractModel):
    items: Annotated[tuple[MemoryItemOutcome, ...], Field(min_length=1, max_length=100)]
    processed: Annotated[int, Field(strict=True, ge=0)]
    duplicates: Annotated[int, Field(strict=True, ge=0)]
    busy: Annotated[int, Field(strict=True, ge=0)]

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        for field, status in (
            ("processed", "PROCESSED"),
            ("duplicates", "DUPLICATE"),
            ("busy", "BUSY"),
        ):
            if getattr(self, field) != sum(
                item.status == status for item in self.items
            ):
                raise ValueError("Memory counts must match item outcomes")
        return self


ResearchText = Annotated[
    str,
    StringConstraints(
        strict=True, strip_whitespace=True, min_length=1, max_length=20000
    ),
]
ResearchSlug = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
]


class AbsoluteResearchWindow(ContractModel):
    kind: Literal["absolute"]
    start_at: AwareDatetime
    end_at: AwareDatetime

    @field_validator("start_at", "end_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if not 0 < (self.end_at - self.start_at).total_seconds() <= 366 * 86400:
            raise ValueError("Research window must span at most 366 days")
        return self


class RelativeResearchWindow(ContractModel):
    kind: Literal["relative"] = "relative"
    hours: Annotated[int, Field(strict=True, ge=1, le=8784)] = 24


class PaperResearchInput(ContractModel):
    subscription_id: ResearchSlug
    processing_profile_version: ResearchSlug = "v1"
    recipient: MailAddress
    keywords: Annotated[tuple[Text, ...], Field(min_length=1, max_length=10)]
    categories: Annotated[
        tuple[
            Annotated[
                str,
                StringConstraints(
                    strict=True, pattern=r"^[a-z][a-z0-9-]*(?:\.[A-Za-z0-9-]+)?$"
                ),
            ],
            ...,
        ],
        Field(max_length=5),
    ] = ()
    window: Annotated[
        AbsoluteResearchWindow | RelativeResearchWindow, Field(discriminator="kind")
    ] = Field(default_factory=RelativeResearchWindow)
    max_papers: Annotated[int, Field(strict=True, ge=1, le=5)] = 3

    @field_validator("keywords")
    @classmethod
    def literal_keywords(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(
            len(value) > 120 or any(ord(c) < 32 or c in '\\"' for c in value)
            for value in values
        ):
            raise ValueError("Keywords must be bounded literal phrases without quotes")
        if len({value.casefold() for value in values}) != len(values):
            raise ValueError("Keywords must be unique")
        return values


class ResearchPaper(ContractModel):
    source: Literal["arxiv", "fake"] = "arxiv"
    arxiv_id: Annotated[
        str,
        StringConstraints(
            strict=True,
            pattern=r"^(?:[0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})v[1-9][0-9]*$",
        ),
    ]
    title: Text
    abstract: ResearchText | None = None
    authors: Annotated[tuple[Text, ...], Field(min_length=1, max_length=200)]
    categories: Annotated[tuple[Text, ...], Field(min_length=1, max_length=30)]
    published_at: AwareDatetime
    updated_at: AwareDatetime
    doi: Text | None = None
    license_url: (
        Annotated[str, StringConstraints(strict=True, max_length=2000)] | None
    ) = None

    @field_validator("published_at", "updated_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.updated_at < self.published_at:
            raise ValueError("Paper update cannot precede publication")
        return self

    @property
    def paper_key(self) -> str:
        return self.source + ":" + self.arxiv_id.rsplit("v", 1)[0]

    @property
    def url(self) -> str:
        return "https://arxiv.org/abs/" + self.arxiv_id


class ResearchSourceSnapshot(ContractModel):
    schema_version: Literal[1] = 1
    source: Literal["arxiv"] = "arxiv"
    query: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=5000)]
    captured_at: AwareDatetime
    total_results: Annotated[int, Field(strict=True, ge=0)]
    papers: Annotated[tuple[ResearchPaper, ...], Field(max_length=50)]

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.total_results < len(self.papers) or any(
            p.source != "arxiv" for p in self.papers
        ):
            raise ValueError("Invalid real-paper snapshot")
        return self


class RetrievalManifest(ContractModel):
    manifest_id: UUID
    task_id: UUID
    source: Literal["arxiv", "fake"]
    retrieval_mode: Literal["live", "replay", "synthetic"] = "live"
    source_captured_at: AwareDatetime | None = None
    request_digest: RequestDigest
    start_at: AwareDatetime
    end_at: AwareDatetime
    retrieved_at: AwareDatetime
    deadline_at: AwareDatetime
    query: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=5000)]
    total_results: Annotated[int, Field(strict=True, ge=0)]
    truncated: StrictBool
    papers: Annotated[tuple[ResearchPaper, ...], Field(max_length=50)]

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.start_at >= self.end_at or self.deadline_at <= self.retrieved_at:
            raise ValueError("Manifest times are inconsistent")
        if self.total_results < len(self.papers):
            raise ValueError("Manifest total cannot be smaller than returned papers")
        if self.truncated != (self.total_results > len(self.papers)):
            raise ValueError("Manifest truncation must agree with total")
        if any(p.source != self.source for p in self.papers):
            raise ValueError("Manifest and paper source must match")
        if self.retrieval_mode == "replay" and self.source_captured_at is None:
            raise ValueError("Replay must disclose the source capture time")
        return self


class ResearchClaim(ContractModel):
    text: Annotated[
        str,
        StringConstraints(
            strict=True, strip_whitespace=True, min_length=1, max_length=1500
        ),
    ]
    quote: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=2000)]


class ResearchDraft(ContractModel):
    overview: ResearchClaim
    research_question: ResearchClaim | None = None
    method: ResearchClaim | None = None
    contributions: Annotated[tuple[ResearchClaim, ...], Field(max_length=3)] = ()
    limitations: Annotated[tuple[ResearchClaim, ...], Field(max_length=3)] = ()
    relevance: ResearchClaim


class ResearchEvidence(ResearchClaim):
    field: Annotated[
        str, StringConstraints(strict=True, pattern=r"^[a-z_]+(?:\.[0-9]+)?$")
    ]
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, ge=1)]


class ModelUsage(ContractModel):
    input_tokens: Annotated[int, Field(strict=True, ge=0)]
    output_tokens: Annotated[int, Field(strict=True, ge=0)]


class ResearchAnalysis(ContractModel):
    analysis_id: UUID
    task_id: UUID
    paper_key: Text
    content_digest: RequestDigest
    provider: Literal["fake", "deepseek", "openai_compatible"]
    model: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    reported_model: (
        Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
        | None
    ) = None
    prompt_version: Literal["v1"] = "v1"
    schema_version: Literal[1] = 1
    content_level: Literal["abstract"] = "abstract"
    input_truncated: StrictBool = False
    input_text: ResearchText
    draft: ResearchDraft
    evidence: Annotated[
        tuple[ResearchEvidence, ...], Field(min_length=2, max_length=10)
    ]
    usage: ModelUsage | None = None
    created_at: AwareDatetime

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        claims = {"overview": self.draft.overview, "relevance": self.draft.relevance}
        for field in ("research_question", "method"):
            if (claim := getattr(self.draft, field)) is not None:
                claims[field] = claim
        for field in ("contributions", "limitations"):
            claims.update(
                {
                    f"{field}.{i}": claim
                    for i, claim in enumerate(getattr(self.draft, field))
                }
            )
        if (
            len(self.evidence) != len(claims)
            or {e.field for e in self.evidence} != claims.keys()
        ):
            raise ValueError("Every claim requires exactly one located evidence")
        for e in self.evidence:
            if (
                not e.start < e.end <= len(self.input_text)
                or self.input_text[e.start : e.end] != e.quote
            ):
                raise ValueError("Evidence does not match the saved input")
            if claims[e.field].text != e.text or claims[e.field].quote != e.quote:
                raise ValueError("Evidence must match its claim")
        return self


class ResearchStats(ContractModel):
    fetched: Annotated[int, Field(strict=True, ge=0, le=50)]
    processed: Annotated[int, Field(strict=True, ge=0, le=5)]
    duplicates: Annotated[int, Field(strict=True, ge=0, le=50)]
    filtered: Annotated[int, Field(strict=True, ge=0, le=50)]
    truncated: StrictBool

    @model_validator(mode="after")
    def counts(self) -> Self:
        if self.fetched != self.processed + self.duplicates + self.filtered:
            raise ValueError("Research counts must account for every candidate")
        return self


ResearchReason = Literal[
    "SOURCE_UNAVAILABLE",
    "SOURCE_INVALID",
    "MODEL_UNAVAILABLE",
    "MODEL_INVALID",
    "MODEL_REFUSED",
    "MODEL_INCOMPLETE",
    "OUTCOME_UNKNOWN",
    "BUDGET_EXHAUSTED",
    "DEADLINE_EXCEEDED",
    "ITEM_BLOCKED",
    "INVALID_EVIDENCE",
]


class ResearchModelCall(ContractModel):
    call_id: UUID
    task_id: UUID
    paper_key: Text
    input_digest: RequestDigest
    config_digest: RequestDigest
    provider: Literal["fake", "deepseek", "openai_compatible"]
    model: Text
    status: Literal["STARTED", "SUCCEEDED", "FAILED", "OUTCOME_UNKNOWN"]
    usage: ModelUsage | None = None
    reason_code: ResearchReason | None = None
    created_at: AwareDatetime
    finished_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def state(self) -> Self:
        if (self.status == "STARTED") != (self.finished_at is None):
            raise ValueError("Only started calls have no completion time")
        if (self.status in {"FAILED", "OUTCOME_UNKNOWN"}) != (
            self.reason_code is not None
        ):
            raise ValueError("Failed and uncertain calls require a safe reason")
        return self


class ResearchPreparation(ContractModel):
    version: Literal[1] = 1
    manifest_id: UUID
    manifest_digest: RequestDigest
    subscription_id: ResearchSlug
    processing_profile_version: ResearchSlug
    stats: ResearchStats
    analyses: Annotated[tuple[ResearchAnalysis, ...], Field(max_length=5)] = ()
    mail: MockMailArguments | None = None

    @model_validator(mode="after")
    def counts(self) -> Self:
        if len(self.analyses) != self.stats.processed or bool(self.analyses) != (
            self.mail is not None
        ):
            raise ValueError("Research preparation must match its analyses")
        if len({a.paper_key for a in self.analyses}) != len(self.analyses):
            raise ValueError("Research analyses must have unique paper identities")
        return self


class ResearchBatch(ContractModel):
    task_id: UUID
    manifest_id: UUID
    analysis_ids: Annotated[tuple[UUID, ...], Field(max_length=5)]
    stats: ResearchStats

    @model_validator(mode="after")
    def count(self) -> Self:
        if len(self.analysis_ids) != self.stats.processed or len(
            set(self.analysis_ids)
        ) != len(self.analysis_ids):
            raise ValueError("Research batch analysis count is inconsistent")
        return self


class PaperResearchResult(PaperBriefingResult):
    prepared: ResearchPreparation


WorkflowInput = (
    TaskInput
    | DemoToolInput
    | DemoMemoryInput
    | PaperBriefingInput
    | PaperResearchInput
)
WorkflowResult = (
    TaskResult
    | DemoToolResult
    | DemoMemoryResult
    | PaperBriefingResult
    | PaperResearchResult
)
_INPUT_MODELS = {
    "demo_echo": TaskInput,
    "demo_tool": DemoToolInput,
    "demo_memory": DemoMemoryInput,
    "paper_briefing": PaperBriefingInput,
    "paper_research": PaperResearchInput,
}
_RESULT_MODELS = {
    "demo_echo": TaskResult,
    "demo_tool": DemoToolResult,
    "demo_memory": DemoMemoryResult,
    "paper_briefing": PaperBriefingResult,
    "paper_research": PaperResearchResult,
}


class CreateTaskRequest(ContractModel):
    # Preserve existing serialized templates and trigger digests at priority zero.
    priority: int = Field(
        default=0, strict=True, ge=0, le=100, exclude_if=lambda x: x == 0
    )
    task_type: TaskType
    input: WorkflowInput

    @model_validator(mode="after")
    def validate_input_type(self) -> Self:
        expected = _INPUT_MODELS[self.task_type]
        if not isinstance(self.input, expected):
            raise ValueError("input does not match task_type")
        return self


class TaskError(ContractModel):
    """Runtime supplies a safe summary, never the raw exception traceback."""

    code: Literal["WORKFLOW_EXECUTION_FAILED"]
    message: Annotated[str, StringConstraints(strict=True, min_length=1)]


class Task(TimedRecord):
    """Validated snapshot; Runtime constructs a new snapshot for each update."""

    task_id: UUID
    thread_id: UUID
    task_type: TaskType
    status: TaskStatus
    input: WorkflowInput
    result: WorkflowResult | None = None
    error: TaskError | None = None

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        if self.task_id == self.thread_id:
            raise ValueError("task_id and thread_id must be distinct")
        expected_input = _INPUT_MODELS[self.task_type]
        if not isinstance(self.input, expected_input):
            raise ValueError("input does not match task_type")
        if self.status == TaskStatus.SUCCEEDED:
            expected_result = _RESULT_MODELS[self.task_type]
            if not isinstance(self.result, expected_result) or self.error is not None:
                raise ValueError("SUCCEEDED requires matching result and no error")
            if isinstance(
                self.input, (PaperBriefingInput, PaperResearchInput)
            ) and isinstance(self.result, PaperBriefingResult):
                mail = self.result.prepared.mail
                if mail is not None and mail.recipient != self.input.recipient:
                    raise ValueError("Briefing recipient must match the task input")
            if isinstance(self.input, DemoToolInput) and isinstance(
                self.result, DemoToolResult
            ):
                if self.input.tool_name != self.result.tool_name:
                    raise ValueError("result tool must match input tool")
        elif self.status == TaskStatus.FAILED:
            if self.error is None or self.result is not None:
                raise ValueError("FAILED requires error and no result")
        elif self.result is not None or self.error is not None:
            raise ValueError("Nonterminal tasks cannot contain result or error")
        return self


class OperationBinding(ContractModel):
    """Persist and recheck the complete binding, not merely an approval ID."""

    task_id: UUID
    thread_id: UUID
    operation_id: UUID
    call_key: CallKey
    tool_name: ToolName
    request_digest: RequestDigest

    @model_validator(mode="after")
    def validate_context(self) -> Self:
        if self.task_id == self.thread_id:
            raise ValueError("task_id and thread_id must be distinct")
        return self


class ToolCall(OperationBinding):
    """C constructs stable IDs/digest and verifies against persisted bindings."""

    arguments: TaskInput | MockMailArguments

    @model_validator(mode="after")
    def validate_argument_type(self) -> Self:
        if (self.tool_name == "mock_send_mail") != isinstance(
            self.arguments, MockMailArguments
        ):
            raise ValueError("Arguments do not match tool")
        if (
            self.tool_name == "mock_send_mail"
            and self.request_digest
            != tool_request_digest(
                self.tool_name, self.arguments.model_dump(mode="json")
            )
        ):
            raise ValueError("Mail arguments do not match the request digest")
        return self


class Approval(OperationBinding, TimedRecord):
    approval_id: UUID
    status: ApprovalStatus
    decision_by: Text | None = None
    reason: Text | None = None
    decided_at: AwareDatetime | None = None

    @field_validator("decided_at")
    @classmethod
    def normalize_decided_at(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        if self.status == ApprovalStatus.PENDING:
            if any(
                value is not None
                for value in (self.decision_by, self.reason, self.decided_at)
            ):
                raise ValueError("PENDING cannot contain a decision")
        else:
            if self.decision_by is None or self.decided_at is None:
                raise ValueError("A decision requires decision_by and decided_at")
            if not self.created_at <= self.decided_at <= self.updated_at:
                raise ValueError("decided_at must be within the record lifetime")
            if self.status == ApprovalStatus.REJECTED and self.reason is None:
                raise ValueError("REJECTED requires a reason")
        return self


class ApprovalDecisionRequest(ContractModel):
    decision: ApprovalDecision
    decision_by: Text
    reason: Text | None = None

    @model_validator(mode="after")
    def validate_rejection(self) -> Self:
        if self.decision == ApprovalDecision.REJECTED and self.reason is None:
            raise ValueError("REJECTED requires a reason")
        return self


class ResumeTaskRequest(ContractModel):
    """Only reference saved approval, never client-provided permission."""

    approval_id: UUID


class ToolOperationError(ContractModel):
    code: Literal["TOOL_EXECUTION_FAILED"]
    message: Text


class ToolOperation(OperationBinding, TimedRecord):
    status: ToolOperationStatus
    arguments_snapshot: MockMailArguments | None = None
    result: TaskResult | MockMailResult | None = None
    error: ToolOperationError | None = None
    started_at: AwareDatetime | None = None
    finished_at: AwareDatetime | None = None

    @field_validator("started_at", "finished_at")
    @classmethod
    def normalize_execution_time(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def validate_execution(self) -> Self:
        if (self.tool_name == "mock_send_mail") != (
            self.arguments_snapshot is not None
        ):
            raise ValueError("Only mail operations require an argument snapshot")
        if (
            self.arguments_snapshot is not None
            and self.request_digest
            != tool_request_digest(
                self.tool_name, self.arguments_snapshot.model_dump(mode="json")
            )
        ):
            raise ValueError("Mail snapshot does not match the request digest")
        if self.result is not None and (
            (self.tool_name == "mock_send_mail")
            != isinstance(self.result, MockMailResult)
        ):
            raise ValueError("Operation result does not match tool")
        if self.status == ToolOperationStatus.PENDING:
            if any(
                value is not None
                for value in (
                    self.result,
                    self.error,
                    self.started_at,
                    self.finished_at,
                )
            ):
                raise ValueError("PENDING cannot contain execution data")
            return self
        if self.started_at is None:
            raise ValueError("Claimed operations require started_at")
        if not self.created_at <= self.started_at <= self.updated_at:
            raise ValueError("started_at must be within the record lifetime")
        if self.status == ToolOperationStatus.EXECUTING:
            if any(
                value is not None
                for value in (self.result, self.error, self.finished_at)
            ):
                raise ValueError("EXECUTING cannot contain terminal execution data")
            return self
        if self.finished_at is None:
            raise ValueError("Terminal operations require finished_at")
        if not self.started_at <= self.finished_at <= self.updated_at:
            raise ValueError("finished_at must follow started_at within the lifetime")
        if self.status == ToolOperationStatus.SUCCEEDED:
            if self.result is None or self.error is not None:
                raise ValueError("SUCCEEDED requires result and no error")
        elif self.error is None or self.result is not None:
            raise ValueError("FAILED requires error and no result")
        return self


class GovernanceEvaluation(ContractModel):
    decision: GovernanceDecision
    reason: Text
    approval_id: UUID | None = None

    @model_validator(mode="after")
    def validate_approval(self) -> Self:
        if (self.decision == GovernanceDecision.CONFIRM) != (
            self.approval_id is not None
        ):
            raise ValueError("Only CONFIRM requires a persisted approval_id")
        return self


class ApprovalPreview(OperationBinding):
    approval_id: UUID
    arguments: MockMailArguments

    @model_validator(mode="after")
    def validate_preview(self) -> Self:
        if (
            self.tool_name != "mock_send_mail"
            or self.request_digest
            != tool_request_digest(
                self.tool_name, self.arguments.model_dump(mode="json")
            )
        ):
            raise ValueError("Preview must match the original mail binding")
        return self


class WorkflowCompleted(ContractModel):
    status: Literal["COMPLETED"] = "COMPLETED"
    result: WorkflowResult


class WorkflowInterrupted(ContractModel):
    status: Literal["WAITING_APPROVAL"] = "WAITING_APPROVAL"
    approval_id: UUID
    operation_id: UUID


WorkflowOutcome = Annotated[
    WorkflowCompleted | WorkflowInterrupted, Field(discriminator="status")
]

# Storage snapshots and API responses share one validated field definition.
TaskResponse = Task


class CreateScheduleRequest(ContractModel):
    task_request: CreateTaskRequest
    interval_seconds: Annotated[int, Field(strict=True, ge=1, le=31536000)]
    start_at: AwareDatetime
    enabled: StrictBool = False

    @field_validator("start_at")
    @classmethod
    def normalize_start(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class Schedule(CreateScheduleRequest, TimedRecord):
    schedule_id: UUID
    revision: Annotated[int, Field(strict=True, ge=0)] = 0
    last_accepted_for: AwareDatetime | None = None
    next_fire_at: AwareDatetime | None = None

    @field_validator("last_accepted_for", "next_fire_at")
    @classmethod
    def normalize_slots(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value else None

    def is_slot(self, value: datetime) -> bool:
        delta = value - self.start_at
        microseconds = (
            delta.days * 86400 + delta.seconds
        ) * 1000000 + delta.microseconds
        return (
            microseconds >= 0 and microseconds % (self.interval_seconds * 1000000) == 0
        )

    @model_validator(mode="after")
    def validate_slots(self) -> Self:
        for slot in (self.last_accepted_for, self.next_fire_at):
            if slot is not None and not self.is_slot(slot):
                raise ValueError("Schedule progress must use an anchored time slot")
        if (
            self.last_accepted_for is not None
            and self.next_fire_at is not None
            and self.next_fire_at <= self.last_accepted_for
        ):
            raise ValueError("next_fire_at must follow last_accepted_for")
        return self


class SetScheduleEnabledRequest(ContractModel):
    enabled: StrictBool


class FireScheduleRequest(ContractModel):
    scheduled_for: AwareDatetime

    @field_validator("scheduled_for")
    @classmethod
    def normalize_slot(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class TriggerEvent(FireScheduleRequest):
    schedule_id: UUID
    source: Literal["timer", "manual"]
    task_request: CreateTaskRequest


class TriggerRecord(TriggerEvent):
    trigger_id: UUID
    request_digest: RequestDigest
    task_id: UUID
    received_at: AwareDatetime

    @field_validator("received_at")
    @classmethod
    def normalize_received(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class TriggerAcceptance(ContractModel):
    record: TriggerRecord
    created: StrictBool


class TriggerResponse(ContractModel):
    trigger_id: UUID
    duplicate: StrictBool
    task: TaskResponse


class ProcessingStatus(StrEnum):
    PROCESSING = "PROCESSING"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"


class ItemProcessingError(ContractModel):
    code: Literal["ITEM_PROCESSING_FAILED"]
    message: Text


class ProcessedItem(TimedRecord):
    scope: MemoryScope = "papers"
    item_key: ItemKey
    identity_kind: Literal["doi", "url", "content"]
    normalized_identity: ItemKey
    identity_version: Literal[1] = 1
    task_id: UUID
    status: ProcessingStatus
    result: TaskResult | PaperSummary | None = None
    error: ItemProcessingError | None = None
    processed_at: AwareDatetime | None = None

    @field_validator("processed_at")
    @classmethod
    def normalize_processed(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value else None

    @model_validator(mode="after")
    def validate_processing(self) -> Self:
        if self.result is not None:
            if (self.scope == "paper_briefing:v1") != isinstance(
                self.result, PaperSummary
            ):
                raise ValueError("Memory result does not match processing scope")
            if (
                isinstance(self.result, PaperSummary)
                and self.result.item_key != self.item_key
            ):
                raise ValueError("Summary identity must match the processing record")
        if self.status == ProcessingStatus.PROCESSING:
            if any(
                value is not None
                for value in (self.result, self.error, self.processed_at)
            ):
                raise ValueError("PROCESSING cannot contain an outcome")
        elif self.status == ProcessingStatus.PROCESSED:
            if (
                self.result is None
                or self.error is not None
                or self.processed_at is None
            ):
                raise ValueError("PROCESSED requires result and processed_at only")
            if not self.created_at <= self.processed_at <= self.updated_at:
                raise ValueError("processed_at must be within the record lifetime")
        elif (
            self.error is None
            or self.result is not None
            or self.processed_at is not None
        ):
            raise ValueError("FAILED requires only a safe error")
        return self


class MemoryClaim(ContractModel):
    record: ProcessedItem
    acquired: StrictBool


class BriefingMemoryOutcome(ContractModel):
    item_key: ItemKey
    status: Literal["PROCESSED", "DUPLICATE", "BUSY"]
    task_id: UUID
    result: PaperSummary | None = None

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        if (self.status == "BUSY") != (self.result is None):
            raise ValueError("Only BUSY has no completed summary")
        if self.result is not None and self.result.item_key != self.item_key:
            raise ValueError("Summary identity must match the outcome")
        return self


class TaskAuditContext(ContractModel):
    approval_id: UUID
    operation_id: UUID


class AuditEventType(StrEnum):
    TASK_CREATED = "task_created"
    TASK_STARTED = "task_started"
    WORKFLOW_INTERRUPTED = "workflow_interrupted"
    WORKFLOW_RESUMED = "workflow_resumed"
    TASK_SUCCEEDED = "task_succeeded"
    TASK_FAILED = "task_failed"
    TRIGGER_ACCEPTED = "trigger_accepted"
    ITEM_CLAIMED = "item_claimed"
    ITEM_PROCESSED = "item_processed"
    ITEM_FAILED = "item_failed"
    DUPLICATE_ITEM_SKIPPED = "duplicate_item_skipped"
    ITEM_BUSY = "item_busy"
    BRIEFING_PREPARED = "briefing_prepared"
    BRIEFING_SKIPPED = "briefing_skipped"
    TOOL_POLICY_ALLOWED = "tool_policy_allowed"
    TOOL_POLICY_CONFIRMATION_REQUIRED = "tool_policy_confirmation_required"
    TOOL_POLICY_DENIED = "tool_policy_denied"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_APPROVED = "approval_approved"
    APPROVAL_REJECTED = "approval_rejected"
    TOOL_OPERATION_STARTED = "tool_operation_started"
    TOOL_OPERATION_SUCCEEDED = "tool_operation_succeeded"
    TOOL_OPERATION_FAILED = "tool_operation_failed"
    TOOL_OPERATION_REUSED = "tool_operation_reused"
    RESEARCH_MANIFEST_SAVED = "research_manifest_saved"
    RESEARCH_ITEM_CLAIMED = "research_item_claimed"
    RESEARCH_DUPLICATE = "research_duplicate"
    RESEARCH_MODEL_STARTED = "research_model_started"
    RESEARCH_MODEL_FINISHED = "research_model_finished"
    RESEARCH_ANALYSIS_SAVED = "research_analysis_saved"
    RESEARCH_BATCH_SAVED = "research_batch_saved"
    RESEARCH_PREPARED = "research_prepared"
    RESEARCH_FAILED = "research_failed"


class AuditDetails(ContractModel):
    """Allowlisted facts only: no free-form messages, raw arguments or metadata."""

    previous_status: TaskStatus | None = None
    next_status: TaskStatus | None = None
    source: Literal["timer", "manual"] | None = None
    scope: MemoryScope | None = None
    item_sha256: RequestDigest | None = None
    owner_task_id: UUID | None = None
    stats: BriefingStats | None = None
    prepared_digest: RequestDigest | None = None
    tool_name: ToolName | None = None
    request_digest: RequestDigest | None = None
    decision_by_sha256: RequestDigest | None = None
    research_digest: RequestDigest | None = None
    model_call_id: UUID | None = None
    research_reason_code: ResearchReason | None = None
    reason_code: (
        Literal[
            "WORKFLOW_EXECUTION_FAILED",
            "ITEM_PROCESSING_FAILED",
            "TOOL_EXECUTION_FAILED",
            "NO_MATCHES",
            "NO_NEW_ITEMS",
            "BUSY",
            "REJECTED",
            "ALLOWED",
            "DENIED",
            "CONFIRM_REQUIRED",
            "SAME_BATCH_DUPLICATE",
        ]
        | None
    ) = None


_AUDIT_DETAIL_FIELDS = {
    **{
        kind: {"research_digest", "model_call_id"}
        for kind in (
            AuditEventType.RESEARCH_MANIFEST_SAVED,
            AuditEventType.RESEARCH_ITEM_CLAIMED,
            AuditEventType.RESEARCH_DUPLICATE,
            AuditEventType.RESEARCH_MODEL_STARTED,
            AuditEventType.RESEARCH_MODEL_FINISHED,
            AuditEventType.RESEARCH_ANALYSIS_SAVED,
            AuditEventType.RESEARCH_BATCH_SAVED,
            AuditEventType.RESEARCH_PREPARED,
            AuditEventType.RESEARCH_FAILED,
        )
    },
    **{
        kind: {"previous_status", "next_status"}
        for kind in (
            AuditEventType.TASK_STARTED,
            AuditEventType.WORKFLOW_INTERRUPTED,
            AuditEventType.WORKFLOW_RESUMED,
            AuditEventType.TASK_SUCCEEDED,
        )
    },
    AuditEventType.RESEARCH_FAILED: {
        "research_digest",
        "model_call_id",
        "research_reason_code",
    },
    AuditEventType.TASK_CREATED: set(),
    AuditEventType.TASK_FAILED: {"previous_status", "next_status", "reason_code"},
    AuditEventType.TRIGGER_ACCEPTED: {"source"},
    **{
        kind: {"scope", "item_sha256", "owner_task_id", "reason_code"}
        for kind in (
            AuditEventType.ITEM_CLAIMED,
            AuditEventType.ITEM_PROCESSED,
            AuditEventType.ITEM_FAILED,
            AuditEventType.DUPLICATE_ITEM_SKIPPED,
            AuditEventType.ITEM_BUSY,
        )
    },
    AuditEventType.BRIEFING_PREPARED: {"stats", "prepared_digest"},
    AuditEventType.BRIEFING_SKIPPED: {"stats", "reason_code", "prepared_digest"},
    **{
        kind: {"tool_name", "request_digest", "reason_code", "decision_by_sha256"}
        for kind in (
            AuditEventType.TOOL_POLICY_ALLOWED,
            AuditEventType.TOOL_POLICY_CONFIRMATION_REQUIRED,
            AuditEventType.TOOL_POLICY_DENIED,
            AuditEventType.APPROVAL_REQUESTED,
            AuditEventType.APPROVAL_APPROVED,
            AuditEventType.APPROVAL_REJECTED,
            AuditEventType.TOOL_OPERATION_STARTED,
            AuditEventType.TOOL_OPERATION_SUCCEEDED,
            AuditEventType.TOOL_OPERATION_FAILED,
            AuditEventType.TOOL_OPERATION_REUSED,
        )
    },
}


class AuditEvent(ContractModel):
    event_id: UUID
    event_key: Annotated[
        str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9:_-]{1,512}$")
    ]
    event_type: AuditEventType
    task_id: UUID
    thread_id: UUID
    trigger_id: UUID | None = None
    schedule_id: UUID | None = None
    approval_id: UUID | None = None
    operation_id: UUID | None = None
    event_time: AwareDatetime
    actor: Literal[
        "runtime", "trigger", "memory", "workflow", "governance", "approval_client"
    ]
    details: AuditDetails = Field(default_factory=AuditDetails)

    @field_validator("event_time")
    @classmethod
    def normalize_event_time(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_event(self) -> Self:
        if self.task_id == self.thread_id:
            raise ValueError("Task and thread must differ")
        present = self.details.model_dump(exclude_none=True).keys()
        if not present <= _AUDIT_DETAIL_FIELDS[self.event_type]:
            raise ValueError("Details do not match audit event type")
        if (self.trigger_id is None) != (self.schedule_id is None):
            raise ValueError("Trigger and schedule correlations must occur together")
        if (
            self.event_type == AuditEventType.TRIGGER_ACCEPTED
            and self.trigger_id is None
        ):
            raise ValueError("Trigger acceptance requires trigger identity")
        return self


AuditSequence = Annotated[int, Field(strict=True, ge=0, le=9223372036854775807)]


class StoredAuditEvent(AuditEvent):
    seq: Annotated[int, Field(strict=True, ge=1)]


class AuditEventPage(ContractModel):
    items: Annotated[tuple[StoredAuditEvent, ...], Field(max_length=100)]
    next_after_seq: AuditSequence

    @model_validator(mode="after")
    def validate_cursor(self) -> Self:
        sequences = [item.seq for item in self.items]
        if sequences != sorted(set(sequences)):
            raise ValueError("Audit page must be strictly ordered")
        if sequences and self.next_after_seq != sequences[-1]:
            raise ValueError("Cursor must refer to the last returned event")
        return self
