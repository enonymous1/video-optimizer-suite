#!/usr/bin/env python3
"""Prerequisite check + repair for the Video Optimizer Suite.

``video-doctor`` verifies everything the suite shells out to or
imports -- Python, ffmpeg/ffprobe on PATH, the libx265 encoder,
the blackdetect/silencedetect filters the padding check needs,
and the optional Flask/tqdm/exiftool -- and prints the exact fix
for anything missing.

The failure this exists for (2026-12-07): winget had installed
BtbN.FFmpeg.GPL, so ``winget install`` said "already installed,
no upgrade", yet ``where.exe ffmpeg`` found nothing -- the
binaries sat under ``%LOCALAPPDATA%\\Microsoft\\WinGet\\Packages``
and their folder never made it onto PATH.  On Windows the doctor
searches that tree, reports the real ``ffmpeg.exe`` it finds,
and with ``--fix-path`` adds its folder to the user PATH
(registry, idempotent).  PATH is never modified without that
explicit flag, and a reopened terminal is still required before
other tools see the change.

Exit code: 0 when every required check passes (warnings are
optional items), 1 when a required prerequisite is missing,
2 for usage errors.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

OK = "ok"
WARN = "warn"
FAIL = "fail"


def _run(argv: list[str]) -> str:
    """Run a probe command, return combined output ('' on error)."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (proc.stdout or "") + (proc.stderr or "")


def _check(name: str, status: str, detail: str,
           fix: list[str] | None = None, **extra) -> dict:
    entry = {"name": name, "status": status, "detail": detail,
             "fix": fix or []}
    entry.update(extra)
    return entry


def find_winget_ffmpeg(environ) -> Path | None:
    """Find ffmpeg.exe under the WinGet packages tree, if any.

    Prefers a build whose folder also holds ffprobe.exe, then the
    most recently modified one.  Returns None when the tree or
    the binary does not exist.
    """
    local = environ.get("LOCALAPPDATA")
    if not local:
        return None
    root = Path(local) / "Microsoft" / "WinGet" / "Packages"
    if not root.is_dir():
        return None
    candidates = [p for p in root.rglob("ffmpeg.exe") if p.is_file()]
    if not candidates:
        return None
    candidates.sort(
        key=lambda p: ((p.parent / "ffprobe.exe").is_file(),
                       p.stat().st_mtime),
        reverse=True)
    return candidates[0]


def _install_hints(platform: str) -> list[str]:
    if platform == "win32":
        return [
            "Install ffmpeg (GPL build: includes libx265 + ffprobe):",
            "  winget install --id BtbN.FFmpeg.GPL -e",
            "  (equivalent: winget install Gyan.FFmpeg)",
            ("Then close and reopen the terminal -- PATH is only "
            "read at terminal start."),
            ("Do not 'pip install ffmpeg'; that is an unrelated "
            "wrapper, not the binaries."),
        ]
    if platform == "darwin":
        return ["Install ffmpeg:  brew install ffmpeg"]
    return [("Install ffmpeg:  sudo apt install ffmpeg"
            "   (or your distro's package)")]


def _ffmpeg_checks(which, runner, platform, environ) -> list[dict]:
    checks = []
    ffmpeg = which("ffmpeg")
    ffprobe = which("ffprobe")
    found_off_path = None
    if (not ffmpeg or not ffprobe) and platform == "win32":
        found_off_path = find_winget_ffmpeg(environ)

    for tool, path in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)):
        if path:
            version = runner([path, "-version"]).splitlines()
            detail = version[0].strip() if version else path
            checks.append(_check(tool, OK, f"{detail}  [{path}]"))
        elif found_off_path is not None:
            checks.append(_check(
                tool, FAIL,
                "not on PATH, but installed in "
                f"{found_off_path.parent}",
                fix=[
                    ("winget installed it without putting its folder "
                    "on PATH. Fix either way:"),
                    ("  video-doctor --fix-path   (adds the folder "
                    "to your user PATH; reopen the terminal after)"),
                    (f'  $env:Path += ";{found_off_path.parent}"'
                    "   (this PowerShell session only)"),
                ],
                found_dir=str(found_off_path.parent)))
        else:
            checks.append(_check(tool, FAIL, "not found on PATH",
                                 fix=_install_hints(platform)))

    if ffmpeg:
        encoders = runner([ffmpeg, "-hide_banner", "-encoders"])
        if "libx265" in encoders:
            checks.append(_check("libx265 encoder", OK,
                                 "present (CPU HEVC encodes)"))
        else:
            checks.append(_check(
                "libx265 encoder", FAIL,
                "ffmpeg build has no libx265 (LGPL build?)",
                fix=[("Install a GPL/full ffmpeg build -- see the "
                     "ffmpeg fix above.")]))
        for encoder, label in (("hevc_nvenc", "NVENC (NVIDIA)"),
                               ("hevc_qsv", "QSV (Intel)")):
            if encoder in encoders:
                checks.append(_check(label, OK,
                                     f"{encoder} listed by ffmpeg"))
            else:
                checks.append(_check(
                    label, WARN,
                    f"{encoder} not listed; hardware encode "
                    "unavailable, CPU x265 still works"))
        filters = runner([ffmpeg, "-hide_banner", "-filters"])
        missing = [f for f in ("blackdetect", "silencedetect")
                   if f not in filters]
        if missing:
            checks.append(_check(
                "padding-check filters", WARN,
                f"missing {', '.join(missing)}; "
                "video-scan --padding-check will not work"))
        else:
            checks.append(_check("padding-check filters", OK,
                                 "blackdetect + silencedetect present"))
    return checks


def run_checks(which=shutil.which, runner=_run, platform=None,
               environ=None, find_spec=importlib.util.find_spec,
               python_version=None) -> list[dict]:
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    version = python_version or sys.version_info
    checks = []
    if tuple(version[:2]) >= (3, 10):
        checks.append(_check(
            "Python", OK,
            f"{version[0]}.{version[1]}.{version[2]} "
            f"({sys.executable})"))
    else:
        checks.append(_check(
            "Python", FAIL,
            f"{version[0]}.{version[1]}.{version[2]}; "
            "the suite needs 3.10+"))
    checks += _ffmpeg_checks(which, runner, platform, environ)
    if find_spec("flask") is not None:
        checks.append(_check("Flask", OK, "importable (dashboard)"))
    else:
        checks.append(_check(
            "Flask", WARN, "not importable; dashboard unavailable",
            fix=["pip install -e .   (from the suite folder)"]))
    if find_spec("tqdm") is not None:
        checks.append(_check("tqdm", OK, "importable (progress bars)"))
    else:
        checks.append(_check(
            "tqdm", WARN,
            "not importable; tools run without progress bars"))
    exiftool = which("exiftool")
    if exiftool:
        checks.append(_check("exiftool", OK, exiftool))
    else:
        checks.append(_check(
            "exiftool", WARN,
            "not on PATH; camcorder metadata merge is skipped "
            "(sidecars copied instead)"))
    return checks


def path_entry_present(path_value: str, entry: str) -> bool:
    """True when entry is already in a ';'-separated PATH value."""
    def norm(part: str) -> str:
        return part.strip().strip('"').rstrip("\\/").casefold()
    return norm(entry) in {norm(p) for p in path_value.split(";")
                           if p.strip()}


def add_to_user_path(entry: str, platform=None) -> tuple[bool, str]:
    """Add entry to the Windows user PATH.  Returns (changed, msg).

    Idempotent; preserves the registry value type.  Raises
    RuntimeError off Windows.
    """
    platform = sys.platform if platform is None else platform
    if platform != "win32":
        raise RuntimeError("--fix-path is Windows-only; on this "
                           "platform add the folder to PATH in "
                           "your shell profile instead")
    import winreg  # Windows-only stdlib module

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment",
                        0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        try:
            current, value_type = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, value_type = "", winreg.REG_EXPAND_SZ
        if path_entry_present(current, entry):
            return False, f"already on user PATH: {entry}"
        new_value = (current.rstrip(";") + ";" + entry
                     if current else entry)
        winreg.SetValueEx(key, "Path", 0, value_type, new_value)
    return True, f"added to user PATH: {entry}"


def main(argv=None, checks_fn=run_checks,
         fix_fn=add_to_user_path) -> int:
    parser = argparse.ArgumentParser(
        prog="video-doctor",
        description="Check the Video Optimizer Suite prerequisites "
                    "and print the exact fix for anything missing.")
    parser.add_argument(
        "--fix-path", action="store_true",
        help="Windows only: if ffmpeg is installed (WinGet) but "
             "its folder is not on PATH, add that folder to the "
             "user PATH. Nothing is changed without this flag.")
    args = parser.parse_args(argv)

    checks = checks_fn()
    labels = {OK: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]"}
    for entry in checks:
        print(f"{labels[entry['status']]} {entry['name']}: "
              f"{entry['detail']}")
        for line in entry["fix"]:
            print(f"       {line}")

    failures = [c for c in checks if c["status"] == FAIL]
    if args.fix_path:
        fixable = [c for c in failures if c.get("found_dir")]
        if not fixable:
            print("\n--fix-path: nothing to fix (no off-PATH "
                  "WinGet ffmpeg found).")
        else:
            entry_dir = fixable[0]["found_dir"]
            try:
                _changed, message = fix_fn(entry_dir)
            except RuntimeError as exc:
                print(f"\nERROR: {exc}", file=sys.stderr)
                return 2
            print(f"\n--fix-path: {message}")
            print("Close and reopen the terminal, then re-run "
                  "video-doctor to verify.")
            failures = [c for c in failures
                        if not c.get("found_dir")]

    if failures:
        print(f"\n{len(failures)} required prerequisite(s) missing "
              "-- see the fixes above.")
        return 1
    print("\nAll required prerequisites present.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
