"""Class containing Debian repository parameters."""

from __future__ import annotations

import logging
import posixpath
import re

from txstore import is_unsafe_path, redact_url

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class RepoParamsException(Exception):
    """Exception raised for errors in the RepoParams class."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Repo parameters: {message}")


# Debian's pseudo-architecture for source packages: its indices live under
# `<component>/source/` and are named `Sources`, never `binary-source/Packages`.
SOURCE_ARCH = "source"

# Debian's architecture-independent pseudo-architecture: its packages serve every
# binary architecture, so it is always selected and never loaded as its own container.
ARCH_ANY = "all"

# The Debian index layout below a component: `binary-<arch>/Packages*` and `source/Sources*`
# -> [VALIDATION.md](VALIDATION.md#repository-index-paths).
BINARY_DIR_PREFIX = "binary-"
BINARY_INDEX_NAME = "Packages"
SOURCE_INDEX_NAME = "Sources"

# The index directories `Component` loads from: `binary-<arch>`, its arch in group `arch`, and
# `source`; one segment of either is an index directory.
BINARY_DIR = rf"{re.escape(BINARY_DIR_PREFIX)}(?P<arch>[^/]+)"
SOURCE_DIR = re.escape(SOURCE_ARCH)
INDEX_DIR = re.compile(rf"{BINARY_DIR}|{SOURCE_DIR}")

# The names a dist's root Release goes by; a root's dists are found by these keys under
# `dists/<dist>/`.
DIST_RELEASE_NAMES = ("Release", "InRelease")

# Fewest `/` segments of a dist name that reads as a component's index directory: in
# `dists/<name>/Release`, `bookworm/main/binary-amd64` names a component Release, never a dist
# -> [VALIDATION.md](VALIDATION.md#distribution-names).
_INDEX_DIR_DIST_SEGMENTS = 3


def reads_as_index_dir(dist: str) -> bool:
    """Report whether a dist name reads as a component's index directory.

    Args:
        dist: A dist name, which may hold `/`.

    Returns:
        True for a name of `_INDEX_DIR_DIST_SEGMENTS` or more segments whose last one is an index
        directory, as `bookworm/main/binary-amd64`.
    """
    parts = dist.split("/")
    return len(parts) >= _INDEX_DIR_DIST_SEGMENTS and INDEX_DIR.fullmatch(parts[-1]) is not None


# The component key of a flat repository whose Release names no `Components`: a flat
# layout holds one index set, so it has exactly one component slot.
FLAT_COMPONENT = "/"

# A Debian architecture name. The token becomes the `binary-<arch>/` directory of a
# storage path, so anything else could steer that path
# -> [VALIDATION.md](VALIDATION.md#architectures).
_ARCH_TOKEN = re.compile(r"[a-z0-9][a-z0-9-]*")

# Longest architecture token; Debian's are under 20 characters, and a remote token of any length
# would otherwise name a storage directory -> [VALIDATION.md](VALIDATION.md#architectures)
ARCH_MAX = 64

# The only payloads a componented layout keeps in its own `dists/<dist>/` tree: binary packages,
# as Docker, MongoDB, and Proxmox place them; no index or Release name ends so, in any case
# -> [VALIDATION.md](VALIDATION.md#filename-safety)
OWN_TREE_PAYLOAD_SUFFIXES = (".deb", ".udeb", ".ddeb")


def is_own_tree_payload(path: str, own_tree: str) -> bool:
    """Report whether a key is a binary package in a dist's own `dists/<dist>/` tree.

    The payload-key refusal and `SharedRoot.deletable`, through `is_own_index_key`, share this
    one rule on purpose: while other dists' claims are unknown, the shared root keeps every key
    a nested dist's `Filename` may name, so widening the ingest rule widens that caution with it
    -> [VALIDATION.md](VALIDATION.md#filename-safety).

    Args:
        path: A POSIX-normalized key.
        own_tree: The own tree, `dists/<dist>/`; empty when the layout has none.

    Returns:
        True for a key under `own_tree`, compared in exact case, with a binary package suffix in
        any case.
    """
    return (
        bool(own_tree)
        and path.startswith(own_tree)
        and path.casefold().endswith(OWN_TREE_PAYLOAD_SUFFIXES)
    )


def is_own_index_key(path: str, own_tree: str) -> bool:
    """Report whether a key is metadata of a dist's own `dists/<dist>/` tree.

    Only the dist itself keeps its Release, signatures, and indices there: a dist nested in the
    tree is refused before any claim is read, so no other dist's index, nor a refused `Filename`,
    keeps such a key -> [VALIDATION.md](VALIDATION.md#index-selection).

    Args:
        path: A POSIX-normalized key.
        own_tree: The own tree, `dists/<dist>/`; empty when the layout has none.

    Returns:
        True for a key under `own_tree`, compared in exact case, that is no binary package.
    """
    return bool(own_tree) and path.startswith(own_tree) and not is_own_tree_payload(path, own_tree)


# a real dist names a directory of a flat layout; the empty string names none
# -> [VALIDATION.md](VALIDATION.md#distribution-names)
_REAL_DIST = re.compile(r"[A-Za-z0-9]+")


def is_safe_name(name: str) -> bool:
    """Report whether a relative storage subpath is safe to build a key from.

    A dist, component, `Sources` `Directory`, or package `Filename`: it may hold `/`
    (`updates/main`), but never a segment that steers the path out of its directory, nor a `.`
    segment, which would let two names alias one key, as `bookworm/./x` and `bookworm/x`
    -> [VALIDATION.md](VALIDATION.md#debian-source-strings),
    [VALIDATION.md](VALIDATION.md#filename-safety).

    Args:
        name: A POSIX-normalized relative subpath.

    Returns:
        True when the name is non-empty, holds no `.` segment, and passes the unsafe-key rule.
    """
    return bool(name) and "." not in name.split("/") and not is_unsafe_path(name)


def pool_path(comp: str | None, source: str, filename: str) -> str:
    """Build the pool key an inserted `.deb` lands on.

    The key follows Debian's source pool layout: the upload's file name nests under its
    source package and that name's prefix, `lib` plus the next letter for a `lib*` name and
    the first letter otherwise, below the component when one is given
    -> [VALIDATION.md](VALIDATION.md#filename-safety).

    Args:
        comp: Component name, or None for a pool without one.
        source: The source package name, a Debian Policy name.
        filename: The upload path inside the incoming storage; only its file name is kept.

    Returns:
        The pool key, e.g. `pool/main/libf/libfoo/libfoo1_1.0_amd64.deb`.
    """
    head = f"pool/{comp}" if comp is not None else "pool"
    prefix = source[:4] if source.startswith("lib") and len(source) > 3 else source[0]
    return f"{head}/{prefix}/{source}/{posixpath.basename(filename)}"


def remove_prefix_from_path(path: str, prefix: str) -> str:
    """Return `path` without the leading `prefix` directory, or unchanged when it lacks it.

    Args:
        path: Storage path.
        prefix: Directory to strip, without a trailing slash.

    Returns:
        The path relative to `prefix`.
    """
    return path.removeprefix(f"{prefix}/")


def is_valid_arch(token: str) -> bool:
    """Report whether a token is a well-formed Debian architecture name.

    Args:
        token: Architecture token from a flag, a Release, or an upload.

    Returns:
        True for at most `ARCH_MAX` lower-case letters, digits, and `-`, not starting with `-`.
    """
    return len(token) <= ARCH_MAX and _ARCH_TOKEN.fullmatch(token) is not None


class RepoParams:
    """Debian Repo input parameters.

    Attributes:
        dist: The distribution name.
        components: The list of components.
        archs: The list of architectures to limit the repo to.
        indices_exclude: Globs of Release-listed index paths to skip.
        verify_gpg: Whether to verify GPG signature of root Release file.
        verify_digests: Whether to verify hex digests like SHA256, SHA512,...
        is_flat: Whether the repository is flat. Default: False (repo with components).
    """

    def __init__(
        self,
        dist: str | None = None,
        components: list[str] | None = None,
        archs: list[str] | None = None,
        indices_exclude: list[str] | None = None,
        verify_gpg: bool = True,
        verify_digests: bool = True,
    ) -> None:
        """Initialize RepoParams.

        Args:
            dist: The distribution name. Defaults to None.
            components: The list of components. Defaults to None.
            archs: The list of architectures. Defaults to None.
            indices_exclude: Globs of Release-listed index paths to skip. Defaults to None (mirror
                every listed index).
            verify_gpg: Whether to verify GPG signature. Defaults to True.
            verify_digests: Whether to verify hex digests. Defaults to True.
        """
        self.dist = dist
        self.components = components
        self.archs = archs
        self.indices_exclude = indices_exclude
        self.verify_gpg = verify_gpg
        self.verify_digests = verify_digests
        self.is_flat = False

    def from_deb_source(self, deb_source: str | None) -> str:
        """Extract debian repo attributes from a deb source string.

        Args:
            deb_source: The deb source string to extract attributes from; None is refused.

        Returns:
            The source URL, which opens the storage.

        Raises:
            RepoParamsException: If the deb source string is invalid.
            RepoParamsException: If a componented source names an unsafe dist or component.
        """
        if not isinstance(deb_source, str):
            raise RepoParamsException("no debian source provided")

        # fields are separated by any whitespace run, leading and trailing runs dropped
        parts: list[str] = deb_source.split()
        if len(parts) < 2:
            # the URL may carry credentials -> [CONFIG.md](CONFIG.md#secrets)
            raise RepoParamsException(
                f"there is no dist/components fields in source {redact_url(' '.join(parts))}"
            )

        url, self.dist, *components = parts
        # a flat dist names a directory only when it is a real dist, which is alphanumeric
        for name in (self.dist, *components) if components else ():
            if not is_safe_name(name):
                raise RepoParamsException(f"unsafe dist or component name: {name!r}")
        # the shared root names other dists by their Release keys, so a dist reading as a
        # component's index directory would make its own Release ambiguous
        if components and reads_as_index_dir(self.dist):
            raise RepoParamsException(f"dist name ends in an index directory: {self.dist!r}")
        if components:
            self.components = components
        else:
            # flat repo without components
            self.components = None
            self.is_flat = True

        logger.debug(
            "Parse deb source: url=%s, dist=%s, components=%s",
            redact_url(url),
            self.dist,
            self.components,
        )
        return url

    @staticmethod
    def arch_dir(arch: str) -> str:
        """Name the per-architecture directory of a componented layout.

        Binary indices nest under `binary-<arch>/`, source indices under `source/`
        -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            arch: Architecture name, or `SOURCE_ARCH`.

        Returns:
            Directory segment, without a trailing slash.
        """
        return SOURCE_ARCH if arch == SOURCE_ARCH else f"{BINARY_DIR_PREFIX}{arch}"

    @staticmethod
    def index_name(arch: str) -> str:
        """Name the package index of an architecture.

        Args:
            arch: Architecture name, or `SOURCE_ARCH`.

        Returns:
            `Sources` for the source architecture, `Packages` otherwise.
        """
        return SOURCE_INDEX_NAME if arch == SOURCE_ARCH else BINARY_INDEX_NAME

    def indices_path(self, inner: str, comp: str | None = None) -> str:
        """Build the full storage path of an indices file.

        The Debian repo layout splits into:
          - non-flat: ``<indices_prefix>/<comp>/<inner>``
            where ``indices_prefix == dists/<dist>``.
            ``inner`` is e.g. ``binary-amd64/Packages.xz`` or ``Contents-amd64.xz``.
          - flat-real-dist: ``<dist>/<inner>``
          - flat-rootless:  ``<inner>``

        `release_key()` maps the result back to what a Release file references,
        relative to the layout prefix, for ``digests`` lookups.

        Args:
            inner: Path under ``<comp>/`` (or bare filename for flat repos).
            comp: Component name; ``None`` is treated as flat-like.

        Returns:
            The full storage path.
        """
        if self.is_flat:
            return f"{self._flat_dir}/{inner}" if self._flat_dir else inner

        path_short = f"{comp}/{inner}" if comp else inner
        return f"{self.indices_prefix}/{path_short}" if self.indices_prefix else path_short

    def release_key(self, path: str) -> str:
        """Map a full index path back to the key the root Release lists it under.

        The inverse of `indices_path()`: it strips exactly the layout prefix that
        method prepends, so `release_key(indices_path(inner, comp))` is `inner`, under
        `comp/` in a componented layout, for every layout. A path that does not carry
        the prefix is returned unchanged, so an already-relative key round-trips. Only for
        paths debkit built with `indices_path()`: a stanza or other remote path takes
        `owned_release_key()`, which owns no path outside the prefix.

        Args:
            path: Full storage path of an index file.

        Returns:
            Path relative to the layout prefix, as the Release lists it.
        """
        if self.is_flat:
            return remove_prefix_from_path(path, self._flat_dir) if self._flat_dir else path

        if self.indices_prefix:
            return remove_prefix_from_path(path, self.indices_prefix)
        return path

    def owned_release_key(self, path: str) -> str | None:
        """Map a stanza path to its Release key only when the path lies under the layout prefix.

        `release_key()` returns a path without the prefix unchanged, so a root `pool/x.deb`
        would match the key the Release lists the dist's own `dists/<dist>/pool/x.deb` under;
        this returns None for it instead -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            path: Full storage path.

        Returns:
            The Release key, or None when the layout has a prefix and `path` lies outside it.
        """
        prefix = self._flat_dir if self.is_flat else self.indices_prefix
        if prefix and not path.startswith(f"{prefix}/"):
            return None
        return self.release_key(path)

    @property
    def indices_prefix(self) -> str:
        """The dist's index tree, derived so it never disagrees with `dist` and `is_flat`.

        Returns:
            `dists/<dist>` for a componented layout with a dist, else empty
            -> [VALIDATION.md](VALIDATION.md#repository-index-paths).
        """
        return "" if self.is_flat or not self.dist else f"dists/{self.dist}"

    @property
    def own_tree(self) -> str:
        """The dist's own index tree as a key prefix, so a prefix test never matches a sibling.

        Returns:
            `dists/<dist>/` when `indices_prefix` is set, else empty, so `dists/8.0/` never
            prefixes `dists/8.0.1/` -> [VALIDATION.md](VALIDATION.md#repository-index-paths).
        """
        return f"{self.indices_prefix}/" if self.indices_prefix else ""

    def in_index_tree(self, path: str) -> bool:
        """Report whether a key lands in the `dists/` tree of the storage root.

        Every componented dist sharing the root keeps its Release and indices there, so a flat
        layout, which has no own tree in it, may share the root with them as well. The first
        segment is compared case-folded, since a case-insensitive storage writes `Dists/` or
        `diſts/` into the same tree -> [VALIDATION.md](VALIDATION.md#filename-safety).

        Args:
            path: A POSIX-normalized key.

        Returns:
            True for a key whose first segment folds to `dists`, in any layout.
        """
        return path.split("/", 1)[0].casefold() == "dists"

    def refuses_payload_key(self, path: str) -> bool:
        """Report whether a remote `Filename` may not name a payload key.

        A key in the `dists/` tree is a payload only under the exact own `dists/<dist>/`
        prefix and with a binary package suffix, which no index, Release, signature, or
        `by-hash` object carries; anything else there could overwrite metadata of this dist
        or another one sharing the root -> [VALIDATION.md](VALIDATION.md#filename-safety).

        Args:
            path: A POSIX-normalized payload key.

        Returns:
            True for a key in the `dists/` tree outside the own tree, or inside it without a
            binary package suffix.
        """
        if not self.in_index_tree(path):
            return False
        return not is_own_tree_payload(path, self.own_tree)

    def names_nested_dist(self, key: str) -> bool:
        """Report whether a Release key would name another dist inside the own tree.

        A `Release` or `InRelease` below the own tree reads as the root Release of a dist
        nested there unless its directory is an index directory, so mirroring it would make
        the target refuse itself as a root of nested dists
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            key: A Release key, relative to the own tree.

        Returns:
            True for a componented layout's key whose directory names no index directory and
            whose last segment is a root Release name, as `main/InRelease`.
        """
        if not self.own_tree:
            return False
        head, _, name = key.rpartition("/")
        return (
            bool(head)
            and name in DIST_RELEASE_NAMES
            and not reads_as_index_dir(f"{self.dist}/{head}")
        )

    @property
    def _flat_dir(self) -> str | None:
        """The directory a flat layout's indices sit in: the dist when it is a real one."""
        return self.dist if self.is_real_dist() else None

    def is_real_dist(self) -> bool:
        """Check if the distribution name is a real dist, one naming a flat layout's directory.

        Returns:
            True when the dist is a non-empty run of ASCII letters and digits; False for None,
            the empty string, or a name such as `/` or `./`
            -> [VALIDATION.md](VALIDATION.md#distribution-names).
        """
        return self.dist is not None and _REAL_DIST.fullmatch(self.dist) is not None
