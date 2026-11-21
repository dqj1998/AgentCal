"""Step/agent contract shared by parent, worker and tests."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Step:
    kind: str
    target: str | None = None


class AgentError(RuntimeError):
    """A step failure with a closed error_class.

    `human_required` is normally a yes/no question for a human, but an agent may
    report a time-based refusal instead: a message of the form
    ``defer:retry_after_s=N:<reason>`` makes the executor requeue the same task at
    now+N and publish an agent-labelled calendar notice, no approval involved.
    """

    def __init__(self, error_class: str, message: str):
        super().__init__(message)
        self.error_class = error_class


class Agent:
    name = "abstract"

    def steps(self, task: dict) -> list[Step]:
        raise NotImplementedError

    def perform(self, step: Step, ctx: dict) -> str | None:
        raise NotImplementedError
