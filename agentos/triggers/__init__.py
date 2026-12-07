"""Stable external-trigger submission, independent of the timer engine."""

from agentos.triggers.identity import trigger_digest, trigger_id_for
from agentos.triggers.service import TriggerSubmissionService

__all__ = ["TriggerSubmissionService", "trigger_digest", "trigger_id_for"]
