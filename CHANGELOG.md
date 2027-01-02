# Changelog

Released changes and their upgrade notes. Planned work → [ROADMAP.md](ROADMAP.md); entry format and
release steps → [SETUP.md](SETUP.md#release).

## Unreleased

| Change | Migration |
| -- | -- |
| txstore | Requires txstore 0.1.9 or later, for S3 folder markers that no longer count as files and safer history writes → [Dependency policy](SETUP.md#dependency-policy). |
| Folder markers on `s3://` | A key ending in `/`, as an S3 console creates for a folder, is no longer a file: `check` does not report it as an orphan, and one under `dists/` no longer reads as a dist that does not load. Before, `check --fix` could not delete it → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#storage-abi). |
| `revert` on `fs://` | It now removes a directory in place of a file when that holds nothing but directories. One that holds any file, a hidden one included, still makes it fail → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#lifecycle). |
| History write whose response was lost | The command now succeeds with a warning when the history did land. Before, it failed, and running `revert` again undid one more change → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#failure-semantics). |
| Broken index at the source | A `sync` now skips, with a warning, an index the source lists but answers over `http://` or `https://` with status 403 or 410 or serves with wrong content, as `Contents-amd64` at packages.couchbase.com and packages.icinga.com. Before, it failed, as it still does for an index the mirror holds, and for a `Packages` or `Sources` index or the `Release` beside it when the content is wrong. You can remove an `--indices-exclude` glob you set only to get past an index that is now skipped (#49) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Source that answers 403 for a missing file | Every command now reads a file an `http://` or `https://` repository answers with status 403 or 410 as missing where it can go on without it: one of `Release` and `InRelease`, one of `Release.gpg` and `InRelease`, a `Packages` or `Sources` form beside another, or a per-arch `Release`. Before, it failed (#103) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Root file refused at the source | A `sync` deletes a `Release`, `InRelease`, or `Release.gpg` the mirror holds when the source refuses it that way and the load goes on without it, also with GPG verification on, as it does for one the source lacks. Before, the `sync` failed and the mirror kept it (#103) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Refused signatures with `--skip-verify-gpg` | When `Release.gpg` and `InRelease` are both refused that way, a `sync` now mirrors the repository as unsigned, with a warning, and deletes the signatures the mirror holds. With GPG verification on, it still fails (#103) → [CRYPTO.md](CRYPTO.md#gpg). |
| Package the root `Release` lists too | In a repository that keeps packages under `dists/<dist>/`, such a `.deb` is now handled as any other package, also with an `--indices-exclude` glob that matches it. The next `sync` copies one the mirror lacks, and fails when the source lacks it or its content does not match the `Release`; `check` reports it missing, `check --fix` keeps it, and `remove` deletes the file. `sync --indices-only` no longer copies or deletes it. Before, a `sync` could leave it out and succeed (#102) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Package file no package index lists | In such a repository, a `sync` no longer copies a `.deb` that only the root `Release` lists, and `check` reports one the mirror holds as an orphan, which `check --fix` deletes (#102) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `Release` entry of a removed package | `remove` now also drops the entry the root `Release` holds for a package file it deletes. Before, a flat repository kept listing the file (#102) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Warning for a listed file that is no index | It now reads `'…' listed in Release is no index.`, without `of a flat repository. Skipped.`, since the file can still be mirrored as a package; update log filters matching the old text (#102). |
| Package named like an index | A `.deb` the root `Release` lists whose name starts like an index beside it, as `Packages.foo_1_amd64.deb`, is no longer read as a form of that index. Before, a command could fail with `unsupported index form`, a save dropped its `Release` entry, and one in another dist of a shared root held back deletions in `pool/` → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Outdated package under current indices | A `sync` now copies a package again, with a warning, when its size in the mirror differs from the `Size` the source records, unless the digests and size debkit stored with it show that it is the source's file. It fails when another dist of the root records other content for the package or does not load. Before, it exited 0 and kept a file apt refuses. Other content of the same size still needs `--verify-existing` (#52) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Wrong `Size` at the source | When it is smaller than the source's own file, a `sync` now fails also if the mirror holds the package without stored digests, as one another tool copied. apt refuses the package, so tell the repository's owner. Until the record is corrected, one `sync --verify-existing` lets later syncs pass only if that copy is the source's file and the mirror's indices already list it (#52) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Package linked out of an `fs://` mirror | A `sync` now fails when a package file is a symbolic link to a file outside the mirror's root. Before, it passed, though `check` could not read the file. Replace the link with the file or a hard link (#52) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Unreadable file in an `fs://` mirror | A `sync` that checks packages now reads the size of every file below the mirror's root, so it fails on one whose size cannot be read, as in a directory it may list but not enter, even if no index names that file. Before, it passed. `--indices-only` and `--skip-verify` read no sizes (#52). |
| Warning for a replaced package | A package of another size now logs `… has another size in target repo.` instead of `… have not valid checksums in target repo.`; update log filters matching the old text (#52). |
| Source that lists one package with different digests | When another dist of the mirror's root lists the package too, a `sync` no longer overwrites it with content that dist does not record. It keeps the held file if that matches any of the source's records, and otherwise fails before it copies anything. Before, it could exit 0 and leave the other dist's clients with a hash mismatch, or fail although the held file matched. The error now reads `… records other bytes for them than a source record, or shares no SHA digest with it`; update log filters matching the old text (#108) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `check --fix` without an architecture | It now fails when `--architectures` is empty and the `Release` field `Architectures` holds no valid name, as `x86_64`. Before, it deleted every package and exited 0; `debkit revert` undoes that while it is the last change. Name the architectures in `--architectures` → [VALIDATION.md](VALIDATION.md#architectures). |
| What `check` reads as an orphan | Only files in `dists/<dist>/` and `pool/`, or in `<dist>/` for a flat repository. For a flat one at the storage root, only binary packages and files named like an index, as `Packages.gz` or `Contents-amd64.gz`, directly in the root. Before, `check --fix` deleted other flat repositories and every other file of the root. A check of a repository with components still deletes the packages a flat repository keeps in `pool/`, so give the flat one its own root. An old package elsewhere, as in `pool/` for a flat repository, or an old source package file or `icons-*.tar.gz` directly in the root, is no longer reported, so delete it by hand (#40) → [VALIDATION.md](VALIDATION.md#purge-scope). |
| Architecture the `Release` does not declare | When `Architectures` omits an architecture, as `i386`, whose package index the `Release` lists, and `--architectures` does not name it, a `sync` no longer copies that index or the architecture's `Contents` and dep11 files. Before, a `sync` copied them without the packages, and `check --fix` kept them but deleted the packages. To mirror everything, name the architecture in `--architectures` for `sync` and `check` (#70) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Such files in a mirror | `check` now reports them as orphans and exits 1; `check --fix` deletes them, and a `sync` deletes each once the source changes it. Without the package index, a `sync` of another dist in the same root deletes nothing in `pool/` and can fail, as for any architecture you do not mirror; to avoid that, name the architecture when you sync the dist that lists it, or give that dist its own root (#70) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Server error from S3 | A 5xx answer never counts as a missing file. Before, one with a not-found code could make the next write replace the whole history → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#backend-specifics). |

## 0.1.8 - 2026-12-31

`sync` that deletes only what the target's own indices named, packages read from a `binary-all`
index where apt reads it, and commands that fail instead of losing packages to an index they cannot
read. Release → [v0.1.8](https://github.com/vinklat/debkit/releases/tag/v0.1.8).

| Change | Migration |
| -- | -- |
| What a `sync` deletes | Only what the target's own indices named and the source dropped, and an unselected index the source changed. Before, it deleted every unrecognised file; `debkit revert` undoes that while it is the last change (#39) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Component only the target URL names | A `sync` still deletes its packages and package indices, even when the source publishes it, so name the same components in both URLs (#39) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Orphans a `sync` leaves | Packages of an architecture you stop selecting, or of a component you drop from both URLs, now stay. `check` reports them and exits 1; `check --fix` with the `sync` components, `--architectures`, and `--indices-exclude` deletes them (#39) → [CONFIG.md](CONFIG.md#check). |
| Package an unselected index lists | A `sync` now keeps a package the source dropped from every index you select while a readable unselected index in the target, unchanged at the source, still lists it. `check` reports it as an orphan (#92) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `sync --indices-only` | It now deletes the same index files as a full `sync`, and still no package (#89) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `sync --verify-existing --indices-only` | It now only warns about corrupt packages, and exits 0. Without `--indices-only`, a `sync` copies them again, and those an earlier release deleted; it keeps, with a warning, one another dist may need (#42) → [CRYPTO.md](CRYPTO.md#verification-failures). |
| Old `InRelease` in a mirror | A `sync`, also with `--indices-only`, now deletes an `InRelease` the source no longer publishes. Before, it could fail, or leave one that made `apt update` fail (#89) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `sync` between different dists | It now fails before changing anything; before, it deleted the target's dist and exited 0. A target URL that leaves out the components of a componented source fails too, so add them → [VALIDATION.md](VALIDATION.md#debian-source-strings). |
| Secrets in a malformed URL | A URL with a query, or a raw space in its credentials, is now refused without being shown; before, messages could print part of a password or token. In credentials, write a space as `%20` and `?` as `%3F` (#93) → [VALIDATION.md](VALIDATION.md#debian-source-strings). |
| `@` in a dist or component name | No longer accepted. Before you upgrade, move the packages to a dist or component with another name: afterwards no URL can name the old one, and `check --fix` deletes such a component's packages as orphans → [VALIDATION.md](VALIDATION.md#debian-source-strings). |
| `binary-all` index | Where `Architectures` lists `all`, every command now reads it when apt does, as in packages.microsoft.com. Before, a `sync` left out or deleted packages only it lists; `check` reports them missing until the next `sync` (#98) → [VALIDATION.md](VALIDATION.md#architectures). |
| `binary-all` without `Architectures` | Where that field is missing or empty, `sync` and `check` now read the index too. `list`, `dump`, `stats`, and `remove` do only without the field and beside another binary architecture (#98) → [VALIDATION.md](VALIDATION.md#architectures). |
| Unreadable `binary-all` index | A `sync`, `insert`, `remove`, or `check --fix` now fails on one, and a `sync` also when the source lists but does not publish it. Do not leave it out with `--indices-exclude`: apt reads it in your mirror too (#98) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Repositories with only `all` packages | `list`, `dump`, `stats`, and `remove` no longer take one for empty when its `Architectures` lists only `all`, or `all` and `source`. To `sync` one, pass `--architectures all` (#98) → [VALIDATION.md](VALIDATION.md#architectures). |
| `insert` of a new architecture | It now adds the architecture, as `riscv64`, to a non-empty `Architectures`; before, `list`, `remove`, and others missed the package. The next `insert` of that architecture that changes something repairs it → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Commands after such an `insert` | Name the new architecture in `--architectures` for `check --fix`, which otherwise deletes its index and packages. A `sync --architectures ""` fails while a selected component has no index for it (#98) → [VALIDATION.md](VALIDATION.md#index-loading). |
| `insert` into an index it did not load | It now keeps packages of a component the URL does not name, or an architecture the `Release` does not declare; before, it dropped them. It fails on a broken index: restore it, not with `check --fix` (#76) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Index held only as `Packages.zst` | `insert`, `remove`, and `check --fix` now fail when an index they need has no form debkit can read; before, its packages could be lost. Publish `Packages.gz` too, with the tool that made the repository (#77) → [VALIDATION.md](VALIDATION.md#index-loading). |
| `check --fix` beside an unreadable `Sources` | With `source` selected, it now fails instead of deleting packages. Publish a `Sources.gz` and its SHA-256 `Release` entry in one step, or `sync` again; do not leave out `source` (#81) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Packages already lost that way | Run `debkit revert` while the `insert` or `check --fix` is the last recorded change; otherwise insert, sync, or restore them. Do that before any `check --fix`, which deletes files no index lists (#76, #77, #81) → [STORAGE.md](STORAGE.md#history-commands). |
| Damaged compressed index | One cut to zero bytes or filled with NUL bytes is now unreadable, and a `sync` from a source that publishes one fails. Before, it could read as empty, so a command could delete the packages of another dist → [VALIDATION.md](VALIDATION.md#index-decoding). |
| Index under an unusable name | Another dist's index listed only as `Packages.`, or any under a name storage cannot hold, counted as missing, so its packages could be deleted. Commands now keep them or fail. Publish it as `Packages.gz` too (#77) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Index forms not rewritten | `insert` and `remove` now refresh or unlist the `Release` entry of a form they do not write, as `Packages.zst`; before, `apt update` could fail with `Hash Sum mismatch`. The next index change repairs it (#72) → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Index files left unlisted | They stay in storage as orphans: `check` reports them and exits 1 until `check --fix` deletes them (#72) → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Mirrors an earlier `insert` or `remove` damaged | A `sync` with the same components and architectures as before restores the indices and undoes the change; add `--allow-release-rollback` while the source's `Date` is older than the change (#72, #76) → [CRYPTO.md](CRYPTO.md#release-freshness). |
| Orphans beside a dist that does not load | While another dist of the root does not load, as one without an index its `Release` lists, `check` skips orphans in `pool/`. A warning names it: sync it if you can, or separate the target roots → [VALIDATION.md](VALIDATION.md#index-selection). |
| `check --fix` on a shared storage root | It still deletes every unrecognised file. Do not run it on a root with a flat repository, a dist nested in another's tree (#32), or other files; on a flat repository, it also deletes every dist beside it (#40) → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Packages taken for index files | A package outside `dists/` whose path the `Release` lists as an index, as `main/dep11/icons-64x64.tar.gz`, is now mirrored and verified. Before, a `sync` skipped it and `check --fix` deleted it → [VALIDATION.md](VALIDATION.md#index-selection). |
| Packages only a per-architecture `Release` lists | They are now mirrored and verified; the next `sync` copies them. Before, a `sync` skipped or deleted them, `check` did not report them missing, and `check --fix` deleted them (#94) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Files that are no package or index | A `sync` now skips one that a package stanza or a flat `Release` names, as an `archive-key.gpg`, with a warning. Before, it overwrote such a file in the target and could later delete it (#90, #91) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Such files in a flat repository | `check` now reports one the `Release` lists, as `archive.key`, `md5sum.txt`, or a file in `dep11/`, as an orphan, and `check --fix` deletes it. Move a file you want to keep out of the storage root first (#91) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Packages a flat `Release` lists | Now handled as any other package: `remove` deletes the file, a `sync` fails when source and mirror both lack it, and `check` reports it. If `check` fails on an old copy, run `sync --verify-existing` once (#91) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Packages with another file name ending | One that does not end like a Debian package, as `.ipk` or `.tar.lz`, is no longer mirrored, with a warning. `check` reports a held copy as an orphan, `check --fix` deletes it, and `remove` keeps it (#90) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| txstore | Requires txstore 0.1.8 or later, for HTTP requests that S3-hosted repositories serve and safer `fs://` commits → [Dependency policy](SETUP.md#dependency-policy). |
| `+` in names on an `http(s)` source | Such a file now loads from Amazon S3, which answered 404 before. Request URLs in log lines and errors show `+` as `%2B`; update filters and proxy rules → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#backend-specifics). |
| Unreadable directory on `fs://` | Commands now fail with `Cannot list`. No repository file changes, so do not `revert`. Make the directory readable or use a root without `lost+found` → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#failure-semantics). |
| Files left by a failed write | They stay hidden. After a failed commit or killed write, check the repository, as they can hold a file's only copy. Then run `prune --orphans` → [txstore guide](https://github.com/vinklat/txstore/blob/v0.1.9/docs/guides/transactions.md#save-what-exists-only-once). |
| Directory in place of a file on `fs://` | Reverting the file or writing `d` and `d/child` now fails, changing nothing. Clear the directory by the guide, not `rm -r` → [txstore guide](https://github.com/vinklat/txstore/blob/v0.1.9/docs/guides/transactions.md#a-directory-left-by-a-refused-commit). |
| Power loss on `fs://` | Written files and the history are now flushed to disk, so writes take longer. Deletes and new directories are not, so run `check` after a power loss → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#failure-semantics). |

## 0.1.7 - 2026-12-28

Security fixes for forged `Release` content and signatures, `InRelease` files verified as apt does,
and `sync` and `remove` that keep files a repository still needs. Release →
[v0.1.7](https://github.com/vinklat/debkit/releases/tag/v0.1.7).

| Change | Migration |
| -- | -- |
| Security: forged Release content | 0.1.3 to 0.1.6 are affected; upgrade to this release. gpg verifies only the first 19 993 bytes of a line under a text signature and ignores NUL and CR at its end, so whoever could change what a source serves could add content, as another digest, to a signed `Release`, and `sync` mirrored the package it named. Such a file now fails with `GPGVerifyException` (Read) → [CRYPTO.md](CRYPTO.md#gpg). |
| Security: forged signatures | 0.1.3 to 0.1.6 are affected; upgrade to this release. A signature by any key, even one no keyring holds, could name a user ID that debkit read as gpg reporting a good signature, so whoever could change what a source serves could replace a whole signed `Release`, and `sync` mirrored it as verified. Such a file now fails with `GPGVerifyException` (Read) → [CRYPTO.md](CRYPTO.md#gpg). |
| Mirrors made before those fixes | Run `check` on each mirror: it now refuses a forged `Release` with `GPGVerifyException` (Read). Then `sync` it again, with `--allow-release-rollback` if the forged `Date` is newer than the source's → [CRYPTO.md](CRYPTO.md#release-freshness). |
| Mirrors changed by `insert` or `remove` before those fixes | `check` cannot clear them: the change signed the `Release` again with your key, forged entries included. `sync` each again even if `check` passes, with `--allow-release-rollback` while the source's `Date` is older than the change, then repeat the change, which the sync undoes → [CRYPTO.md](CRYPTO.md#release-freshness). |
| txstore | Requires txstore 0.1.7 or later, for S3 copies that keep digest metadata → [Dependency policy](SETUP.md#dependency-policy). |
| Large payloads on S3 | A payload of 8 MiB or more keeps its digest metadata on S3 → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#s3-copies). |
| Repeated copies of large payloads | With s3transfer before 0.18, as on Debian, 0.1.0 to 0.1.6 lost that metadata, so `sync` copied a held payload again when its index entry was new or changed; one stored before the upgrade may be copied once more in that case → [STORAGE.md](STORAGE.md#transactions). |
| History lock on Ceph RGW | An expired S3 history lock is taken over on Ceph RGW, instead of every write timing out until the lock is deleted by hand → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#s3-conditional-writes). |
| S3 permissions at 5 GiB or more | Grant `s3:GetObjectTagging`, and `s3:PutObjectTagging` for objects with tags; writing, replacing, or deleting an S3 object of 5 GiB or more, or reverting that, now fails without them → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#s3-copies). |
| S3 permissions for tagged objects | If something else tags objects under the target, grant `s3:GetObjectTagging` and `s3:PutObjectTagging`: on AWS, replacing or deleting a tagged object of 8 MiB or more, or reverting that, now copies its tags and can fail without them → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#s3-copies). |
| Lost S3 copy response at 5 GiB or more | Optionally grant `s3:ListMultipartUploadParts`, so a copy that landed while its response was lost succeeds instead of failing → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#s3-copies). |
| Invalid architecture directories | `sync` no longer mirrors or verifies an index under a `binary-<name>/` directory whose name is not an architecture, as `binary-x86_64/` in the Percona repositories, where a wrong digest failed every sync (#50) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Invalid architecture directories in a mirror | An existing target purges those indices on its next sync; until then `check` reports them as orphans and fails, and `check --fix` deletes them (#50) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `InRelease` that apt accepts | An `InRelease` whose layout gpg refuses and apt accepts now verifies, as those of the Microsoft, Azul Zulu, and Adoptium repositories; before, every command that verifies it stopped with `GPGVerifyException` (Read) (#51, #57) → [CRYPTO.md](CRYPTO.md#gpg). |
| `InRelease` that apt refuses | An `InRelease` whose signature holds text that is not base64, or a header with no value, as `Version:`, now fails with `GPGVerifyException` (Read); before, gpg could accept it, and `sync` then mirrored a file apt refuses. The source has to repair it (#57) → [CRYPTO.md](CRYPTO.md#gpg). |
| Signed files with an overlong line, a NUL, or a stray CR | A `Release` or `InRelease` holding one now fails with `GPGVerifyException` (Read) even when its signature is good, as a `Release.gpg` over a line longer than 19 993 bytes. The source has to repair it → [CRYPTO.md](CRYPTO.md#gpg). |
| Unreadable `Release.gpg` | One that gpg cannot read, as a truncated file or an HTML page, beside a `Release` over about 128 KB now fails with `GPGVerifyException` (Read); before, the command stopped with an uncaught exception reported as a debkit bug → [CRYPTO.md](CRYPTO.md#gpg). |
| Overlong line in a saved `Release` | `insert` or `remove` that would sign a `Release` with a line over 19 993 bytes, as a `Components` field naming hundreds of components, now fails with `ReleaseWriteException` (Write) and changes nothing; before, it succeeded and no later command could load the repository. `debkit revert` on that repository undoes it while it is the last change → [CRYPTO.md](CRYPTO.md#gpg). |
| Memory of a signature check | Checking an `InRelease` or `Release` of many short lines takes a small multiple of its size; before, a 16 MiB `InRelease` that gpg accepted could take over 1 GiB. Reading the fields of an accepted file still takes tens of times its size → [STYLE.md](STYLE.md#performance). |
| New signature over an unchanged `Release` | `sync` now copies an `InRelease` or `Release.gpg` the source signed again, as after a key rotation; before, the mirror kept the old signature until the `Release` changed. The next `sync` corrects an existing mirror (#56) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Root files replaced mid-sync | `sync` writes the root `Release`, `InRelease`, and `Release.gpg` it verified instead of fetching them again, so a source whose hosts serve different signatures, or that signs again mid-run, no longer fails it with `ChecksumException` (Distrustful) (#60) → [CRYPTO.md](CRYPTO.md#verification-order). |
| Root Release file a flat index stopped naming | `sync` no longer deletes the root `Release`, `InRelease`, or `Release.gpg` it copied when the index of a flat mirror named it as a package and the source's index no longer does. The next `sync` corrects an existing mirror (#63) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Unpublished root file a flat index names | When a flat repository's index names a root Release file it does not publish, `sync` no longer keeps the mirror's old copy or fails on the missing file, and `check` no longer reports it as missing. The next `sync` corrects an existing mirror (#63) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `remove` of a package naming an index | When a flat repository's package names an index or a root Release file, `remove` drops the package and keeps the file, instead of deleting it or failing on a missing one. Restore an index `remove` already deleted, as `Contents-amd64.gz`, by hand. A `.deb` the Release itself lists is kept too, with a warning (#65) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `remove` of a package two indices list | `remove` keeps a file another index it loaded still lists, as two architectures with a different `Section`, and in a repository with components one any other index of the dist lists, as a component the target URL does not name; before, it deleted the file and `check` reported it missing (#67) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `remove` beside a broken index | In a repository with components, `remove` now fails, changing nothing, when no index it loaded still lists a removed package's file and another index of the dist is in storage but cannot be read, since it may list the file: one the target URL or the Release's `Architectures` does not select, a `Sources` index, or one held only as `Packages.zst`; repair that index, or sync it again, first (#67) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Shared file `remove` already deleted | If that `remove` is the last transaction, run `debkit revert`, which also brings the removed stanza back, then repeat the `remove`; else insert or sync the package again, which also lists it again where it was removed (#67) → [VALIDATION.md](VALIDATION.md#index-selection). |

## 0.1.6 - 2026-12-21

Field names compared without case as apt reads them, a hint on a history lock timeout, and `remove`
that no longer creates a missing target. Release →
[v0.1.6](https://github.com/vinklat/debkit/releases/tag/v0.1.6).

| Change | Migration |
| -- | -- |
| txstore | Requires txstore 0.1.6 or later, for `StorageLockTimeoutException` → [Dependency policy](SETUP.md#dependency-policy). |
| `remove` on a missing target | `remove` no longer creates a missing target directory, with its `.transactions.lock`, or an empty S3 bucket; 0.1.0 to 0.1.5 created them before failing in the Read group; now a missing one fails at the history lock (Generic) → [STORAGE.md](STORAGE.md#construction). |
| Lock timeout | A write, `revert` without `--dry-run`, or `prune` that times out on the S3 history lock logs txstore's message, then a hint to wait for any other writer and retry, instead of the bare timeout (#24) → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). |
| `.deb` control `Filename` and `Size` | A `.deb` whose control file names `filename:`, `size:`, or a digest field in another case can no longer set the published `Filename`, `Size`, or digests; 0.1.0 to 0.1.5 published its values, so an uploader to the incoming storage could point a stanza at another package's pool path (#11) → [VALIDATION.md](VALIDATION.md#field-names). |
| `.deb` control `Architecture` | An inserted `.deb`, bare or listed in a `.changes`, reads its control `Architecture` named in any case, so `architecture: amd64` now targets only `amd64`, where 0.1.0 to 0.1.5 inserted it into every arch, and `architecture: source` is refused (#11) → [VALIDATION.md](VALIDATION.md#architectures), names → [VALIDATION.md](VALIDATION.md#field-names). |
| `.deb` control `Source` | A `.deb` control's `Package`, `Source`, and `Version` are read in any case, so a lowercase `source:` now names the pool path, which 0.1.0 to 0.1.5 took from the package name, and a lowercase `package:` or `version:` no longer refuses the upload (#11) → [VALIDATION.md](VALIDATION.md#filename-safety), names → [VALIDATION.md](VALIDATION.md#field-names). |
| `.changes` source upload | `insert` refuses a `.changes` whose `Architecture` field, named in any case, lists `source`; 0.1.0 to 0.1.5 read only `Architecture` and inserted its `.deb` (#11) → [VALIDATION.md](VALIDATION.md#sources-stanzas), names → [VALIDATION.md](VALIDATION.md#field-names). |
| `--pkg-pattern` keys without case | A `--pkg-pattern` key matches its field in any case, so `remove` with `{"package": …}` now removes the packages it names; 0.1.0 to 0.1.5 matched none (#11) → [VALIDATION.md](VALIDATION.md#package-pattern-matching). |
| Release freshness without case | `sync` reads `Date` and `Valid-Until` named in any case, so an expired `valid-until:` that 0.1.0 to 0.1.5 ignored is now refused, a `date:` source is compared instead of refused for having no `Date`, and a target's `date:` now sets the floor (#11) → [CRYPTO.md](CRYPTO.md#release-freshness), names → [VALIDATION.md](VALIDATION.md#field-names). |
| Release continuation across paragraphs | A bare token after an empty line no longer joins a Release's second paragraph to its first, so the first paragraph's `Valid-Until` and digests stay in force, as apt reads them; 0.1.0 to 0.1.5 let the second paragraph's override them after `Architectures:` or `Components:` → [VALIDATION.md](VALIDATION.md#blank-lines). |
| Field names without case | Field names are compared without case, as apt reads them, so a lowercase `checksums-sha256:` in a `.changes`, a `sha256:` block, `components:`, or `architectures:` in a Release, `architecture:` in a per-arch Release, and an upstream stanza with `filename:` or `directory:` now load; a Release `sha256:` block now produces digests and listed indices, and a flat index's `architecture:` now splits `dump` and `stats` slots (#11) → [VALIDATION.md](VALIDATION.md#field-names). |

## 0.1.5 - 2026-12-17

Own-tree payloads and asctime Release dates. Release →
[v0.1.5](https://github.com/vinklat/debkit/releases/tag/v0.1.5).

| Change | Migration |
| -- | -- |
| Own-tree payloads | A `.deb`, `.udeb`, or `.ddeb` whose `Filename` lies under the dist's own `dists/<dist>/`, as in the Docker, MongoDB, pgAdmin, and Proxmox repositories, is mirrored and kept as a payload; 0.1.0 to 0.1.4 skipped it, so a sync read the source as empty and deleted every held payload, and `check --fix` deleted those payloads as orphans (#25) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Target emptied by an earlier release | On a transactional target an earlier sync or `check --fix` of such a repository emptied, run `debkit revert` until that run is undone, each run reverting the latest transaction `debkit log` lists, then sync again → [CONFIG.md](CONFIG.md#revert). |
| Nested dist in an own tree | A sync of a dist writes the binary packages its index lists under a dist nested in its tree, as `dists/bookworm/mongodb-org/8.0/` in `dists/bookworm/`, over the nested dist's copies; sync such dists into separate target roots (#32) → [ROADMAP.md](ROADMAP.md#known-deviations). |
| asctime Release dates | A `Date` or `Valid-Until` in asctime form, as the Open Build Service writes it for `pkgs.k8s.io` and CRI-O, is read as UTC as apt reads it; 0.1.0 to 0.1.4 refused it, so every sync that checked Release freshness rolled back (#29) → [VALIDATION.md](VALIDATION.md#release-dates). |

## 0.1.4 - 2026-12-14

Approved redirects of GPG-verified repositories, the transaction outcome after a failed write, and
safer logging of untrusted repository text. Release →
[v0.1.4](https://github.com/vinklat/debkit/releases/tag/v0.1.4).

| Change | Migration |
| -- | -- |
| Redirects | `--allow-redirects` follows the redirects txstore approves for a GPG-verified `http(s)` repository, as to a CDN; `--redirect-targets` adds prefixes → [STORAGE.md](STORAGE.md#construction). |
| Refused redirect | A refused redirect names its target in the error and in a warning; on a storage in the Redirect scope, follow it with `--allow-redirects`, adding the target with `--redirect-targets` → [STORAGE.md](STORAGE.md#construction). |
| Skipped architecture cause | An architecture skipped as unavailable logs its cause, such as a refused redirect → [VALIDATION.md](VALIDATION.md#index-loading). |
| txstore | Requires txstore 0.1.5 or later, for `RedirectPolicy` → [Dependency policy](SETUP.md#dependency-policy). |
| `%25` in names | A file, dist, or component name holding `%25`, as `100%25.dsc`, is no longer refused as an unsafe key; one still holding a `%XX` escape after one decode is → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#filename-safety). |
| Failed-write messages | An `insert`, `remove`, `sync`, or `check --fix` write that raises after its transaction started ends with what it left on the target, as `The transaction was rolled back; the target is unchanged.` → [STORAGE.md](STORAGE.md#transaction-outcome). |
| Removed warnings | `Some data may have been left unfinished.` and `Some data may have remained incomplete.` are no longer logged; update log filters matching them. |
| Closed-write log | A successful write on a transactional target logs `Transaction closed.` at INFO → [STORAGE.md](STORAGE.md#transaction-outcome). |
| Quoted names in messages | A file name, path, Release key, or field value debkit reads from a `.changes`, a `.deb`, an index, or a Release is quoted and cut at 80 characters where a log line or error message names it, as `Copy (1/3): 'pool/main/f/foo/foo_1_amd64.deb'` → [STYLE.md](STYLE.md#logging). |
| Quoted names upgrade | Update log filters matching a bare file name or path → [STYLE.md](STYLE.md#logging). |
| Log message cap | Each log message, in `plain` and `json` format, is cut at 4096 characters with `...(+N chars)` before its control characters are escaped, so a storage error naming a long remote key no longer makes a line as long; each traceback line is cut the same way → [STYLE.md](STYLE.md#logging). |
| Per-file error lines | A per-file or per-architecture failure line, as `Error transfer file …: …`, shows the storage error cut at 256 characters with `...(+N chars)`, since the error names the whole key the line already quotes cut → [STYLE.md](STYLE.md#logging). |
| Escaped log text | `json` log messages now escape control characters as `\xNN` like `plain`, so a newline reads `\x0a` in the decoded message; update log filters matching a raw newline → [STYLE.md](STYLE.md#logging). |
| Escaped format characters | Both log formats and `brief` output also escape Unicode format characters (bidi, zero-width, tag) and U+2028/U+2029 as `\uNNNN`, or `\UNNNNNNNN` above U+FFFF, and a traceback's control characters → [STYLE.md](STYLE.md#logging). |
| Capped token warnings | A Release with many distinct invalid `Components` or `Architectures` tokens, or index paths naming no architecture, logs the first 10 of each instead of one line per token → [STYLE.md](STYLE.md#logging). |
| Token count line | Past the first 10, one line counts the rest, as `5 more invalid tokens in Release Architectures not logged.` → [STYLE.md](STYLE.md#logging). |
| Component name whitespace | `--component` and `DEBKIT_COMPONENT` refuse a name holding whitespace with a usage error; before, `insert --component "a b"` wrote it into `Components`, where it read back as two components → [VALIDATION.md](VALIDATION.md#debian-source-strings). |
| Architecture length | An architecture token longer than 64 characters, from `--architectures`, a Release, or an upload, is refused or dropped like a malformed one → [VALIDATION.md](VALIDATION.md#architectures). |
| Token warning wording | A dropped Release `Components` token reads like an architecture one, as `'../x' in Release Components is not a safe name. Skipped.`, and a dropped index-path architecture ends in `Skipped.`; update log filters matching `Release component '…'` → [STYLE.md](STYLE.md#logging). |
| Capped record warnings | Many unsafe `Filename` stanzas in an index, unsafe index paths in a Release, index paths a Release digest block owns, payloads with inconsistent digests across source indices, or unsafe or unloadable shared-root dists log the first 10 lines of each walk → [STYLE.md](STYLE.md#logging). |
| Record count line | Past the first 10, one line counts the rest, as `5 more skipped stanzas in an index not logged.` → [STYLE.md](STYLE.md#logging). |
| Capped name lists | A sync refusing to overwrite many held payloads, the `Shared root: keeping what dists … claim` line, and the DEBUG `failed packages:` line after a sync's retries name the first 10 and count the rest, as `and 5 more` → [STYLE.md](STYLE.md#logging). |
| Check listing lines | `check` logs each missing file (DEBUG) and orphan file (INFO) on its own line, as `Missing file: 'pool/…'`, instead of one line listing them all; update log filters matching `Missing files:` or `Orphan files:` → [STYLE.md](STYLE.md#logging). |
| Missing Components warning | `Components field not found in Release of non-flat repo.` is no longer logged when the deb source string names the components, since the field is then never read → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Shared-root refusals | A shared-root dist with an unsafe name or one that does not load logs only what failed, without `its payloads are kept.` or `nothing outside dists/<dist>/ is deleted or overwritten.` → [STYLE.md](STYLE.md#logging). |
| Shared-root summary | A walk with any such dist ends with `Shared root incomplete: N dists with an unsafe name, M failing to load; nothing outside dists/<dist>/ is deleted or overwritten.` → [STYLE.md](STYLE.md#logging). |
| Crash traceback | An exception no exit group catches, or one ending a worker thread, a debkit bug, is now logged at CRITICAL through the log handler instead of Python's default report: escaped, one JSON object under `--log-format json`, and indented under its line in `plain` → [STYLE.md](STYLE.md#logging). |
| Crash exit status | An uncaught exception in the main thread still exits 1 → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). |
| Crash traceback upgrade | Update tooling that scrapes a raw Python traceback → [STYLE.md](STYLE.md#logging). |
| Ignored exception | An exception Python ignores, as one raised in a finalizer, is logged at ERROR through the log handler the same way; a record that fails to format is reported as one escaped `--- Logging error:` line → [STYLE.md](STYLE.md#logging). |
| Long traceback | A traceback longer than 220 lines keeps its first 200 and last 20 around `...(+N lines)` → [STYLE.md](STYLE.md#logging). |
| Interrupt | Ctrl-C logs `Interrupted.` at WARNING, one JSON object under `--log-format json`, instead of Python's traceback, which is logged only at DEBUG; update tooling matching `KeyboardInterrupt` → [STYLE.md](STYLE.md#logging). |

## 0.1.3 - 2026-12-07

A blank line before an `InRelease` signature, several signatures, non-ASCII signed Releases, and
stricter input checks. Release → [v0.1.3](https://github.com/vinklat/debkit/releases/tag/v0.1.3).

| Change | Migration |
| -- | -- |
| InRelease blank line | An `InRelease` with a blank line before its signature now matches its `Release` instead of failing the load with `ChecksumException` (Distrustful) → [CRYPTO.md](CRYPTO.md#gpg). |
| Components on save | `insert` or `remove` through a URL naming some components, as `URL DIST main`, now keeps every other component the root Release lists in `Components` instead of dropping it, which made apt skip it → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Non-ASCII signed Release | A signed root Release with a non-ASCII field value, as `Description: Dépôt`, now gets an `InRelease` that verifies; before, its body was double-encoded, apt reported a bad signature, and every later `insert` or `remove` failed with `GPGVerifyException` (Read). `Release` and `Release.gpg` stayed valid, so delete such an `InRelease` and the next `insert` or `remove` writes a good one → [CRYPTO.md](CRYPTO.md#gpg). |
| Malformed `.deb` header | A `.deb` whose ar member header holds a non-numeric field now fails with `DebFileException` (Read) instead of a Python traceback → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). |
| Several signatures | A signed Release with a good signature from the trusted keyring followed by one whose key is not in it now verifies, as apt accepts it, instead of failing with `GPGVerifyException` (Read); one bad signature, or signature input gpg cannot read, still refuses it, in any order → [CRYPTO.md](CRYPTO.md#gpg). |
| Release date tokens | A Release `Date` or `Valid-Until` with text between its fifth token and the last, as `… 08:47:46 CEST UTC`, is now refused as `VALIDATION.md` states; before, the named zone read silently as UTC → [VALIDATION.md](VALIDATION.md#release-dates). |
| `.` as a listed file | A `Sources` stanza or a `.changes` that lists a file named `.` is now refused with `PackagesException` or `ChangesException` (Read); before, a `Sources` payload key named its directory → [VALIDATION.md](VALIDATION.md#filename-safety). |

## 0.1.2 - 2026-12-05

S3 CA bundle trust on txstore 0.1.4, nested component selection, and Release-listed per-arch indices
only. Release → [v0.1.2](https://github.com/vinklat/debkit/releases/tag/v0.1.2).

| Change | Migration |
| -- | -- |
| txstore | Requires txstore 0.1.4 or later → [Dependency policy](SETUP.md#dependency-policy). |
| S3 CA bundle | With TLS verification on, S3 now follows boto3's CA bundle lookup instead of always certifi → [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.9/CONFIG.md#tls-trust). |
| S3 CA settings for other tools | With TLS verification on, check the CA bundle settings you set for other tools → [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.9/CONFIG.md#tls-trust). |
| S3 CA bundle path | A path that does not resolve now fails the S3 connection, at construction for a target debkit creates → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#construction). |
| S3 private CA | A private-CA endpoint no longer needs `--skip-verify-ssl` → [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.9/CONFIG.md#tls-trust). |
| S3 AWS environment | An unknown AWS profile or, with verification on, an empty CA bundle setting now fails S3 construction → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#construction); which group each URL ends in → [STORAGE.md](STORAGE.md#construction). |
| HTTP CA bundle | A CA bundle path that does not resolve is now a `StorageException` from the HTTPS request instead of a raw `OSError` → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#construction). |
| HTTP CA bundle failures | An HTTP CA bundle path that does not resolve → `RepoReadException`, `ChangesException`, or `DebFileException` (Read) → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). |
| Unlisted per-arch Release | A per-arch `Release` the root Release does not list is now absent, never probed or read, even with `--skip-verify`, so a command that loads the repository, both ends of `sync` included, no longer stops on it → [VALIDATION.md](VALIDATION.md#index-loading). |
| Unlisted per-arch Release failures | The load no longer fails on one with `ChecksumException` (Distrustful), or with `ReleaseReadException` (Read) past the size cap → [VALIDATION.md](VALIDATION.md#index-loading). |
| Unlisted per-arch Release under `--skip-verify` | The load no longer fails on one with `ReleaseReadException` (Read) when it did not parse, or with `ComponentException` (Read) when it named no or another architecture → [VALIDATION.md](VALIDATION.md#architectures). |
| Unlisted per-arch Release storage | Storage is no longer probed or read for one, so a backend failure there no longer stops `insert`, `remove`, or `check --fix` with `ComponentException` (Read) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Unlisted per-arch Release in a mirror | `sync` no longer copies one, so one an earlier `sync --skip-verify` mirrored is purged from a listable target; `check` reports one as an orphan and `check --fix` deletes it → [VALIDATION.md](VALIDATION.md#index-loading). |
| Nested components | A sync selecting `main`, by its source string or by `Components`, no longer mirrors the indices of a component its source Release lists below it, such as `main/debug`, unless the selection names that component too → [VALIDATION.md](VALIDATION.md#index-selection). |
| Nested components in a mirror | An existing target purges those indices on its next sync; `check` reports them as orphans, and `check --fix` deletes them → [VALIDATION.md](VALIDATION.md#index-selection). |
| Deep components | A `Components` token past the component depth cap is now dropped and logged → [VALIDATION.md](VALIDATION.md#index-selection). |
| Release log line | A Release load now logs its identifying, date, and selection fields, each quoted and cut at 80 characters, instead of every field, so `Description`, `Changelogs`, `Acquire-By-Hash`, and other fields debkit does not read are no longer logged → [STYLE.md](STYLE.md#logging). |
| Index directory components | A `Components` token with a `/` ending in an index directory, such as `main/source` or `main/binary-amd64`, is now dropped and logged rather than loaded as a component → [VALIDATION.md](VALIDATION.md#index-selection). |
| Index directory components failures | A load that reads its components from the Release no longer fails on such a token with `ComponentException` (Read) → [VALIDATION.md](VALIDATION.md#index-selection). |

## 0.1.1 - 2026-11-22

Size-capped storage reads on txstore 0.1.3. Release →
[v0.1.1](https://github.com/vinklat/debkit/releases/tag/v0.1.1).

| Change | Migration |
| -- | -- |
| txstore | Requires txstore 0.1.3 or later → [Dependency policy](SETUP.md#dependency-policy). |
| Unsupported operation | An operation the backend lacks is now a `StorageNotSupportedException` instead of a bare `NotImplementedError`, handled like any storage failure → [EXCEPTIONS.md](EXCEPTIONS.md#domain-exceptions). |
| Oversized objects | A checked copy longer than its recorded `Size` stops → `ChecksumException` (Distrustful); when a cap applies → [VALIDATION.md](VALIDATION.md#object-sizes). |
| Stream read failures | A backend error while an S3 or HTTP body is read is now a `StorageException` instead of escaping unwrapped → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#storage-abi). |
| Stream read failures in a sync copy | A failed copy is retried, then → `RepoSyncException` (Sync) → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). |
| Read metrics | A read refused at its cap counts one read error and no read bytes in the `-o json` metrics → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#storage-abi). |

## 0.1.0 - 2026-11-12

Initial public release, on the public txstore storage package: insert, remove, inspect, sync, and
check Debian repositories on fs, S3, and HTTP, with transactional writes and history. Release →
[v0.1.0](https://github.com/vinklat/debkit/releases/tag/v0.1.0).

| Change | Migration |
| -- | -- |
| Variables | Every variable gains the `DEBKIT_` prefix: `TARGET_URL` → `DEBKIT_TARGET_URL`, `S3_SECRET` → `DEBKIT_S3_SECRET`, and so on → [CONFIG.md](CONFIG.md). |
| Switches | `--skip-verify 1` → `--skip-verify`; `--skip-verify-gpg false` → omit it or pass `--no-skip-verify-gpg`. The same holds for `--skip-verify-ssl` and `--allow-release-rollback`. |
| Logging | `-l` gains `DEBKIT_LOG_LEVEL` and drops `TRACING`; `--log-format json` is new. |
| Filesystem URLs | `fs://` takes an absolute path only: `fs://debian` → `debian` or `fs:///abs/debian` → [VALIDATION.md](VALIDATION.md#storage-urls). |
| S3 bucket ACL | A created bucket no longer inherits `--s3-default-acl`; pass `--s3-bucket-acl` to set one. |
| S3 credentials | Unset S3 credentials fall back to `TXSTORE_S3_ACCESS` / `TXSTORE_S3_SECRET`. |
| `--history-max-age` | Now has an upper bound → [VALIDATION.md](VALIDATION.md#history-retention). |
| Help | `--help` no longer prints secret values taken from the environment. |
| Secret flags | `-t`/`--s3-secret` and `--gnupg-passphrase` are gone: set `DEBKIT_S3_SECRET` and `DEBKIT_GNUPG_PASSPHRASE` instead → [CONFIG.md](CONFIG.md#secrets). |
| Pool layout | An inserted `.deb` lands in Debian's source pool layout under its source package name, not its upload path's first letter and `Package` name → [VALIDATION.md](VALIDATION.md#filename-safety). Old pool keys stay valid; re-inserting an existing version adds a second stanza under its new key. |
| GnuPG home | `--gnupg-home` defaults to `~/.gnupg`, not `.gnupg` under the working directory, so a checkout cannot plant the trusted keyring → [CONFIG.md](CONFIG.md#global-flags). Keep a per-directory home with `DEBKIT_GNUPG_HOME=$PWD/.gnupg`. |
| Trusted keys | Verification reads no `gpg.conf`, so its `keyring` lines and key retrieval or import no longer authenticate a signer: import the keys into the trusted keyring → [CRYPTO.md](CRYPTO.md#gpg). GnuPG has a minimum version → [Prerequisites](SETUP.md#prerequisites-and-install). |
| Signing without a passphrase | Fixed: with no `DEBKIT_GNUPG_PASSPHRASE`, gpg read the first line of the Release as the passphrase, so `Release.gpg` and `InRelease` signed the Release without it. Re-sign such a repository with any `insert` or `remove`. |
