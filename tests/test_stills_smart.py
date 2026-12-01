#!/usr/bin/env python3
"""Smart stills tests (no pytest needed).

    python tests/test_stills_smart.py

Covers the --smart / --dedup addition (v2.6.0): scene-change
detection keeps one still per distinct scene, mpdecimate dedup
keeps only frames that differ, a fully static video falls back
to a single midpoint still instead of twelve copies of the same
frame, --max-stills caps and --min-gap de-clusters, and the
smart-only knobs error when used with a uniform mode.

Fixtures are synthetic solid-colour segments (black / white /
red, 5s each — hard cuts scene detection actually fires on;
a red->green cut scores below threshold, so it is NOT used
here). Requires ffmpeg/ffprobe on PATH.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
_ROOT = Path(__file__).resolve().parent.parent
os.environ["PYTHONPATH"] = (str(_ROOT) + os.pathsep
                              + os.environ.get("PYTHONPATH", ""))

from video_optimizer.stills import (  # noqa: E402
    _thin_change_times,
    extract_for_video,
    main as stills_main,
    probe_video,
    resolve_timestamps,
)


def _make_scenes(path: Path) -> None:
    """Black 5s + white 5s + red 5s, hard cuts at 5s and 10s."""
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", "color=c=black:s=320x240:d=5",
           "-f", "lavfi", "-i", "color=c=white:s=320x240:d=5",
           "-f", "lavfi", "-i", "color=c=red:s=320x240:d=5",
           "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
           "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
           "-r", "30", str(path)]
    subprocess.run(cmd, capture_output=True, check=True)


def _make_static(path: Path) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", "color=c=red:s=320x240:d=15",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", str(path)]
    subprocess.run(cmd, capture_output=True, check=True)


def _args(**overrides) -> argparse.Namespace:
    args = argparse.Namespace(
        count=None, interval=None, timestamps=None, percents=None,
        start=0.0, end=None, smart=False, dedup=False,
        scene_threshold=None, max_stills=None, min_gap=None,
        seek="accurate", width=None, height=None, quality=2,
        format="jpg", overwrite=False, dry_run=False)
    for k, v in overrides.items():
        setattr(args, k, v)
    return args


def _raises_value_error(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


def main() -> int:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("SKIP: ffmpeg/ffprobe not on PATH")
        return 0
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(("PASS " if cond else "FAIL ") + name + (f" -- {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        scenes = root / "scenes.mp4"
        static = root / "static.mp4"
        _make_scenes(scenes)
        _make_static(static)
        dur_scenes = probe_video(scenes)["duration_s"]
        dur_static = probe_video(static)["duration_s"]
        check("scene fixture is 15s", abs(dur_scenes - 15) < 0.5, f"{dur_scenes}")

        # 1. --smart on 3 scenes: opening + both cuts, nothing else.
        times = resolve_timestamps(dur_scenes, _args(smart=True), video=scenes)
        check("smart keeps one still per scene",
              times == [0.0, 5.0, 10.0], str(times))

        # 2. --dedup on the same file: same three distinct frames.
        times = resolve_timestamps(dur_scenes, _args(dedup=True), video=scenes)
        check("dedup keeps one still per distinct frame",
              times == [0.0, 5.0, 10.0], str(times))

        # 3. --smart on a static video: one midpoint still, not 12 copies.
        times = resolve_timestamps(dur_static, _args(smart=True), video=static)
        check("smart on static video falls back to one midpoint still",
              times == [7.5], str(times))

        # 4. --dedup on a static video: mpdecimate keeps only frame 0.
        times = resolve_timestamps(dur_static, _args(dedup=True), video=static)
        check("dedup on static video keeps only the first frame",
              times == [0.0], str(times))

        # 5. Contrast: uniform --count 12 on the same static video
        #    is exactly the near-duplicate pile smart mode avoids.
        times = resolve_timestamps(dur_static, _args(count=12), video=static)
        check("uniform count 12 on static video is 12 timestamps",
              len(times) == 12, str(len(times)))

        # 6. --max-stills caps: 2 kept, first and last survive.
        times = resolve_timestamps(dur_scenes, _args(smart=True, max_stills=2),
                                   video=scenes)
        check("max-stills 2 keeps first and last",
              times == [0.0, 10.0], str(times))

        # 7. --min-gap 0 changes nothing here (cuts are 5s apart).
        times = resolve_timestamps(dur_scenes,
                                   _args(smart=True, min_gap=0.0), video=scenes)
        check("min-gap 0 keeps all three scenes",
              times == [0.0, 5.0, 10.0], str(times))

        # 8. Unit: min-gap de-clusters a burst of changes.
        kept = _thin_change_times([0.0, 1.0, 2.0, 10.0, 11.0, 20.0],
                                  0.0, 30.0, 5.0, 12)
        check("thin drops changes inside min-gap",
              kept == [0.0, 10.0, 20.0], str(kept))

        # 9. Unit: cap thins evenly, first and last kept.
        kept = _thin_change_times([float(t) for t in range(0, 60, 2)],
                                  0.0, 60.0, 0.0, 12)
        check("thin caps to max-stills, first and last kept",
              len(kept) == 12 and kept[0] == 0.0 and kept[-1] == 58.0,
              str(kept))

        # 10-16. Validation: bad combinations raise ValueError.
        check("smart + count raises",
              _raises_value_error(lambda: resolve_timestamps(
                  dur_scenes, _args(smart=True, count=4), video=scenes)))
        check("smart + dedup raises",
              _raises_value_error(lambda: resolve_timestamps(
                  dur_scenes, _args(smart=True, dedup=True), video=scenes)))
        check("scene-threshold 0 raises",
              _raises_value_error(lambda: resolve_timestamps(
                  dur_scenes, _args(smart=True, scene_threshold=0.0),
                  video=scenes)))
        check("scene-threshold 2 raises",
              _raises_value_error(lambda: resolve_timestamps(
                  dur_scenes, _args(smart=True, scene_threshold=2.0),
                  video=scenes)))
        check("max-stills 0 raises",
              _raises_value_error(lambda: resolve_timestamps(
                  dur_scenes, _args(smart=True, max_stills=0), video=scenes)))
        check("min-gap -1 raises",
              _raises_value_error(lambda: resolve_timestamps(
                  dur_scenes, _args(smart=True, min_gap=-1.0), video=scenes)))
        check("scene-threshold without smart/dedup raises",
              _raises_value_error(lambda: resolve_timestamps(
                  dur_scenes, _args(count=4, scene_threshold=0.2),
                  video=scenes)))
        check("smart without a video raises",
              _raises_value_error(lambda: resolve_timestamps(
                  dur_scenes, _args(smart=True))))

        # 17. Real CLI run: single --smart extracts 3 stills + manifest.
        out_dir = root / "stills"
        manifest: list[dict] = []
        ok, failed = extract_for_video(scenes, out_dir, _args(smart=True),
                                       manifest)
        check("single --smart extracts 3 stills",
              ok == 3 and failed == 0, f"ok={ok} failed={failed}")
        jpgs = sorted(out_dir.glob("*.jpg"))
        check("single --smart writes 3 jpgs",
              len(jpgs) == 3, str([p.name for p in jpgs]))
        check("manifest has one entry per still",
              len(manifest) == 3
              and [m["timestamp_s"] for m in manifest] == [0.0, 5.0, 10.0],
              str(manifest))

        # 18. CLI compare --smart --dry-run: same timestamps both sides.
        rc = stills_main(["compare", "--original", str(scenes),
                          "--converted", str(scenes),
                          "--out-dir", str(root / "cmp"),
                          "--smart", "--dry-run"])
        check("compare --smart dry-run exits 0", rc == 0, f"rc={rc}")

        # 19. CLI rejects smart + count with a non-zero exit.
        rc = stills_main(["single", "--input", str(scenes),
                          "--out-dir", str(root / "bad"),
                          "--smart", "--count", "4", "--dry-run"])
        check("CLI smart + count exits non-zero", rc != 0, f"rc={rc}")

    print(f"\n{len(failures)} failure(s)" if failures else "\nAll smart-stills checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
