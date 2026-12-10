"""Demo runner failures that map to a non-zero but explainable exit."""


class DemoFailure(RuntimeError):
    """A transport, timeout, evidence or assertion failure in a scenario."""


class DemoUsageError(ValueError):
    """Invalid command-line parameters such as an existing run directory."""
