"""Run the classroom workbench on its own persistent offline database pair."""

from argparse import ArgumentParser
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn

from agentos.core.config import Settings
from agentos.main import create_app
from agentos.models import CreateTaskRequest


def seed(runtime):
    examples = [
        ("demo_echo", {"text": "Hello, AgentOS"}),
        ("demo_tool", {"tool_name": "mock_echo", "text": "工具直通测试"}),
        (
            "demo_memory",
            {"items": [{"title": "Operating Systems", "doi": "10.1234/os"}]},
        ),
        ("demo_tool", {"tool_name": "mock_notify", "text": "检查点已保存"}),
        ("demo_echo", {"text": "运行时自检"}),
        ("demo_tool", {"tool_name": "mock_blocked", "text": "策略拦截测试"}),
        (
            "demo_memory",
            {"items": [{"title": "Operating Systems", "doi": "10.1234/os"}]},
        ),
        (
            "paper_briefing",
            {"recipient": "owner@example.org", "dataset": "security_demo"},
        ),
    ]
    for kind, payload in examples:
        runtime.create_and_run(CreateTaskRequest(task_type=kind, input=payload))


def classroom(directory: Path):
    settings = Settings(
        _env_file=None,
        environment="classroom",
        task_database_path=directory / "tasks.sqlite3",
        checkpoint_database_path=directory / "checkpoints.sqlite3",
        scheduler_enabled=False,
        research_mode="fake",
        research_replay_file=None,
    )
    app = create_app(settings)
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def startup(app):
        fresh = not settings.task_database_path.exists()
        async with lifespan(app):
            if fresh:
                seed(app.state.runtime)
            yield

    app.router.lifespan_context = startup
    return app


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    uvicorn.run(classroom(Path(".runs/workbench")), host="127.0.0.1", port=args.port)
