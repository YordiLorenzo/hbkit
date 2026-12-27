#!/usr/bin/env python3
"""Probe an unknown Hyper Backup archive and report whether it can be recovered.

This exists because the tool has only ever been proven against a handful of archives.
Rather than claim generality, `doctor` inspects what is actually in front of it, then
*proves* readability by reconstructing a random sample of real files and checking every
chunk against the archive's own MD5 and CRC32. A PASS is evidence, not an assertion.
"""
from __future__ import annotations

import os
import random
import sqlite3
import stat
import sys
import time


from . import archive as hbk

CODECS = {"0": "none", "1": "lz4", "2": "lz4-hc", "4": "zlib"}


class Report:
    def __init__(self):
        self.facts: list[tuple[str, str]] = []
        self.checks: list[tuple[str, bool, str]] = []
        self.blockers: list[str] = []
        self.warnings: list[str] = []

    def fact(self, k, v):
        self.facts.append((k, str(v)))

    def check(self, name, ok, detail=""):
        self.checks.append((name, bool(ok), detail))
        return ok

    @property
    def ok(self):
        return not self.blockers and all(c[1] for c in self.checks)


def human(n):
    n = float(n or 0)
    for u in ("B", "K", "M", "G", "T"):
        if abs(n) < 1024 or u == "T":
            return f"{n:.0f}B" if u == "B" else f"{n:,.1f}{u}"
        n /= 1024
    return f"{n:,.1f}T"


def diagnose(path: str, sample: int = 10, seed: int = 0, password: str | None = None,
             version: str | int | None = None, allow_incomplete: bool = False) -> Report:
    r = Report()

    try:
        arc = hbk.Archive(path, password=password, version=version,
                          allow_incomplete=allow_incomplete)
    except hbk.VersionNotFound as e:
        r.blockers.append(f"version: {e}")
        return r
    except hbk.UnsupportedArchive as e:
        r.blockers.append(f"unsupported layout: {e}")
        return r
    except hbk.NeedPassword:
        r.blockers.append("archive is ENCRYPTED - re-run with --password")
        return r
    except Exception as e:                                   # noqa: BLE001
        r.blockers.append(f"cannot open archive: {type(e).__name__}: {e}")
        return r

    cfg = arc.task_config()
    r.fact("archive", arc.root)
    r.fact("task", cfg.get("name", "?"))
    r.fact("source host", cfg.get("host_name", "?"))
    r.fact("source model", cfg.get("source_model", "?"))
    r.fact("created by", cfg.get("compatible_info", "?")[:80])
    r.fact("backed-up paths", cfg.get("backup_folders", "?"))
    codec = CODECS.get(cfg.get("data_compress_type", ""), f"unknown({cfg.get('data_compress_type')})")
    r.fact("chunk codec", codec)
    r.fact("encrypted", "yes (unlocked)" if arc.crypto else "no")
    if arc.crypto:
        r.fact("data keys", len(arc.crypto.data_keys))
    r.fact("dedup across files", cfg.get("support_cross_file_dedup", "?"))

    # --- blockers -------------------------------------------------------
    if arc.is_encrypted():
        r.check("password unlocks the archive", arc.crypto is not None,
                "derived public key matches Config/public.pem")
    if codec.startswith("unknown"):
        r.warnings.append(f"unrecognised data_compress_type {cfg.get('data_compress_type')!r}; "
                          "lz4 and zlib are both attempted per chunk, so it may still work")

    # --- structural layout ----------------------------------------------
    r.fact("virtual_file record", f"{arc.vf.record_size} B")
    r.fact("chunk_index record", f"{arc.ci.record_size} B "
                                 f"({'v3' if arc.ci.record_size == 29 else 'v1/v2'})")
    r.fact("file_chunk shards", ", ".join(str(k) for k in arc.fc.known))
    r.check("virtual_file layout known", arc.vf.record_size == 56, f"{arc.vf.record_size} B")
    r.check("chunk_index layout known", arc.ci.record_size in (16, 29), f"{arc.ci.record_size} B")

    if len(arc.pools) > 1:
        r.warnings.append(f"{len(arc.pools)} pool directories present; only pool "
                          f"{os.path.basename(arc.pool)} is read")
    r.fact("pool dirs", len(arc.pools))

    # bucket index variant, sampled from the first bucket we can find
    try:
        first = None
        for d in sorted(os.listdir(arc.pool), key=lambda x: int(x) if x.isdigit() else 1 << 30):
            if d.isdigit():
                first = int(d) << 11
                break
        if first is not None:
            arc._bucket(first)
            n = arc._brec[first]
            kind = {32: "md5+crc32", 28: "md5 only, legacy", 12: "md5 in the bucket, oldest"}
            r.fact("bucket index record", f"{n} B ({kind.get(n, 'unknown')})")
            r.check("bucket layout known", n in kind, f"{n} B")
    except hbk.UnsupportedArchive as e:
        r.blockers.append(str(e))
    except Exception as e:                                   # noqa: BLE001
        r.warnings.append(f"could not probe a bucket: {type(e).__name__}: {e}")

    # --- shares and versions --------------------------------------------
    shares = arc.shares()
    r.fact("shares", ", ".join(shares) or "(none)")
    if not shares:
        r.blockers.append("no shares found under Config/@Share")
    try:
        versions = {v.id: v for v in arc.versions()}
    except hbk.UnsupportedArchive as e:
        versions = {}
        r.warnings.append(f"cannot read backup versions: {e}")
    try:
        vid = arc.selected_version()
    except (hbk.VersionNotFound, hbk.UnsupportedArchive) as e:
        r.blockers.append(f"version: {e}")
        arc.close()
        return r
    v = versions.get(vid)
    r.fact("backup versions", len(versions) or "?")
    if v is not None:
        when = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v.timestamp))
                if v.timestamp is not None else "date unknown")
        r.fact("reading version", f"{v.id} ({when}, {v.status or 'status unknown'})"
                                  + ("" if arc.version is not None else
                                     " - newest" if arc.allow_incomplete else
                                     " - newest complete"))
    if len(versions) > 1 and arc.version is None:
        which = "newest" if arc.allow_incomplete else "newest complete"
        r.warnings.append(f"{len(versions)} backup versions present; checking the {which} "
                          "one - pick another with --version (see `versions`)")
    for s in shares:
        try:
            arc.share_version(s)
        except FileNotFoundError as e:
            r.warnings.append(f"share {s}: {e}")

    # --- prove it by actually rebuilding files ---------------------------
    if not r.blockers:
        picked = []
        for s in shares:
            try:
                db_path = arc.share_db(s)
            except FileNotFoundError:
                continue                                     # warned about above
            try:
                db = sqlite3.connect(f"file:{db_path}?immutable=1", uri=True)
                rows = db.execute(
                    "SELECT file_name,size,off_virtual_file,mode FROM version_list "
                    "WHERE size>0 AND off_virtual_file>=0").fetchall()
                db.close()
            except Exception as e:                           # noqa: BLE001
                # nothing in this share can be listed or restored, so this is not a pass
                r.check(f"share {s}: file list readable", False, str(e))
                continue
            # One random file from each of `sample` equal slices of the virtual_file stream,
            # which backups append to, so the newest files are always covered. On an
            # encrypted archive their new chunks sit under the newest version's own key.
            rows = sorted((x for x in rows if stat.S_ISREG(x[3] or 0)), key=lambda x: x[2])
            if rows:
                rnd = random.Random(seed or 1234)
                k = min(sample, len(rows))
                for i in range(k):
                    row = rows[rnd.randrange(i * len(rows) // k, (i + 1) * len(rows) // k)]
                    picked.append((s, *row[:3]))

        if not picked:
            r.warnings.append("no regular files found to sample")
        else:
            ok = bad = 0
            nbytes = 0
            errs = []
            t0 = time.time()
            for share, name, size, ovf in picked:
                try:
                    d = arc.extract(ovf, size, verify=True)
                    if len(d) == size:
                        ok += 1
                        nbytes += size
                    else:
                        bad += 1
                        errs.append(f"{name}: got {len(d)} want {size}")
                except Exception as e:                       # noqa: BLE001
                    bad += 1
                    errs.append(f"{name}: {type(e).__name__}: {e}")
            el = max(time.time() - t0, 1e-6)
            r.check(f"rebuilt {len(picked)} sampled files, all chunks verified",
                    bad == 0, f"{ok} ok, {bad} failed" + (f" - {errs[0]}" if errs else ""))
            if arc.crypto:
                r.fact("data keys used", f"{len(set(arc._bkey.values()))} of "
                                         f"{len(arc.crypto.data_keys)} by the sample")
            r.fact("sample throughput", f"{human(nbytes)} in {el:.1f}s "
                                        f"({nbytes/el/1e6:,.0f} MB/s, single-threaded)")
    arc.close()
    return r


def render(r: Report) -> str:
    out = []
    w = max((len(k) for k, _ in r.facts), default=0)
    for k, v in r.facts:
        out.append(f"  {k.rjust(w)} : {v}")
    if r.checks:
        out.append("")
        for name, ok, detail in r.checks:
            out.append(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    for wmsg in r.warnings:
        out.append(f"\n  WARNING: {wmsg}")
    for b in r.blockers:
        out.append(f"\n  BLOCKED: {b}")
    out.append("")
    if r.blockers:
        out.append("  VERDICT: this archive cannot be recovered by this tool.")
    elif r.ok:
        out.append("  VERDICT: recoverable. Sampled files rebuilt byte-exact and checksum-verified.")
    else:
        out.append("  VERDICT: layout recognised but sample extraction FAILED - do not trust output.")
    return "\n".join(out)


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("archive")
    ap.add_argument("-p", "--password", help="for encrypted archives")
    ap.add_argument("-n", "-s", "--sample", type=int, default=10,
                    help="files to rebuild per share as proof (default 10)")
    a = ap.parse_args()
    r = diagnose(a.archive, a.sample, password=a.password)
    print(render(r))
    return 0 if r.ok and not r.blockers else 1


if __name__ == "__main__":
    sys.exit(main())
