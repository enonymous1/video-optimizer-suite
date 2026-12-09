#!/usr/bin/env python3
"""Single-file and batch scan tests (no pytest needed).

    python tests/test_scan_files.py

Covers the --file / --files-from addition (v2.5.0): a single file,
a repeated --file batch that scans ONLY the named files (not the
whole directory), a --files-from list with comments/blanks, a
--file glob, a missing named file (Error row, not a crash), a
--dir + --file union (duplicates probed once), and a missing
--files-from list (clean exit 2, no report).

Requires ffmpeg/ffprobe on PATH. Synthetic H.264 + AAC files only,
never a real library file.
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

from video_optimizer.video_optimizer_scan import (  # noqa: E402
    collect_explicit_files,
    main as scan_main,
    read_files_list,
    scan_files,
)


def _make_source(path: Path, size: str = "320x240", freq: int = 440) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
           "-i", f"testsrc=duration=5:size={size}:rate=30",
           "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=5",
           "-c:v", "libx264", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-shortest", str(path)]
    subprocess.run(cmd, capture_output=True, check=True)


def _read_json(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    assert isinstance(data, list)
    return data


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
        media = root / "media"
        media.mkdir()
        a = media / "a.mkv"
        b = media / "b.mp4"
        c = media / "c.mkv"
        _make_source(a)
        _make_source(b, size="640x360", freq=880)
        _make_source(c, freq=220)
        reports = root / "reports"

        # 1. scan_files() on one file: full row, no error.
        rows, errs = scan_files([a], workers=2)
        check("scan_files single file returns 1 row",
              len(rows) == 1 and not errs, f"rows={len(rows)} errs={errs}")
        if rows:
            check("single-file row has codec + candidate",
                  rows[0].get("Video_Codec") == "H.264"
                  and rows[0].get("Optimization_Candidate") in
                  ("High Priority", "Medium", "Low"),
                  str(rows[0].get("Video_Codec")))
            check("single-file row has no Error",
                  not rows[0].get("Error"), str(rows[0].get("Error")))

        # 2. --file twice: ONLY those two files, third file in the
        #    same directory is absent — the subset promise.
        rc = scan_main(["--file", str(a), "--file", str(b),
                        "--out-dir", str(reports), "--stem", "two",
                        "--threads", "2"])
        two = _read_json(reports / "two.json")
        check("repeated --file exits 0", rc == 0, f"rc={rc}")
        check("repeated --file scans only named files",
              sorted(r["Filename"] for r in two) == ["a.mkv", "b.mp4"],
              str(sorted(r["Filename"] for r in two)))

        # 3. --files-from with a comment, a blank line, and quotes.
        batch = root / "batch.txt"
        batch.write_text("# a batch list\n\n"
                         f'"{a}"\n'
                         f"{c}\n", encoding="utf-8")
        rc = scan_main(["--files-from", str(batch),
                        "--out-dir", str(reports), "--stem", "batch",
                        "--threads", "2"])
        batched = _read_json(reports / "batch.json")
        check("files-from exits 0", rc == 0, f"rc={rc}")
        check("files-from honours comments/blanks/quotes",
              sorted(r["Filename"] for r in batched) == ["a.mkv", "c.mkv"],
              str(sorted(r["Filename"] for r in batched)))

        # 4. --file glob: only the *.mkv matches, not b.mp4.
        rc = scan_main(["--file", str(media / "*.mkv"),
                        "--out-dir", str(reports), "--stem", "glob",
                        "--threads", "2"])
        globbed = _read_json(reports / "glob.json")
        check("glob --file exits 0", rc == 0, f"rc={rc}")
        check("glob --file matches only *.mkv",
              sorted(r["Filename"] for r in globbed) == ["a.mkv", "c.mkv"],
              str(sorted(r["Filename"] for r in globbed)))

        # 5. Missing named file: Error row, run still exits 0.
        missing = media / "nope.mkv"
        rc = scan_main(["--file", str(a), "--file", str(missing),
                        "--out-dir", str(reports), "--stem", "missing",
                        "--threads", "2"])
        missed = _read_json(reports / "missing.json")
        by_name = {r["Filename"]: r for r in missed}
        check("missing file exits 0", rc == 0, f"rc={rc}")
        check("missing file is an Error row, good file still scanned",
              "nope.mkv" in by_name and by_name["nope.mkv"].get("Error")
              and "a.mkv" in by_name and not by_name["a.mkv"].get("Error"),
              str({k: v.get("Error") for k, v in by_name.items()}))

        # 6. --dir + --file union: the dir's 3 files, a.mkv once.
        rc = scan_main(["--dir", str(media), "--file", str(a),
                        "--out-dir", str(reports), "--stem", "union",
                        "--threads", "2"])
        unioned = _read_json(reports / "union.json")
        check("dir + file union exits 0", rc == 0, f"rc={rc}")
        check("dir + file union dedupes",
              sorted(r["Filename"] for r in unioned)
              == ["a.mkv", "b.mp4", "c.mkv"],
              str(sorted(r["Filename"] for r in unioned)))

        # 7. Missing --files-from: clean exit 2, no report written.
        rc = scan_main(["--files-from", str(root / "nope.txt"),
                        "--out-dir", str(reports), "--stem", "nolist",
                        "--threads", "2"])
        check("missing files-from exits 2", rc == 2, f"rc={rc}")
        check("missing files-from writes no report",
              not (reports / "nolist.json").exists())

        # 8. Unit-level: list parsing + dedupe, no probing needed.
        listed, err = read_files_list(batch)
        check("read_files_list skips comments/blanks",
              err is None and listed == [a, c], f"{listed} err={err}")
        collected, err = collect_explicit_files([a, a, b], None)
        check("collect_explicit_files dedupes",
              err is None and collected == [a, b], f"{collected} err={err}")
        _, err = read_files_list(root / "nope.txt")
        check("read_files_list reports missing list file",
              err is not None and "nope.txt" in err, str(err))

        # 9. ffprobe off PATH: error points at video-doctor
        # (installed-but-off-PATH) before install commands.
        import os
        import subprocess
        env = dict(os.environ, PATH=str(root))
        proc = subprocess.run(
            [sys.executable, "-m",
             "video_optimizer.video_optimizer_scan",
             "--dir", str(root), "--out-dir", str(reports)],
            capture_output=True, text=True, env=env, check=False)
        check("ffprobe-missing error points at video-doctor",
              proc.returncode == 2
              and "video-doctor --fix-path" in proc.stderr,
              proc.stderr[:200])

    print(f"\n{len(failures)} failure(s)" if failures else "\nAll scan-files checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
