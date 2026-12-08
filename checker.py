#!/usr/bin/env python3
"""
checker.py - find empty, truncated or unreadable video and JPEG files.

Needs ffmpeg and ffprobe for video (on PATH, or point --ffmpeg-dir at them).
Needs Pillow for full JPEG checks (pip install pillow); without it, JPEGs get the basic checks only.

Video checks:
  1. 0-byte file                                  -> BAD
  2. file ends in a block of null bytes           -> WARN (typical of a disk-full / preallocated write)
  3. AVI RIFF size / MP4 box sizes run past EOF   -> BAD (header expected more data than exists)
  4. header frame count > actual duration         -> BAD
  5. ffprobe can't open it (eg MP4 missing moov)  -> BAD
  6. no video stream                              -> BAD
  7. no duration in header                        -> WARN (unfinished MKV/AVI often look like this)
  8. decode first few seconds                     -> BAD if nothing decodes
  9. decode the last ~15s the header claims       -> BAD if nothing decodes or file ended early, WARN on errors
 10. --deep: decode the whole file                -> WARN/BAD on decode errors (slow)

JPEG checks:
  1. 0-byte file                                  -> BAD
  2. not a JPEG at all (eg HEIC/PNG named .jpg)   -> WARN if another image type, BAD if unrecognised
  3. file ends in a block of null bytes           -> WARN
  4. full decode with Pillow                      -> BAD if truncated or corrupt

Skips: folders named in EXCLUDE_DIRS (NAS recycle bins and system folders) and macOS "._" resource-fork files.

Usage:
  python3 checker.py /path/to/media [more paths] [-j 4] [--deep] [-o report.csv] [--problems-only]
"""
import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
except ImportError:
    Image = None

VIDEO_EXTS = {".mp4", ".m4v", ".mkv", ".avi", ".mov", ".wmv", ".ts", ".webm", ".mpg", ".mpeg"}
IMAGE_EXTS = {".jpg", ".jpeg"}
EXTS = VIDEO_EXTS | IMAGE_EXTS
EXCLUDE_DIRS = {"@eaDir", "#recycle", "$RECYCLE.BIN", "System Volume Information", ".Trash-1000",
                ".AppleDouble"}
FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
TRUNC_RE = re.compile(r"ended prematurely|truncat|end of file|moov atom not found", re.I)


def kind_of(path):
    return "image" if os.path.splitext(path)[1].lower() in IMAGE_EXTS else "video"


def run(cmd, timeout):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "timed out"


def tail_is_zeros(path, size, n=65536):
    n = min(n, size)
    with open(path, "rb") as f:
        f.seek(size - n)
        b = f.read(n)
    return len(b) > 0 and b.count(0) == len(b)


def structure_check(path, size):
    """Cheap container sanity check. Returns an issue string or None."""
    ext = os.path.splitext(path)[1].lower()
    with open(path, "rb") as f:
        head = f.read(12)
        if ext == ".avi" and head[:4] == b"RIFF":
            riff = int.from_bytes(head[4:8], "little") + 8
            if riff > size:
                return f"AVI header expects {riff / 1048576:.1f} MB but file is {size / 1048576:.1f} MB (truncated)"
        elif ext in (".mp4", ".m4v", ".mov"):
            pos = 0
            while pos + 8 <= size:
                f.seek(pos)
                hdr = f.read(16)
                box = int.from_bytes(hdr[:4], "big")
                if box == 1 and len(hdr) >= 16:
                    box = int.from_bytes(hdr[8:16], "big")
                elif box == 0:
                    box = size - pos
                if box < 8:
                    return f"invalid MP4 box at offset {pos}"
                if pos + box > size:
                    name = hdr[4:8].decode("ascii", "replace")
                    return f"MP4 '{name}' box runs {(pos + box - size) / 1048576:.1f} MB past end of file (truncated)"
                pos += box
    return None


def decode(path, start=None, length=None, timeout=300):
    """Decode video (first video stream) and return (frames_decoded, error_lines)."""
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", path, "-map", "0:v:0"]
    if length is not None:
        cmd += ["-t", str(length)]
    cmd += ["-f", "null", "-progress", "pipe:1", "-"]
    rc, out, err = run(cmd, timeout)
    frames = 0
    for m in re.finditer(r"^frame=(\d+)", out, re.M):
        frames = int(m.group(1))
    errs = [l.strip() for l in err.splitlines() if l.strip()]
    if rc == -1:
        errs.append("timed out")
    return frames, errs


def sniff_image(head):
    if head[:3] == b"\xff\xd8\xff":
        return "JPEG"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if head[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypmsf1", b"ftyphevc"):
        return "HEIC"
    if head[4:12] == b"ftypavif":
        return "AVIF"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WEBP"
    if head[:3] == b"GIF":
        return "GIF"
    if head[:2] in (b"II", b"MM"):
        return "TIFF/RAW"
    if head[:4] == b"<!DO" or head[:5].lower() == b"<html":
        return "HTML"
    return None


def check_image(path, size, flag, r):
    with open(path, "rb") as f:
        head = f.read(16)
    real = sniff_image(head)
    if real is None:
        flag("BAD", "not an image (unrecognised content)" if head.strip(b"\x00") else "file is all null bytes")
        return
    if real != "JPEG":
        flag("WARN" if real != "HTML" else "BAD", f"named .jpg but is actually {real}")
        return
    if tail_is_zeros(path, size):
        flag("WARN", "file ends in null bytes (likely incomplete write)")
    if Image is None:
        with open(path, "rb") as f:
            f.seek(max(0, size - 65536))
            if b"\xff\xd9" not in f.read():
                flag("WARN", "no JPEG end marker near end of file (install Pillow for a proper check)")
        return
    try:
        with Image.open(path) as im:
            r["dims"] = f"{im.width}x{im.height}"
            im.draft("RGB", (max(1, im.width // 8), max(1, im.height // 8)))
            im.load()
    except Exception as e:
        msg = str(e)
        flag("BAD", f"truncated JPEG: {msg}" if "truncat" in msg.lower() else f"JPEG won't decode: {msg}")


def check(path, deep=False):
    r = {"status": "OK", "path": path, "kind": kind_of(path), "size_mb": "", "duration_s": "",
         "dims": "", "issues": []}

    def flag(level, msg):
        r["issues"].append(msg)
        if level == "BAD" or (level == "WARN" and r["status"] == "OK"):
            r["status"] = level

    try:
        size = os.path.getsize(path)
    except OSError as e:
        flag("BAD", f"can't read file: {e}")
        return r
    r["size_mb"] = f"{size / 1048576:.1f}"

    if size == 0:
        flag("BAD", "0-byte file")
        return r

    if r["kind"] == "image":
        try:
            check_image(path, size, flag, r)
        except OSError as e:
            flag("BAD", f"read error: {e}")
        return r

    try:
        if tail_is_zeros(path, size):
            flag("WARN", "file ends in null bytes (likely incomplete write)")
        s = structure_check(path, size)
        if s:
            flag("BAD", s)
    except OSError as e:
        flag("BAD", f"read error: {e}")
        return r

    rc, out, err = run([FFPROBE, "-v", "error", "-show_entries",
                        "format=duration,format_name:stream=codec_type,codec_name,nb_frames,avg_frame_rate,width,height",
                        "-of", "json", path], 120)
    first_err = next((l.strip() for l in err.splitlines() if l.strip()), "")
    try:
        data = json.loads(out) if out.strip() else {}
    except json.JSONDecodeError:
        data = {}
    streams = data.get("streams", [])
    if rc != 0 or not streams:
        flag("BAD", f"ffprobe can't open it: {first_err or 'no streams'}")
        return r

    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v is None:
        flag("BAD", "no video stream")
        return r
    if v.get("width") and v.get("height"):
        r["dims"] = f"{v['width']}x{v['height']}"

    try:
        dur = float(data.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        dur = None
    if dur is None or dur <= 0:
        flag("WARN", "no duration in header (often an unfinished MKV/AVI)")
    else:
        r["duration_s"] = f"{dur:.0f}"
        # header frame count vs actual duration (catches AVIs whose header promised more than was written)
        try:
            num, den = (float(x) for x in v.get("avg_frame_rate", "0/0").split("/"))
            expected = int(v.get("nb_frames")) / (num / den)
            if expected > 20 and dur < expected * 0.95:
                flag("BAD", f"header promises {expected / 60:.1f} min of video but only {dur / 60:.1f} min is there")
        except (TypeError, ValueError, ZeroDivisionError):
            pass

    frames, errs = decode(path, length=5, timeout=120)
    if frames == 0:
        flag("BAD", f"nothing decodes at the start{': ' + errs[0] if errs else ''}")
        return r

    if dur and dur > 20:
        start = max(0.0, dur - 15)
        frames, errs = decode(path, start=start, length=15, timeout=300)
        if frames == 0:
            flag("BAD", f"truncated - header says {dur / 60:.1f} min but nothing decodes in the last 15s")
        elif errs:
            lvl = "BAD" if any(TRUNC_RE.search(e) for e in errs) else "WARN"
            flag(lvl, f"decode errors near end: {errs[0]}")

    if deep:
        frames, errs = decode(path, timeout=6 * 3600)
        if errs:
            lvl = "BAD" if len(errs) > 50 or any(TRUNC_RE.search(e) for e in errs) else "WARN"
            flag(lvl, f"{len(errs)} decode error(s) in full pass, first: {errs[0]}")

    return r


def find_files(paths, exclude_dirs=None):
    excl = EXCLUDE_DIRS if exclude_dirs is None else exclude_dirs
    for p in paths:
        if os.path.isfile(p):
            yield p
            continue
        for root, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if d not in excl]
            for f in files:
                if f.startswith("._"):
                    continue
                if os.path.splitext(f)[1].lower() in EXTS:
                    yield os.path.join(root, f)


def main():
    global FFMPEG, FFPROBE
    ap = argparse.ArgumentParser(description="Find empty, truncated or unreadable video and JPEG files.")
    ap.add_argument("paths", nargs="+", help="folders or files to scan")
    ap.add_argument("-j", "--jobs", type=int, default=4, help="parallel checks (default 4; keep low on NAS/USB)")
    ap.add_argument("--deep", action="store_true", help="also fully decode every video (slow, catches mid-file damage)")
    ap.add_argument("-o", "--output", default="media_check_report.csv", help="CSV report path")
    ap.add_argument("--problems-only", action="store_true", help="only write WARN/BAD rows to the CSV")
    ap.add_argument("--ffmpeg-dir", help="folder containing ffmpeg and ffprobe")
    a = ap.parse_args()

    if a.ffmpeg_dir:
        ext = ".exe" if os.name == "nt" else ""
        FFMPEG = os.path.join(a.ffmpeg_dir, "ffmpeg" + ext)
        FFPROBE = os.path.join(a.ffmpeg_dir, "ffprobe" + ext)
    for tool in (FFMPEG, FFPROBE):
        if not (shutil.which(tool) or os.path.isfile(tool)):
            sys.exit(f"Can't find {tool}. Install ffmpeg or use --ffmpeg-dir.")
    if Image is None:
        print("Pillow not installed: JPEGs get basic checks only (pip install pillow for full checks)")

    files = sorted(set(find_files(a.paths)))
    print(f"Checking {len(files)} file(s) with {a.jobs} worker(s){' (deep)' if a.deep else ''}...")

    results, counts = [], {"OK": 0, "WARN": 0, "BAD": 0}
    with ThreadPoolExecutor(max_workers=a.jobs) as ex:
        futs = {ex.submit(check, f, a.deep): f for f in files}
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                r = fut.result()
            except Exception as e:
                r = {"status": "BAD", "path": futs[fut], "kind": kind_of(futs[fut]), "size_mb": "",
                     "duration_s": "", "dims": "", "issues": [f"checker crashed: {e}"]}
            counts[r["status"]] += 1
            results.append(r)
            if r["status"] != "OK":
                print(f"[{i}/{len(files)}] {r['status']:4} {r['path']}\n            {'; '.join(r['issues'])}")
            elif i % 50 == 0:
                print(f"[{i}/{len(files)}] ...")

    order = {"BAD": 0, "WARN": 1, "OK": 2}
    results.sort(key=lambda r: (order[r["status"]], r["path"]))
    with open(a.output, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["status", "type", "path", "size_mb", "duration_s", "dimensions", "issues"])
        for r in results:
            if a.problems_only and r["status"] == "OK":
                continue
            w.writerow([r["status"], r["kind"], r["path"], r["size_mb"], r["duration_s"], r["dims"],
                        "; ".join(r["issues"])])

    print(f"\nDone. OK: {counts['OK']}  WARN: {counts['WARN']}  BAD: {counts['BAD']}")
    print(f"Report: {os.path.abspath(a.output)}")


if __name__ == "__main__":
    main()
