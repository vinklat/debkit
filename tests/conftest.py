"""Pytest fixtures for debkit.

See TESTING.md for the test matrix and conventions.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from argparse import Namespace
from collections.abc import Iterator

import pytest

from debkit._logging import QUIET_LOGGERS
from debkit.argparser import parse_cli

# Variables that pick botocore's profile or a backend's CA store → TESTING.md#harness-and-gates.
_PROFILE_AND_CA_VARS = (
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)
# Unset, botocore falls back to the files under ``~/.aws``.
_AWS_FILE_VARS = ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE")


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the caller's shell out of every test.

    Unsets every ``DEBKIT_*`` and ``TXSTORE_*`` variable and the AWS profile and CA bundle
    variables, and points the AWS config files at ``os.devnull``: each ``StorageS3`` reads them at
    construction, so an unknown profile or an empty CA bundle there would fail every S3 test.
    Restores ``sys.excepthook``, ``threading.excepthook``, and ``sys.unraisablehook`` after the
    test.
    """
    for name in list(os.environ):
        if name.startswith(("DEBKIT_", "TXSTORE_")):
            monkeypatch.delenv(name)
    for name in _PROFILE_AND_CA_VARS:
        monkeypatch.delenv(name, raising=False)
    for name in _AWS_FILE_VARS:
        monkeypatch.setenv(name, os.devnull)
    # `configure_logging` replaces them; `_restore_logging` undoes the rest of it
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    monkeypatch.setattr(sys, "unraisablehook", sys.unraisablehook)


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """Undo what `configure_logging` set on the root and quiet loggers after every test.

    A test that left the root at `ERROR` would hide the warnings a later `caplog` test reads.

    Yields:
        Nothing; the test runs between capture and restore.
    """
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    quiet = {name: logging.getLogger(name).level for name in QUIET_LOGGERS}
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    for name, quiet_level in quiet.items():
        logging.getLogger(name).setLevel(quiet_level)
    logging.captureWarnings(False)


@pytest.fixture(scope="session")
def moto_server() -> Iterator[str]:
    """Spin up a single in-process ``moto`` server for the whole session.

    Yields:
        Endpoint URL (``http://127.0.0.1:<port>``) suitable for passing to
        ``StorageS3`` via its ``entrypoint`` argument.
    """
    from moto import server as moto_server_module

    # Proxy env vars in the sandbox would otherwise force boto3 through
    # an outbound proxy and never reach the in-process server.
    proxy_keys = (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    )
    saved = {k: os.environ.pop(k, None) for k in proxy_keys}
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

    server = moto_server_module.ThreadedMotoServer(port=0, verbose=False)
    server.start()
    # started, so the WSGI server exists
    assert server._server is not None
    port = server._server.socket.getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.stop()
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


@pytest.fixture
def fake_pars() -> Namespace:
    """A `parse_cli` namespace with verification off, as `cli.main()` receives it.

    Tests override `.command` and any per-command attributes as needed.
    """
    pars = parse_cli(
        [
            "--skip-verify",
            "--skip-verify-ssl",
            "--skip-verify-gpg",
            "--target-url",
            "fs:///tmp/repo bookworm main",
            "list",
        ]
    )
    pars.command = None
    return pars
