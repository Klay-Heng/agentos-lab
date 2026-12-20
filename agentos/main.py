"""FastAPI application factory."""

import logging
from contextlib import ExitStack, asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos import __version__
from agentos.adapters.langgraph import LangGraphWorkflowAdapter
from agentos.api.approvals import router as approvals_router
from agentos.api.audit import router as audit_router
from agentos.api.experiment import Lab
from agentos.api.experiment import router as experiment_router
from agentos.api.health import router as health_router
from agentos.api.memory import router as memory_router
from agentos.api.research import router as research_router
from agentos.api.schedules import router as schedules_router
from agentos.api.tasks import router as tasks_router
from agentos.api.triggers import router as triggers_router
from agentos.api.workbench import STATIC
from agentos.api.workbench import router as workbench_router
from agentos.audit.service import TaskAuditService
from agentos.contracts import TaskStorageError
from agentos.core.config import Settings
from agentos.core.logging import configure_logging
from agentos.governance import (
    ApprovalDecisionService,
    MockMailExecutor,
    MockToolExecutor,
    ToolGovernanceService,
)
from agentos.memory import (
    BriefingMemoryService,
    BriefingService,
    MockPaperProcessor,
    MockSummaryProcessor,
    PaperMemoryService,
)
from agentos.research.analyzers import ChatCompletionsAnalyzer, FakePaperAnalyzer
from agentos.research.service import ResearchService
from agentos.research.sources import (
    ArxivPaperSource,
    FakePaperSource,
    ReplayPaperSource,
)
from agentos.research.storage import ResearchRepository
from agentos.runtime.scheduler import ScheduledRuntime, pool
from agentos.scheduling import ScheduleScheduler, ScheduleService
from agentos.storage import (
    SQLiteApprovalRepository,
    SQLiteAuditRepository,
    SQLiteMemoryRepository,
    SQLiteScheduleRepository,
    SQLiteTaskRepository,
    SQLiteToolOperationRepository,
    SQLiteTriggerRepository,
)
from agentos.triggers import TriggerSubmissionService
from agentos.workflows.briefing import BriefingSnapshotValidator

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None, *, experiment: bool = False
) -> FastAPI:
    settings = settings if settings is not None else Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not experiment:
            configure_logging(settings.log_level)
        logger.info("Starting %s API (%s)", settings.app_name, settings.environment)
        with ExitStack() as resources:
            try:
                # Settings may predate a filesystem change; check aliases before
                # initializing either database or starting any background work.
                settings.separate_databases()
                repository = SQLiteTaskRepository(settings.task_database_path)
                repository.initialize()
                audit_repository = SQLiteAuditRepository(settings.task_database_path)
                audit_repository.initialize()
                audit_service = TaskAuditService(audit_repository, repository)
                approvals = SQLiteApprovalRepository(settings.task_database_path)
                operations = SQLiteToolOperationRepository(settings.task_database_path)
                approvals.initialize()
                operations.initialize()
                triggers = SQLiteTriggerRepository(settings.task_database_path)
                triggers.initialize()
                schedules = SQLiteScheduleRepository(settings.task_database_path)
                schedules.initialize()
                memory_repository = SQLiteMemoryRepository(settings.task_database_path)
                memory_repository.initialize()
                paper_processor = MockPaperProcessor()
                memory_service = PaperMemoryService(
                    memory_repository,
                    processor=paper_processor,
                    tasks=repository,
                    audit=audit_repository,
                )
                summary_processor = MockSummaryProcessor()
                briefing_memory_service = BriefingMemoryService(
                    memory_repository,
                    tasks=repository,
                    audit=audit_repository,
                    processor=summary_processor,
                )
                briefing_service = BriefingService(
                    briefing_memory_service,
                    tasks=repository,
                    audit=audit_repository,
                )
                executor = MockToolExecutor()
                mail_executor = MockMailExecutor()
                governance = ToolGovernanceService(
                    approvals,
                    operations,
                    repository,
                    tool_executor=executor,
                    mail_executor=mail_executor,
                    audit=audit_repository,
                )
                decisions = ApprovalDecisionService(approvals, operations, repository)
                settings.checkpoint_database_path.parent.mkdir(
                    parents=True, exist_ok=True
                )
                saver = resources.enter_context(
                    SqliteSaver.from_conn_string(str(settings.checkpoint_database_path))
                )
                saver.setup()
                research_repository = ResearchRepository(settings.task_database_path)
                research_repository.initialize()
                research_service = ResearchService(
                    research_repository,
                    repository,
                    triggers,
                    settings,
                    FakePaperSource()
                    if settings.research_mode in {"disabled", "fake"}
                    else ReplayPaperSource(settings.research_replay_file)
                    if settings.research_replay_file is not None
                    else ArxivPaperSource(
                        request_timeout=settings.research_request_timeout_seconds,
                        max_candidates=settings.research_max_candidates,
                    ),
                    ChatCompletionsAnalyzer(settings)
                    if settings.research_mode == "online"
                    else FakePaperAnalyzer(),
                )
                adapter = LangGraphWorkflowAdapter(
                    saver,
                    governance=governance,
                    memory=memory_service,
                    briefing=briefing_service,
                    operations=operations,
                    briefing_validator=BriefingSnapshotValidator(
                        repository, memory_repository, audit_repository
                    ),
                    research=research_service,
                )
                runtime = ScheduledRuntime(
                    repository,
                    adapter,
                    approval_repository=approvals,
                    operation_repository=operations,
                )
                runtime.triggers = triggers
                resources.enter_context(pool(runtime, settings))
                trigger_service = TriggerSubmissionService(triggers, runtime)
                schedule_service = ScheduleService(
                    schedules,
                    trigger_service,
                    validate_task_type=adapter.validate_new_task,
                )
                scheduler = None
                if settings.scheduler_enabled:
                    scheduler = ScheduleScheduler(
                        schedules,
                        schedule_service,
                        misfire_grace_seconds=(
                            settings.scheduler_misfire_grace_seconds
                        ),
                    )
                    schedule_service.bind_scheduler(scheduler)
                    # LIFO: stop and drain the scheduler before the saver closes.
                    resources.callback(scheduler.stop)
                    scheduler.start()
            except Exception as exc:
                # Normalize assembly failures; errors after yield keep their semantics.
                raise TaskStorageError("Could not initialize runtime") from exc
            app.state.runtime = runtime
            app.state.audit_service = audit_service
            app.state.approval_service = decisions
            app.state.tool_executor = executor
            app.state.mail_executor = mail_executor
            app.state.approval_preview_service = decisions
            app.state.trigger_service = trigger_service
            app.state.schedule_service = schedule_service
            app.state.memory_service = memory_service
            app.state.paper_processor = paper_processor
            app.state.briefing_memory_service = briefing_memory_service
            app.state.briefing_service = briefing_service
            app.state.summary_processor = summary_processor
            app.state.research_service = research_service
            if not experiment:
                app.state.lab = Lab()
                resources.callback(app.state.lab.close)
            if scheduler is not None:
                app.state.scheduler = scheduler
            try:
                yield
            finally:
                for attribute in (
                    "runtime",
                    "audit_service",
                    "approval_service",
                    "tool_executor",
                    "mail_executor",
                    "approval_preview_service",
                    "trigger_service",
                    "schedule_service",
                    "memory_service",
                    "paper_processor",
                    "briefing_memory_service",
                    "briefing_service",
                    "summary_processor",
                    "research_service",
                    "scheduler",
                ):
                    if hasattr(app.state, attribute):
                        delattr(app.state, attribute)
                logger.info("Stopping %s API", settings.app_name)

    app = FastAPI(title=settings.app_name, version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.include_router(health_router)
    app.include_router(tasks_router)
    app.include_router(audit_router)
    app.include_router(approvals_router)
    app.include_router(schedules_router)
    app.include_router(triggers_router)
    app.include_router(memory_router)
    app.include_router(research_router)
    app.include_router(workbench_router)
    if not experiment:
        app.include_router(experiment_router)
    app.mount("/workbench", StaticFiles(directory=STATIC), name="workbench")
    return app
