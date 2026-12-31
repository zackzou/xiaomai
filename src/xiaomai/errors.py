"""Exception hierarchy for xiaomai.

Every error raised for business reasons derives from ``XiaomaiError`` so the CLI can
turn it into a clean ``错误：...`` message and exit code 1.
"""

from __future__ import annotations


class XiaomaiError(Exception):
    """Base class for all xiaomai errors."""


class ConfigError(XiaomaiError):
    """Invalid domain genome, config file, or missing environment variable."""


class DomainLockError(XiaomaiError):
    """The domain genome is missing, already locked, or failed verification."""


class ValidationError(XiaomaiError):
    """Memory/skill data or a proposed write violates structural or capacity rules."""


class StoreError(XiaomaiError):
    """A storage file is missing, unreadable, or corrupt."""


class LedgerIntegrityError(XiaomaiError):
    """The evolution ledger hash chain is broken or incomplete."""


class LLMError(XiaomaiError):
    """The language model endpoint failed or returned an unusable response."""


class HttpRequestError(XiaomaiError):
    """A generic HTTP request could not be completed."""


class ChannelError(XiaomaiError):
    """A channel adapter could not verify, decrypt, parse, or send a message."""


class EvaluationError(XiaomaiError):
    """An evaluation set or report is malformed or missing."""


class BackupError(XiaomaiError):
    """A backup or restore operation failed or was refused for safety."""
