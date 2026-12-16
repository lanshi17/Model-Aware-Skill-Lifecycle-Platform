"""Domain-level errors raised when lifecycle rules are violated."""

from __future__ import annotations


class LifecycleError(Exception):
    """Base class for lifecycle rule violations."""


class InvalidDefinitionError(LifecycleError):
    """An asset definition cannot be assembled into a valid asset."""


class ComparisonError(LifecycleError):
    """An evaluation comparison is incomplete or cannot answer the request."""


class AdapterNotAvailableError(LifecycleError):
    """No adapter matches the model profile and the policy forbids fallback."""

    def __init__(self, skill_name: str, adapter_key: str | None) -> None:
        super().__init__(
            f"skill {skill_name!r} has no adapter for adapter key {adapter_key!r}"
        )
        self.skill_name = skill_name
        self.adapter_key = adapter_key


class PromotionError(LifecycleError):
    """A candidate cannot be promoted to a release."""


class DecisionMismatchError(PromotionError):
    """The approval decision refers to a different candidate."""


class StaleCandidateError(PromotionError):
    """The candidate does not extend the currently released revision."""


class RollbackError(LifecycleError):
    """A released asset cannot be moved to the requested version."""
