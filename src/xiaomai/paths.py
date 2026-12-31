"""Filesystem layout for one xiaomai instance (one domain)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class InstancePaths:
    """All well-known paths inside an instance directory."""

    root: Path

    @classmethod
    def at(cls, root: Path | str) -> InstancePaths:
        return cls(Path(root).expanduser())

    @property
    def domain(self) -> Path:
        """Immutable domain genome (TOML)."""
        return self.root / "domain.toml"

    @property
    def lock(self) -> Path:
        """Hash + HMAC lock for the domain genome."""
        return self.root / "lock.json"

    @property
    def key(self) -> Path:
        """Per-instance HMAC key (mode 0600)."""
        return self.root / ".instance_key"

    @property
    def config(self) -> Path:
        """Mutable runtime configuration."""
        return self.root / "config.toml"

    @property
    def memory_dir(self) -> Path:
        return self.root / "memory"

    @property
    def memory_json(self) -> Path:
        """Source of truth for long-term memory."""
        return self.memory_dir / "memory.json"

    @property
    def memory_md(self) -> Path:
        """Human-readable rendering of memory (regenerated on every write)."""
        return self.memory_dir / "MEMORY.md"

    @property
    def memory_usage(self) -> Path:
        """Recall hit statistics for memory entries (sidecar, not memory content)."""
        return self.memory_dir / "usage.json"

    @property
    def skills_dir(self) -> Path:
        return self.root / "skills"

    @property
    def sessions_dir(self) -> Path:
        return self.root / "sessions"

    @property
    def evolution_dir(self) -> Path:
        return self.root / "evolution"

    @property
    def ledger(self) -> Path:
        """Append-only hash-chained evolution ledger (JSONL)."""
        return self.evolution_dir / "ledger.jsonl"

    @property
    def state(self) -> Path:
        """Per-session processed-message watermarks."""
        return self.evolution_dir / "state.json"

    @property
    def snapshots_dir(self) -> Path:
        return self.evolution_dir / "snapshots"

    @property
    def evals_dir(self) -> Path:
        """Saved evaluation reports, used as baselines for later runs."""
        return self.evolution_dir / "evals"

    def ensure_dirs(self) -> None:
        """Create the instance directory tree (idempotent)."""
        for directory in (
            self.root,
            self.memory_dir,
            self.skills_dir,
            self.sessions_dir,
            self.evolution_dir,
            self.snapshots_dir,
            self.evals_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
