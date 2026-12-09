#!/usr/bin/env python3
"""Duplicate checker checks: exact, re-encode, different episode."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from video_optimizer.dupes import (
    _keep_score,
    average_hash,
    fingerprint_distance,
    main,
    parse_episode_id,
)

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def make_video(path, source, size="320x240"):
    """12s structured test pattern (solid colors hash identically
    under an average hash, so fixtures need real structure)."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         f"{source}=size={size}:rate=10:duration=12",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True, capture_output=True)


def main_test():
    check("episode id SxxEyy",
          parse_episode_id("Show - S01E02 - Pilot.mkv") == "S01E02")
    check("episode id 1x02",
          parse_episode_id("Show 1x02.mkv") == "S01E02")
    check("no episode id", parse_episode_id("Movie (2020).mkv") is None)
    check("average hash stable",
          average_hash(bytes([255] * 32 + [0] * 32))
          == average_hash(bytes([200] * 32 + [10] * 32)))
    hevc = {"width": 1920, "height": 1080, "video_codec": "hevc",
            "size_bytes": 219_000_000, "duration_s": 1270,
            "audio_channels": 6, "subtitle_tracks": 1}
    h264 = dict(hevc, video_codec="h264", size_bytes=551_000_000)
    check("keep pick prefers HEVC over bigger H.264",
          _keep_score(hevc) > _keep_score(h264))
    check("fingerprint distance identical",
          fingerprint_distance([1, 2], [1, 2]) == 0.0)

    if not shutil.which("ffmpeg"):
        print("SKIP integration: ffmpeg not on PATH")
        return 1 if failures else 0

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        show = root / "show"
        show.mkdir()
        ep_a = show / "Show - S01E01 - Pilot.mkv"
        make_video(ep_a, "testsrc2")
        # Same content, different name/encode/resolution.
        reenc = show / "totally different name.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(ep_a),
             "-vf", "scale=160:120", "-c:v", "libx265",
             "-pix_fmt", "yuv420p", str(reenc)],
            check=True, capture_output=True)
        # Exact copy.
        exact = show / "copy of pilot.mkv"
        shutil.copyfile(ep_a, exact)
        # Different episode, same duration.
        ep_b = show / "Show - S01E02 - Second.mkv"
        make_video(ep_b, "testsrc")
        # Same episode id as A, different content (mislabel).
        conflict = show / "Show - S01E01 - Wrong.mkv"
        make_video(conflict, "smptebars")

        out = root / "out"
        rc = main(["--dir", str(show), "--out-dir", str(out)])
        check("dupes run exits 0", rc == 0, f"rc={rc}")
        result = json.loads(
            (out / "duplicates_report.json").read_text())
        check("one duplicate group", len(result["groups"]) == 1,
              json.dumps(result)[:300])
        if result["groups"]:
            names = {Path(f["path"]).name
                     for f in result["groups"][0]["files"]}
            check("group is A + re-encode + exact copy",
                  names == {ep_a.name, reenc.name, exact.name},
                  str(names))
            check("keep pick is a full-res copy",
                  Path(result["groups"][0]["keep"]).name
                  in {ep_a.name, exact.name})
            check("reclaimable > 0",
                  result["reclaimable_bytes"] > 0)
        check("episode conflict flagged, not grouped",
              len(result["episode_conflicts"]) == 1
              and result["episode_conflicts"][0]["episode_id"]
              == "S01E01", json.dumps(result["episode_conflicts"])[:200])
        check("report md written",
              (out / "duplicates_report.md").is_file())

    print(f"\n{len(failures)} failure(s)" if failures
          else "\nAll dupes checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main_test())
