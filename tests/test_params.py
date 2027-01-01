"""Coverage for `debkit.repo.params`.

Mirrors the deb-source rules in ``VALIDATION.md`` § "Debian Source Strings".
"""

from __future__ import annotations

import logging

import pytest

from debkit.repo.params import (
    ARCH_MAX,
    SOURCE_ARCH,
    RepoParams,
    RepoParamsException,
    is_package_file,
    is_valid_arch,
    pool_path,
    remove_prefix_from_path,
)


def test_componented_source_parses() -> None:
    p = RepoParams()
    assert p.from_deb_source("https://example.com/debian bookworm main contrib") == (
        "https://example.com/debian"
    )
    assert p.dist == "bookworm"
    assert p.components == ["main", "contrib"]
    assert p.is_flat is False
    assert p.indices_prefix == "dists/bookworm"


def test_flat_source_parses() -> None:
    p = RepoParams()
    assert p.from_deb_source("https://example.com/debian /") == "https://example.com/debian"
    assert p.dist == "/"
    assert p.components is None
    assert p.is_flat is True
    assert p.indices_prefix == ""


def test_whitespace_collapsed() -> None:
    p = RepoParams()
    p.from_deb_source("   https://example.com/debian   bookworm   main  ")
    assert p.dist == "bookworm"
    assert p.components == ["main"]


def test_one_field_raises() -> None:
    with pytest.raises(RepoParamsException):
        RepoParams().from_deb_source("https://example.com/debian")


_SECRET = "s3cr3tpw"


def test_parse_logs_the_source_url_without_its_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """URL userinfo is a secret -> CONFIG.md#secrets."""
    p = RepoParams()
    with caplog.at_level(logging.DEBUG, logger="debkit.repo.params"):
        url = p.from_deb_source(f"https://u:{_SECRET}@host/debian bookworm main")

    assert url == f"https://u:{_SECRET}@host/debian"
    assert "url=https://***@host/debian" in caplog.text
    assert all(_SECRET not in rec.getMessage() for rec in caplog.records)


def test_one_field_raises_without_the_credentials_of_the_url() -> None:
    with pytest.raises(RepoParamsException) as excinfo:
        RepoParams().from_deb_source(f"https://u:{_SECRET}@host/debian")

    assert _SECRET not in str(excinfo.value)
    assert "https://***@host/debian" in str(excinfo.value)


@pytest.mark.parametrize(
    "source",
    [
        f"https://u:pa {_SECRET}@host/debian bookworm main",
        f"https://u:pa {_SECRET}@host:1/debian bookworm main",
        f"https://u:pa {_SECRET}@host/debian",
        f"https://u:pa {_SECRET} x@host/debian bookworm main",
        f"https://u:{_SECRET} x@host/debian bookworm main",
    ],
    ids=["dist", "unsafe-dist", "flat", "component", "url"],
)
def test_a_space_in_the_credentials_raises_without_naming_a_field(
    source: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The password split there, so its tail was printed and logged as the dist."""
    with (
        caplog.at_level(logging.DEBUG, logger="debkit.repo.params"),
        pytest.raises(RepoParamsException, match="percent-encode") as excinfo,
    ):
        RepoParams().from_deb_source(source)

    assert _SECRET not in str(excinfo.value)
    assert caplog.messages == []


@pytest.mark.parametrize(
    "source",
    [
        f"https://host/r?token=ab {_SECRET} bookworm main",
        f"https://host/r?token=ab /{_SECRET} bookworm main",
        f"https://host/r?token=ab {_SECRET}",
        f"https://host/r?token={_SECRET}",
        f"https://host/r? {_SECRET} main",
    ],
    ids=["dist", "unsafe-dist", "flat", "url", "empty-query"],
)
def test_a_query_raises_without_naming_a_field(
    source: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression (#93): a space split the query, so its tail was printed and logged as the dist."""
    with (
        caplog.at_level(logging.DEBUG, logger="debkit.repo.params"),
        pytest.raises(RepoParamsException, match="percent-encode") as excinfo,
    ):
        RepoParams().from_deb_source(source)

    assert _SECRET not in str(excinfo.value)
    assert caplog.messages == []


def test_an_encoded_question_mark_in_the_url_parses() -> None:
    assert RepoParams().from_deb_source("https://host/r%3Fa bookworm main") == "https://host/r%3Fa"


def test_non_string_input_raises() -> None:
    with pytest.raises(RepoParamsException):
        RepoParams().from_deb_source(None)


@pytest.mark.parametrize(
    ("dist", "expected"),
    [
        ("bookworm", True),
        ("Bookworm123", True),
        ("", False),
        ("/", False),
        ("noble-updates", False),
        ("with space", False),
        (None, False),
    ],
)
def test_is_real_dist(dist: str | None, expected: bool) -> None:
    p = RepoParams(dist=dist)
    assert p.is_real_dist() is expected


def test_indices_prefix_with_no_dist() -> None:
    """``dist=None`` must not produce ``dists/None`` (regression guard)."""
    p = RepoParams()
    assert p.indices_prefix == ""


_LAYOUTS = [
    # non-flat: dists/<dist>/<comp>/<inner>
    (
        "bookworm",
        False,
        "main",
        "binary-amd64/Packages.xz",
        ("dists/bookworm/main/binary-amd64/Packages.xz", "main/binary-amd64/Packages.xz"),
    ),
    # non-flat, no component (Contents sometimes lives at the dists root)
    (
        "bookworm",
        False,
        None,
        "Contents-amd64.xz",
        ("dists/bookworm/Contents-amd64.xz", "Contents-amd64.xz"),
    ),
    # flat-real-dist: <dist>/<inner>
    ("stable", True, None, "Packages.xz", ("stable/Packages.xz", "Packages.xz")),
    # flat-rootless, e.g. a "/" dist
    ("/", True, None, "Packages.xz", ("Packages.xz", "Packages.xz")),
    # flat with an empty dist: no directory, not "/Packages.xz"
    ("", True, None, "Packages.xz", ("Packages.xz", "Packages.xz")),
    # non-flat with empty indices_prefix — falls back to comp-relative
    (
        None,
        False,
        "main",
        "binary-amd64/Packages.xz",
        ("main/binary-amd64/Packages.xz", "main/binary-amd64/Packages.xz"),
    ),
]


def test_indices_prefix_follows_the_layout_it_is_derived_from() -> None:
    """A flat layout has no index tree, whichever dist it names."""
    p = RepoParams(dist="stable")
    assert p.indices_prefix == "dists/stable"

    p.is_flat = True

    assert p.indices_prefix == ""


@pytest.mark.parametrize(
    ("dist", "is_flat", "path", "expected"),
    [
        ("bookworm", False, "dists/bookworm/pool/x.deb", True),
        ("bookworm", False, "dists/bookworm/main/binary-amd64/x.udeb", True),
        ("bookworm", False, "dists/bookworm/x.ddeb", True),
        ("bookworm/mongodb-org/8.0", False, "dists/bookworm/mongodb-org/8.0/x.deb", True),
        ("bookworm", False, "dists/trixie/x.deb", False),
        ("bookworm", False, "dists/bookworm2/x.deb", False),
        ("bookworm/mongodb-org/8.0", False, "dists/bookworm/mongodb-org/7.0/x.deb", False),
        ("bookworm", False, "dists/Bookworm/x.deb", False),
        ("bookworm", False, "dists/bookworm/x.DEB", False),
        ("bookworm", False, "dists/bookworm/x.deb.gz", False),
        ("bookworm", False, "dists/bookworm/main/binary-amd64/Packages.gz", False),
        ("bookworm", False, "dists/bookworm/InRelease", False),
        ("bookworm", False, "pool/main/x.deb", False),
        ("bookworm", True, "dists/bookworm/x.deb", False),
        (None, False, "dists/x.deb", False),
    ],
    ids=[
        "deb",
        "udeb",
        "ddeb",
        "nested-own",
        "other-dist",
        "prefix-alike",
        "nested-sibling",
        "dist-case",
        "suffix-case",
        "suffix-near-miss",
        "own-index",
        "own-inrelease",
        "pool",
        "flat",
        "no-dist",
    ],
)
def test_is_own_tree_payload_names_only_binary_packages_in_the_own_tree(
    dist: str | None, is_flat: bool, path: str, expected: bool
) -> None:
    p = RepoParams(dist=dist)
    p.is_flat = is_flat

    assert p.is_own_tree_payload(path) is expected


@pytest.mark.parametrize(
    "name",
    [
        "foo_1_amd64.deb",
        "foo_1_amd64.udeb",
        "foo-dbgsym_1_amd64.ddeb",
        "foo_1-1.dsc",
        "foo_1-1.diff.gz",
        "foo_1.orig.tar.gz",
        "foo_1.orig-docs.tar.xz",
        "foo_1-1.debian.tar.zst",
        "foo_1.orig.tar.gz.asc",
        "foo_1.tar.bz2",
        "foo_1.git",
        "foo_1.gitshallow",
    ],
)
def test_is_package_file_accepts_the_names_debian_gives_package_files(name: str) -> None:
    assert is_package_file(f"pool/main/f/foo/{name}")
    assert is_package_file(name)


@pytest.mark.parametrize(
    "path",
    [
        "Release",
        "InRelease",
        "stable/Release.gpg",
        "stable/Packages.gz",
        "archive-key.gpg",
        "archive-key.asc",
        "index.html",
        "pool/f/foo.DEB",
        "pool/f/foo.deb.html",
        "pool/f/foo.deb/index.html",
        "pool/f/foo.tar.gz/index.html",
        "pool/f/foo.tar.gz\n",
        "site/backup.tar.gpg",
        "site/backup.tar.gpg.asc",
        "site/backup.tar.asc",
        "site/archive.tar.html",
        "pool/f/foodeb",
        "pool/f/foo",
        "site/.git",
    ],
)
def test_is_package_file_refuses_any_other_name(path: str) -> None:
    assert not is_package_file(path)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("Packages", True),
        ("Packages.gz", True),
        ("Sources.lzma", True),
        ("Contents-amd64.gz", True),
        ("Translation-en.bz2", True),
        ("Components-amd64.yml.gz", True),
        ("Commands-amd64.xz", True),
        ("icons-64x64.tar.gz", True),
        ("Packages.zst", True),
        ("Sources.lz4", True),
        ("Components-amd64.yml", True),
        ("icons-64x64.tar", True),
        ("Packages.gpg", False),
        ("Packages.old", False),
        ("Packages.gz.asc", False),
        ("Contents-key.gpg", False),
        ("Components-amd64.gz", False),
        ("icons-foo_1_amd64.deb", False),
        ("archive-key.gpg", False),
        ("foo_1_amd64.deb", False),
        ("Packages-old", False),
        ("PackagesX.gz", False),
        ("packages.gz", False),
        ("Contents-", False),
        ("md5sum.txt", False),
        ("Packages.gz/x", False),
        ("Packages\n", False),
        ("main/binary-amd64/Packages.gz", False),
        ("dists/bookworm/Release", False),
        ("i18n/Translation-en.bz2", False),
    ],
)
def test_is_index_key_limits_a_flat_layout_to_index_names_in_its_directory(
    key: str, expected: bool
) -> None:
    params = RepoParams(dist="/")
    params.is_flat = True
    assert params.is_index_key(key) is expected


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("main/binary-amd64/Packages.gz", True),
        ("main/binary-amd64/Release", True),
        ("Contents-amd64.gz", True),
        ("md5sum.txt", True),
        # a source package file name can be an index, so only a binary package suffix tells
        ("main/dep11/icons-64x64.tar.gz", True),
        ("main/binary-amd64/foo_1_amd64.DEB", True),
        ("main/binary-amd64/foo_1_amd64.deb", False),
        ("pool/main/f/foo/foo_1_amd64.udeb", False),
        ("foo_1_amd64.ddeb", False),
    ],
)
def test_is_index_key_refuses_only_binary_packages_in_a_componented_layout(
    key: str, expected: bool
) -> None:
    assert RepoParams(dist="bookworm").is_index_key(key) is expected


def test_is_own_tree_payload_pins_the_deviation_reading_a_nested_dist_tree_as_the_parents() -> None:
    """Pins the known deviation: a nested dist's tree lies under the parent's prefix, so the
    parent reads its packages as its own (#32); remove with its row
    -> [ROADMAP.md](../ROADMAP.md#known-deviations)."""
    assert RepoParams(dist="bookworm").is_own_tree_payload("dists/bookworm/mongodb-org/8.0/x.deb")


@pytest.mark.parametrize(("dist", "is_flat", "comp", "inner", "expected"), _LAYOUTS)
def test_indices_path_layouts(
    dist: str | None, is_flat: bool, comp: str | None, inner: str, expected: tuple[str, str]
) -> None:
    p = RepoParams(dist=dist)
    p.is_flat = is_flat
    assert p.indices_path(inner, comp) == expected[0]


@pytest.mark.parametrize(("dist", "is_flat", "comp", "inner", "expected"), _LAYOUTS)
def test_release_key_round_trips_indices_path(
    dist: str | None, is_flat: bool, comp: str | None, inner: str, expected: tuple[str, str]
) -> None:
    """`release_key` strips exactly the prefix `indices_path` added, in every layout."""
    p = RepoParams(dist=dist)
    p.is_flat = is_flat
    assert p.release_key(p.indices_path(inner, comp)) == expected[1]


def test_release_key_strips_flat_dist_prefix() -> None:
    """A flat repo with a real dist name keys its Release entries without the dist."""
    p = RepoParams(dist="stable")
    p.is_flat = True
    assert p.release_key("stable/Packages.xz") == "Packages.xz"


def test_release_key_leaves_unprefixed_path_unchanged() -> None:
    """A path that never carried the layout prefix round-trips untouched."""
    p = RepoParams(dist="/")
    p.is_flat = True
    assert p.release_key("Packages.xz") == "Packages.xz"


def test_indices_path_flat_without_dist_returns_bare_inner() -> None:
    """A flat repo with no dist has no prefix to add (failure-side of the flat branch)."""
    p = RepoParams()
    p.is_flat = True
    assert p.indices_path("Packages.xz") == "Packages.xz"


@pytest.mark.parametrize(
    ("arch", "expected"),
    [("amd64", "binary-amd64"), ("kfreebsd-amd64", "binary-kfreebsd-amd64"), ("all", "binary-all")],
)
def test_arch_dir_nests_a_binary_architecture(arch: str, expected: str) -> None:
    assert RepoParams.arch_dir(arch) == expected


def test_arch_dir_keeps_the_source_architecture_bare() -> None:
    """Debian publishes source indices under `source/`, never `binary-source/`."""
    assert RepoParams.arch_dir(SOURCE_ARCH) == "source"


@pytest.mark.parametrize(
    ("arch", "expected"), [("amd64", "Packages"), ("all", "Packages"), (SOURCE_ARCH, "Sources")]
)
def test_index_name_is_sources_only_for_the_source_architecture(arch: str, expected: str) -> None:
    assert RepoParams.index_name(arch) == expected


def test_indices_exclude_defaults_to_none() -> None:
    """No exclusion means every Release-listed index is eligible for sync."""
    assert RepoParams().indices_exclude is None


@pytest.mark.parametrize(
    "token",
    ["amd64", "arm64", "ppc64el", "hurd-i386", "kfreebsd-amd64", "all", "source", "a" * ARCH_MAX],
)
def test_is_valid_arch_accepts_debian_architectures(token: str) -> None:
    assert is_valid_arch(token)


@pytest.mark.parametrize(
    "token",
    [
        "",
        "-amd64",
        "AMD64",
        "x/../..",
        "..",
        "a.b",
        "a\\b",
        "%2e%2e",
        "amd64\x00",
        "a" * (ARCH_MAX + 1),
    ],
)
def test_is_valid_arch_refuses_a_token_that_could_steer_a_path(token: str) -> None:
    assert not is_valid_arch(token)


@pytest.mark.parametrize(
    "source",
    [
        "fs:///r ../../evil main",
        "fs:///r bookworm ../x",
        "fs:///r bookworm main /abs",
        "fs:///r . main",
    ],
)
def test_componented_source_with_an_unsafe_name_raises(source: str) -> None:
    with pytest.raises(RepoParamsException, match="unsafe dist or component name"):
        RepoParams().from_deb_source(source)


@pytest.mark.parametrize("source", ["fs:///r bookworm/updates main", "fs:///r stable updates/main"])
def test_componented_source_with_a_slashed_name_parses(source: str) -> None:
    params = RepoParams()
    params.from_deb_source(source)
    assert params.is_flat is False


def test_flat_source_with_a_path_like_dist_parses() -> None:
    params = RepoParams()
    params.from_deb_source("fs:///r ./")
    assert params.is_flat is True


@pytest.mark.parametrize(
    ("comp", "source", "filename", "expected"),
    [
        ("main", "foo", "foo_1.0_amd64.deb", "pool/main/f/foo/foo_1.0_amd64.deb"),
        ("main", "foo", "libfoo1_1.0_amd64.deb", "pool/main/f/foo/libfoo1_1.0_amd64.deb"),
        ("main", "libbar", "libbar1_1.0_amd64.deb", "pool/main/libb/libbar/libbar1_1.0_amd64.deb"),
        ("main", "lib", "lib_1.0_all.deb", "pool/main/l/lib/lib_1.0_all.deb"),
        (None, "foo", "foo_1.0_amd64.deb", "pool/f/foo/foo_1.0_amd64.deb"),
        ("main", "foo", "incoming/foo_1.0_amd64.deb", "pool/main/f/foo/foo_1.0_amd64.deb"),
    ],
    ids=["source", "binary-of-other-source", "lib-prefix", "bare-lib", "no-component", "nested"],
)
def test_pool_path_follows_the_debian_source_pool_layout(
    comp: str | None, source: str, filename: str, expected: str
) -> None:
    assert pool_path(comp, source, filename) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("dists/bookworm/main/binary-amd64/Packages", "main/binary-amd64/Packages"),
        ("dists/bookwormish/Release", "dists/bookwormish/Release"),
        ("pool/main/f/foo.deb", "pool/main/f/foo.deb"),
    ],
    ids=["under-prefix", "name-only-starts-alike", "elsewhere"],
)
def test_remove_prefix_from_path_strips_only_the_prefix_directory(path: str, expected: str) -> None:
    assert remove_prefix_from_path(path, "dists/bookworm") == expected


_UNCLAIMED = {
    "dists/bookworm/main/x",
    "dists/bookworm2/Release",
    "pool/old.deb",
    "pool2/old.deb",
    "stable/notes.txt",
    "stable2/Release",
    "debs/old.deb",
    "old.deb",
    "old.dsc",
    "Packages.zst",
    "archive.key",
}


@pytest.mark.parametrize(
    ("dist", "is_flat", "payloads", "expected"),
    [
        ("bookworm", False, [], {"dists/bookworm/main/x", "pool/old.deb"}),
        (
            "bookworm",
            False,
            ["debs/x.deb", "dists/bookworm/x.deb"],
            {"dists/bookworm/main/x", "pool/old.deb", "debs/old.deb"},
        ),
        ("bookworm", False, ["x.deb"], {"dists/bookworm/main/x", "pool/old.deb"}),
        ("stable", True, ["stable/x.deb"], {"stable/notes.txt"}),
        ("stable", True, ["pool/main/x.deb"], {"stable/notes.txt", "pool/old.deb"}),
        ("stable", True, ["dists/bookworm/x.deb"], {"stable/notes.txt"}),
        ("/", True, ["debs/x.deb", "x.deb"], {"old.deb", "old.dsc", "Packages.zst"}),
        ("foo-bar", True, [], {"old.deb", "old.dsc", "Packages.zst"}),
    ],
    ids=[
        "componented",
        "componented-payload-directory",
        "componented-root-payload",
        "flat",
        "flat-payload-directory",
        "flat-payload-under-dists",
        "rootless",
        "flat-dist-naming-no-directory",
    ],
)
def test_purgeable_keeps_to_the_scope_of_the_layout(
    dist: str, is_flat: bool, payloads: list[str], expected: set[str]
) -> None:
    params = RepoParams(dist=dist)
    params.is_flat = is_flat

    assert params.purgeable(_UNCLAIMED, payloads) == expected
