"""Unit tests for the on-disk tree helpers → TESTING.md#harness-and-gates."""

from __future__ import annotations

from pathlib import Path

from helpers.storage import commit_transaction
from helpers.trees import read_tree
from txstore import StorageFS


def test_read_tree_hides_txstore_state_and_shows_a_dot_directory_key(tmp_path: Path) -> None:
    """txstore's footmarks and transaction state are `.`-leading files; a key under a
    `.`-leading directory is an object a regression may write, so it stays visible."""
    storage = StorageFS(str(tmp_path))
    commit_transaction(storage, "dists/x/.hidden/Packages")
    commit_transaction(storage, "pool/a.deb")

    assert any(path.name.startswith(".") for path in tmp_path.rglob("*") if path.is_file())
    assert sorted(read_tree(tmp_path)) == ["dists/x/.hidden/Packages", "pool/a.deb"]
