"""Prerequisite doctor tests (no pytest needed).

    python tests/test_doctor.py

Covers the v2.9.1 video-doctor: required vs optional checks,
the WinGet-installed-but-not-on-PATH ffmpeg failure (found in
the packages tree, fix printed, --fix-path repairs via an
injected fixer), install hints when ffmpeg is truly absent,
libx265 absence as a failure, hardware encoders as warnings,
and PATH-entry dedupe. All probes are fakes; nothing touches
the real PATH or registry.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from video_optimizer import doctor
from video_optimizer.doctor import (
    find_winget_ffmpeg,
    path_entry_present,
    run_checks,
)


def _runner(encoders=" V..... libx265  V..... hevc_nvenc",
            filters=" blackdetect silencedetect"):
    def run(argv):
        if "-version" in argv:
            return f"{Path(argv[0]).name} version 8.1.2\n"
        if "-encoders" in argv:
            return encoders
        if "-filters" in argv:
            return filters
        return ""
    return run


def _by_name(checks):
    return {c["name"]: c for c in checks}


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(("PASS " if cond else "FAIL ") + name
              + (f" -- {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    # ---- all present: no failures, warnings only for optionals ----
    checks = run_checks(
        which=lambda name: f"/usr/bin/{name}",
        runner=_runner(), platform="linux", environ={},
        find_spec=lambda name: object())
    by = _by_name(checks)
    check("all present: ffmpeg/ffprobe/libx265 ok",
          by["ffmpeg"]["status"] == "ok"
          and by["ffprobe"]["status"] == "ok"
          and by["libx265 encoder"]["status"] == "ok", str(by))
    check("all present: no failures",
          not [c for c in checks if c["status"] == "fail"], str(checks))
    check("missing hardware encoder is a warning, not a failure",
          by["QSV (Intel)"]["status"] == "warn", str(by["QSV (Intel)"]))

    # ---- libx265 missing (LGPL build) is a failure -----------------
    checks = run_checks(
        which=lambda name: f"/usr/bin/{name}",
        runner=_runner(encoders=" V..... libx264"),
        platform="linux", environ={},
        find_spec=lambda name: object())
    by = _by_name(checks)
    check("no libx265 fails with GPL-build fix",
          by["libx265 encoder"]["status"] == "fail"
          and any("GPL" in line for line in by["libx265 encoder"]["fix"]),
          str(by["libx265 encoder"]))

    # ---- ffmpeg truly absent on Windows: install hint --------------
    checks = run_checks(
        which=lambda name: None, runner=_runner(),
        platform="win32", environ={"LOCALAPPDATA": "/nonexistent"},
        find_spec=lambda name: None)
    by = _by_name(checks)
    check("absent ffmpeg fails with winget install hint",
          by["ffmpeg"]["status"] == "fail"
          and any("winget install --id BtbN.FFmpeg.GPL" in line
                  for line in by["ffmpeg"]["fix"]),
          str(by["ffmpeg"]))
    check("absent Flask is a warning with pip fix",
          by["Flask"]["status"] == "warn"
          and any("pip install" in line for line in by["Flask"]["fix"]),
          str(by["Flask"]))

    # ---- the 2026-12-07 case: WinGet installed, not on PATH --------
    with tempfile.TemporaryDirectory() as tmp:
        bin_dir = (Path(tmp) / "Microsoft" / "WinGet" / "Packages"
                   / "BtbN.FFmpeg.GPL_source" / "ffmpeg-N-1-win64-gpl"
                   / "bin")
        bin_dir.mkdir(parents=True)
        (bin_dir / "ffmpeg.exe").touch()
        (bin_dir / "ffprobe.exe").touch()
        env = {"LOCALAPPDATA": tmp}
        found = find_winget_ffmpeg(env)
        check("finds WinGet ffmpeg.exe in packages tree",
              found == bin_dir / "ffmpeg.exe", str(found))
        checks = run_checks(
            which=lambda name: None, runner=_runner(),
            platform="win32", environ=env,
            find_spec=lambda name: object())
        by = _by_name(checks)
        check("off-PATH ffmpeg fails but names the install folder",
              by["ffmpeg"]["status"] == "fail"
              and str(bin_dir) in by["ffmpeg"]["detail"]
              and by["ffmpeg"].get("found_dir") == str(bin_dir),
              str(by["ffmpeg"]))
        check("off-PATH fix offers --fix-path and session PATH",
              any("--fix-path" in line for line in by["ffmpeg"]["fix"])
              and any("$env:Path" in line for line in by["ffmpeg"]["fix"]),
              str(by["ffmpeg"]["fix"]))
        check("doctor main exits 1 with required failures",
              doctor.main([], checks_fn=lambda: checks) == 1)
        fixed = []
        rc = doctor.main(
            ["--fix-path"], checks_fn=lambda: checks,
            fix_fn=lambda entry: (fixed.append(entry)
                                  or (True, f"added: {entry}")))
        check("--fix-path repairs via fixer and exits 0",
              rc == 0 and fixed == [str(bin_dir)], f"rc={rc} {fixed}")

    check("find_winget_ffmpeg: no LOCALAPPDATA -> None",
          find_winget_ffmpeg({}) is None)
    check("find_winget_ffmpeg: missing tree -> None",
          find_winget_ffmpeg({"LOCALAPPDATA": "/nonexistent"}) is None)

    # ---- PATH entry dedupe ------------------------------------------
    check("path_entry_present: exact, case, trailing slash, quotes",
          path_entry_present(r"C:\Windows;C:\ffmpeg\bin", r"c:\FFMPEG\bin\\")
          and path_entry_present(r'"C:\ffmpeg\bin";C:\Windows',
                                 r"C:\ffmpeg\bin")
          and not path_entry_present(r"C:\Windows", r"C:\ffmpeg\bin")
          and not path_entry_present("", r"C:\ffmpeg\bin"))

    # ---- --fix-path guard off Windows --------------------------------
    try:
        doctor.add_to_user_path(r"C:\ffmpeg\bin", platform="linux")
        raised = False
    except RuntimeError:
        raised = True
    check("add_to_user_path refuses off Windows", raised)

    # ---- old Python fails ---------------------------------------------
    checks = run_checks(
        which=lambda name: f"/usr/bin/{name}", runner=_runner(),
        platform="linux", environ={},
        find_spec=lambda name: object(), python_version=(3, 9, 1))
    check("Python < 3.10 fails",
          _by_name(checks)["Python"]["status"] == "fail")

    print(f"\n{len(failures)} failure(s)" if failures
          else "\nAll doctor checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
