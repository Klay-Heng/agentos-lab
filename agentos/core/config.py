"""Application settings loaded from environment variables and optional .env."""

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGENTOS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        validate_default=True,
    )

    app_name: str = Field(default="AgentOS", min_length=1)
    environment: str = Field(default="development", min_length=1)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    task_database_path: Path = Path("data/tasks.sqlite3")
    checkpoint_database_path: Path = Path("data/checkpoints.sqlite3")
    scheduler_enabled: bool = False
    max_workers: int = Field(default=4, ge=1, le=64)
    runtime_policy: Literal["fcfs", "priority"] = "fcfs"
    runtime_limits: dict[
        Literal[
            "demo_echo", "demo_tool", "demo_memory", "paper_research", "paper_briefing"
        ],
        int,
    ] = Field(default_factory=lambda: {"paper_research": 1})

    @field_validator("runtime_limits")
    @classmethod
    def check_limits(cls, value):
        if any(limit < 1 for limit in value.values()):
            raise ValueError("Runtime limits must be positive")
        return value

    scheduler_misfire_grace_seconds: int = Field(default=60, ge=1, le=86400)
    research_mode: Literal["disabled", "fake", "source", "online"] = "disabled"
    model_provider: Literal["deepseek", "openai_compatible"] = "deepseek"
    model_base_url: str = "https://api.deepseek.com"
    model_name: str = Field(default="deepseek-flash", min_length=1, max_length=200)
    model_api_key: SecretStr | None = Field(default=None, repr=False)
    research_request_timeout_seconds: float = Field(
        default=30, gt=0, le=120, allow_inf_nan=False
    )
    research_batch_timeout_seconds: float = Field(
        default=120, gt=0, le=600, allow_inf_nan=False
    )
    research_max_input_chars: int = Field(default=12000, ge=500, le=12000)
    research_max_output_tokens: int = Field(default=1200, ge=256, le=4000)
    research_daily_call_limit: int = Field(default=20, ge=1, le=1000)
    research_max_candidates: int = Field(default=20, ge=5, le=50)
    research_replay_file: Path | None = None

    @field_validator("model_base_url")
    @classmethod
    def validate_model_endpoint(cls, value: str) -> str:
        from urllib.parse import urlsplit

        try:
            parts = urlsplit(value)
            valid = (
                parts.hostname
                and parts.port != 0
                and parts.username is None
                and parts.password is None
                and not parts.query
                and not parts.fragment
                and not any(c.isspace() or ord(c) < 32 for c in value)
                and (
                    parts.scheme == "https"
                    or (
                        parts.scheme == "http"
                        and parts.hostname in {"localhost", "127.0.0.1", "::1"}
                    )
                )
                and all(segment not in {".", ".."} for segment in parts.path.split("/"))
                and "%" not in parts.path
                and "\\" not in value
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                "Model endpoint must use HTTPS or loopback HTTP, without credentials"
            )
        return value.rstrip("/")

    @field_validator("task_database_path", "checkpoint_database_path")
    @classmethod
    def resolve_database_path(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @model_validator(mode="after")
    def separate_databases(self) -> Self:
        task, checkpoint = self.task_database_path, self.checkpoint_database_path
        if task == checkpoint:
            raise ValueError("Task and checkpoint databases must use separate files")
        try:
            same_file = task.samefile(checkpoint)
        except FileNotFoundError:
            # The application creates new database files during startup.
            same_file = False
        except OSError as exc:
            raise ValueError("Could not verify database file separation") from exc
        if same_file:
            raise ValueError("Task and checkpoint databases must use separate files")
        return self
