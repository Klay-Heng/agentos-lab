"""FastAPI application factory."""

import logging
from contextlib import ExitStack, asynccontextmanager

from fastapi import FastAPI
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.adapters.langgraph import LangGraphWorkflowAdapter
from agentos.api.approvals import router as approvals_router
from agentos.api.health import router as health_router
from agentos.api.tasks import router as tasks_router
from agentos.contracts import TaskStorageError
from agentos.core.config import Settings
from agentos.core.logging import configure_logging
from agentos.governance import (
    ApprovalDecisionService,
    MockToolExecutor,
    ToolGovernanceService,
)
from agentos.runtime.service import RuntimeService
from agentos.storage import (
    SQLiteApprovalRepository,
    SQLiteTaskRepository,
    SQLiteToolOperationRepository,
    SQLiteTriggerRepository,
)
from agentos.triggers import TriggerSubmissionService

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings.log_level)
        logger.info("Starting %s API (%s)", settings.app_name, settings.environment)
        with ExitStack() as resources:
            try:
                repository = SQLiteTaskRepository(settings.task_database_path)
                repository.initialize()
                approvals = SQLiteApprovalRepository(settings.task_database_path)
                operations = SQLiteToolOperationRepository(settings.task_database_path)
                approvals.initialize()
                operations.initialize()
                triggers = SQLiteTriggerRepository(settings.task_database_path)
                triggers.initialize()
                executor = MockToolExecutor()
                governance = ToolGovernanceService(
                    approvals, operations, repository, tool_executor=executor
                )
                decisions = ApprovalDecisionService(approvals, operations, repository)
                settings.checkpoint_database_path.parent.mkdir(
                    parents=True, exist_ok=True
                )
                saver = resources.enter_context(
                    SqliteSaver.from_conn_string(str(settings.checkpoint_database_path))
                )
                saver.setup()
                adapter = LangGraphWorkflowAdapter(saver, governance=governance)
                runtime = RuntimeService(
                    repository,
                    adapter,
                    approval_repository=approvals,
                    operation_repository=operations,
                )
                trigger_service = TriggerSubmissionService(triggers, runtime)
            except Exception as exc:
                # Normalize assembly failures; errors after yield keep their semantics.
                raise TaskStorageError("Could not initialize runtime") from exc
            app.state.runtime = runtime
            app.state.approval_service = decisions
            app.state.tool_executor = executor
            app.state.trigger_service = trigger_service
            try:
                yield
            finally:
                del app.state.runtime
                del app.state.approval_service
                del app.state.tool_executor
                del app.state.trigger_service
                logger.info("Stopping %s API", settings.app_name)

    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.include_router(health_router)
    app.include_router(tasks_router)
    app.include_router(approvals_router)
    return app
