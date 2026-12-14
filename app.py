#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""پنل وب دانلود آهنگ های MusicHero — مدیریت و دانلود آهنگ های حساب.

اجرا:
    python app.py
سپس: http://127.0.0.1:5000
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request, send_from_directory

from musichero_downloader import (
    DEFAULT_TOKEN,
    OUTPUT_FOLDER_NAME,
    TOKEN_FILE_NAME,
    Config,
    MusicHeroClient,
    collect_tracks,
    download_track,
    is_already_downloaded,
    load_state,
    make_label,
    resolve_token,
    write_outputs,
)

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / OUTPUT_FOLDER_NAME
PANEL_STATE_FILE = BASE_DIR / "panel_state.json"
TOKEN_FILE = BASE_DIR / TOKEN_FILE_NAME

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["JSON_AS_ASCII"] = False

_state_lock = threading.Lock()
_jobs_lock = threading.Lock()
_jobs: dict[str, dict[str, Any]] = {}
_runner_lock = threading.Lock()

TOKEN_RE = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


# --------------------------------------------------------------------------- #
# ذخیره ساده 상태 پنل
# --------------------------------------------------------------------------- #
def load_panel_state() -> dict[str, Any]:
    try:
        data = json.loads(PANEL_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"schedule": {"enabled": False, "weekday": 0, "time": "03:00", "lastRun": ""}, "jobs": []}


def save_panel_state(data: dict[str, Any]) -> None:
    with _state_lock:
        PANEL_STATE_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )


# --------------------------------------------------------------------------- #
# توکن
# --------------------------------------------------------------------------- #
def token_source() -> str:
    if os.environ.get("MUSICHERO_TOKEN", "").strip():
        return "env"
    if TOKEN_FILE.exists() and TOKEN_FILE.read_text(encoding="utf-8").strip():
        return "file"
    return "code"


def mask_token(token: str) -> str:
    token = token or ""
    if len(token) < 24:
        return "••••••"
    return f"{token[:14]}…{token[-10:]}"


# --------------------------------------------------------------------------- #
# لاگ و job ها
# --------------------------------------------------------------------------- #
def job_log(job_id: str, level: str, message: str) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["logs"].append(
            {"time": datetime.now().strftime("%H:%M:%S"), "level": level, "message": message}
        )
        if len(job["logs"]) > 400:
            job["logs"] = job["logs"][-400:]


def job_update(job_id: str, **fields: Any) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.update(fields)


def archive_jobs() -> None:
    """آخرین job های تمام شده را ذخیره می کند تا بعد از ریستارت هم گزارش باقی بماند."""
    with _jobs_lock:
        finished = [job for job in _jobs.values() if job["status"] in {"done", "error"}]
        if not finished:
            return
        snapshot = sorted(finished, key=lambda j: j["started"], reverse=True)[:30]
    panel = load_panel_state()
    panel["jobs"] = snapshot
    save_panel_state(panel)


def get_client(token: str | None = None) -> MusicHeroClient:
    return MusicHeroClient(resolve_token(token), timeout=30, retries=2)


# --------------------------------------------------------------------------- #
# اجرای دانلود
# --------------------------------------------------------------------------- #
def run_download_job(job_id: str, keys: list[str], force: bool = False) -> None:
    cfg = Config(
        token=resolve_token(), output_dir=OUT_DIR, workers=4, min_size_bytes=100_000
    )
    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        job_log(job_id, "info", "دریافت لیست آهنگ ها از حساب…")
        with get_client() as client:
            records = list(client.iter_records(archive=False))
            records.extend(client.iter_records(archive=True))
        tracks = collect_tracks(records)
        by_key = {track.key: track for track in tracks}

        if not keys:
            selected = tracks
            job_log(job_id, "info", f"حالت گروهی: {len(selected)} آهنگ شناسایی شد.")
        else:
            selected = [by_key[key] for key in keys if key in by_key]
            job_log(job_id, "info", f"حالت تکی: {len(selected)} آهنگ انتخاب شد.")

        job_update(job_id, total=len(selected), status="running")

        state = load_state(OUT_DIR)
        pending: list[Any] = []
        skipped = expired = failed = done = 0

        for track in selected:
            if not force and is_already_downloaded(track, state, OUT_DIR, cfg.min_size_bytes):
                skipped += 1
                job_log(job_id, "skip", f"{track.file_name} — از قبل دانلود شده، رد شد.")
            elif not track.available:
                expired += 1
                job_log(job_id, "warn", f"{track.file_name} — لینک منقضی شده است.")
            else:
                pending.append(track)

        job_update(job_id, skipped=skipped, expired=expired)

        if pending:
            with ThreadPoolExecutor(max_workers=cfg.workers) as pool:
                futures = {pool.submit(download_track, t, OUT_DIR, cfg): t for t in pending}
                for future in as_completed(futures):
                    track = futures[future]
                    try:
                        updated, status = future.result()
                        state[track.key] = updated.state_entry()
                        done += 1
                        job_log(job_id, "ok", f"{track.file_name} — دانلود شد.")
                    except Exception as exc:  # noqa: BLE001
                        failed += 1
                        job_log(job_id, "error", f"{track.file_name} — {exc}")
                    job_update(job_id, done=done, failed=failed)

        write_outputs(state, OUT_DIR)
        job_update(
            job_id,
            status="error" if failed else "done",
            finished=datetime.now().isoformat(timespec="seconds"),
            done=done,
            skipped=skipped,
            expired=expired,
            failed=failed,
        )
        job_log(
            job_id,
            "ok" if not failed else "error",
            f"پایان: {done} دانلود شد | {skipped} ردشده | {expired} منقضی | {failed} ناموفق",
        )
    except Exception as exc:  # noqa: BLE001
        job_update(
            job_id,
            status="error",
            finished=datetime.now().isoformat(timespec="seconds"),
        )
        job_log(job_id, "error", f"خطای کلی: {exc}")
    finally:
        archive_jobs()


# --------------------------------------------------------------------------- #
# زمان بند هفتگی
# --------------------------------------------------------------------------- #
def weekly_loop() -> None:
    while True:
        try:
            panel = load_panel_state()
            schedule = panel.get("schedule") or {}
            if schedule.get("enabled"):
                now = datetime.now()
                current = f"{now.hour:02d}:{now.minute:02d}"
                today = now.strftime("%Y-%m-%d")
                if (
                    int(schedule.get("weekday", 0)) == now.weekday()
                    and str(schedule.get("time", "")) == current
                    and schedule.get("lastRun") != today
                ):
                    schedule["lastRun"] = today
                    panel["schedule"] = schedule
                    save_panel_state(panel)
                    job_id = new_job("weekly", "دانلود هفتگی خودکار")
                    threading.Thread(
                        target=run_download_job, args=(job_id, [], False), daemon=True
                    ).start()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(20)


def new_job(kind: str, title: str) -> str:
    job_id = uuid.uuid4().hex[:10]
    with _jobs_lock:
        _jobs[job_id] = {
            "id": job_id,
            "kind": kind,
            "title": title,
            "status": "queued",
            "total": 0,
            "done": 0,
            "skipped": 0,
            "expired": 0,
            "failed": 0,
            "started": datetime.now().isoformat(timespec="seconds"),
            "finished": None,
            "logs": [],
        }
    return job_id


# --------------------------------------------------------------------------- #
# Route ها
# --------------------------------------------------------------------------- #
@app.route("/")
def index() -> Any:
    return send_from_directory("templates", "index.html")


@app.route("/api/overview")
def overview() -> Any:
    state = load_state(OUT_DIR)
    files = [entry for entry in state.values() if (OUT_DIR / str(entry.get("file") or "")).exists()]
    size = sum(int(entry.get("sizeBytes") or 0) for entry in files)
    panel = load_panel_state()
    with _jobs_lock:
        live_jobs = list(_jobs.values())
    jobs = sorted(live_jobs or panel.get("jobs", []), key=lambda item: item["started"], reverse=True)[:12]
    return jsonify(
        {
            "token": {"set": bool(resolve_token().strip()), "source": token_source(), "masked": mask_token(resolve_token())},
            "library": {
                "downloaded": len(files),
                "sizeMB": round(size / (1024 * 1024), 1),
                "folder": str(OUT_DIR),
            },
            "schedule": panel.get("schedule", {}),
            "recentJobs": jobs,
        }
    )


@app.route("/api/songs")
def songs() -> Any:
    try:
        with get_client() as client:
            user = client.get_user_info()
            records = list(client.iter_records(archive=False))
            records.extend(client.iter_records(archive=True))
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400

    tracks = collect_tracks(records)
    state = load_state(OUT_DIR)
    library_bytes = sum(int(entry.get("sizeBytes") or 0) for entry in state.values())
    items: list[dict[str, Any]] = []
    for track in tracks:
        downloaded = is_already_downloaded(track, state, OUT_DIR, 100_000)
        entry = state.get(track.key) or {}
        local_file = OUT_DIR / str(entry.get("file") or "")
        items.append(
            {
                "id": track.key,
                "title": track.title or make_label(track.prompt),
                "recordId": track.record_id,
                "audioIndex": track.audio_index,
                "created": track.created,
                "duration": track.duration,
                "available": track.available,
                "downloaded": downloaded,
                "file": local_file.name if downloaded and local_file.exists() else track.file_name,
                "sizeMB": round((local_file.stat().st_size if downloaded and local_file.exists() else 0) / (1024 * 1024), 1),
            }
        )

    return jsonify(
        {
            "songs": items,
            "account": {
                "email": user.get("email"),
                "id": user.get("id"),
                "credits": user.get("totalCredits"),
                "remain": user.get("generateRemainCount"),
            },
            "library": {"sizeMB": round(library_bytes / (1024 * 1024), 1)},
            "summary": {
                "total": len(items),
                "downloaded": sum(1 for item in items if item["downloaded"]),
                "pending": sum(1 for item in items if not item["downloaded"] and item["available"]),
                "expired": sum(1 for item in items if not item["downloaded"] and not item["available"]),
            },
        }
    )


@app.route("/api/token", methods=["GET", "POST", "PUT", "DELETE"])
def token_api() -> Any:
    if request.method == "GET":
        return jsonify({"token": mask_token(resolve_token()), "source": token_source(), "set": bool(resolve_token().strip())})

    if request.method == "DELETE":
        try:
            TOKEN_FILE.unlink(missing_ok=True)
        except OSError as exc:
            return jsonify({"error": str(exc)}), 500
        return jsonify({"ok": True, "message": "توکن فایل حذف شد. توکن پیش فرض کد دوباره فعال است."})

    payload = request.get_json(silent=True) or {}
    token = str(payload.get("token") or "").strip()
    if not TOKEN_RE.match(token):
        return jsonify({"error": "فرمت توکن نامعتبر است. باید رشته JWT سه قسمتی باشد."}), 400
    TOKEN_FILE.write_text(token + "\n", encoding="utf-8")
    return jsonify({"ok": True, "token": mask_token(token), "source": "file"})


@app.route("/api/token/test", methods=["POST"])
def token_test() -> Any:
    try:
        with get_client() as client:
            user = client.get_user_info()
        return jsonify({"ok": True, "email": user.get("email"), "id": user.get("id")})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/download", methods=["POST"])
def download_api() -> Any:
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids") or []
    force = bool(payload.get("force", False))
    if not isinstance(ids, list):
        return jsonify({"error": "ids باید لیست باشد."}), 400

    title = "دانلود گروهی" if not ids else f"دانلود تکی ({len(ids)})"
    job_id = new_job("all" if not ids else "single", title)
    threading.Thread(target=run_download_job, args=(job_id, ids, force), daemon=True).start()
    return jsonify({"jobId": job_id})


@app.route("/api/jobs")
def jobs_api() -> Any:
    with _jobs_lock:
        items = sorted(_jobs.values(), key=lambda item: item["started"], reverse=True)[:30]
    return jsonify({"jobs": items})


@app.route("/api/jobs/<job_id>")
def job_api(job_id: str) -> Any:
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None:
        return jsonify({"error": " job یافت نشد."}), 404
    return jsonify({"job": job})


@app.route("/api/schedule", methods=["GET", "POST"])
def schedule_api() -> Any:
    panel = load_panel_state()
    if request.method == "GET":
        return jsonify({"schedule": panel.get("schedule", {})})
    payload = request.get_json(silent=True) or {}
    weekday = int(payload.get("weekday", 0))
    time_value = str(payload.get("time", "03:00"))
    if not 0 <= weekday <= 6 or not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", time_value):
        return jsonify({"error": "روز یا زمان نامعتبر است."}), 400
    schedule = {
        "enabled": bool(payload.get("enabled", False)),
        "weekday": weekday,
        "time": time_value,
        "lastRun": (panel.get("schedule") or {}).get("lastRun", ""),
    }
    panel["schedule"] = schedule
    save_panel_state(panel)
    return jsonify({"ok": True, "schedule": schedule})


@app.route("/api/reports")
def reports_api() -> Any:
    state = load_state(OUT_DIR)
    files = list(state.values())
    by_record: dict[str, int] = {}
    for entry in files:
        key = str(entry.get("recordId"))
        by_record[key] = by_record.get(key, 0) + 1
    with _jobs_lock:
        jobs = list(_jobs.values())
    if not jobs:
        jobs = load_panel_state().get("jobs", [])
    total_mb = sum(int(entry.get("sizeBytes") or 0) for entry in files) / (1024 * 1024)
    return jsonify(
        {
            "library": {
                "files": len(files),
                "sizeMB": round(total_mb, 1),
                "groups": len(by_record),
                "latest": sorted(
                    (entry.get("created") or "" for entry in files), reverse=True
                )[:5],
            },
            "jobs": {
                "total": len(jobs),
                "success": sum(1 for job in jobs if job["status"] == "done"),
                "failed": sum(1 for job in jobs if job["status"] == "error"),
                "downloaded": sum(int(job.get("done") or 0) for job in jobs),
                "skipped": sum(int(job.get("skipped") or 0) for job in jobs),
            },
        }
    )


if __name__ == "__main__":
    if not OUT_DIR.exists():
        OUT_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=weekly_loop, daemon=True).start()
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
