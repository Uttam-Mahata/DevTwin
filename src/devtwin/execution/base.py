"""Abstract base class for engineering worker execution backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from devtwin.config import Settings
    from devtwin.execution.worker_bridge import WorkerRequest, WorkerResult


class WorkerBackend(ABC):
    """Contract implemented by every engineering worker backend (subprocess, gVisor Pod, AgentSandbox)."""

    name: str

    @classmethod
    @abstractmethod
    def from_settings(cls, settings: Settings, options: dict[str, Any] | None = None) -> WorkerBackend:
        """Construct a backend instance from process Settings and optional plugin overrides."""

    @abstractmethod
    async def run(
        self,
        req: WorkerRequest,
        *,
        token_file: str = "",
        correlation: dict[str, Any] | None = None,
        on_session: Callable[[str], None] | None = None,
    ) -> WorkerResult:
        """Execute one worker request and return its collected result."""

    async def sweep_orphans(self, active_pods: set[str] | None = None) -> int:
        """Clean up any orphaned execution resources left behind after crashes."""
        return 0
