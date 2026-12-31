"""Existence checks that count a file the source refuses as missing."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, TypeGuard

from txstore import StorageException, StorageHTTPStatusException

from debkit._escape import brief_error, quote_brief

if TYPE_CHECKING:
    from txstore import Storage

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# HTTP statuses that can mean a file is not published, as a 404 does: Amazon S3 gives a 403 for a
# missing key to a client that may not list the bucket
UNPUBLISHED_STATUSES = frozenset({403, 410})


def is_refusal(exc: StorageException) -> TypeGuard[StorageHTTPStatusException]:
    """Report whether a storage error can mean that the source does not publish the file.

    Args:
        exc: The error a probe or a transfer raised.

    Returns:
        True for an HTTP status in `UNPUBLISHED_STATUSES`; other backends carry no status.
    """
    return isinstance(exc, StorageHTTPStatusException) and exc.status in UNPUBLISHED_STATUSES


class Probe:
    """The existence checks of one load step, which read a refused file as missing.

    A refusal can also mean that access is denied, so a step that cannot go on without the files
    it found missing calls `raise_if_refused` before it reports them missing
    -> [VALIDATION.md](VALIDATION.md#index-loading).

    Attributes:
        storage: The storage probed.
        refused: Each refused path -> the refusal, in the order probed.
    """

    def __init__(self, storage: Storage) -> None:
        """Start with nothing probed.

        Args:
            storage: The storage to probe.
        """
        self.storage = storage
        self.refused: dict[str, StorageHTTPStatusException] = {}

    def exists(self, path: str) -> bool:
        """Report whether the storage holds a file, recording a refusal.

        Args:
            path: The storage path.

        Raises:
            StorageException: The probe fails in any way but a refusal.

        Returns:
            True when it does; False when the file is missing or refused.
        """
        try:
            return self.storage.exists(path)
        except StorageException as exc:
            if not is_refusal(exc):
                raise
            logger.debug("%s refused: %s", quote_brief(path), brief_error(exc))
            self.refused[path] = exc
            return False

    def raise_if_refused(self) -> None:
        """Raise the first refusal recorded, if any.

        Raises:
            StorageHTTPStatusException: A probed file was refused.
        """
        if self.refused:
            raise next(iter(self.refused.values()))
