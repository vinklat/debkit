# Changelog

Released changes and their upgrade notes. Planned work → [ROADMAP.md](ROADMAP.md); entry format and
release steps → [SETUP.md](SETUP.md#release).

## Unreleased

| Change | Migration |
| -- | -- |
| What a `sync` deletes | A `sync` now deletes only the packages and index files that the target's own indices named and the source dropped. Before, it deleted every file of the storage root it did not recognise, as an `archive-key.gpg` or another flat repository, and exited 0; `debkit revert` restores them while that `sync` is the last recorded change → [STORAGE.md](STORAGE.md#history-commands) (#39) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Orphans a `sync` leaves | A `sync` no longer deletes the files of an architecture or index you stop selecting. Nor does a later `sync` delete a dropped package that one with `--indices-only`, or one beside a dist that does not load, left behind. `check` reports them and exits 1, and `apt update` can fail with `Hash Sum mismatch` on an index left that way. Run `debkit check --fix` with the components, `--architectures`, and `--indices-exclude` of the `sync` (#39) → [CONFIG.md](CONFIG.md#check). |
| `InRelease` a source lists but does not publish | A `sync` now deletes an old copy the target holds. Before, it failed when the source's `Release` named such an `InRelease` or `Release.gpg` in its digest block → [VALIDATION.md](VALIDATION.md#index-selection). |
| `sync --indices-only` | It now deletes an index file the source dropped, and an old `InRelease` the source no longer publishes. Before, that `InRelease` stayed beside the new `Release`, and `apt update` could fail until the next full `sync` (#89) → [VALIDATION.md](VALIDATION.md#index-selection). |
| Packages at a path that reads like an index | A package the repository keeps outside `dists/` and `pool/` at a path its `Release` also lists for an index, as `main/dep11/icons-64x64.tar.gz`, is now mirrored and verified as a package. Before, a `sync` skipped it and exited 0, `remove` left its file, and `check --fix` deleted it → [VALIDATION.md](VALIDATION.md#index-selection). |
| A package stanza that names a file that is no package | A `sync` now skips it with a warning, as an `archive-key.gpg` or another repository's `Release`. Before, it overwrote such a file in the target with the source's copy, and deleted it once the source no longer named it. A flat source's `Release` that lists such a file [still does both](ROADMAP.md#known-deviations) (#90) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Packages with another file name ending | A package file that does not end like a Debian one, as `.ipk` or `.DEB`, is no longer mirrored, and its index still lists it. A `sync` keeps a copy you already hold, but `check` reports it as an orphan and `check --fix` deletes it (#90) → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `check --fix` on a storage root with other content | It still deletes every file it does not recognise. Do not run it on a storage root that also holds a flat repository, a dist nested in another's tree, as `dists/bookworm/updates/` (#32), or files that belong to no repository; checking a flat repository also deletes every other dist beside it (#40) → [CONFIG.md](CONFIG.md#check). |
| Index forms `insert` and `remove` do not write | When the `Release` lists a plain `Packages` that the repository does not hold, both now refresh its entry. They unlist every other form they do not write, as a `Packages.zst`, or a `Packages.xz` the repository does not hold. Before, those entries kept describing the old index, and `apt update` could fail with `Hash Sum mismatch` (#72) → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Repositories changed before that fix | The next `insert` or `remove` that changes the same index corrects it. A `sync` corrects a mirror too, and undoes the change; add `--allow-release-rollback` while the source's `Date` is older than the change (#72) → [CRYPTO.md](CRYPTO.md#release-freshness). |
| Unlisted index files | An index file `insert` or `remove` unlisted stays in storage as an orphan: `check` reports it and fails until `check --fix` deletes it (#72) → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| `insert` into an index it did not load | `insert` now keeps the packages of a component the target URL does not name, and of an architecture the `Release` lists an index for but does not declare. Before, it replaced that index with one listing only the new package, and exited 0 (#76) → [VALIDATION.md](VALIDATION.md#index-loading). |
| `insert` into a broken index it did not load | `insert` now fails, changing nothing, when such an index does not decode or fails its digest; before, it replaced the index and exited 0. Restore the index first, and not with `check --fix`, which can delete its packages; a mirror can be synced again with the same URLs and `--architectures` as before (#76) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Indices replaced before that fix | `debkit revert` undoes the `insert` while it is the last recorded change → [STORAGE.md](STORAGE.md#history-commands); otherwise insert the lost packages again. An `all` package returns only to the architectures the `Release` declares (#76) → [VALIDATION.md](VALIDATION.md#architectures). |
| `check --fix` after such an `insert` | Restore the packages first, since it deletes their payloads. Name every component of the repository in its target URL and every architecture in `--architectures`, not only the restored ones: it deletes the files of any it leaves out (#76) → [CONFIG.md](CONFIG.md#check). |
| Mirrors replaced before that fix | A `sync` that selects the same components and architectures as before restores the index too, and undoes the `insert`; add `--allow-release-rollback` while the source's `Date` is older than the `insert` (#76) → [CRYPTO.md](CRYPTO.md#release-freshness). |
| Index held only as `Packages.zst` | `insert`, `remove`, and `check --fix` now fail, changing nothing, when a `Packages` index they select, or one `insert` adds a package to without selecting it, is held only in a form debkit cannot read. Before, `check --fix` deleted its packages and `insert` replaced the index, both with exit 0. Publish the index as `Packages.gz` too, with the tool that made the repository (#77) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Packages lost to such an index | Before any other `check --fix`, which would delete the packages of a replaced index, run `debkit revert` while the `check --fix` or `insert` that lost them is the last recorded change, twice if the `check --fix` followed the `insert` → [STORAGE.md](STORAGE.md#history-commands). Otherwise insert them again if `insert` replaced the index, or restore them and publish `Packages.gz` with the tool that made the repository. A mirror whose source publishes `Packages.gz` can be synced again as in the #76 row on mirrors above, without an `--indices-exclude` that leaves out `Packages.gz` (#77). |
| `check --fix` beside an unreadable `Sources` | With `source` selected, `check --fix` now fails, changing nothing, when it cannot read a `Sources` index, as a `Sources.zst` or one with only MD5 checksums. Before, it deleted the source packages only that index lists, and exited 0. With the tool that made the repository, replace the index and its `Release` entry in one step with a `Sources.gz` with SHA-256 checksums: `check --fix` deletes the packages of an index the `Release` does not list. Or `sync` the mirror again from a source with a readable index that `--indices-exclude` does not leave out. Do not drop `source` from `--architectures` instead: that deletes the source packages → [CONFIG.md](CONFIG.md#check) (#81) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Source packages lost to such a `check --fix` | `debkit revert` restores them while that `check --fix` is the last recorded change → [STORAGE.md](STORAGE.md#history-commands). Otherwise `sync` the mirror again as in the row above, or restore the files by hand (#81). |
| Index form with an impossible name | When no readable form of an index is held, every command that loads it now fails with a storage error if the `Release` also lists a form whose name storage cannot hold, as one over 255 bytes on `fs://`. Before, the index counted as missing, and `check --fix` deleted its packages. With the tool that made the repository, remove the entry and publish the index as `Packages.gz` in one step: with the entry gone and no readable form held, the index counts as missing again, and `check --fix` deletes its packages (#77) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Index listed only as `Packages.` | `sync`, `check --fix`, and `remove` now keep the packages of another dist whose index has only this name, with an empty extension, and `remove` fails, changing nothing, when an undeclared architecture's index has it and may list the package. Before, they could delete those packages. `debkit revert` undoes that while it is the last recorded change; publish the index as `Packages.gz` too (#77) → [VALIDATION.md](VALIDATION.md#index-selection). |
| txstore | Requires txstore 0.1.8 or later, for HTTP requests that S3-hosted repositories serve and safer `fs://` commits → [Dependency policy](SETUP.md#dependency-policy). |
| `+` in names on an `http(s)` source | A file whose name holds `+`, as `foo_1.0+deb13u1_amd64.deb`, now loads from a repository hosted on Amazon S3, which answered 404 before. Log lines and errors show the `+` of a request URL as `%2B`, so update filters and proxy rules matching the raw `+` → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#backend-specifics). |
| Unreadable directory on `fs://` | A command that lists or writes an `fs://` storage now fails with a storage error when a directory under its root cannot be listed, instead of skipping it. Make it readable to the user running debkit; for a root on a mount point with a root-owned `lost+found`, use a subdirectory as the root → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#failure-semantics). |
| Files left by such a failure | A write that fails with `Cannot list` changes no repository file, so do not `revert` it, but each try can leave its staged files hidden in the storage. Once the directory is readable, `prune --orphans` deletes them, together with what every other failed write left. If an earlier write failed with `Failed to commit` or `Refusing to commit`, or was killed, check the repository first: those files can hold the only copy of one it replaced or deleted → [txstore transactions guide](https://github.com/vinklat/txstore/blob/v0.1.8/docs/guides/transactions.md#save-what-exists-only-once). |
| Directory in place of a file on `fs://` | A `revert` of a file whose path is now a directory, and a write that stages both a file and a path below it, as `d` and `d/child`, now fail before changing any file, instead of possibly part-way. A refused `revert` stays in the history: run it again once the directory is cleared. A refused `sync` works again once its source lists only one of the two; if that is the file `d`, clear the directory `d` first too. Clear it as the guide says, not with `rm -r`: it, or the target of a symlink in its place, can hold files you need → [txstore transactions guide](https://github.com/vinklat/txstore/blob/v0.1.8/docs/guides/transactions.md#a-directory-left-by-a-refused-commit). |
| Power loss on `fs://` | The files a commit or `revert` writes, and the history, are flushed to disk, so writes to an `fs://` target take longer. Deletes and newly created directories are not: after a power loss, a deleted file can be back, and a new file can be missing together with its new directory, so run `check` → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#failure-semantics). |
| `sync --verify-existing --indices-only` | It now warns about corrupt packages and deletes none; the exit status is still 0, so look for the warnings in the log. Before, it deleted them, and nothing copied them again. To replace them, run `sync --verify-existing` without `--indices-only`: it copies each again while the source still lists it, but keeps, with a warning, one that another dist sharing the root may need (#42) → [CRYPTO.md](CRYPTO.md#verification-failures). |
| Packages deleted by such a `sync` | A `sync` without `--indices-only` copies them again while the source still lists them (#42). |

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
| Large payloads on S3 | A payload of 8 MiB or more keeps its digest metadata on S3 → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#s3-copies). |
| Repeated copies of large payloads | With s3transfer before 0.18, as on Debian, 0.1.0 to 0.1.6 lost that metadata, so `sync` copied a held payload again when its index entry was new or changed; one stored before the upgrade may be copied once more in that case → [STORAGE.md](STORAGE.md#transactions). |
| History lock on Ceph RGW | An expired S3 history lock is taken over on Ceph RGW, instead of every write timing out until the lock is deleted by hand → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#s3-conditional-writes). |
| S3 permissions at 5 GiB or more | Grant `s3:GetObjectTagging`, and `s3:PutObjectTagging` for objects with tags; writing, replacing, or deleting an S3 object of 5 GiB or more, or reverting that, now fails without them → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#s3-copies). |
| S3 permissions for tagged objects | If something else tags objects under the target, grant `s3:GetObjectTagging` and `s3:PutObjectTagging`: on AWS, replacing or deleting a tagged object of 8 MiB or more, or reverting that, now copies its tags and can fail without them → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#s3-copies). |
| Lost S3 copy response at 5 GiB or more | Optionally grant `s3:ListMultipartUploadParts`, so a copy that landed while its response was lost succeeds instead of failing → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#s3-copies). |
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
| `%25` in names | A file, dist, or component name holding `%25`, as `100%25.dsc`, is no longer refused as an unsafe key; one still holding a `%XX` escape after one decode is → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.8/VALIDATION.md#filename-safety). |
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
| S3 CA bundle | With TLS verification on, S3 now follows boto3's CA bundle lookup instead of always certifi → [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.8/CONFIG.md#tls-trust). |
| S3 CA settings for other tools | With TLS verification on, check the CA bundle settings you set for other tools → [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.8/CONFIG.md#tls-trust). |
| S3 CA bundle path | A path that does not resolve now fails the S3 connection, at construction for a target debkit creates → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#construction). |
| S3 private CA | A private-CA endpoint no longer needs `--skip-verify-ssl` → [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.8/CONFIG.md#tls-trust). |
| S3 AWS environment | An unknown AWS profile or, with verification on, an empty CA bundle setting now fails S3 construction → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#construction); which group each URL ends in → [STORAGE.md](STORAGE.md#construction). |
| HTTP CA bundle | A CA bundle path that does not resolve is now a `StorageException` from the HTTPS request instead of a raw `OSError` → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#construction). |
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
| Stream read failures | A backend error while an S3 or HTTP body is read is now a `StorageException` instead of escaping unwrapped → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#storage-abi). |
| Stream read failures in a sync copy | A failed copy is retried, then → `RepoSyncException` (Sync) → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). |
| Read metrics | A read refused at its cap counts one read error and no read bytes in the `-o json` metrics → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.8/STORAGE.md#storage-abi). |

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
