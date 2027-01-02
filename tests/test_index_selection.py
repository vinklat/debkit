"""Coverage for debkit.repo.index_selection.

Selection is a pure rule over Release keys, so each selection case calls
`IndexSelection.selects` directly -> VALIDATION.md#index-selection.
"""

from __future__ import annotations

import logging
import timeit
import tracemalloc

import pytest

from debkit.repo.index_selection import (
    MAX_COMPONENT_SEGMENTS,
    ComponentNames,
    IndexSelection,
    ListedIndex,
    ends_in_index_dir,
    listed_index_heads,
    parse_listed_index,
)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("main/binary-amd64/Packages.xz", True),
        ("main/binary-i386/Packages.xz", False),
        ("main/Contents-udeb-i386.gz", False),
        ("main/Contents-all.gz", True),
        ("main/dep11/icons-64x64.tar.gz", True),
        ("main/dep11/CID-Index-i386.json.gz", False),
        ("main/i18n/Translation-en.xz", True),
        ("main/debian-installer/binary-i386/Packages.gz", False),
        ("contrib/binary-amd64/Packages.xz", False),
        # a Contents file at the dists root belongs to no component
        ("Contents-amd64.gz", True),
        ("Contents-i386.gz", False),
    ],
)
def test_index_selection_component_and_arch_rules(key: str, expected: bool) -> None:
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64", "i386"}),
            excludes=(),
        ).selects(key)
        is expected
    )


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("Packages.xz", True),
        # the structural rules still read the whole key
        ("binary-x86_64/Packages.xz", False),
    ],
)
def test_index_selection_flat_repo_skips_only_the_component_rule(key: str, expected: bool) -> None:
    """A flat repo has no component segment, so the component rule does not apply."""
    assert (
        IndexSelection(
            components=None,
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64"}),
            excludes=(),
        ).selects(key)
        is expected
    )


def test_index_selection_exclude_glob_wins_over_selection() -> None:
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64"}),
            excludes=("*/i18n/*",),
        ).selects("main/i18n/Translation-en.bz2")
        is False
    )


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("main/binary-kfreebsd-amd64/Packages.xz", True),
        ("main/Contents-kfreebsd-amd64.gz", True),
        # a selected arch is kept even though its suffix arch is unselected
        ("main/binary-hurd-i386/Packages.xz", False),
        ("main/binary-amd64/Packages.xz", False),
        ("main/binary-i386/Packages.xz", False),
    ],
)
def test_index_selection_longest_architecture_token_owns_the_match(
    key: str, expected: bool
) -> None:
    """A hyphenated arch owns its token, so an unselected suffix cannot drop it."""
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset({"kfreebsd-amd64"}),
            arch_universe=frozenset({"kfreebsd-amd64", "amd64", "i386", "hurd-i386"}),
            excludes=(),
        ).selects(key)
        is expected
    )


def test_index_selection_keeps_every_key_when_no_architecture_is_known() -> None:
    """With an empty universe no name part can be an architecture token."""
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset(),
            arch_universe=frozenset(),
            excludes=(),
        ).selects("main/Contents-amd64.gz")
        is True
    )


@pytest.mark.parametrize(
    ("key", "wanted"),
    [
        ("extra-amd64/binary-arm64/Packages.xz", True),
        ("installer-amd64/binary-arm64/Packages.xz", True),
        ("debian-installer/binary-arm64/Packages.xz", True),
        ("Contents-udeb-extras/binary-arm64/Packages.xz", True),
        # the path below the component still carries the unselected token
        ("extra-amd64/binary-amd64/Packages.xz", False),
    ],
)
def test_index_selection_component_name_is_not_read_as_a_token(key: str, wanted: bool) -> None:
    """A component is a chosen name, so only the path below it can trip a structural rule."""
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({key.partition("/")[0]})),
            archs=frozenset({"arm64"}),
            arch_universe=frozenset({"amd64", "arm64"}),
            excludes=(),
        ).selects(key)
        is wanted
    )


@pytest.mark.parametrize(
    ("key", "wanted"),
    [
        ("main/binary-x86_64/Packages.gz", False),
        ("main/binary-x86_64/Release", False),
        ("main/binary-x86_64/Packages.diff/Index", False),
        # an empty name is no architecture name either
        ("main/binary-/Packages.gz", False),
        ("main/binary-amd64/Packages.gz", True),
        ("main/binary-all/Packages.gz", True),
        # a valid name the Release does not declare is not known either (#70)
        ("main/binary-armhf/Packages.gz", False),
        ("main/binary-armhf/Release", False),
        # the whole name counts, not the selected one it ends in
        ("main/binary-kfreebsd-amd64/Packages.gz", False),
        # only a directory below the component names an architecture
        ("main/binary-x86_64", True),
        ("binary-x86_64/binary-amd64/Packages.gz", True),
    ],
)
def test_index_selection_drops_a_binary_directory_of_no_selected_architecture(
    key: str, wanted: bool
) -> None:
    """Regression: neither `x86_64`, which fails the token rule (#50), nor an undeclared `armhf`
    (#70) is a known architecture, so no rule dropped the indices no load parses."""
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main", "binary-x86_64"})),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64", "i386"}),
            excludes=(),
        ).selects(key)
        is wanted
    )


@pytest.mark.parametrize(
    ("key", "wanted"),
    [
        ("updates/main/binary-amd64/Packages.xz", True),
        ("updates/main/binary-i386/Packages.xz", False),
        ("updates/contrib/binary-amd64/Packages.xz", False),
        ("updates/main/source/Sources.xz", False),
        # the longest selected component owns the key
        ("main/debug/binary-amd64/Packages.xz", True),
        ("main/debug/binary-i386/Packages.xz", False),
    ],
)
@pytest.mark.parametrize(
    "nested",
    [frozenset(), frozenset({"updates", "updates/main", "main", "main/debug"})],
    ids=["not-nested", "nested"],
)
def test_index_selection_component_with_slash_is_matched_whole(
    key: str, wanted: bool, nested: frozenset[str]
) -> None:
    """A component holding `/` is read whole, the longest selected one first; nesting the
    selected ones too changes nothing."""
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"updates/main", "main", "main/debug"}), nested),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64", "i386"}),
            excludes=(),
        ).selects(key)
        is wanted
    )


@pytest.mark.parametrize(
    ("key", "wanted"),
    [
        ("main/debug/binary-amd64/Packages.xz", False),
        ("main/debug/source/Sources.xz", False),
        ("main/debug/i18n/Translation-en.xz", False),
        ("main/binary-amd64/Packages.xz", True),
        ("main/source/Sources.xz", True),
        # a directory no listed index heads stays under `main`
        ("main/i18n/Translation-en.xz", True),
    ],
)
def test_index_selection_nested_component_is_not_selected(key: str, wanted: bool) -> None:
    """Regression: `main/debug` split at the selected `main`, so its indices were mirrored
    while no `Component` loaded their payloads."""
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main"}), frozenset({"main", "main/debug"})),
            archs=frozenset({"amd64", "source"}),
            arch_universe=frozenset({"amd64", "i386"}),
            excludes=(),
        ).selects(key)
        is wanted
    )


@pytest.mark.parametrize(
    ("key", "nested"),
    [
        ("main/debug/binary-amd64/Packages.xz", frozenset({"contrib"})),
        ("contrib/binary-amd64/Packages.xz", frozenset({"contrib", "contrib/debug"})),
    ],
    ids=["kept", "dropped"],
)
def test_index_selection_nested_name_off_the_key_changes_nothing(
    key: str, nested: frozenset[str]
) -> None:
    """Nested names come from a remote Release, so one the key is not below can neither drop it
    nor select it."""

    def selected(nested_names: frozenset[str]) -> bool:
        return IndexSelection(
            components=ComponentNames(frozenset({"main"}), nested_names),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64"}),
            excludes=(),
        ).selects(key)

    assert selected(nested) is selected(frozenset())


@pytest.mark.parametrize(
    "key",
    [
        "main/source/Sources.xz",
        "main/source/Release",
        "main/source/by-hash/SHA256/0123abcd",
        "main/source/Sources.diff/Index",
        "main/Contents-source.gz",
        "Contents-source.gz",
    ],
)
@pytest.mark.parametrize("selected", [False, True])
def test_index_selection_source_indices_follow_the_source_selection(
    key: str, selected: bool
) -> None:
    """An unselected source architecture drops its indices, as any other would.

    The universe omits `source`, as a Debian `Architectures` field does, so the source
    rule alone has to own every shape of the key.
    """
    archs = {"amd64", "source"} if selected else {"amd64"}

    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset(archs),
            arch_universe=frozenset({"amd64", "i386"}),
            excludes=(),
        ).selects(key)
        is selected
    )


@pytest.mark.parametrize(
    ("key", "wanted"),
    [
        ("main/debian-installer/binary-amd64/Packages.gz", False),
        ("main/debian-installer/binary-amd64/Release", False),
        ("main/debian-installer/binary-amd64/Packages.diff/Index", False),
        ("main/installer-amd64/current/images/SHA256SUMS", False),
        ("main/installer-amd64/20230607+deb12u12/images/MD5SUMS", False),
        ("main/Contents-udeb-amd64.gz", False),
        ("Contents-udeb-amd64.gz", False),
        ("main/binary-amd64/Packages.gz", True),
        ("main/Contents-amd64.gz", True),
        # an installer tree names an architecture; any other suffix is a plain directory
        ("main/installer-extras/binary-amd64/Packages.gz", True),
    ],
)
def test_index_selection_unparsed_index_directory_is_dropped(key: str, wanted: bool) -> None:
    """Nothing parses these, so mirroring one would advertise udebs the mirror lacks.

    The selected architecture is the point: `-amd64` is wanted everywhere else, so
    only the unparsed rule can drop an installer tree or a udeb listing named for it.
    """
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64", "i386"}),
            excludes=(),
        ).selects(key)
        is wanted
    )


def test_index_selection_unparsed_directory_is_independent_of_user_excludes() -> None:
    """The rule is structural: a user glob replaces the exclude list, not this."""
    assert (
        IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64"}),
            excludes=("*/i18n/*",),
        ).selects("main/debian-installer/binary-amd64/Packages.gz")
        is False
    )


@pytest.mark.parametrize("selected", [False, True])
def test_index_selection_flat_sources_index_follows_the_source_selection(
    selected: bool,
) -> None:
    """A flat repo keeps its `Sources` index at the root, with no component segment."""
    archs = {"amd64", "source"} if selected else {"amd64"}

    assert (
        IndexSelection(
            components=None,
            archs=frozenset(archs),
            arch_universe=frozenset({"amd64"}),
            excludes=(),
        ).selects("Sources.xz")
        is selected
    )


# a name 200 001 segments deep below `main`, and as many segments below that
_DEEP_NAME = "main/" + "a/" * 200_000
_DEEP_BELOW = "b/" * 200_000

# a head 2 000 000 segments deep, and the first `MAX_COMPONENT_SEGMENTS` of them
_DEEP_HEAD = "/".join(["a"] * 2_000_000)
_DEEP_HEAD_CUT = "/".join(["a"] * MAX_COMPONENT_SEGMENTS)

# a selected name `MAX_COMPONENT_SEGMENTS` segments deep, which a `Components` token may be
_DEEPEST_TOKEN = "/".join(["main"] + ["s"] * (MAX_COMPONENT_SEGMENTS - 1))


@pytest.mark.parametrize(
    ("nested", "key", "component"),
    [
        (f"{_DEEP_NAME}z", f"{_DEEP_NAME}x/Packages", "main"),
        (f"{_DEEP_NAME}z", f"{_DEEP_NAME}z/{_DEEP_BELOW}Packages", f"{_DEEP_NAME}z"),
    ],
    ids=["deep-nested-name", "deep-key"],
)
def test_component_names_split_is_linear_in_the_key_length(
    nested: str, key: str, component: str
) -> None:
    """A split walks the key once: slicing every `/` cut takes about 24 s on a key of 200 000
    segments, and a cut bounded by the longest name is still quadratic on a deep nested one.
    Measured: the walk takes about 0.1 s (0.3 s under coverage), either quadratic cut about 15 s,
    so the bound leaves room for a loaded runner."""
    result: list[tuple[str | None, str]] = []

    elapsed = timeit.timeit(
        lambda: result.append(ComponentNames(frozenset({"main"}), frozenset({nested})).split(key)),
        number=1,
    )

    assert result[0][0] == component
    assert elapsed < 5


@pytest.mark.parametrize(
    ("head", "key", "component"),
    [
        (_DEEP_HEAD, f"{_DEEP_HEAD}/binary-amd64/Packages", "a"),
        (
            f"main/{_DEEP_HEAD}",
            f"main/{_DEEP_HEAD}/binary-amd64/Packages",
            f"main/{_DEEP_HEAD_CUT}",
        ),
        (
            f"{_DEEPEST_TOKEN}/{_DEEP_HEAD}",
            f"{_DEEPEST_TOKEN}/{_DEEP_HEAD}/binary-amd64/Packages",
            f"{_DEEPEST_TOKEN}/{_DEEP_HEAD_CUT}",
        ),
    ],
    ids=["below-no-selected-name", "below-a-selected-name", "below-the-deepest-token"],
)
def test_component_names_from_release_bounds_a_deep_head(
    head: str, key: str, component: str
) -> None:
    """A head is never indexed whole: one 2 000 000 segments deep would build a trie of about
    500 MB; a head below a selected name is cut to `MAX_COMPONENT_SEGMENTS` below it, which
    still owns every key under it."""
    tracemalloc.start()
    try:
        names = ComponentNames.from_release(
            frozenset({"main", _DEEPEST_TOKEN}), [f"{head}/source/Sources"]
        )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert names.split(key)[0] == component
    assert peak < 64 * 2**20


@pytest.mark.parametrize("index", ["binary-amd64/Packages", "source/Sources.xz"])
@pytest.mark.parametrize("index_dir", ["binary-amd64", "source"])
def test_component_names_from_release_cuts_a_deep_head_back_past_an_index_directory(
    index_dir: str, index: str
) -> None:
    """A head whose cut to `MAX_COMPONENT_SEGMENTS` ends in an index directory still nests, so
    its keys do not split at `main` and get mirrored while no `Component` loads them."""
    above = "/".join(["main"] + ["a"] * (MAX_COMPONENT_SEGMENTS - 1))
    key = f"{above}/{index_dir}/z/{index}"
    names = ComponentNames.from_release(frozenset({"main"}), [key])

    assert names.split(key)[0] == above
    assert not IndexSelection(
        components=names,
        archs=frozenset({"amd64", "source"}),
        arch_universe=frozenset({"amd64"}),
        excludes=(),
    ).selects(key)


def _segments(count: int) -> str:
    """Name a head below `main` that is `count` `/` segments deep."""
    return "/".join(["main"] + ["a"] * (count - 1))


@pytest.mark.parametrize(
    ("head", "nested"),
    [
        (_segments(MAX_COMPONENT_SEGMENTS + 1), _segments(MAX_COMPONENT_SEGMENTS + 1)),
        (_segments(MAX_COMPONENT_SEGMENTS + 2), _segments(MAX_COMPONENT_SEGMENTS + 1)),
        (f"{_segments(MAX_COMPONENT_SEGMENTS)}/source", _segments(MAX_COMPONENT_SEGMENTS)),
        (
            f"{_segments(MAX_COMPONENT_SEGMENTS)}/source/z",
            _segments(MAX_COMPONENT_SEGMENTS),
        ),
        (
            f"{_segments(MAX_COMPONENT_SEGMENTS - 1)}/binary-amd64/source/z",
            _segments(MAX_COMPONENT_SEGMENTS - 1),
        ),
        ("main/x/binary-amd64", "main/x"),
    ],
    ids=[
        "exactly-max",
        "cut-to-max",
        "exactly-max-ending-in-an-index-directory",
        "cut-back-one-level",
        "cut-back-two-levels",
        "uncut-back-one-level",
    ],
)
def test_component_names_from_release_trims_a_head_whatever_its_depth(
    head: str, nested: str
) -> None:
    """A head ending in an index directory is trimmed back past it whatever its depth, so one
    segment of depth never decides whether its keys are mirrored under `main`."""
    key = f"{head}/binary-amd64/Packages"
    names = ComponentNames.from_release(frozenset({"main"}), [key])

    assert names.split(f"{nested}/binary-amd64/Packages")[0] == nested
    assert not IndexSelection(
        components=names,
        archs=frozenset({"amd64"}),
        arch_universe=frozenset({"amd64"}),
        excludes=(),
    ).selects(key)


@pytest.mark.parametrize("depth", [MAX_COMPONENT_SEGMENTS - 1, MAX_COMPONENT_SEGMENTS, 9])
@pytest.mark.parametrize("below", ["debug", "binary-amd64/z", "source/binary-amd64/z"])
def test_component_names_from_release_nests_below_a_selected_name_of_any_depth(
    depth: int, below: str
) -> None:
    """A selected name at or past the depth cap still nests the heads below it, so a nested
    index is not mirrored under it while no `Component` loads its payloads."""
    selected = "/".join(["main"] + ["s"] * (depth - 1))
    key = f"{selected}/{below}/binary-amd64/Packages"
    names = ComponentNames.from_release(frozenset({selected}), [key])

    assert names.split(key)[0] == f"{selected}/{below}"
    assert not IndexSelection(
        components=names,
        archs=frozenset({"amd64", "source"}),
        arch_universe=frozenset({"amd64"}),
        excludes=(),
    ).selects(key)


def test_component_names_from_release_nests_a_directory_a_listed_index_sits_below() -> None:
    """The listed key alone nests `main/i18n`, though no index exists there, so the
    translations leave `main`; a Release could leave them out anyway."""
    translations = "main/i18n/Translation-en.xz"
    names = ComponentNames.from_release(
        frozenset({"main"}), [translations, "main/i18n/source/Sources"]
    )

    assert names.split(translations) == ("main/i18n", "Translation-en.xz")
    assert not IndexSelection(
        components=names,
        archs=frozenset({"amd64", "source"}),
        arch_universe=frozenset({"amd64"}),
        excludes=(),
    ).selects(translations)


def test_component_names_from_release_nests_no_name_above_a_selected_one() -> None:
    """A head is cut and trimmed only below the selected name it sits under, so no nested name
    above that name splits keys the selected name does not own."""
    selected = f"{_segments(MAX_COMPONENT_SEGMENTS - 1)}/source"
    keys = [
        f"{selected}/x/y/binary-amd64/Packages",
        f"{_segments(MAX_COMPONENT_SEGMENTS - 1)}/zz/binary-amd64/Packages",
    ]
    names = ComponentNames.from_release(frozenset({selected}), keys)

    assert names.split(keys[1])[0] == "main"


@pytest.mark.parametrize(
    ("key", "split"),
    [
        ("main/debug/binary-amd64/Packages", ("main/debug", "binary-amd64/Packages")),
        ("main/binary-amd64/Packages", ("main", "binary-amd64/Packages")),
        ("main/debugger/binary-amd64/Packages", ("main", "debugger/binary-amd64/Packages")),
        # the walk passes `x`, which ends no name, and falls back to `main/debug`
        ("main/debug/x/binary-amd64/Packages", ("main/debug", "x/binary-amd64/Packages")),
        ("updates/main/binary-amd64/Packages", ("updates", "main/binary-amd64/Packages")),
        ("main/binary-/Packages", ("main", "binary-/Packages")),
        ("main", (None, "main")),
        ("Contents-amd64.gz", (None, "Contents-amd64.gz")),
    ],
)
def test_component_names_split_takes_the_longest_known_name(
    key: str, split: tuple[str | None, str]
) -> None:
    names = ComponentNames(frozenset({"main"}), frozenset({"main/debug", "main/debug/x/y"}))
    assert names.split(key) == split


@pytest.mark.parametrize(
    ("key", "split"),
    [
        ("main/debug", ("main", "debug")),
        ("main/debug/x", ("main/debug", "x")),
    ],
)
def test_component_names_split_never_splits_a_name_at_itself(
    key: str, split: tuple[str | None, str]
) -> None:
    names = ComponentNames(frozenset({"main"}), frozenset({"main/debug"}))
    assert names.split(key) == split


@pytest.mark.parametrize(
    ("name", "split"),
    [
        ("main/debug", "main/debug"),
        # a deeper nested name is read whole, not cut at a shallower one
        ("main/debug/x", "main/debug/x"),
        ("main/binary-amd64", "main"),
        ("main/i18n", "main"),
        ("contrib/debug", "contrib"),
    ],
    ids=["nested", "nested-twice", "index-directory", "no-index-below", "below-no-selected-one"],
)
def test_component_names_from_release_nests_a_listed_head_below_a_selected_one(
    name: str, split: str
) -> None:
    """The heads of listed indices decide, so no `Components` token is read."""
    keys = [
        "main/debug/binary-amd64/Packages",
        "main/debug/x/source/Sources.xz",
        "main/binary-amd64/binary-amd64/Packages",
        "main/i18n/Translation-en.xz",
        "contrib/debug/binary-amd64/Packages",
    ]
    names = ComponentNames.from_release(frozenset({"main"}), keys)

    assert names.split(f"{name}/binary-amd64/Packages")[0] == split


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("main/binary-amd64", True),
        ("main/binary-kfreebsd-amd64", True),
        ("main/debug/source", True),
        ("main", False),
        ("main/debug", False),
        ("main/debian-installer", False),
        ("main/sources", False),
        ("main/binary-", False),
        ("updates/main", False),
        ("binary-amd64", False),
    ],
)
def test_ends_in_index_dir_matches_a_trailing_index_directory(name: str, expected: bool) -> None:
    assert ends_in_index_dir(name) is expected


@pytest.mark.parametrize(
    ("key", "head", "arch"),
    [
        ("main/binary-amd64/Packages", "main", "amd64"),
        ("main/binary-amd64/Packages.xz", "main", "amd64"),
        ("main/binary-amd64/Packages.", "main", "amd64"),
        ("updates/main/binary-arm64/Packages", "updates/main", "arm64"),
        ("main/debug/source/Sources.gz", "main/debug", None),
        # the tail holds one `/`, so a key reads its head before the last two segments
        ("main/binary-amd64/binary-s390x/Packages", "main/binary-amd64", "s390x"),
    ],
    ids=["binary", "compressed", "empty-ext", "slash-head", "nested-source", "index-dir-head"],
)
def test_parse_listed_index_reads_the_head_and_arch_before_the_index_tail(
    key: str, head: str, arch: str | None
) -> None:
    assert parse_listed_index(key) == ListedIndex(head, arch)


@pytest.mark.parametrize(
    "key",
    [
        "main/i18n/Translation-en.xz",
        "main/i18n/foo/x",
        "main/binary-amd64/Release",
        "main/binary-amd64/Packages.foo_1_amd64.deb",
        "main/source/Sources.foo_1_amd64.deb",
        "main/source/Sources/x",
        "main/binary-/Packages",
        "binary-amd64/Packages",
        "Contents-amd64.gz",
    ],
)
def test_parse_and_listed_index_heads_skip_a_key_that_is_no_binary_or_source_index(
    key: str,
) -> None:
    assert parse_listed_index(key) is None
    assert listed_index_heads([key]) == frozenset()


def test_listed_index_heads_collect_each_binary_and_source_head() -> None:
    keys = [
        "main/binary-amd64/Packages",
        "main/binary-i386/Packages.xz",
        "main/debug/source/Sources.xz",
        "contrib/i18n/Translation-en",
    ]
    assert listed_index_heads(keys) == frozenset({"main", "main/debug"})


def test_index_selection_logs_a_skipped_key_cut_to_the_brief_limit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Release key is remote metadata, so the skip line quotes it cut → STYLE.md#logging."""
    key = "main/" + "d" * 200 + "/Contents-i386.gz"
    with caplog.at_level(logging.DEBUG, logger="debkit.repo.index_selection"):
        assert not IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64", "i386"}),
            excludes=(),
        ).selects(key)
    assert "chars) carries unselected architecture 'i386'" in caplog.text
    assert key not in caplog.text


def test_index_selection_logs_a_binary_directory_as_its_own_rule(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: the line called `x86_64` an unselected architecture, though
    `--architectures` refuses it."""
    with caplog.at_level(logging.DEBUG, logger="debkit.repo.index_selection"):
        assert not IndexSelection(
            components=ComponentNames(frozenset({"main"})),
            archs=frozenset({"amd64"}),
            arch_universe=frozenset({"amd64"}),
            excludes=(),
        ).selects("main/binary-x86_64/Packages.gz")
    assert caplog.messages == [
        "'main/binary-x86_64/Packages.gz' is below a binary directory of no selected "
        "architecture. Skipped."
    ]
