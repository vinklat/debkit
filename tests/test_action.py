"""Tests for action/__init__.py: the output enum, JSON encoder, `emit()`, shared CLI args, and the
`attach_storage_*` helpers that turn the target URL into a storage.

`make_storage()` URL dispatch itself is txstore's; its tests cover it.
"""

from __future__ import annotations

import json
import logging
from argparse import Namespace
from pathlib import Path
from typing import NoReturn, cast
from unittest.mock import patch

import pytest
from helpers.factories import make_action_namespace
from helpers.storage import CDN_POLICY, TxnStorageStub, record_redirects, storage_namespace
from txstore import (
    HistoryRetention,
    RedirectPolicy,
    Storage,
    StorageException,
    StorageFS,
    StorageHTTP,
    StorageNull,
    TransactionHistory,
    history_lock,
    maybe_transaction,
)

from debkit._options import EnvArgumentParser
from debkit.action import (
    COMMIT_FAILED_NOTE,
    OUTPUT_DEFAULT,
    ROLLED_BACK_NOTE,
    Action,
    ActionException,
    OutputType,
    RepoJSONEncoder,
    VerifyPolicy,
    add_output_cli_args,
    attach_storage_repo,
    attach_storage_root,
    dump_json,
    emit,
    history_retention,
    open_storage,
    open_target_repo,
    recorded_write,
    redirect_policy,
    storage_url,
    verify_policy,
)
from debkit.repo import RepoReadException
from debkit.repo.gnupg import GnuPG
from debkit.repo.params import RepoParamsException

# --- OutputType ---------------------------------------------------------------------------------


def test_output_type_str_is_the_flag_value() -> None:
    """`choices=list(OutputType)` renders these in the usage text."""
    assert str(OutputType.brief) == "brief"
    assert str(OutputType.json) == "json"


def test_output_type_is_built_from_the_flag_value() -> None:
    assert OutputType("json") is OutputType.json


def test_output_type_rejects_an_unknown_value() -> None:
    with pytest.raises(ValueError, match="not a valid OutputType"):
        OutputType("yaml")


def test_the_default_output_is_brief() -> None:
    assert OUTPUT_DEFAULT is OutputType.brief


# --- ActionException ----------------------------------------------------------------------------


def test_action_exception_prefixes_its_message() -> None:
    assert str(ActionException("no package matched")) == "Action: no package matched"


# --- JSON output --------------------------------------------------------------------------------


def test_dump_json_serialises_a_plain_structure() -> None:
    assert json.loads(dump_json({"id": 1})) == {"id": 1}


def test_dump_json_delegates_to_a_dump_method() -> None:
    class _Dumpable:
        def dump(self) -> dict[str, int]:
            return {"size": 2}

    assert json.loads(dump_json({"pkg": _Dumpable()})) == {"pkg": {"size": 2}}


def test_dump_json_indents_by_two_by_default() -> None:
    assert dump_json({"id": 1}) == '{\n  "id": 1\n}'


def test_the_encoder_still_rejects_an_unserialisable_object() -> None:
    with pytest.raises(TypeError):
        json.dumps(object(), cls=RepoJSONEncoder)


def _never() -> NoReturn:
    raise AssertionError("the unselected report was built")


def test_emit_prints_only_the_brief_report(capsys: pytest.CaptureFixture[str]) -> None:
    """The payload stays unbuilt: a `dump` or `list` payload walks the whole repo."""
    emit(OutputType.brief, lambda: print("brief"), _never)

    assert capsys.readouterr().out == "brief\n"


def test_emit_prints_only_the_json_payload(capsys: pytest.CaptureFixture[str]) -> None:
    emit(OutputType.json, _never, lambda: {"id": 1})

    assert capsys.readouterr().out == '{\n  "id": 1\n}\n'


# --- shared CLI args ----------------------------------------------------------------------------


def test_add_output_cli_args_defaults_to_brief() -> None:
    parser = EnvArgumentParser()
    add_output_cli_args(parser)

    assert parser.parse_args([]).output is OutputType.brief


def test_add_output_cli_args_converts_the_value_to_the_enum() -> None:
    parser = EnvArgumentParser()
    add_output_cli_args(parser)

    assert parser.parse_args(["--output", "json"]).output is OutputType.json


def test_add_output_cli_args_rejects_an_unknown_format(capsys: pytest.CaptureFixture[str]) -> None:
    parser = EnvArgumentParser()
    add_output_cli_args(parser)

    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["--output", "yaml"])
    assert excinfo.value.code == 2
    assert "invalid OutputType value: 'yaml'" in capsys.readouterr().err


def test_add_output_cli_args_falls_back_to_its_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEBKIT_OUTPUT", "json")
    parser = EnvArgumentParser()
    add_output_cli_args(parser)

    assert parser.parse_args([]).output is OutputType.json
    assert parser.parse_args(["--output", "brief"]).output is OutputType.brief


# --- Action.__init__ ----------------------------------------------------------------------------


def _pars(tmp_path: Path, **flags: object) -> Namespace:
    """Namespace `Action.__init__` accepts for an `fs://` target without GPG."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(exist_ok=True)
    return make_action_namespace(repo_dir, **flags)


def test_action_init_builds_history_retention_from_pars(tmp_path: Path) -> None:
    action = Action(_pars(tmp_path, history_keep=3, history_max_age=7))
    assert action.history_retention == HistoryRetention(keep=3, max_age_days=7)


def test_action_init_defaults_history_retention_from_the_flag_defaults(tmp_path: Path) -> None:
    action = Action(_pars(tmp_path))
    assert action.history_retention == HistoryRetention()
    assert action.history_retention.enabled


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ({"skip_verify": True, "skip_verify_gpg": True}, "--skip-verify is set"),
        ({"skip_verify": False, "skip_verify_gpg": True}, "--skip-verify-gpg is set"),
    ],
    ids=["skip-verify", "skip-verify-gpg"],
)
def test_action_init_warns_once_when_verification_is_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, flags: dict[str, bool], message: str
) -> None:
    with caplog.at_level(logging.WARNING):
        action = Action(_pars(tmp_path, **flags))

    assert action.gpg is None
    skipped = [rec for rec in caplog.records if "verification skipped" in rec.getMessage()]
    assert len(skipped) == 1
    assert skipped[0].levelno == logging.WARNING
    assert message in skipped[0].getMessage()


def test_action_init_does_not_warn_with_verification_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch("debkit.action.GnuPG") as gnupg,
        caplog.at_level(logging.WARNING),
    ):
        action = Action(
            _pars(
                tmp_path,
                skip_verify=False,
                skip_verify_gpg=False,
                gnupg_home="home",
                gnupg_keyring="ring.gpg",
                gnupg_passphrase="pw",
                gnupg_sign_key="repo@example.invalid",
            )
        )

    gnupg.assert_called_once_with("home", "ring.gpg", "pw", "repo@example.invalid")
    assert action.gpg is gnupg.return_value
    assert "verification skipped" not in caplog.text


def test_action_pkg_view_never_builds_a_source_repo(tmp_path: Path) -> None:
    """Only `ActionSync` opens `--source-url`, even when a namespace carries one."""
    from debkit.action.action_pkg import ActionPkgView
    from debkit.repo.repo_sync import RepoSync

    pars = _pars(tmp_path, source_url="fs:///tmp/src bookworm main")

    with patch.object(RepoSync, "__init__") as sync_init:
        action = ActionPkgView(pars)

    sync_init.assert_not_called()
    assert not hasattr(action, "source_repo")


def test_action_init_reads_the_output_flag(tmp_path: Path) -> None:
    assert Action(_pars(tmp_path, output=OutputType.json)).output is OutputType.json


# --- attach_storage_* ----------------------------------------------------------------------------


def test_attach_storage_repo_invalid_url() -> None:
    """A deb-source URL with only one field cannot become a valid RepoParams."""
    with pytest.raises(RepoParamsException):
        attach_storage_repo(storage_namespace(), "https://example.com/debian", redirects=None)


def test_attach_storage_repo_wraps_storage_url_errors() -> None:
    """Repository attachment preserves read-error CLI semantics."""
    with pytest.raises(RepoReadException) as exc_info:
        attach_storage_repo(storage_namespace(), "http:///no-host bookworm main", redirects=None)

    assert "Invalid HTTP URL" in str(exc_info.value)


def test_attach_storage_repo_fs() -> None:
    storage, params = attach_storage_repo(
        storage_namespace(), "fs:///tmp/repo bookworm main", redirects=None
    )
    assert isinstance(storage, StorageFS)
    assert params.dist == "bookworm"
    assert params.components == ["main"]


def test_attach_storage_repo_raises_on_empty_url() -> None:
    with pytest.raises(RepoParamsException, match="no dist/components fields"):
        attach_storage_repo(storage_namespace(), "    ", redirects=None)


def test_open_storage_skips_deb_source_parsing() -> None:
    storage = open_storage(storage_namespace(), "http://example.com/incoming")
    assert isinstance(storage, StorageHTTP)


def test_open_storage_raises_the_storage_construction_error() -> None:
    """A plain URL keeps txstore's error, unwrapped → STORAGE.md#construction."""
    with pytest.raises(StorageException, match="Invalid HTTP URL"):
        open_storage(storage_namespace(), "http:///no-host")


def test_attach_storage_root_accepts_bare_url() -> None:
    """Root-scoped commands need no dist/components fields."""
    storage = attach_storage_root(storage_namespace(), "fs:///tmp/repo")
    assert isinstance(storage, StorageFS)


def test_attach_storage_root_ignores_dist_components() -> None:
    """The documented `<url> <dist> <component>` form still resolves to the root."""
    bare = attach_storage_root(storage_namespace(), "fs:///tmp/repo")
    suffixed = attach_storage_root(storage_namespace(), "fs:///tmp/repo bookworm main")
    assert isinstance(bare, StorageFS)
    assert isinstance(suffixed, StorageFS)
    assert suffixed.base_dir == bare.base_dir


def test_attach_storage_root_raises_on_blank_url() -> None:
    for url in ("", "   "):
        with pytest.raises(StorageException, match="Empty storage URL"):
            attach_storage_root(storage_namespace(), url)


# --- open_storage / storage_url → STORAGE.md#construction ------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("s3://endpoint/bucket", "s3://endpoint/bucket"),
        ("fs:///srv/repo", "fs:///srv/repo"),
        ("https://deb.debian.org/debian", "https://deb.debian.org/debian"),
    ],
)
def test_storage_url_keeps_a_url(url: str, expected: str) -> None:
    assert storage_url(url) == expected


def test_storage_url_makes_a_bare_path_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert storage_url("repo") == f"fs://{tmp_path.resolve() / 'repo'}"
    assert storage_url("/srv/repo") == "fs:///srv/repo"


def test_open_storage_opens_a_bare_path(tmp_path: Path) -> None:
    storage = open_storage(storage_namespace(), str(tmp_path), create_path=False)
    assert isinstance(storage, StorageFS)


@pytest.mark.parametrize(
    ("url", "match"),
    [("fs://relative/repo", "absolute"), ("foo://x/repo", "Unknown storage scheme")],
    ids=["relative-fs", "unknown-scheme"],
)
def test_open_storage_refuses_a_url_txstore_rejects_as_a_params_error(url: str, match: str) -> None:
    """A rejected URL is input, so it maps to the Generic group, not a stray `ValueError`."""
    with pytest.raises(RepoParamsException, match=match) as excinfo:
        open_storage(storage_namespace(), url)
    assert isinstance(excinfo.value.__cause__, ValueError)


def test_open_storage_passes_the_resolved_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def fake_make_storage(url: str, **kwargs: object) -> object:
        calls.append({"url": url, **kwargs})
        return object()

    monkeypatch.setattr("debkit.action.make_storage", fake_make_storage)
    pars = storage_namespace(skip_verify=False, skip_verify_ssl=False, s3_bucket_acl="private")
    open_storage(pars, "s3://endpoint/bucket", create_path=True)
    assert calls == [
        {
            "url": "s3://endpoint/bucket",
            "create_path": True,
            "verify_ssl": True,
            "s3_access": "k",
            "s3_secret": "s",
            "s3_default_acl": "public-read",
            "s3_bucket_acl": "private",
            "http_redirects": None,
        }
    ]


@pytest.mark.parametrize(("skip", "skip_ssl"), [(True, False), (False, True)])
def test_open_storage_skip_flags_turn_tls_verification_off(
    skip: bool, skip_ssl: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[object] = []
    monkeypatch.setattr(
        "debkit.action.make_storage", lambda url, **kw: seen.append(kw["verify_ssl"])
    )
    open_storage(storage_namespace(skip_verify=skip, skip_verify_ssl=skip_ssl), "fs:///srv")
    assert seen == [False]


@pytest.mark.parametrize(
    ("variable", "value", "skip_ssl"),
    [
        ("AWS_PROFILE", "debkit-test-no-such-profile", True),
        ("REQUESTS_CA_BUNDLE", "", False),
    ],
    ids=["unknown-profile", "empty-ca-bundle"],
)
def test_s3_construction_refusing_the_aws_environment_maps_like_any_construction_failure(
    variable: str, value: str, skip_ssl: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A botocore-refused AWS setting: plain URL → `StorageException`, repo → `RepoReadException`.

    → STORAGE.md#construction.
    """
    monkeypatch.setenv(variable, value)
    pars = storage_namespace(skip_verify=False, skip_verify_ssl=skip_ssl)
    with pytest.raises(StorageException):
        open_storage(pars, "s3://endpoint/bucket")
    with pytest.raises(RepoReadException) as excinfo:
        attach_storage_repo(pars, "s3://endpoint/bucket bookworm main", redirects=None)
    assert isinstance(excinfo.value.__cause__, StorageException)


def test_history_retention_reads_the_flags() -> None:
    retention = history_retention(storage_namespace(history_keep=3, history_max_age=7))
    assert (retention.keep, retention.max_age_days) == (3, 7)


@pytest.mark.parametrize(
    ("skip", "skip_ssl", "skip_gpg", "expected"),
    [
        (False, False, False, VerifyPolicy(True, True, True)),
        (True, False, False, VerifyPolicy(False, False, False)),
        (False, True, False, VerifyPolicy(False, True, True)),
        (False, False, True, VerifyPolicy(True, False, True)),
        (True, True, True, VerifyPolicy(False, False, False)),
    ],
    ids=["all-on", "skip-verify", "skip-verify-ssl", "skip-verify-gpg", "all-off"],
)
def test_verify_policy_resolves_the_skip_switches(
    skip: bool, skip_ssl: bool, skip_gpg: bool, expected: VerifyPolicy
) -> None:
    """→ CRYPTO.md#verification-switches."""
    pars = storage_namespace(skip_verify=skip, skip_verify_ssl=skip_ssl, skip_verify_gpg=skip_gpg)

    assert verify_policy(pars) == expected


# --------------------------------------------------------------------------- #
# Redirects → CRYPTO.md#verification-switches, STORAGE.md#construction
# --------------------------------------------------------------------------- #

_VERIFIED = {"skip_verify": False, "skip_verify_ssl": False, "skip_verify_gpg": False}
_GPG = cast("GnuPG", object())


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        pytest.param({"allow_redirects": False}, None, id="not-allowed"),
        pytest.param({"allow_redirects": True}, RedirectPolicy(), id="no-targets"),
        pytest.param(
            {"allow_redirects": True, "redirect_targets": CDN_POLICY}, CDN_POLICY, id="targets"
        ),
        pytest.param({"allow_redirects": False, "redirect_targets": CDN_POLICY}, None, id="inert"),
    ],
)
def test_redirect_policy_resolves_the_flags(
    flags: dict[str, object], expected: RedirectPolicy | None
) -> None:
    assert redirect_policy(storage_namespace(**_VERIFIED, **flags), gpg=_GPG) == expected


@pytest.mark.parametrize("skip", ["skip_verify", "skip_verify_ssl", "skip_verify_gpg"])
def test_redirect_policy_is_none_with_any_verification_off(skip: str) -> None:
    """The second guard behind `parse_cli`: a namespace built without it never follows."""
    pars = storage_namespace(**{**_VERIFIED, skip: True}, allow_redirects=True)
    assert redirect_policy(pars, gpg=_GPG) is None


def test_redirect_policy_is_none_without_a_gnupg() -> None:
    """An unverified Release cannot authenticate a redirected body → STORAGE.md#construction."""
    pars = storage_namespace(**_VERIFIED, allow_redirects=True, redirect_targets=CDN_POLICY)
    assert redirect_policy(pars, gpg=None) is None


@pytest.mark.parametrize("off", ["verify_ssl", "verify_gpg", "verify_digests"])
def test_verify_policy_all_on_is_false_with_any_check_off(off: str) -> None:
    policy = VerifyPolicy(verify_ssl=True, verify_gpg=True, verify_digests=True)
    assert policy.all_on
    assert not policy._replace(**{off: False}).all_on


@pytest.mark.parametrize(("gpg", "expected"), [(_GPG, CDN_POLICY), (None, None)])
def test_open_target_repo_follows_redirects_only_with_gpg(
    monkeypatch: pytest.MonkeyPatch, gpg: GnuPG | None, expected: RedirectPolicy | None
) -> None:
    seen = record_redirects(monkeypatch)
    pars = storage_namespace(
        **_VERIFIED,
        allow_redirects=True,
        redirect_targets=CDN_POLICY,
        target_url="https://repo.example/debian bookworm main",
    )
    open_target_repo(pars, gpg=gpg)
    assert seen == {"https://repo.example/debian": expected}


@pytest.mark.parametrize("split", ["12/SEC ss1", "12#SEC ss1"])
def test_open_target_repo_logs_no_credentials_a_space_splits(
    split: str, caplog: pytest.LogCaptureFixture
) -> None:
    """`redact_url` masks no password that also holds `/` or `#`, and the URL was logged first."""
    pars = storage_namespace(target_url=f"https://user:{split}@host.invalid/debian bookworm main")
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(RepoParamsException, match="percent-encode"),
    ):
        open_target_repo(pars, gpg=None)
    assert caplog.messages == []


def test_open_target_repo_logs_no_query_a_space_splits(caplog: pytest.LogCaptureFixture) -> None:
    """Regression (#93): `redact_url` keeps a tail after `#`, so the refusal precedes the log."""
    pars = storage_namespace(target_url="https://host.invalid/r?t=a#b SECRET bookworm main")
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(RepoParamsException, match="percent-encode") as excinfo,
    ):
        open_target_repo(pars, gpg=None)
    assert "SECRET" not in str(excinfo.value)
    assert caplog.messages == []


def test_attach_storage_root_never_follows_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    """`log`, `revert`, and `prune` verify nothing they read → STORAGE.md#construction."""
    seen = record_redirects(monkeypatch)
    pars = storage_namespace(**_VERIFIED, allow_redirects=True, redirect_targets=CDN_POLICY)
    attach_storage_root(pars, "https://repo.example/debian bookworm main")
    assert seen == {"https://repo.example/debian": None}


# --- recorded_write ---------------------------------------------------------------------------
# What a failed write notes on its exception → STORAGE.md#transaction-outcome

_RETENTION = HistoryRetention(keep=10, max_age_days=0)


def _write_then_fail(storage: StorageFS | StorageNull, data: bytes) -> None:
    """Write `data` to `a` inside `recorded_write`, then fail the body."""
    with recorded_write(storage, _RETENTION):
        storage.put("a", data)
        raise ActionException("boom")


def test_recorded_write_hands_storage_and_retention_to_maybe_transaction(tmp_path: Path) -> None:
    storage = StorageFS(str(tmp_path))

    with (
        patch("debkit.action.maybe_transaction", wraps=maybe_transaction) as spy,
        recorded_write(storage, _RETENTION),
    ):
        pass

    spy.assert_called_once_with(storage, _RETENTION)


def test_recorded_write_body_failure_notes_the_rollback(tmp_path: Path) -> None:
    storage = StorageFS(str(tmp_path))
    storage.put("a", b"old")

    with pytest.raises(ActionException) as excinfo:
        _write_then_fail(storage, b"new")

    assert excinfo.value.__notes__ == [ROLLED_BACK_NOTE]
    assert (tmp_path / "a").read_bytes() == b"old"
    assert TransactionHistory(storage).load() == []


def test_recorded_write_discard_failure_still_notes_the_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    storage = StorageFS(str(tmp_path))
    storage.put("a", b"old")

    def discard_lost() -> None:
        raise StorageException("discard lost")

    monkeypatch.setattr(storage, "transaction_discard", discard_lost)

    with pytest.raises(ActionException, match="boom") as excinfo:
        _write_then_fail(storage, b"new")

    assert excinfo.value.__notes__ == [ROLLED_BACK_NOTE]
    assert storage.list() == ["a"]
    assert (tmp_path / "a").read_bytes() == b"old"
    assert "Failed to discard transaction during rollback" in caplog.messages


class _CommitFailsStub(TxnStorageStub):
    """A transactional stub whose commit hook raises."""

    def _commit_listed(self) -> NoReturn:
        raise StorageException("commit lost")


def test_recorded_write_commit_failure_notes_the_commit() -> None:
    """A raising commit is abandoned, not rolled back; the note must say so."""
    with (
        pytest.raises(StorageException) as excinfo,
        recorded_write(cast(Storage, _CommitFailsStub()), _RETENTION),
    ):
        pass

    assert excinfo.value.__notes__ == [COMMIT_FAILED_NOTE]


def test_recorded_write_history_record_failure_notes_the_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The commit lands but goes unrecorded; the note must not claim a rollback."""
    storage = StorageFS(str(tmp_path))

    def append_lost(*_: object, **__: object) -> None:
        raise StorageException("history lost")

    monkeypatch.setattr(TransactionHistory, "append", append_lost)

    with pytest.raises(StorageException) as excinfo, recorded_write(storage, _RETENTION):
        storage.put("a", b"new")

    assert excinfo.value.__notes__ == [COMMIT_FAILED_NOTE]
    assert (tmp_path / "a").read_bytes() == b"new"
    assert TransactionHistory(storage).load() == []


def test_recorded_write_failure_before_the_body_adds_no_note(tmp_path: Path) -> None:
    """A held history lock refuses `maybe_transaction` as it is entered."""
    storage = StorageFS(str(tmp_path))

    with (
        pytest.raises(StorageException) as excinfo,
        history_lock(storage),
        recorded_write(storage, _RETENTION),
    ):
        pytest.fail("the body ran")  # pragma: no cover - never reached

    assert not hasattr(excinfo.value, "__notes__")


def test_recorded_write_non_transactional_target_adds_no_note() -> None:
    with pytest.raises(ActionException) as excinfo:
        _write_then_fail(StorageNull(), b"data")

    assert not hasattr(excinfo.value, "__notes__")


def test_recorded_write_success_logs_the_close(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    storage = StorageFS(str(tmp_path))

    with caplog.at_level(logging.INFO, logger="debkit.action"), recorded_write(storage, _RETENTION):
        storage.put("a", b"new")

    assert "Transaction closed." in caplog.messages
    assert len(TransactionHistory(storage).load()) == 1


def test_recorded_write_empty_body_logs_the_close_and_records_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    storage = StorageFS(str(tmp_path))

    with caplog.at_level(logging.INFO, logger="debkit.action"), recorded_write(storage, _RETENTION):
        pass

    assert "Transaction closed." in caplog.messages
    assert TransactionHistory(storage).load() == []
