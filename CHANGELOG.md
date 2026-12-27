# Changelog

## 0.5.4

### Fixed

- Archives whose bucket index records are 12 bytes, a layout of older Hyper Backup
  versions, now restore. `doctor` stopped on them with "index record size 12, only 28 and
  32 are implemented" (#11). The layout comes from Synology's own reader and has not been
  restored from a real archive yet, so run `doctor` first. Every chunk is still checked
  against its MD5, which this layout keeps in the bucket in front of the chunk's data.
- `doctor` fails when a share's file list cannot be read. Before, it skipped the share and
  could still call the archive recoverable with nothing sampled. By @mh-masum6875 (#13).

## 0.5.3

### Fixed

- Archives stored without compression (`data_compress_type` 0, "none" in `doctor`) now
  restore. Every chunk of such an archive failed before. Found and diagnosed by @tabrindle
  on two 12 TB archives, with the patch this fix builds on (#9). A stored chunk that is
  itself valid zlib data, such as a git object, comes back as stored: hbkit keeps the
  decoding whose MD5 matches.

## 0.5.2

No change to how hbkit reads or restores archives.

- CI now restores the synthetic test archives on Windows too, with liblz4 built by vcpkg.
  The README says what that does and doesn't prove.
- The project page links the new site guides: restoring without a NAS, damaged backups,
  and Apple silicon Macs.
- PyPI metadata: the homepage is the site, Python 3.10 to 3.13 are listed, more keywords.

## 0.5.1

### Fixed

- The test suite no longer needs `/bin/bash`, so it runs in Nix and other build sandboxes.
  The closed-pipe test now closes the pipe itself, before hbk writes anything.

## 0.5.0

### New

- **Backup versions.** `list`, `get`, `verify`, `info`, `doctor` and `tui` read any
  version: `--version N`, `--version @YYYY-MM-DD[ HH:MM[:SS]]` / `--before '…'` (newest
  complete version that started no later than that local time), `--allow-incomplete`.
  The default is still the newest version, but now the newest *complete* one, read for
  every share alike.
- **`hbk <archive> versions [--porcelain]`** lists versions with start time and status.
  It needs no password.
- `list` accepts the same glob as `get` when the pattern contains `*`, `?` or `[`.
- `--` ends the options.
- Each backup version gets its own cached index; superseded ones are deleted.

### Changed — check your scripts

Exit codes are now distinct and documented (README, "Exit codes"):

| situation | 0.4.8 | 0.5.0 |
|---|---|---|
| password missing (non-interactive) | 1 | 3 |
| wrong password | 1 or 2 | 3 |
| glob/pattern matched nothing (`get`, `verify`) | 1 | 5 |
| pattern matched nothing (`list`) | 0 | 5 |
| not enough disk space | 1 | 6 |
| usage error / usage text shown | 1 | 2 |
| interrupted `get`/`verify` | 0 or 1 | 130 |
| unexpected internal error | 1 | 2 |
| requested version missing / not complete | — | 4 |
| output pipe closed (`… \| head`), `list`/`versions`/`info` | 1 (traceback) | 0 |
| output pipe closed, `get`/`verify` | 1 (traceback) | 141 |

Arguments and options a command used to ignore are refused with code 2: a stray word
after the destination (an unquoted path with a space), `--strict` outside `get`, `-j` on
`list`/`info`/`doctor`, a repeated option, `--porcelain` outside `versions`.

`hbk --version` alone still prints hbkit's version; `hbk --version 3 <archive> …` now
selects backup version 3.

### Fixed

- Resuming into a directory that holds another version's restore no longer keeps a file
  just because its size matches; the restore record now names each file's source.
