"""Fixed offline paper batches used by the paper briefing workflow.

The datasets are deliberately small and ordered: selection, summarization and
briefing generation must be reproducible without network access or a model.
"""

from typing import Literal

from agentos.models import PaperInput

BriefingDataset = Literal["security_demo", "security_rejected", "security_empty"]


def load_briefing_dataset(name: str) -> tuple[PaperInput, ...]:
    """Return the declared batch order for a bounded server-side dataset id."""
    try:
        return _DATASETS[name]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Unknown briefing dataset: {name!r}") from exc


_SECURITY_DEMO = (
    PaperInput(
        title="Zero Trust Network Segmentation",
        abstract="Practical security controls for segmented enterprise networks.",
        doi="10.1234/zt.001",
    ),
    PaperInput(
        title="Zero Trust Network Segmentation (mirror)",
        abstract="Duplicated security record with an equivalent DOI.",
        doi="https://doi.org/10.1234/ZT.001",
    ),
    PaperInput(
        title="Privacy Preserving Telemetry",
        abstract="Privacy engineering for device telemetry collection.",
        url="https://papers.example.org/telemetry?id=7&utm_source=feed",
    ),
    PaperInput(
        title="Privacy Preserving Telemetry (mirror)",
        abstract="Duplicated privacy record with tracking parameters removed.",
        url="https://papers.example.org/telemetry?id=7",
    ),
    PaperInput(
        title="Offline Security Note",
        abstract="Cybersecurity incident review from an offline corpus.",
    ),
    PaperInput(
        title="Patch Management Metrics",
        abstract="Cybersecurity measurement for patch latency.",
        doi="10.1234/pm.002",
    ),
    PaperInput(
        title="Sourdough Baking Guide",
        abstract="Fermentation schedules and oven temperatures.",
    ),
    PaperInput(
        title="Household Plant Care",
        abstract="Watering and light schedules for indoor plants.",
    ),
    PaperInput(
        title="Astronomy Field Notes",
        abstract="Observation logs from a remote telescope.",
        doi="10.1234/astro.020",
    ),
)

_SECURITY_REJECTED = (
    PaperInput(
        title="Incident Response Playbooks",
        abstract="Security incident response procedures for small teams.",
        doi="10.1234/ir.010",
    ),
    PaperInput(
        title="Threat Intelligence Sharing",
        abstract="Cybersecurity and privacy information sharing agreements.",
        doi="10.1234/ti.011",
    ),
    PaperInput(
        title="Endpoint Hardening Baseline",
        abstract="Cybersecurity hardening baseline for managed endpoints.",
        url="https://papers.example.org/endpoint?id=11",
    ),
)

_SECURITY_EMPTY = (
    PaperInput(
        title="Sourdough Starter Science",
        abstract="Yeast populations and feeding schedules.",
    ),
    PaperInput(
        title="Telescope Maintenance Log",
        abstract="Cleaning and alignment notes for a backyard telescope.",
        doi="10.1234/astro.030",
    ),
)

_DATASETS = {
    "security_demo": _SECURITY_DEMO,
    "security_rejected": _SECURITY_REJECTED,
    "security_empty": _SECURITY_EMPTY,
}
