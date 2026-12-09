"""Dashboard run-action tests (no pytest needed).

    python tests/test_dashboard_runs.py

Covers the v2.7.0 safe run actions: a scan and a smart stills
run started from the dashboard actually run and land in the run
history; a convert dry-run starts; bad input is a 400 before
any subprocess exists; demo mode refuses with 403; a non-loopback
remote address refuses with 403; a form POST redirects to /runs;
and the run history shows the exact argv.

Skips (exit 0) when Flask is not installed. Fixtures are
synthetic solid-colour videos, never a real library file.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
_ROOT = Path(__file__).resolve().parent.parent
os.environ["PYTHONPATH"] = (str(_ROOT) + os.pathsep
                              + os.environ.get("PYTHONPATH", ""))

try:
    import flask  # noqa: F401
except ImportError:
    print("SKIP: Flask not installed (dashboard run tests need it).")
    raise SystemExit(0)

from video_optimizer.dashboard import create_app, write_demo_db


def _make_scenes(path: Path) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", "color=c=black:s=320x240:d=5",
           "-f", "lavfi", "-i", "color=c=white:s=320x240:d=5",
           "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
           "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
           "-r", "30", str(path)]
    subprocess.run(cmd, capture_output=True, check=True)


def _wait_done(client, run_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = client.get(f"/api/runs/{run_id}").get_json()
        if rec.get("status") in ("done", "failed"):
            return rec
        time.sleep(0.2)
    raise AssertionError(f"run {run_id} did not finish in {timeout}s")


def main() -> int:
    if os.environ.get("PATH") and not __import__("shutil").which("ffmpeg"):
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
        video = media / "scenes.mp4"
        _make_scenes(video)
        db = root / "state.db"
        # Build the DB through StateDB, not hand-rolled DDL: the
        # converter's startup recovery queries columns (e.g.
        # attempts.error) that a minimal hand-made schema lacks,
        # and a hand-made DB makes hevc_convert exit 1 before it
        # ever reaches the dry-run selection.
        from video_optimizer.state_manager import StateDB
        _sdb = StateDB(db)
        _sdb.close()

        app = create_app(db)
        app.testing = True
        client = app.test_client()
        json_hdr = {"Accept": "application/json"}

        # 1. /runs page loads and lists the three run forms.
        body = client.get("/runs").get_data(as_text=True)
        check("runs page loads with scan/stills/convert forms",
              client.get("/runs").status_code == 200
              and "/api/run/scan" in body
              and "/api/run/stills" in body
              and "/api/run/convert-dry-run" in body
              and "/api/run/padding-preview" in body,
              body[:200])
        check("queue page links to the runs page",
              "/runs" in client.get("/").get_data(as_text=True))
        check("scan form has the padding-check checkbox",
              'name="padding_check"' in body)
        check("runs page has command nav pills + tab sections",
              all(f'data-run-tab="{s}"' in body for s in (
                  "run-scan", "run-convert", "run-stills",
                  "run-padding-preview"))
              and 'href="#run-history"' in body
              and 'id="run-history"' in body
              and 'class="run-form"' in body)

        # 2. Scan a single file from the dashboard: runs, writes a report.
        resp = client.post("/api/run/scan",
                           data={"target": "file", "files": str(video),
                                 "out_dir": str(root / "reports"),
                                 "padding_check": "on"},
                           headers=json_hdr)
        check("scan POST starts a run (202)", resp.status_code == 202,
              f"{resp.status_code} {resp.get_data(as_text=True)[:200]}")
        rec = _wait_done(client, resp.get_json()["id"])
        check("dashboard scan finishes done",
              rec["status"] == "done", str(rec)[:300])
        check("dashboard scan wrote the report JSON",
              (root / "reports" / "video_optimization_report.json").is_file())
        check("run record shows the exact argv",
              any("video_optimizer_scan" in a for a in rec["argv"])
              and str(video) in rec["argv"]
              and "--padding-check" in rec["argv"], str(rec["argv"]))

        # 3. Smart stills from the dashboard: 2 stills (black, white).
        resp = client.post("/api/run/stills",
                           data={"mode": "single", "input": str(video),
                                 "out_dir": str(root / "stills"),
                                 "timing": "smart"},
                           headers=json_hdr)
        rec = _wait_done(client, resp.get_json()["id"])
        stills = sorted((root / "stills").glob("*.jpg"))
        check("dashboard smart stills finish done, 2 stills",
              rec["status"] == "done" and len(stills) == 2,
              f"{rec['status']} stills={[p.name for p in stills]}")

        # 3b. Padding preview from the dashboard: preview only,
        # proposal written, --apply-trim never in the argv.
        resp = client.post("/api/run/padding-preview",
                           data={"input": str(video),
                                 "out_dir": str(root / "padpreview"),
                                 "padding_min_seconds": "5"},
                           headers=json_hdr)
        check("padding preview POST starts (202)",
              resp.status_code == 202, f"{resp.status_code}")
        rec = _wait_done(client, resp.get_json()["id"])
        check("dashboard padding preview finishes, proposal written",
              rec["status"] == "done"
              and (root / "padpreview" / "proposal.md").is_file(),
              str(rec)[:300])
        check("padding preview argv can never apply a trim",
              any("padding_trim" in a for a in rec["argv"])
              and "--apply-trim" not in rec["argv"], str(rec["argv"]))
        check("padding preview output streams progress percent",
              "padding check:" in rec["output"]
              and "%" in rec["output"], rec["output"][:300])
        pad_run_id = rec["id"]

        # 3c. Review the preview in the browser: proposal, stills,
        # clip served from the run's own output directory.
        resp = client.get(f"/runs/{pad_run_id}/review")
        review = resp.get_data(as_text=True)
        check("review page shows proposal + stills + clip",
              resp.status_code == 200
              and "Padding preview review" in review
              and "preview-file/still_" in review
              and "preview_clip.mkv" in review
              and "proposal.md" in review,
              f"{resp.status_code} {review[:200]}")
        still_name = next(
            (root / "padpreview").glob("still_*.jpg")).name
        resp = client.get(
            f"/runs/{pad_run_id}/preview-file/{still_name}")
        check("preview still served as jpeg",
              resp.status_code == 200
              and resp.mimetype == "image/jpeg",
              f"{resp.status_code} {resp.mimetype}")
        check("non-allowlisted preview file is 404",
              client.get(f"/runs/{pad_run_id}/preview-file/"
                         "state.db").status_code == 404)
        check("unknown padding review is 404",
              client.get("/runs/run-99999/review").status_code == 404)
        resp = client.get(f"/runs/{pad_run_id}/review",
                          environ_base={"REMOTE_ADDR": "192.168.1.50"})
        check("LAN review is refused with 403",
              resp.status_code == 403, f"{resp.status_code}")
        check("runs page links to the review",
              f"/runs/{pad_run_id}/review"
              in client.get("/runs").get_data(as_text=True))

        # 3d. Manual cut-at + regenerate from the form; bad cut-at
        # is a 400 before any subprocess exists.
        resp = client.post("/api/run/padding-preview",
                           data={"input": str(video),
                                 "out_dir": str(root / "padpreview"),
                                 "cut_at": "0:00:07",
                                 "regenerate": "on"},
                           headers=json_hdr)
        rec = _wait_done(client, resp.get_json()["id"])
        check("manual cut-at + regenerate preview runs",
              rec["status"] == "done"
              and "--cut-at" in rec["argv"]
              and "0:00:07" in rec["argv"]
              and "--overwrite" in rec["argv"]
              and "--apply-trim" not in rec["argv"],
              str(rec["argv"]))
        before = len(client.get("/api/runs").get_json())
        resp = client.post("/api/run/padding-preview",
                           data={"input": str(video),
                                 "out_dir": str(root / "padpreview"),
                                 "cut_at": "--apply-trim"},
                           headers=json_hdr)
        check("flag-like cut-at is a 400, no run recorded",
              resp.status_code == 400
              and len(client.get("/api/runs").get_json()) == before,
              f"{resp.status_code}")

        # 3d2. A path pasted with its CLI quotes still works;
        # a browser form error returns to /runs with a banner,
        # not a raw JSON page.
        resp = client.post("/api/run/padding-preview",
                           data={"input": f'"{video}"',
                                 "out_dir": str(root / "padpreview"),
                                 "padding_min_seconds": "5"},
                           headers=json_hdr)
        rec = _wait_done(client, resp.get_json()["id"])
        check("quoted pasted path is accepted, quotes stripped",
              rec["status"] == "done"
              and str(video) in rec["argv"]
              and f'"{video}"' not in rec["argv"], str(rec["argv"]))
        resp = client.post("/api/run/padding-preview",
                           data={"input": str(root / "nope.mp4"),
                                 "out_dir": str(root / "padpreview")})
        check("browser form error redirects to /runs banner",
              resp.status_code == 303
              and resp.headers.get("Location", "").startswith(
                  "/runs?error="),
              f"{resp.status_code} {resp.headers.get('Location')}")
        banner = client.get(
            resp.headers["Location"]).get_data(as_text=True)
        runs_body = client.get("/runs").get_data(as_text=True)
        check("run history polls via HTMX, no page reload",
              'hx-get="/api/runs-html"' in runs_body
              and "location.reload" not in runs_body)
        frag = client.get("/api/runs-html").get_data(as_text=True)
        sig = frag.split('data-sig="')[1].split('"')[0]
        check("unchanged poll is a 204 no-swap",
              client.get(f"/api/runs-html?sig={sig}").status_code == 204
              and client.get("/api/runs-html?sig=stale").status_code == 200)
        resp = client.post("/api/run/duplicates",
                           data={"dir": str(root),
                                 "out_dir": str(root / "dupes")},
                           headers=json_hdr)
        rec = _wait_done(client, resp.get_json()["id"])
        check("duplicates run completes via dashboard",
              rec["status"] == "done"
              and (root / "dupes" / "duplicates_report.md").is_file(),
              str(rec.get("output", ""))[:200])
        check("error banner shows on the runs page",
              "Run not started" in banner and "not found" in banner)

        # 3e. Run output streams while the run is still running.
        from video_optimizer.dashboard import _RUNS, _start_run
        live = _start_run("probe", [sys.executable, "-c",
                                    ("import time; "
                                    "print('live-line', flush=True); "
                                    "time.sleep(2)")])
        deadline = time.time() + 5
        streamed = False
        while time.time() < deadline:
            snapshot = dict(_RUNS[live["id"]])
            if "live-line" in snapshot["output"] and (
                    snapshot["status"] == "running"):
                streamed = True
                break
            time.sleep(0.1)
        check("run output streams before the run finishes", streamed)
        _wait_done(client, live["id"])

        # 4. Convert dry-run starts (empty DB: nothing to do, exit 0).
        resp = client.post("/api/run/convert-dry-run",
                           data={"priority": "high"},
                           headers=json_hdr)
        check("convert dry-run POST starts (202)",
              resp.status_code == 202, f"{resp.status_code}")
        rec = _wait_done(client, resp.get_json()["id"])
        check("convert dry-run finishes done",
              rec["status"] == "done", str(rec)[:300])

        # 5. Bad input is a 400, no run recorded for it.
        before = len(client.get("/api/runs").get_json())
        resp = client.post("/api/run/scan",
                           data={"target": "file",
                                 "files": str(root / "nope.mp4"),
                                 "out_dir": str(root / "reports")},
                           headers=json_hdr)
        check("missing file is a 400", resp.status_code == 400,
              f"{resp.status_code}")
        resp = client.post("/api/run/scan",
                           data={"target": "dir", "dir": str(root),
                                 "out_dir": "--replace"},
                           headers=json_hdr)
        check("flag-like out_dir is a 400", resp.status_code == 400,
              f"{resp.status_code}")
        resp = client.post("/api/run/stills",
                           data={"mode": "single", "input": str(video),
                                 "out_dir": str(root / "stills"),
                                 "timing": "smart",
                                 "scene_threshold": "2"},
                           headers=json_hdr)
        check("bad scene threshold is a 400", resp.status_code == 400,
              f"{resp.status_code}")
        after = len(client.get("/api/runs").get_json())
        check("400s record no run", after == before, f"{before} -> {after}")

        # 6. Unknown run id is a 404.
        check("unknown run id is 404",
              client.get("/api/runs/run-99999").status_code == 404)

        # 7. A form POST (browser, no JSON Accept) redirects to /runs.
        resp = client.post("/api/run/scan",
                           data={"target": "file", "files": str(video),
                                 "out_dir": str(root / "reports2")})
        check("form POST redirects to run history",
              resp.status_code == 303
              and resp.headers.get("Location") == "/runs#run-history",
              f"{resp.status_code} {resp.headers.get('Location')}")

        # 8. Non-loopback remote address is refused, nothing started.
        before = len(client.get("/api/runs").get_json())
        resp = client.post("/api/run/scan",
                           data={"target": "dir", "dir": str(root),
                                 "out_dir": str(root / "reports")},
                           headers=json_hdr,
                           environ_base={"REMOTE_ADDR": "192.168.1.50"})
        check("LAN address is refused with 403",
              resp.status_code == 403, f"{resp.status_code}")
        after = len(client.get("/api/runs").get_json())
        check("LAN refusal starts no run", after == before)

    # 9. Demo mode: /runs says disabled, POST is 403.
    with tempfile.TemporaryDirectory() as td:
        demo_db = write_demo_db(Path(td) / "demo.db")
        demo_app = create_app(demo_db, demo=True)
        demo_app.testing = True
        dclient = demo_app.test_client()
        check("demo runs page says runs are disabled",
              "runs are disabled" in dclient.get("/runs").get_data(as_text=True))
        resp = dclient.post("/api/run/scan",
                            data={"target": "dir", "dir": "/tmp",
                                  "out_dir": "/tmp/x"},
                            headers={"Accept": "application/json"})
        check("demo scan POST is 403", resp.status_code == 403,
              f"{resp.status_code}")
        check("demo padding review is 403",
              dclient.get("/runs/run-1/review").status_code == 403)

    print(f"\n{len(failures)} failure(s)" if failures else "\nAll dashboard-run checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
