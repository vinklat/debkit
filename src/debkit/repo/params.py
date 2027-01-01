"""Class containing Debian repository parameters."""

from __future__ import annotations

import logging
import posixpath
import re
from typing import TYPE_CHECKING

from txstore import is_unsafe_path, redact_url

if TYPE_CHECKING:
    from collections.abc import Iterable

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

# Debian's architecture-independent pseudo-architecture: its packages serve every binary
# architecture, so its indices are always mirrored, and loaded where apt reads them
# -> [VALIDATION.md](VALIDATION.md#architectures).
ARCH_ANY = "all"

# The Debian index layout below a component: `binary-<arch>/Packages*` and `source/Sources*`
# -> [VALIDATION.md](VALIDATION.md#repository-index-paths).
BINARY_DIR_PREFIX = "binary-"
BINARY_INDEX_NAME = "Packages"
SOURCE_INDEX_NAME = "Sources"

# The only payloads a componented dist keeps in its own `dists/<dist>/` tree: binary packages,
# whose suffix names no metadata -> [VALIDATION.md](VALIDATION.md#filename-safety).
BINARY_PACKAGE_SUFFIXES = (".deb", ".udeb", ".ddeb")

# The compression suffixes a source tarball or a flat index can carry, whether or not debkit reads
# the form -> [VALIDATION.md](VALIDATION.md#filename-safety).
_COMPRESSION_SUFFIX = r"\.(?:gz|bz2|xz|lzma|lz4|zst)"

# The files of a source package, as the `dpkg-source` formats name them; `.asc` signs an upstream
# tarball -> [VALIDATION.md](VALIDATION.md#filename-safety).
_SOURCE_PACKAGE_FILE = re.compile(
    rf"[^/]\.(?:dsc|diff\.gz|tar{_COMPRESSION_SUFFIX}(?:\.asc)?|git|gitshallow)\Z"
)

# The indices of a flat layout, plain or compressed, whether or not debkit reads the form, with no
# `/`: its Release sits in a directory that can hold other content
# -> [VALIDATION.md](VALIDATION.md#filename-safety).
_FLAT_INDEX_KEY = re.compile(
    rf"(?:{BINARY_INDEX_NAME}|{SOURCE_INDEX_NAME}|(?:Contents|Translation|Commands)-[^/.\s]+"
    rf"|Components-[^/.\s]+\.yml|icons-[^/.\s]+\.tar)(?:{_COMPRESSION_SUFFIX})?"
)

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

# a real dist names a directory of a flat layout; the empty string names none
# -> [VALIDATION.md](VALIDATION.md#distribution-names)
_REAL_DIST = re.compile(r"[A-Za-z0-9]+")


def is_safe_name(name: str) -> bool:
    """Report whether a relative storage subpath is safe to build a key from.

    A dist, component, `Sources` `Directory`, or package `Filename`: it may hold `/`
    (`updates/main`), but never a segment that steers the path out of its directory
    -> [VALIDATION.md](VALIDATION.md#debian-source-strings),
    [VALIDATION.md](VALIDATION.md#filename-safety).

    Args:
        name: A POSIX-normalized relative subpath.

    Returns:
        True when the name is non-empty, not `.`, and passes the unsafe-key rule.
    """
    return name not in ("", ".") and not is_unsafe_path(name)


def split_deb_source(source: str) -> list[str]:
    """Split a deb source string into its URL, dist, and components.

    Fields are separated by any whitespace run. A raw space in the credentials of the URL ends the
    URL field early, so the rest of a password would pass for a dist or component, which messages
    name -> [CONFIG.md](CONFIG.md#secrets). The `@` that ends the credentials then follows the URL.
    A space in its query does the same and leaves no such mark, so a `?` in the URL field is refused
    here, before a caller logs a field; storage takes no query either.

    Args:
        source: The deb source string, or a URL alone.

    Returns:
        The fields, the URL first; empty for a blank string.

    Raises:
        RepoParamsException: If a field after the URL holds `@`, or the URL holds `?`.
    """
    fields = source.split()
    if any("@" in field for field in fields[1:]):
        raise RepoParamsException(
            "a dist or component holds '@': percent-encode a space in the credentials of the URL"
        )
    if fields and "?" in fields[0]:
        raise RepoParamsException(
            "the URL holds '?': it takes no query; percent-encode a '?' in its credentials"
        )
    return fields


def is_package_file(path: str) -> bool:
    """Report whether a payload key ends like a binary or source package file.

    A `Filename` or `Directory` is remote metadata, so one naming any other file, as a key or
    another repository's `Release`, could overwrite it in a shared root
    -> [VALIDATION.md](VALIDATION.md#filename-safety).

    Args:
        path: A POSIX-normalized payload key.

    Returns:
        True for a binary package suffix or a source package one, compared in exact case.
    """
    return path.endswith(BINARY_PACKAGE_SUFFIXES) or _SOURCE_PACKAGE_FILE.search(path) is not None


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
            RepoParamsException: If the deb source string is invalid, a space splits the
                credentials of its URL, or its URL holds a query.
            RepoParamsException: If a componented source names an unsafe dist or component.
        """
        if not isinstance(deb_source, str):
            raise RepoParamsException("no debian source provided")

        parts = split_deb_source(deb_source)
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
        the prefix is returned unchanged, so an already-relative key round-trips.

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

    @property
    def indices_prefix(self) -> str:
        """The dist's index tree, derived so it never disagrees with `dist` and `is_flat`.

        Returns:
            `dists/<dist>` for a componented layout with a dist, else empty
            -> [VALIDATION.md](VALIDATION.md#repository-index-paths).
        """
        return "" if self.is_flat or not self.dist else f"dists/{self.dist}"

    def is_index_key(self, key: str) -> bool:
        """Report whether a key a root Release lists can be an index of this layout.

        A componented Release reaches only its own `dists/<dist>/`, which holds indices and
        own-tree payloads. A flat one sits in a directory that can hold other content, at the
        storage root every other repository, so listing a file does not make it an index
        -> [VALIDATION.md](VALIDATION.md#filename-safety).

        Args:
            key: Path as the Release lists it, relative to the layout prefix.

        Returns:
            In a componented layout, True unless the key ends like a binary package; in a flat
            one, True for a key with no `/` that is named like an index, which a root Release file
            is not.
        """
        if self.is_flat:
            return _FLAT_INDEX_KEY.fullmatch(key) is not None
        # not `is_package_file`: a source package suffix also ends an index, as `icons-*.tar.gz`
        return not key.endswith(BINARY_PACKAGE_SUFFIXES)

    def is_index_tree_key(self, path: str) -> bool:
        """Report whether a payload key lands in the `dists/` tree of a componented layout.

        Every dist sharing the root keeps its Release and indices there, so a remote
        `Filename` or `Directory` naming that tree could overwrite another dist's metadata
        -> [VALIDATION.md](VALIDATION.md#filename-safety). A flat layout has no such tree. This
        reports location only: a `Packages` caller exempts `is_own_tree_payload()` keys, a
        `Sources` caller exempts none.

        Args:
            path: A POSIX-normalized payload key.

        Returns:
            True for `dists` or a key under `dists/` in a componented layout.
        """
        return not self.is_flat and (path == "dists" or path.startswith("dists/"))

    def is_own_tree_payload(self, path: str) -> bool:
        """Report whether a payload key is a binary package in the dist's own index tree.

        Some repositories keep their packages under `dists/<dist>/`; a binary package suffix
        names no metadata, and the exact own prefix keeps the key out of every sibling dist's
        tree -> [VALIDATION.md](VALIDATION.md#filename-safety). A dist nested under the prefix
        still reads as own (#32) -> [ROADMAP.md](ROADMAP.md#known-deviations).

        Args:
            path: A POSIX-normalized payload key.

        Returns:
            True for a key under `dists/<dist>/` whose suffix is in `BINARY_PACKAGE_SUFFIXES`,
            both compared in exact case; False for a flat layout or a missing dist.
        """
        prefix = self.indices_prefix
        return (
            bool(prefix)
            and path.startswith(f"{prefix}/")
            and path.endswith(BINARY_PACKAGE_SUFFIXES)
        )

    def purgeable(self, unclaimed: Iterable[str], payloads: Iterable[str]) -> set[str]:
        """Filter held paths no index claims down to those in the layout's purge scope.

        The storage root may hold other repositories and files, so only a path in the scope is
        an orphan -> [VALIDATION.md](VALIDATION.md#purge-scope).

        Args:
            unclaimed: Held paths that neither the package set nor the index set holds.
            payloads: The payload paths the loaded indices list.

        Returns:
            The paths of `unclaimed` in the scope.
        """
        if self.is_flat and not self._flat_dir:
            return {
                path
                for path in unclaimed
                if "/" not in path and (is_package_file(path) or self.is_index_key(path))
            }

        own = (f"{self._flat_dir}/",) if self.is_flat else (f"{self.indices_prefix}/", "pool/")
        payload_dirs = {
            path.partition("/")[0] for path in payloads if "/" in path and not path.startswith(own)
        }
        # a flat layout reads no other dist's claims, so one stanza would expose all of them
        payload_dirs.discard("dists")
        scope = (*own, *(f"{name}/" for name in payload_dirs))
        return {path for path in unclaimed if path.startswith(scope)}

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
