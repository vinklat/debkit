"""Tests for the refusal rule a load step and a transfer share → `debkit.repo.probe`."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from helpers.storage import http_error
from txstore import StorageException, StorageHTTPStatusException, StorageNotFoundException

from debkit.repo.probe import Probe, is_refusal


@pytest.mark.parametrize("status", [403, 410])
def test_probe_reads_a_refused_file_as_missing(status: int) -> None:
    storage = MagicMock()
    refusals = {"a": http_error(status), "b": http_error(status)}
    storage.exists.side_effect = [refusals["a"], True, False, refusals["b"]]
    probe = Probe(storage)

    assert [probe.exists(path) for path in ("a", "held", "absent", "b")] == [
        False,
        True,
        False,
        False,
    ]
    assert probe.refused == refusals
    with pytest.raises(StorageHTTPStatusException) as excinfo:
        probe.raise_if_refused()
    assert excinfo.value is refusals["a"]


@pytest.mark.parametrize(
    "error",
    [http_error(401), http_error(429), http_error(503), StorageException("connection reset")],
    ids=["401", "429", "503", "transport"],
)
def test_probe_raises_any_other_storage_error(error: StorageException) -> None:
    """Only a 403 or 410 can mean the file is not published."""
    storage = MagicMock()
    storage.exists.side_effect = error
    probe = Probe(storage)

    with pytest.raises(StorageException) as excinfo:
        probe.exists("a")
    assert excinfo.value is error
    assert not probe.refused
    assert not is_refusal(error)


def test_probe_without_a_refusal_raises_nothing() -> None:
    storage = MagicMock()
    storage.exists.return_value = False
    probe = Probe(storage)

    assert not probe.exists("a")
    probe.raise_if_refused()


def test_is_refusal_leaves_a_missing_file_to_its_own_rule() -> None:
    assert is_refusal(http_error(403))
    assert not is_refusal(StorageNotFoundException("gone"))
