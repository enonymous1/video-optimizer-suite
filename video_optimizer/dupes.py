#!/usr/bin/env python3
"""Duplicate-episode checker: same content, different names.

Three signals, strongest first:

  exact    byte-identical files (SHA-256, only same-size files
           are hashed)
  content  sampled frame fingerprints match: an 8x8 average
           hash of a grayscale frame at five points through the
           file. A re-encode at another resolution/bitrate keeps
           the same picture structure, so it still matches;
           a different episode of the same show does not, even
           though durations are near-identical.
  episode  two files claim the same SxxEyy (or 1x02) id but
           their content does not match -- a mislabel or a
           different cut, flagged for a human look, never
           auto-grouped as duplicates.

Report only: groups with a keep recommendation (resolution,
bitrate, audio channels, subtitles) and reclaimable size.
Nothing is deleted, moved, or renamed -- ever.

    video-dupes --dir "I:\\data\\media\\tv\\American Dad! (2005)" --out-dir reports\\american-dad-dupes
    video-dupes --report reports\\american-dad\\video_optimization_report.json --out-dir reports\\dupes
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from video_optimizer.video_optimizer_scan import find_video_files

SAMPLE_PERCENTS = (12, 32, 52, 72, 88)
# Mean per-sample Hamming distance (of 64 bits) at or below
# which two files are the same content. Re-encodes land near
# 0-4; different episodes of one animated show land far above.
MATCH_MAX_MEAN_DISTANCE = 8.0
_EPISODE_RE = re.compile(
    r"[Ss]([0-9]{1,2})[Ee]([0-9]{1,3})"
    r"|(?<![0-9])([0-9]{1,2})x([0-9]{1,3})(?![0-9])")


def parse_episode_id(name: str) -> str | None:
    """'S01E02' from a filename, or None. Also accepts 1x02."""
    m = _EPISODE_RE.search(name)
    if not m:
        return None
    season = int(m.group(1) or m.group(3))
    episode = int(m.group(2) or m.group(4))
    return f"S{season:02d}E{episode:02d}"


def average_hash(gray8x8: bytes) -> int:
    """64-bit average hash of an 8x8 grayscale frame."""
    if len(gray8x8) != 64:
        raise ValueError(f"need 64 bytes, got {len(gray8x8)}")
    mean = sum(gray8x8) / 64
    bits = 0
    for i, px in enumerate(gray8x8):
        if px >= mean:
            bits |= 1 << i
    return bits


def hash_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def fingerprint_distance(a: list[int], b: list[int]) -> float | None:
    """Mean per-sample Hamming distance; None if incomparable."""
    if not a or len(a) != len(b):
        return None
    return sum(hash_distance(x, y) for x, y in zip(a, b)) / len(a)


def _probe(path: Path) -> dict | None:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         ("format=duration:stream=codec_type,codec_name,width,height,"
         "channels,bit_rate"),
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
        duration = float(data["format"]["duration"])
    except (ValueError, KeyError, TypeError):
        return None
    video = next((s for s in data.get("streams", [])
                  if s.get("codec_type") == "video"), {})
    audio = [s for s in data.get("streams", [])
             if s.get("codec_type") == "audio"]
    subs = [s for s in data.get("streams", [])
            if s.get("codec_type") == "subtitle"]
    size = path.stat().st_size
    return {
        "path": str(path), "name": path.name, "size_bytes": size,
        "duration_s": round(duration, 1),
        "width": video.get("width") or 0,
        "height": video.get("height") or 0,
        "video_codec": video.get("codec_name") or "?",
        "audio_channels": max((s.get("channels") or 0 for s in audio),
                              default=0),
        "audio_tracks": len(audio), "subtitle_tracks": len(subs),
        "episode_id": parse_episode_id(path.name),
    }


def _frame_hash(path: Path, at_seconds: float) -> int | None:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{at_seconds:.2f}",
         "-i", str(path), "-frames:v", "1",
         "-vf", "scale=8:8,format=gray", "-f", "rawvideo", "-"],
        capture_output=True, timeout=120, check=False)
    if proc.returncode != 0 or len(proc.stdout) < 64:
        return None
    return average_hash(proc.stdout[:64])


def _fingerprint(info: dict) -> list[int]:
    path = Path(info["path"])
    hashes = []
    for pct in SAMPLE_PERCENTS:
        h = _frame_hash(path, info["duration_s"] * pct / 100)
        if h is None:
            return []
        hashes.append(h)
    return hashes


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_CODEC_RANK = {"av1": 3, "hevc": 3, "vp9": 3, "h264": 2,
               "mpeg4": 1, "mpeg2video": 1}


def _keep_score(info: dict) -> tuple:
    """Higher is the copy to keep.

    Codec efficiency outranks raw bitrate: an HEVC copy at
    1.2 Mbps is not worse than the H.264 copy at 3.1 Mbps it
    replaced, and keeping by size alone would pick the H.264.
    """
    return (info["width"] * info["height"],
            _CODEC_RANK.get(info["video_codec"].lower(), 0),
            info["subtitle_tracks"], info["audio_channels"],
            info["size_bytes"] / max(info["duration_s"], 1))


def find_duplicates(infos: list[dict]) -> dict:
    """Group duplicate infos; pure logic, fingerprints prefilled.

    Each info needs duration_s/size_bytes/episode_id and may
    carry 'fingerprint' (list[int]) and 'sha256' (str).
    """
    parent = list(range(len(infos)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        parent[find(i)] = find(j)

    pair_kinds: dict[tuple[int, int], str] = {}
    for i in range(len(infos)):
        for j in range(i + 1, len(infos)):
            a, b = infos[i], infos[j]
            kind = None
            if a.get("sha256") and a["sha256"] == b.get("sha256"):
                kind = "exact"
            else:
                tol = max(3.0, 0.01 * max(a["duration_s"],
                                           b["duration_s"]))
                if abs(a["duration_s"] - b["duration_s"]) <= tol:
                    dist = fingerprint_distance(
                        a.get("fingerprint") or [],
                        b.get("fingerprint") or [])
                    if dist is not None and (
                            dist <= MATCH_MAX_MEAN_DISTANCE):
                        kind = "content"
            if kind:
                union(i, j)
                pair_kinds[(i, j)] = kind

    groups: dict[int, list[int]] = {}
    for i in range(len(infos)):
        groups.setdefault(find(i), []).append(i)

    dup_groups = []
    grouped: set[int] = set()
    for members in groups.values():
        if len(members) < 2:
            continue
        grouped.update(members)
        kinds = {k for (i, j), k in pair_kinds.items()
                 if i in members and j in members}
        keep = max(members, key=lambda i: _keep_score(infos[i]))
        dup_groups.append({
            "kind": "exact" if kinds == {"exact"} else "content",
            "episode_ids": sorted({infos[i]["episode_id"]
                                   for i in members
                                   if infos[i]["episode_id"]}),
            "keep": infos[keep]["path"],
            "reclaimable_bytes": sum(
                infos[i]["size_bytes"] for i in members if i != keep),
            "files": [infos[i] for i in members],
        })

    # Same episode id, content did NOT match: mislabel / cut.
    by_episode: dict[str, list[int]] = {}
    for i, info in enumerate(infos):
        if info["episode_id"]:
            by_episode.setdefault(info["episode_id"], []).append(i)
    conflicts = []
    for ep, members in sorted(by_episode.items()):
        if len(members) < 2:
            continue
        roots = {find(i) for i in members}
        if len(roots) > 1:
            conflicts.append({
                "episode_id": ep,
                "files": [infos[i] for i in members],
            })

    dup_groups.sort(key=lambda g: -g["reclaimable_bytes"])
    return {"groups": dup_groups, "episode_conflicts": conflicts,
            "files_checked": len(infos),
            "reclaimable_bytes": sum(g["reclaimable_bytes"]
                                     for g in dup_groups)}


def _fmt_gb(n: int) -> str:
    return f"{n / 1e9:.2f} GB"


def write_report(result: dict, out_dir: Path, source: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Duplicate check",
        "",
        f"- Source: `{source}`",
        f"- Files checked: {result['files_checked']}",
        f"- Duplicate groups: {len(result['groups'])}",
        (f"- Reclaimable if you keep one per group: "
        f"{_fmt_gb(result['reclaimable_bytes'])}"),
        (f"- Episode-id conflicts (same SxxEyy, different content): "
        f"{len(result['episode_conflicts'])}"),
        "",
        "Report only — nothing was deleted, moved, or renamed.",
        "",
    ]
    for n, group in enumerate(result["groups"], 1):
        eps = ", ".join(group["episode_ids"]) or "no episode id"
        lines += [f"## Group {n} — {group['kind']} duplicate ({eps})",
                  "",
                  f"Keep: `{group['keep']}`  ",
                  f"Reclaimable: {_fmt_gb(group['reclaimable_bytes'])}",
                  ""]
        for f in group["files"]:
            mark = "keep" if f["path"] == group["keep"] else "dupe"
            lines.append(
                f"- [{mark}] `{f['path']}` — {f['width']}x{f['height']} "
                f"{f['video_codec']}, {_fmt_gb(f['size_bytes'])}, "
                f"{f['duration_s']:.0f}s, {f['audio_channels']}ch audio, "
                f"{f['subtitle_tracks']} subtitle track(s)")
        lines.append("")
    for conflict in result["episode_conflicts"]:
        lines += [(f"## Episode conflict {conflict['episode_id']} — "
                  "same id, different content"), ""]
        for f in conflict["files"]:
            lines.append(f"- `{f['path']}` — {f['width']}x{f['height']} "
                         f"{f['video_codec']}, "
                         f"{_fmt_gb(f['size_bytes'])}, "
                         f"{f['duration_s']:.0f}s")
        lines += ["", ("One of these is probably mislabeled or a "
                  "different cut. Check before deleting either."), ""]
    if not result["groups"] and not result["episode_conflicts"]:
        lines.append("No duplicates and no episode-id conflicts found.")
    md_path = out_dir / "duplicates_report.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out_dir / "duplicates_report.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8")
    return md_path


def collect_paths(args) -> tuple[list[Path], str]:
    if args.report:
        rows = json.loads(Path(args.report).read_text(encoding="utf-8"))
        return [Path(r["Path"]) for r in rows if r.get("Path")], \
            f"report {args.report}"
    return find_video_files(Path(args.dir), 0), f"directory {args.dir}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Find duplicate episodes (same content, any name).")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--dir", help="directory to check (recursive)")
    src.add_argument("--report",
                     help="video-scan JSON report to take paths from")
    ap.add_argument("--out-dir", default="reports/duplicates")
    ap.add_argument("--threads", type=int, default=8)
    args = ap.parse_args(argv)

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ERROR: ffmpeg/ffprobe not found on PATH. If installed "
              "but off PATH (the WinGet trap), run:  "
              "video-doctor --fix-path", file=sys.stderr)
        return 2
    try:
        paths, source = collect_paths(args)
    except (OSError, ValueError, KeyError) as exc:
        print(f"ERROR: cannot read source: {exc}", file=sys.stderr)
        return 2
    paths = [p for p in paths if p.is_file()]
    if not paths:
        print("ERROR: no video files found.", file=sys.stderr)
        return 2

    print(f"Checking {len(paths)} file(s) from {source} ...", flush=True)
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, args.threads)) as pool:
        infos = [i for i in pool.map(_probe, paths) if i]
        fingerprints = list(pool.map(_fingerprint, infos))
    for info, fp in zip(infos, fingerprints):
        info["fingerprint"] = fp
    # Hash only same-size files (exact copies share a size).
    by_size: dict[int, list[dict]] = {}
    for info in infos:
        by_size.setdefault(info["size_bytes"], []).append(info)
    for same in by_size.values():
        if len(same) > 1:
            for info in same:
                try:
                    info["sha256"] = _sha256(Path(info["path"]))
                except OSError as exc:
                    # Locked/unreadable file (e.g. Plex holding it):
                    # skip exact-hash for it, fingerprint still applies.
                    print(f"warning: cannot hash {info['path']}: {exc}")

    result = find_duplicates(infos)
    md_path = write_report(result, Path(args.out_dir), source)
    print(f"Files checked: {result['files_checked']}")
    print(f"Duplicate groups: {len(result['groups'])} "
          f"(reclaimable {_fmt_gb(result['reclaimable_bytes'])})")
    print(f"Episode-id conflicts: {len(result['episode_conflicts'])}")
    print(f"Report: {md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
