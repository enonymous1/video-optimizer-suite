"""Padding preview + proposed trim tests (no pytest needed).

    python tests/test_padding_trim.py

Covers the v2.9.0 video-padding-trim tool: only the black+silent
overlap proposes a cut (black-only credits and silence-only end
cards do not), preview stills/clip + proposal are written without
trimming anything, --dry-run writes nothing, --apply-trim writes
a NEW stream-copied file and verifies it, an existing output is
refused without --overwrite, and the input can never be the
output. Synthetic solid-colour files only.
"""
from __future__ import annotations

import json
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

from video_optimizer.padding_trim import (
    build_trim_argv,
    preview_timestamps,
    propose_cut,
)
from video_optimizer.padding_trim import (
    main as trim_main,
)


def _make(path: Path, video_segments: list[tuple[str, int]],
          audio_segments: list[tuple[str, int]]) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for colour, dur in video_segments:
        cmd += ["-f", "lavfi", "-i",
                f"color=c={colour}:s=320x240:d={dur}:r=30"]
    audio_inputs = []
    for kind, dur in audio_segments:
        audio_inputs.append(len(video_segments) + len(audio_inputs))
        if kind == "tone":
            cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}"]
        else:
            cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    v_labels = "".join(f"[{i}:v]" for i in range(len(video_segments)))
    filt = f"{v_labels}concat=n={len(video_segments)}:v=1:a=0[v]"
    a_labels = []
    for n, (idx, (_kind, dur)) in enumerate(zip(audio_inputs, audio_segments)):
        filt += f";[{idx}:a]atrim=0:{dur}[a{n}]"
        a_labels.append(f"[a{n}]")
    filt += f";{''.join(a_labels)}concat=n={len(audio_segments)}:v=0:a=1[a]"
    cmd += ["-filter_complex", filt, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-shortest", str(path)]
    subprocess.run(cmd, capture_output=True, check=True)


def _duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(("PASS " if cond else "FAIL ") + name + (f" -- {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    # ---- unit: proposal logic -----------------------------------------
    pad = {"Trailing_Black_Seconds": 750.0,
           "Trailing_Silence_Seconds": 750.0,
           "Trailing_Black_Silence_Seconds": 750.0,
           "Last_Content_Seconds": 150.0}
    prop = propose_cut(900.0, pad, min_seconds=30.0, keep_seconds=2.0)
    check("overlap proposes cut at overlap start + keep",
          prop["cut_seconds"] == 152.0, str(prop))
    pad = {"Trailing_Black_Seconds": 600.0,
           "Trailing_Silence_Seconds": 0.0,
           "Trailing_Black_Silence_Seconds": 0.0,
           "Last_Content_Seconds": 300.0}
    prop = propose_cut(900.0, pad, min_seconds=30.0)
    check("black-only (credits) proposes no trim",
          prop["cut_seconds"] is None
          and any("credits" in w for w in prop["warnings"]), str(prop))
    pad = {"Trailing_Black_Seconds": 0.0,
           "Trailing_Silence_Seconds": 600.0,
           "Trailing_Black_Silence_Seconds": 0.0,
           "Last_Content_Seconds": 300.0}
    prop = propose_cut(900.0, pad, min_seconds=30.0)
    check("silence-only proposes no trim",
          prop["cut_seconds"] is None, str(prop))
    pad = {"Trailing_Black_Seconds": 900.0,
           "Trailing_Silence_Seconds": 300.0,
           "Trailing_Black_Silence_Seconds": 300.0,
           "Last_Content_Seconds": 0.0}
    prop = propose_cut(900.0, pad, min_seconds=30.0, keep_seconds=2.0)
    check("credits black before overlap: cut keeps the audio",
          prop["cut_seconds"] == 602.0
          and any("keeps that audio" in w for w in prop["warnings"]),
          str(prop))
    prop = propose_cut(900.0, None, cut_at=7262.0 / 10)
    check("manual cut-at overrides detection",
          prop["cut_seconds"] == 726.2, str(prop))
    check("preview timestamps clamp + dedupe",
          preview_timestamps(7.0, 15.0, 30.0) == [0.0, 5.0, 9.0, 14.5],
          str(preview_timestamps(7.0, 15.0, 30.0)))
    argv = build_trim_argv(Path("in.mkv"), Path("out.mkv"), 152.0)
    check("trim argv is stream copy, never-overwrite by default",
          "-n" in argv and "-y" not in argv
          and argv[argv.index("-t") + 1] == "152.000"
          and "copy" in argv, str(argv))
    argv = build_trim_argv(Path("in.mkv"), Path("out.mkv"), 152.0,
                           overwrite=True)
    check("explicit overwrite switches to -y", "-y" in argv, str(argv))

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("SKIP: ffmpeg/ffprobe not on PATH (integration half)")
        print(f"\n{len(failures)} failure(s)" if failures
              else "\nAll padding-trim unit checks passed.")
        return 1 if failures else 0

    # ---- integration ----------------------------------------------------
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        padded = root / "padded.mp4"
        credits = root / "credits.mp4"
        _make(padded, [("white", 5), ("black", 10)],
              [("tone", 5), ("silence", 10)])
        _make(credits, [("white", 5), ("black", 10)], [("tone", 15)])
        original_size = padded.stat().st_size

        preview = root / "preview"
        rc = trim_main(["--file", str(padded),
                        "--padding-min-seconds", "5",
                        "--out-dir", str(preview)])
        manifest = json.loads(
            (preview / "padding_preview_manifest.json")
            .read_text(encoding="utf-8"))
        proposal = (preview / "proposal.md").read_text(encoding="utf-8")
        check("preview run exits 0 and proposes the overlap cut",
              rc == 0 and manifest["cut_seconds"] is not None
              and 6 <= manifest["cut_seconds"] <= 8, str(manifest))
        check("preview stills keep/drop + clip written, nothing trimmed",
              any(s["side"] == "keep" for s in manifest["preview"]["stills"])
              and any(s["side"] == "drop"
                      for s in manifest["preview"]["stills"])
              and (preview / "preview_clip.mkv").is_file()
              and not (preview / "padded.trimmed.mp4").exists()
              and padded.stat().st_size == original_size)
        check("proposal shows exact trim + go-ahead commands",
              "Proposed cut" in proposal
              and "-c copy" in proposal
              and "--apply-trim" in proposal)

        dry = root / "dry"
        rc = trim_main(["--file", str(padded),
                        "--padding-min-seconds", "5",
                        "--out-dir", str(dry), "--dry-run"])
        check("dry-run writes nothing", rc == 0 and not dry.exists())

        rc = trim_main(["--file", str(padded),
                        "--out-dir", str(preview),
                        "--cut-at", "7", "--apply-trim"])
        trimmed = preview / "padded.trimmed.mp4"
        check("apply writes a new trimmed file, verified duration",
              rc == 0 and trimmed.is_file()
              and 6 <= _duration(trimmed) <= 8.5
              and padded.stat().st_size == original_size)
        rc = trim_main(["--file", str(padded),
                        "--out-dir", str(preview),
                        "--cut-at", "7", "--apply-trim"])
        check("second apply refused: output exists", rc == 2)
        rc = trim_main(["--file", str(padded),
                        "--out-dir", str(preview),
                        "--cut-at", "7", "--apply-trim", "--overwrite"])
        check("explicit overwrite re-applies", rc == 0)
        rc = trim_main(["--file", str(padded),
                        "--out-dir", str(preview),
                        "--trim-out", str(padded),
                        "--cut-at", "7", "--apply-trim", "--overwrite"])
        check("trim-out = input refused even with overwrite", rc == 2)

        credits_preview = root / "credits_preview"
        rc = trim_main(["--file", str(credits),
                        "--padding-min-seconds", "5",
                        "--out-dir", str(credits_preview)])
        manifest = json.loads(
            (credits_preview / "padding_preview_manifest.json")
            .read_text(encoding="utf-8"))
        check("credits-like file: preview, but no trim proposed",
              rc == 0 and manifest["cut_seconds"] is None
              and (credits_preview / "proposal.md").is_file())
        rc = trim_main(["--file", str(credits),
                        "--padding-min-seconds", "5",
                        "--out-dir", str(credits_preview),
                        "--apply-trim"])
        check("apply with no proposal is a clean error", rc == 2)
        rc = trim_main(["--file", str(credits),
                        "--out-dir", str(root / "manual"),
                        "--cut-at", "0:00:12", "--dry-run"])
        check("manual cut-at accepts H:MM:SS", rc == 0)

        check("missing file exits 2",
              trim_main(["--file", str(root / "nope.mp4")]) == 2)
        no_path_env = dict(os.environ, PATH=str(root / "empty-path"))
        (root / "empty-path").mkdir(exist_ok=True)
        proc = subprocess.run(
            [sys.executable, "-m", "video_optimizer.padding_trim",
             "--file", str(padded)],
            capture_output=True, text=True, env=no_path_env,
            cwd=str(_ROOT), check=False)
        check("ffmpeg missing exits 2 and points at video-doctor",
              proc.returncode == 2 and "video-doctor" in proc.stderr,
              f"rc={proc.returncode} err={proc.stderr[:200]}")
        check("bad keep-seconds exits 2",
              trim_main(["--file", str(padded),
                         "--keep-seconds", "999"]) == 2)
        check("cut-at outside file exits 2",
              trim_main(["--file", str(padded),
                         "--cut-at", "9999"]) == 2)

    print(f"\n{len(failures)} failure(s)" if failures
          else "\nAll padding-trim checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
