"""Read a Synology Hyper Backup (.hbk) archive directly. No Synology software required.

Format (reverse engineered; all integers BIG-ENDIAN):
  version_list.off_virtual_file -> virtual_file.index record (56B)
    i64 @0 = (file_chunk_index_id << 48) | byte_offset
  -> Config/file_chunk<id>.index @byte_offset : flat array of BE i64 keys, 8B each
  -> each key = byte offset into Pool/chunk_index (29B records)
       u8 mode @0 ; if mode&1 -> i64 cite_offset @1 (indirect, recurse)
                    else      -> i32 bucket_id @1, i32 bucket_index_offset @5
  -> Pool/<pool>/<bucket_id>>11>/<bucket_id & 0x7FF>.index @bucket_index_offset  (32B record)
       u32 comp_len, u32 offset, u32 uncomp_len, md5[16] of DECOMPRESSED chunk,
       u32 crc32 of record[0:28]  (28B: the same without the CRC; 12B: u32 len, u32 offset,
       u32 mod_ver, with the chunk's md5 in the 16 bucket bytes before its stored data)
  -> same-named .bucket @offset, comp_len bytes: raw LZ4 BLOCK (zlib is the fallback codec;
     SYNO::Backup::decompress dispatches type 1/2/4 = lz4 / lz4-hc / zlib; type 0 stores the
     chunk uncompressed, comp_len == uncomp_len)

Index families are <N>.idx shards concatenated in numeric order; records start at stream
offset 64; only shard 0 carries the 64-byte header (magic 0x7053A86E).

Synology writes a generation suffix on most files (`0.idx.2`, `1.db.2`, `index_ver.json.1`).
Everything here resolves `name`, `name.1`, `name.2`... transparently, preferring the highest
generation, and ignores macOS AppleDouble junk (`._*`).
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import struct
import zlib
from collections import OrderedDict
from dataclasses import dataclass

class NeedPassword(Exception):
    """The archive is encrypted and no password was supplied."""


class UnsupportedArchive(Exception):
    """The archive uses a layout this reader does not implement. Never guess - a wrong
    guess here means silently wrong bytes, which is the one outcome a recovery tool
    must never produce."""


def parse_moment(text: str) -> float:
    """'YYYY-MM-DD[ HH:MM[:SS]]' (or with 'T') in local time -> the last unix second it
    covers: a bare date runs to the next local midnight (23 or 25 hours on a DST change),
    a minute to :59, a second is exact. Raises ValueError for anything else."""
    import datetime as dt

    text = text.strip()
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?", text)
    if not m:
        raise ValueError(f"not a date: {text!r} (want YYYY-MM-DD[ HH:MM[:SS]])")
    day = dt.date.fromisoformat(m.group(1))
    if m.group(2) is None:
        return dt.datetime.combine(day + dt.timedelta(days=1), dt.time()).timestamp() - 1
    else:
        start = dt.datetime.combine(day, dt.time(int(m.group(2)), int(m.group(3)),
                                                 int(m.group(4) or 0)))
        span = 1 if m.group(4) is not None else 60
    return start.timestamp() + span - 1


class VersionNotFound(Exception):
    """The requested backup version does not exist, is not complete, or no version
    matches the requested date."""


class InvalidVersionSpec(ValueError):
    """A version selector that is neither a number nor '@' plus a date: a typo, not a
    missing backup."""


@dataclass(frozen=True)
class Version:
    """One backup run. `timestamp` (unix seconds, start of the run) and `status` are None
    when the archive has no Config/version_info.db to say."""
    id: int
    timestamp: int | None = None
    status: str | None = None

    @property
    def complete(self) -> bool | None:
        """True only for status 'Complete', the one value seen on real archives; any
        other status counts as unfinished. None when the archive does not record it."""
        return None if self.status is None else self.status == "Complete"


MAX_OPEN_BUCKETS = int(os.environ.get("HBK_MAX_OPEN", "64"))
BUCKET_BUF = int(os.environ.get("HBK_BUCKET_BUF", 1 << 22))   # read-ahead; platter drives care
INDEX_BUF = int(os.environ.get("HBK_INDEX_BUF", 1 << 16))     # chunk keys are mostly sequential;
                                                             # unbuffered = one syscall per 29 B
MAGIC = 0x7053A86E
SHARD_SIZE = 8 << 20        # every index shard is exactly 8 MiB except the last

_LZ4_CANDIDATES = [
    os.environ.get("HBK_LZ4"),
    "/opt/homebrew/lib/liblz4.dylib",
    "/usr/local/lib/liblz4.dylib",
    "/usr/lib/x86_64-linux-gnu/liblz4.so.1",
    "/usr/lib/aarch64-linux-gnu/liblz4.so.1",
    "liblz4.so.1", "liblz4.so", "liblz4.dylib",
    "liblz4.dll", "lz4.dll",                       # Windows (untested)
]
_lz4 = None


def lz4():
    """Lazily bind liblz4. Note the x86_64 dylib inside HyperBackupExplorer.app will
    not load on Apple Silicon - use a native one (brew install lz4)."""
    global _lz4
    if _lz4 is None:
        for c in _LZ4_CANDIDATES:
            if not c:
                continue
            try:
                lib = ctypes.CDLL(c)
            except OSError:
                continue
            lib.LZ4_decompress_safe.argtypes = [ctypes.c_char_p, ctypes.c_char_p,
                                                ctypes.c_int, ctypes.c_int]
            lib.LZ4_decompress_safe.restype = ctypes.c_int
            _lz4 = lib
            break
        else:
            raise RuntimeError("liblz4 not found - set HBK_LZ4 to its path (brew install lz4)")
    return _lz4


def _decodings(raw: bytes, ulen: int, stored_first: bool):
    """The ways a chunk payload can decode to `ulen` bytes: a raw LZ4 block, zlib (compress
    type 4), or the payload as stored (compress type 0, where the stored length equals the
    uncompressed one). A stored payload can itself be valid LZ4 or zlib data (a git object
    is a zlib stream), so the caller keeps the first decoding whose MD5 matches. An archive
    whose task says type 0 tries the stored bytes first.
    """
    if stored_first and len(raw) == ulen:
        yield raw
    dst = ctypes.create_string_buffer(ulen)
    if lz4().LZ4_decompress_safe(raw, dst, len(raw), ulen) == ulen:
        yield dst.raw
    try:
        z = zlib.decompress(raw)
    except zlib.error:
        z = None
    if z is not None:
        yield z
    if not stored_first and len(raw) == ulen:
        yield raw


def _decode(raw: bytes, ulen: int, md5: bytes, verify: bool, stored_first: bool) -> bytes | None:
    """The first decoding whose MD5 matches, or the first decoding at all when not verifying."""
    for data in _decodings(raw, ulen, stored_first):
        if not verify or hashlib.md5(data).digest() == md5:
            return data
    return None


# ------------------------------------------------------------ path resolution

_SHARD = re.compile(r"^(\d+)\.idx(?:\.(\d+))?$")


def resolve(d: str, base: str) -> str:
    """Find `base` / `base.<gen>` inside directory `d`, preferring the highest generation."""
    best = None
    try:
        names = os.listdir(d)
    except OSError as e:
        raise FileNotFoundError(f"{d}: {e}") from e
    for f in names:
        if f.startswith("._"):
            continue
        if f == base:
            gen = 0
        elif f.startswith(base + "."):
            suf = f[len(base) + 1:]
            if not suf.isdigit():
                continue
            gen = int(suf)
        else:
            continue
        if best is None or gen > best[0]:
            best = (gen, f)
    if best is None:
        raise FileNotFoundError(f"no {base}[.gen] in {d}")
    return os.path.join(d, best[1])


class Cat:
    """Numbered <N>.idx[.gen] shards presented as a single logical byte stream.

    Shards are a fixed SHARD_SIZE except the last, so offsets are computed rather than
    measured. That matters enormously on network mounts: stat-ing every shard cost ~2,600
    round-trips on a 3 TB archive (minutes before reading a byte). We now do one directory
    listing plus a single stat of the final shard.

    The numbering can have GAPS: a real archive was missing 7.idx from one family and
    27.idx from another. A shard's logical position therefore comes from its filename,
    never from its position in the sorted list - compacting the list slides every shard
    after a gap 8 MiB early, and the wrong bytes still parse as plausible records. That
    was issue #1: valid chunk lists read as garbage for any file stored past a gap.

    Reading inside a gap returns nothing rather than the neighbouring shard's bytes, so
    a hole surfaces as a short read and then a loud failure upstream, never as silent
    corruption.
    """

    def __init__(self, d: str):
        self.d = d
        found: dict[int, tuple[int, str]] = {}
        for f in os.listdir(d):
            if f.startswith("._"):
                continue
            m = _SHARD.match(f)
            if not m:
                continue
            n, gen = int(m.group(1)), int(m.group(2) or 0)
            if n not in found or gen > found[n][0]:
                found[n] = (gen, f)
        if not found:
            raise FileNotFoundError(f"no .idx shards in {d}")
        shard_ids = sorted(found)
        self.files = [found[k][1] for k in shard_ids]
        last = os.path.getsize(os.path.join(d, self.files[-1]))
        self.sizes = [SHARD_SIZE] * (len(self.files) - 1) + [last]
        self.starts = [k * SHARD_SIZE for k in shard_ids]
        self.total = self.starts[-1] + last
        self._positions = dict(zip(shard_ids, range(len(shard_ids))))
        self._fh: dict[int, object] = {}
        # Shard 0 carries a 64-byte header that declares the record size, so readers do
        # not have to hardcode per-DSM-version layouts.
        with open(os.path.join(d, self.files[0]), "rb") as fh:
            head = fh.read(64)
        if len(head) < 64:
            raise UnsupportedArchive(f"{d}: shard 0 is shorter than its header")
        w = struct.unpack(">16I", head)
        if w[0] != MAGIC:
            raise UnsupportedArchive(f"{d}: bad magic {w[0]:#010x}, expected {MAGIC:#010x}")
        self.kind, self.variant = w[1], w[2]
        self.record_size = w[4]
        self.declared_total = (w[5] << 32) | w[6]

    def read(self, off: int, n: int) -> bytes:
        """Read n bytes at logical offset off, spanning shards as needed."""
        out = b""
        i = off // SHARD_SIZE
        while n > 0:
            pos = self._positions.get(i)
            if pos is None:
                break
            st = self.starts[pos]
            take = min(n, st + self.sizes[pos] - off)
            if take <= 0:
                break
            fh = self._fh.get(pos)
            if fh is None:
                fh = self._fh[pos] = open(os.path.join(self.d, self.files[pos]), "rb",
                                          buffering=INDEX_BUF)
            fh.seek(off - st)
            got = fh.read(take)
            out += got
            if len(got) < take:            # short shard: stop rather than mis-align
                break
            off += take
            n -= take
            i += 1
        return out

    def close(self):
        for fh in self._fh.values():
            fh.close()
        self._fh.clear()


class _LazyCats(dict):
    """file_chunk<N>.index families, opened only when a file actually references one."""

    def __init__(self, dirs: dict[int, str]):
        super().__init__()
        self._dirs = dirs

    def get(self, k, default=None):
        if k in self:
            return self[k]
        d = self._dirs.get(k)
        if d is None:
            return default
        self[k] = c = Cat(d)
        return c

    def __missing__(self, k):
        c = self.get(k)
        if c is None:
            raise KeyError(k)
        return c

    def values(self):
        return [v for v in dict.values(self)]

    @property
    def known(self) -> list[int]:
        """Every shard id the archive has, opened or not.

        Iterating the dict yields only what something has already touched, so a
        caller that just wants to *describe* the archive - `doctor` - has to ask
        for this instead, or it reports an archive with shards as having none.
        """
        return sorted(self._dirs)


def is_archive(d: str) -> bool:
    return os.path.isdir(os.path.join(d, "Pool")) and os.path.isdir(os.path.join(d, "Config"))


def find_archive_root(path: str) -> str:
    """Accept the .hbk directory itself, a parent containing one, or the .bkpi file."""
    path = os.path.abspath(os.path.expanduser(path))
    if os.path.isfile(path):
        path = os.path.dirname(path)
    if is_archive(path):
        return path
    if os.path.isdir(path):
        for e in sorted(os.listdir(path)):
            c = os.path.join(path, e)
            if not e.startswith("._") and os.path.isdir(c) and is_archive(c):
                return c
    raise FileNotFoundError(f"no Hyper Backup archive at {path}")


# --------------------------------------------------------------------- archive

class Archive:
    """One .hbk archive. Cheap to construct; caches open handles and bucket indexes."""

    def __init__(self, root: str, password: str | None = None,
                 version: str | int | None = None, allow_incomplete: bool = False,
                 unlock: bool = True):
        """`version` picks the backup version to read (see `resolve_version`); None reads
        the newest complete one. Only the share databases depend on it - the data pool is
        shared by every version - so extraction itself needs no version.

        `unlock=False` opens an encrypted archive without its password, for metadata that
        is stored in the clear (versions, task settings); names and data stay unreadable.
        """
        self.root = find_archive_root(root)
        self.crypto = None
        c, p = f"{self.root}/Config", f"{self.root}/Pool"
        self.vf = Cat(f"{c}/virtual_file.index")
        self.ci = Cat(f"{p}/chunk_index")
        self._fc_dirs: dict[int, str] = {}
        for e in os.listdir(c):
            m = re.match(r"^file_chunk(\d+)\.index$", e)
            if m and os.path.isdir(os.path.join(c, e)):
                self._fc_dirs[int(m.group(1))] = os.path.join(c, e)
        if not self._fc_dirs:
            raise FileNotFoundError(f"no file_chunk<N>.index directories in {c}")
        self.fc: dict[int, Cat] = _LazyCats(self._fc_dirs)
        pools = [e for e in os.listdir(p) if e.isdigit() and os.path.isdir(os.path.join(p, e))]
        if not pools:
            raise FileNotFoundError(f"no numbered pool directory under {p}")
        self.pools = sorted(pools, key=int)
        self.pool = os.path.join(p, self.pools[0])
        self._bidx: OrderedDict[int, bytes] = OrderedDict()
        self._bdat: OrderedDict[int, object] = OrderedDict()
        self._brec: dict[int, int] = {}
        self._bkey: dict[int, int] = {}      # bucket id -> index into crypto.data_keys
        self._stored_first = self.task_config().get("data_compress_type") == "0"
        self._password = None
        # The version list is stored in the clear: check the selector before unlocking,
        # so a typo or a missing version is reported without asking for a password.
        # an encrypted archive opened without its password: metadata only, never data
        self._locked = not unlock and self.is_encrypted()
        self.allow_incomplete = allow_incomplete
        self.version: int | None = None          # set only when explicitly chosen
        self._selected: tuple[int | None] | None = None   # memo of selected_version()
        if version is not None:
            self.version = self.resolve_version(version, allow_incomplete)
        if unlock and self.is_encrypted():
            if password is None:
                raise NeedPassword(f"{self.root} is encrypted - a password is required")
            self.crypto = self._open_crypto(password)
            self._password = password        # kept in memory so workers can be given it

        if self.vf.record_size != 56:
            raise UnsupportedArchive(
                f"virtual_file record size {self.vf.record_size}, only 56 is implemented")
        if self.ci.record_size not in (16, 29):
            raise UnsupportedArchive(
                f"chunk_index record size {self.ci.record_size}, "
                "only 16 (v1/v2) and 29 (v3) are implemented")

    # -- metadata ---------------------------------------------------------

    def task_config(self) -> dict:
        out: dict[str, str] = {}
        try:
            p = resolve(self.root, "_Syno_TaskConfig")
        except FileNotFoundError:
            return out
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "=" in line and not line.startswith("["):
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"')
        return out

    def _open_crypto(self, password: str):
        """Unwrap every version's data key using the password. Raises WrongPassword on mismatch."""
        import sqlite3

        from .crypto import ArchiveCrypto

        cfg = self.task_config()
        unikey = cfg.get("unikey")
        if not unikey:
            raise UnsupportedArchive("encrypted archive has no unikey in _Syno_TaskConfig")
        with open(resolve(f"{self.root}/Config", "public.pem"), "rb") as fh:
            pub = fh.read()
        db = sqlite3.connect(f"file:{resolve(f'{self.root}/Pool', 'vkey.db')}?immutable=1", uri=True)
        rows = db.execute("SELECT rsa_vkey, rsa_vkey_iv FROM vkey ORDER BY version_id").fetchall()
        db.close()
        if not rows:
            raise UnsupportedArchive("encrypted archive has no rows in vkey db")
        return ArchiveCrypto(password, unikey, pub, [(bytes(k), bytes(iv)) for k, iv in rows])

    def decrypt_name(self, stored: str) -> str:
        """Decrypt a stored filename, or return it unchanged for plaintext archives."""
        return self.crypto.decrypt_name(stored) if self.crypto else stored

    def is_encrypted(self) -> bool:
        return self.task_config().get("enable_data_encrypt", "false").lower() == "true"

    def shares(self) -> list[str]:
        d = f"{self.root}/Config/@Share"
        if not os.path.isdir(d):
            return []
        return sorted(e for e in os.listdir(d)
                      if not e.startswith("._") and os.path.isdir(os.path.join(d, e)))

    def share_versions(self, share: str) -> list[int]:
        d = f"{self.root}/Config/@Share/{share}"
        vs = set()
        for f in os.listdir(d):
            if f.startswith("._") or f.startswith("complete_list"):
                continue
            m = re.match(r"^(\d+)\.db(?:\.\d+)?$", f)
            if m:
                vs.add(int(m.group(1)))
        return sorted(vs)

    def versions(self) -> list[Version]:
        """Every backup version the archive records, oldest first.

        Read from Config/version_info.db (plain SQLite even on encrypted archives). An
        archive without that file falls back to the version numbers of the share
        databases, with no dates and no completion status. A version_info.db without the
        columns hbkit relies on, or without any rows, is refused rather than guessed at.
        """
        import sqlite3

        try:
            p = resolve(f"{self.root}/Config", "version_info.db")
        except FileNotFoundError as e:
            if e.__cause__ is not None:   # Config/ could not be listed: unknown, not absent
                raise UnsupportedArchive(f"cannot look for version_info.db: {e}") from None
            ids = sorted({v for s in self.shares() for v in self.share_versions(s)})
            return [Version(i) for i in ids]
        try:
            db = sqlite3.connect(f"file:{p}?immutable=1", uri=True)
            try:
                cols = {r[1] for r in db.execute("PRAGMA table_info(version_info)")}
                if not {"id", "timestamp", "status"} <= cols:
                    raise UnsupportedArchive(
                        f"{p}: no version_info(id, timestamp, status) table - unknown layout")
                rows = db.execute(
                    "SELECT id, timestamp, status FROM version_info ORDER BY id").fetchall()
            finally:
                db.close()
        except sqlite3.Error as e:
            raise UnsupportedArchive(f"{p}: unreadable ({e})") from None
        if not rows:            # e.g. a first backup that never finished: nothing to trust
            raise UnsupportedArchive(f"{p}: the version_info table has no rows")
        return [Version(int(i), None if t is None else int(t), "" if s is None else str(s))
                for i, t, s in rows]

    def resolve_version(self, spec: str | int | None, allow_incomplete: bool = False) -> int:
        """Turn a version selector into a version id.

        None: the newest complete version. N: exactly version N, which must exist and,
        unless `allow_incomplete`, be complete. '@YYYY-MM-DD[ HH:MM[:SS]]': the newest
        complete version that started no later than that local time (see `parse_moment`).
        Raises VersionNotFound otherwise.
        """
        text = None if spec is None else str(spec).strip()
        if text is not None and text.startswith("@"):
            try:
                cutoff = parse_moment(text[1:])
            except ValueError as e:
                raise InvalidVersionSpec(f"--version {text}: {e}") from None
        elif text is not None and not (text.isascii() and text.isdigit()):
            raise InvalidVersionSpec(f"--version {text}: want a version number, "
                                     "or @YYYY-MM-DD[ HH:MM[:SS]]")
        vs = self.versions()
        # A version whose file lists are all gone (rotated away while its row stayed, or
        # never written) has nothing to read: never select it.
        shares = self.shares()
        present = {i for s in shares for i in self.share_versions(s)}
        listed = [v for v in vs if not shares or v.id in present]
        usable = [v for v in listed if allow_incomplete or v.complete is not False]
        if text is None:
            if not usable:
                raise VersionNotFound("the archive has no complete backup version; "
                                      "pass --allow-incomplete to read an unfinished one")
            return usable[-1].id
        if text.startswith("@"):
            if vs and all(v.timestamp is None for v in vs):
                raise VersionNotFound("this archive records no version dates "
                                      "(no Config/version_info.db); choose a version number")
            hits = [v for v in usable if v.timestamp is not None and v.timestamp <= cutoff]
            if not hits:
                kind = "version" if allow_incomplete else "complete version"
                raise VersionNotFound(f"no {kind} at or before {text[1:]}")
            return max(hits, key=lambda v: (v.timestamp, v.id)).id
        want = int(text)
        found = next((v for v in vs if v.id == want), None)
        if found is None:
            have = ", ".join(str(v.id) for v in vs) or "none"
            raise VersionNotFound(f"version {want} does not exist (versions: {have})")
        if shares and want not in present:
            why = ("removed by retention?" if found.complete is not False else
                   f"status {found.status!r}; its lists are deleted after a failed run")
            raise VersionNotFound(f"version {want} has no file lists in this archive ({why})")
        if found.complete is False and not allow_incomplete:
            raise VersionNotFound(f"version {want} is not complete (status {found.status!r}); "
                                  "pass --allow-incomplete to read it anyway")
        return want

    def selected_version(self) -> int | None:
        """The one version every share is read from: the explicit choice, else the
        newest complete version (any newest one with `allow_incomplete`).

        None when the archive has no version_info.db, or - only with `allow_incomplete`
        - has one hbkit cannot read: each share then falls back to its own newest
        database, as before versions were supported. Without `allow_incomplete` an
        unreadable version list raises UnsupportedArchive, because nothing then tells a
        finished backup from one still being written. Raises VersionNotFound when
        versions are known but none qualifies.
        """
        if self.version is not None:
            return self.version
        # Resolved once per Archive and kept: a backup that finishes while hbkit runs
        # must not switch versions between two shares of the same index.
        if self._selected is None:
            try:
                vs = self.versions()
            except UnsupportedArchive as e:
                if not self.allow_incomplete:
                    raise UnsupportedArchive(
                        f"{e}; cannot tell finished backup versions from unfinished ones - "
                        "pass --allow-incomplete to read the newest file list of each "
                        "share anyway") from None
                vs = []
            if not vs or all(v.status is None for v in vs):
                self._selected = (None,)
            else:
                self._selected = (self.resolve_version(None, self.allow_incomplete),)
        return self._selected[0]

    def share_version(self, share: str) -> int:
        """The version of `share` to read (see `selected_version`)."""
        d = f"{self.root}/Config/@Share/{share}"
        have = self.share_versions(share)
        vid = self.selected_version()
        if vid is not None:
            if vid not in have:
                raise FileNotFoundError(f"share {share} is not in version {vid}")
            return vid
        if not have:
            raise FileNotFoundError(f"no version db in {d}")
        return max(have)

    def share_db(self, share: str, version: int | None = None) -> str:
        d = f"{self.root}/Config/@Share/{share}"
        if version is None:
            version = self.share_version(share)
        return resolve(d, f"{version}.db")

    # -- chunk plumbing ---------------------------------------------------

    def _bucket(self, bid: int):
        idx = self._bidx.get(bid)
        if idx is None:
            sub = os.path.join(self.pool, str(bid >> 11))
            f = bid & 0x7FF
            with open(resolve(sub, f"{f}.index"), "rb") as fh:
                idx = fh.read()
            w = struct.unpack(">16I", idx[:64])
            if w[0] != MAGIC:
                raise UnsupportedArchive(f"bucket {bid}: bad index magic {w[0]:#010x}")
            if w[4] not in (12, 28, 32):
                raise UnsupportedArchive(
                    f"bucket {bid}: index record size {w[4]}, only 12, 28 and 32 are implemented")
            self._brec[bid] = w[4]
            self._bidx[bid] = idx
            self._bdat[bid] = open(resolve(sub, f"{f}.bucket"), "rb", buffering=BUCKET_BUF)
            while len(self._bidx) > MAX_OPEN_BUCKETS:
                k, _ = self._bidx.popitem(last=False)
                self._bdat.pop(k).close()
        else:
            self._bidx.move_to_end(bid)
            self._bdat.move_to_end(bid)
        return idx, self._bdat[bid]

    def chunk_ref(self, key: int, depth: int = 0):
        """Resolve a chunk_index key to (bucket_id, bucket_index_offset)."""
        if depth > 16:
            raise ValueError("chunk_index cite loop")
        n = self.ci.record_size
        r = self.ci.read(key, n)
        if len(r) < min(n, 9):
            raise ValueError(f"short chunk_index record at {key}")
        if n == 16:                       # v1/v2: bucket_id and offset sit at the front
            return struct.unpack(">ii", r[0:8])
        if r[0] & 1:                      # v3 bit0 = intra-cite indirection (dedup)
            return self.chunk_ref(struct.unpack(">q", r[1:9])[0], depth + 1)
        return struct.unpack(">ii", r[1:9])

    def read_chunk(self, bid: int, boff: int, verify: bool = True) -> bytes:
        idx, fh = self._bucket(bid)
        n = self._brec[bid]
        rec = idx[boff:boff + n]
        if len(rec) < n:
            raise ValueError(f"bucket {bid} index truncated at {boff}")
        if n == 12:
            # The oldest layout records only the stored length and the offset. The chunk's
            # MD5 sits in the bucket, in the 16 bytes before its data, and the chunk is
            # stored as is: Synology's reader takes the stored length as the chunk length.
            clen, off = struct.unpack(">II", rec[:8])
            fh.seek(off)
            md5 = fh.read(16)
            raw = fh.read(clen)
            ulen = clen
        else:
            clen, off, ulen = struct.unpack(">III", rec[:12])
            # 32-byte records carry a trailing CRC32 over the record; 28-byte legacy ones do not
            if verify and n == 32 and (zlib.crc32(rec[:28]) & 0xFFFFFFFF) != struct.unpack(">I", rec[28:32])[0]:
                raise ValueError(f"bucket index CRC32 mismatch b{bid}@{boff}")
            fh.seek(off)
            raw = fh.read(clen)
            md5 = rec[12:28]
        if self.crypto is not None:
            return self._decrypt(bid, boff, raw, ulen, md5)
        data = _decode(raw, ulen, md5, verify, self._stored_first or n == 12)
        if data is None:
            raise ValueError(f"MD5 mismatch b{bid}@{boff}: no decoding matches (want={ulen})"
                             if verify else f"decompress failed b{bid}@{boff} want={ulen}")
        return data

    def _decrypt(self, bid: int, boff: int, raw: bytes, ulen: int, md5: bytes) -> bytes:
        """Decrypt and decompress one chunk of an encrypted archive.

        Each backup version encrypts its chunks with its own data key, and nothing records
        which version wrote a bucket. Try the key that last worked for this bucket, then
        the others, and accept a key only when the output matches the chunk's MD5, whatever
        `verify` says: a wrong key can still decompress to the right length.
        """
        n = len(self.crypto.data_keys)
        first = self._bkey.get(bid, 0)
        for k in (first, *(i for i in range(n) if i != first)):
            data = _decode(self.crypto.decrypt_chunk(raw, k), ulen, md5, True, self._stored_first)
            if data is not None:
                self._bkey[bid] = k
                return data
        raise ValueError(f"no data key decodes b{bid}@{boff} ({n} tried, want={ulen})")

    def extract(self, ovf: int, size: int, verify: bool = True, out=None, on_bytes=None):
        """Rebuild one file. Writes to `out` if given (returns byte count), else returns bytes.

        `on_bytes(n)` is called periodically with bytes produced since the last call, so a
        caller can report progress *within* a large file rather than only when it finishes.
        """
        if getattr(self, "_locked", False):
            raise NeedPassword(f"{self.root} was opened without its password; "
                               "file data cannot be read")
        if not size:
            return 0 if out is not None else b""
        if ovf is None or ovf < 0:
            # sentinel: the whole file is deduped into Pool/file_pool rather than chunked.
            # Exactly 1 of 501,278 files in the reference archive. Not decoded.
            raise ValueError("whole-file dedup entry (Pool/file_pool) - not supported")
        v = struct.unpack(">q", self.vf.read(ovf, 8))[0]
        fc = self.fc.get(v >> 48)
        if fc is None:
            raise ValueError(f"no file_chunk{v >> 48}.index in archive")
        off = v & 0xFFFFFFFFFFFF
        parts, got, i, BATCH = [], 0, 0, 4096
        pending = 0
        while got < size:
            blob = fc.read(off + i * 8, 8 * BATCH)
            if not blob:
                raise ValueError(f"chunk list exhausted at {got}/{size} bytes")
            for j in range(0, len(blob) - 7, 8):
                if got >= size:
                    break
                bid, boff = self.chunk_ref(struct.unpack(">q", blob[j:j + 8])[0])
                d = self.read_chunk(bid, boff, verify=verify)
                got += len(d)
                if out is not None:
                    out.write(d)
                else:
                    parts.append(d)
                i += 1
                if on_bytes is not None:
                    pending += len(d)
                    if pending >= 1 << 22:          # report about every 4 MB
                        on_bytes(pending)
                        pending = 0
        if on_bytes is not None and pending:
            on_bytes(pending)
        if got != size:
            raise ValueError(f"size mismatch: rebuilt {got}, expected {size}")
        return got if out is not None else b"".join(parts)

    def close(self):
        self.vf.close()
        self.ci.close()
        for c in self.fc.values():
            c.close()
        for fh in self._bdat.values():
            fh.close()
        self._bdat.clear()
        self._bidx.clear()


# ------------------------------------------------- module-level convenience API
# One cached Archive per root, so worker processes build it once and reuse it.

_cache: dict[str, Archive] = {}


def open_archive(root: str | None = None, password: str | None = None) -> Archive:
    root = root or os.environ.get("HBK_ROOT") or ""
    if password is None:
        password = os.environ.get("HBK_PASSWORD") or None
    key = os.path.abspath(os.path.expanduser(root))
    a = _cache.get(key)
    if a is None:
        a = _cache[key] = Archive(root, password=password)
    return a


def extract(ovf: int, size: int, verify: bool = True, out=None,
            root: str | None = None, password: str | None = None):
    return open_archive(root, password).extract(ovf, size, verify=verify, out=out)
