"""Domain exceptions exposed by the broker core."""


class DispatcherError(Exception):
    """Base class for expected broker failures."""


class ValidationError(DispatcherError):
    """Untrusted input failed validation."""


class ConflictError(DispatcherError):
    """An external identity was reused with different content."""


class NotFoundError(DispatcherError):
    """A requested durable object does not exist."""


class ApprovalError(DispatcherError):
    """Approval is absent or does not bind the current request."""


class ClaimError(DispatcherError):
    """A job is not eligible for an execution claim."""


class StateTransitionError(DispatcherError):
    """A requested lifecycle transition is not defined."""


class ExecutorError(DispatcherError):
    """A trusted executor adapter failed safely."""


class ExecutorDisabledError(ExecutorError):
    """Production execution was not explicitly enabled."""


class ExecutorCommandError(ExecutorError):
    """An executor command failed before an execution could be established."""


class ExecutorOutputLimitError(ExecutorCommandError):
    """A child was created but its bounded output contract was exceeded."""


class AdapterTimeoutError(ExecutorError):
    """The adapter deadline expired after process creation."""


class AmbiguousExecutionError(ExecutorError):
    """An executor invocation may have launched work; reconciliation is required."""


class ArtifactError(DispatcherError):
    """Local executor evidence failed bounded artifact validation."""
