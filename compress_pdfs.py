"""Shrink big PDFs in pdfs/ so the site stays under GitHub Pages' 1 GB limit.

Each PDF at or above --min-mb is re-written with Ghostscript's "ebook" preset (images downsampled to
150 dpi, text and links kept). The result replaces the original only when it
  * has the same number of pages,
  * keeps at least 90% of the extractable text (nothing was dropped), and
  * is at least 15% smaller.
Files that cannot be shrunk (already small, scans of text, protected PDFs Ghostscript refuses) are left alone.
Every file looked at is remembered in pdfs/.compressed.json by content hash, so it is not retried on every run.

Usage:
    python compress_pdfs.py --dry-run             # report only; nothing is changed
    python compress_pdfs.py --min-mb 10           # compress everything of 10 MB or more
    python compress_pdfs.py --min-mb 15           # what Sync PDFs runs after each upload
Needs `gs` (Ghostscript) and `pdfinfo` (poppler-utils) on the PATH.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

PDF_DIR = Path(__file__).parent / "pdfs"
MANIFEST = PDF_DIR / ".compressed.json"
MIN_SAVING = 0.15          # keep the result only if it is at least this much smaller
GS_TIMEOUT = 600


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def page_count(path: Path) -> int | None:
    try:
        out = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"^Pages:\s+(\d+)", out, re.M)
    return int(m.group(1)) if m else None


def word_count(path: Path) -> int | None:
    try:
        out = subprocess.run(["pdftotext", "-q", str(path), "-"], capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return len(out.split())


def gs_compress(src: Path, dst: Path) -> tuple[bool, str]:
    cmd = ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.6",
           "-dPDFSETTINGS=/ebook", "-dDetectDuplicateImages=true", "-dCompressFonts=true",
           f"-sOutputFile={dst}", str(src)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=GS_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, "timed out"
    except OSError as e:
        return False, f"could not run gs: {e}"
    if r.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        return False, (r.stderr.strip().splitlines() or ["gs failed"])[-1][:120]
    return True, ""


def load_manifest() -> dict:
    try:
        return json.loads(MANIFEST.read_text())
    except (OSError, ValueError):
        return {}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--min-mb", type=float, default=10.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="process at most N files (largest first)")
    ap.add_argument("--count-pending", action="store_true", help="print how many files still need a look, then exit")
    args = ap.parse_args()

    manifest = load_manifest()
    files = sorted((p for p in PDF_DIR.glob("*.pdf") if p.stat().st_size >= args.min_mb * 1e6),
                   key=lambda p: -p.stat().st_size)
    if args.limit:
        files = files[: args.limit]
    if args.count_pending:
        print(sum(1 for p in files if (manifest.get(p.name) or {}).get("sha") != file_hash(p)))
        return
    rows, saved_total = [], 0
    for path in files:
        before = path.stat().st_size
        digest = file_hash(path)
        known = manifest.get(path.name)
        if known and known.get("sha") == digest:
            continue                      # already compressed or already tried
        pages_before = page_count(path)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.pdf"
            ok, why = gs_compress(path, out)
            after = out.stat().st_size if ok else before
            if ok and pages_before is not None and page_count(out) != pages_before:
                ok, why = False, "page count changed"
            if ok:
                words_before, words_after = word_count(path), word_count(out)
                if words_before and words_before > 200 and (words_after or 0) < 0.9 * words_before:
                    ok, why = False, "text was lost"
            if ok and after > before * (1 - MIN_SAVING):
                ok, why = False, "not meaningfully smaller"
            result = "compressed" if ok else "kept"
            if ok:
                saved_total += before - after
                if not args.dry_run:
                    shutil.copyfile(out, path)
        rows.append((path.name, before, after if ok else before, result, why))
        print(f"{'would compress' if (ok and args.dry_run) else result:>15}  {before/1e6:6.1f} -> {(after if ok else before)/1e6:6.1f} MB  {path.name}" + (f"  ({why})" if why else ""))
        if not args.dry_run:
            manifest[path.name] = {"sha": file_hash(path), "result": result, "reason": why}

    if not args.dry_run and rows:
        MANIFEST.write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
    done = sum(1 for r in rows if r[3] == "compressed")
    total_now = sum(p.stat().st_size for p in PDF_DIR.glob("*.pdf"))
    msg = (f"{len(rows)} file(s) examined, {done} {'would be ' if args.dry_run else ''}compressed, "
           f"{saved_total/1e6:.0f} MB {'would be ' if args.dry_run else ''}saved. pdfs/ is {total_now/1e6:.0f} MB.")
    print("\n" + msg)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"### PDF compression{' (dry run)' if args.dry_run else ''}\n\n{msg}\n\n| file | before MB | after MB | result |\n|---|---:|---:|---|\n")
            f.write("".join(f"| {n} | {b/1e6:.1f} | {a/1e6:.1f} | {r}{' – ' + w if w else ''} |\n" for n, b, a, r, w in rows))


if __name__ == "__main__":
    main()
