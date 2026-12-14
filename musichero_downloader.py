#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""دانلود آهنگ های حساب MusicHero.ai به صورت ایمن، موازی و بدون تکرار.

ویژگی اصلی: هر آهنگ با شناسه پایدار (recordId + audioId) در فایل
download_state.json ثبت می شود. در اجرای بعدی اسکریپت فقط آهنگ های جدید
را دانلود می کند و حتی اگر لینک موقت آهنگ قدیمی منقضی شده باشد، فایلی
که از قبل روی دیسک هست دوباره دانلود نخواهد شد.

نحوه عوض کردن توکن (ساده ترین):
    فایل token.txt کنار اسکریپت را باز کن، محتوای آن را با توکن جدید جایگزین کن.
    بقیه کارها خودکار است؛ نیازی به ویرایش کد نیست.

نحوه استفاده:
    python musichero_downloader.py
    python musichero_downloader.py --dry-run
    python musichero_downloader.py --token "..." --workers 6 --overwrite

وابستگی:
    pip install -r requirements.txt

نکته امنیتی: هیچ توکنی داخل کد ذخیره نشده است. توکن را از طریق token.txt،
متغیر MUSICHERO_TOKEN یا گزینه --token وارد کنید. فایل token.txt نباید
وارد مخزن Git شود (در .gitignore قرار دارد).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

LOG = logging.getLogger("musichero")

# --------------------------------------------------------------------------- #
# ثوابت
# --------------------------------------------------------------------------- #
API_BASE = "https://api.musichero.ai"
ENDPOINT_USER_INFO = "/api/auth/user-info"
ENDPOINT_RECENT = "/api/v1/suno/cursorRecordList"
ENDPOINT_ARCHIVE = "/api/v1/suno/cursorColdRecordList"

DEFAULT_TOKEN = ""  # هیچ توکنی در کد ذخیره نمیشود؛ از token.txt / env / --token استفاده کن
DEFAULT_UNIQUE_ID = "ea66342f196f44a281a9eaf31e85fc22"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

OUTPUT_FOLDER_NAME = "آهنگ های دانلود شده"
MANIFEST_FILE_NAME = "manifest.json"
INDEX_FILE_NAME = "فهرست آهنگ ها.txt"
STATE_FILE_NAME = "download_state.json"
TOKEN_FILE_NAME = "token.txt"  # ساده ترین راه عوض کردن توکن: فقط این فایل را ویرایش کن

INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
AUDIO_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)
WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


# --------------------------------------------------------------------------- #
# مدل ها و خطاها
# --------------------------------------------------------------------------- #
class MusicHeroError(RuntimeError):
    """خطای عمومی در ارتباط با API."""


class AuthenticationError(MusicHeroError):
    """توکن نامعتبر یا منقضی شده است."""


class DownloadError(MusicHeroError):
    """دانلود یک فایل شکست خورده است."""


@dataclass(frozen=True, slots=True)
class Config:
    token: str
    output_dir: Path
    include_archive: bool = True
    overwrite: bool = False
    workers: int = 4
    timeout: float = 60.0
    retries: int = 3
    min_size_bytes: int = 100_000
    chunk_size: int = 1 << 20  # 1 MiB
    dry_run: bool = False


@dataclass(frozen=True, slots=True)
class Track:
    key: str
    file_name: str
    record_id: Any
    audio_index: int
    title: str
    created: str
    duration: float | None
    source_url: str
    prompt: str
    size_bytes: int = 0
    available: bool = True

    def state_entry(self) -> dict[str, Any]:
        return {
            "file": self.file_name,
            "recordId": self.record_id,
            "audioIndex": self.audio_index,
            "title": self.title,
            "created": self.created,
            "duration": self.duration,
            "sizeBytes": self.size_bytes,
            "sourceUrl": self.source_url,
            "prompt": self.prompt,
            "downloadedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }


# --------------------------------------------------------------------------- #
# کلاینت API
# --------------------------------------------------------------------------- #
class MusicHeroClient:
    """کلاینت کوچک و ایمن برای endpoint های مورد نیاز musichero.ai."""

    def __init__(
        self,
        token: str,
        *,
        timeout: float = 60.0,
        retries: int = 3,
        unique_id: str = DEFAULT_UNIQUE_ID,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        token = (token or "").strip()
        if not token:
            raise AuthenticationError("توکن خالی است. --token یا MUSICHERO_TOKEN را تنظیم کنید.")
        self._timeout = timeout
        self.session = requests.Session()

        retry = Retry(
            total=retries,
            connect=retries,
            read=retries,
            backoff_factor=0.7,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD"}),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        self.session.mount("https://", adapter)
        self.session.headers.update(
            {
                "Authorization": token,
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://musichero.ai",
                "Referer": "https://musichero.ai/",
                "Uniqueid": unique_id,
                "User-Agent": user_agent,
            }
        )

    def __enter__(self) -> MusicHeroClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.session.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = self.session.get(
                f"{API_BASE}{path}", params=params or None, timeout=self._timeout
            )
        except requests.RequestException as exc:
            raise MusicHeroError(f"خطای شبکه هنگام درخواست {path}: {exc}") from exc

        if response.status_code == 401:
            raise AuthenticationError("توکن نامعتبر یا منقضی شده است (HTTP 401).")
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            raise MusicHeroError(f"HTTP {response.status_code} از {path}") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise MusicHeroError(f"پاسخ JSON نامعتبر از {path}") from exc

        code = payload.get("code")
        if code == 401:
            raise AuthenticationError("توکن نامعتبر یا منقضی شده است (code=401).")
        if code != 200:
            raise MusicHeroError(f"{path}: ({code}) {payload.get('msg', 'خطای نامشخص')}")

        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def get_user_info(self) -> dict[str, Any]:
        return self._get(ENDPOINT_USER_INFO)

    def iter_records(self, *, archive: bool = False) -> Iterator[dict[str, Any]]:
        """همه رکوردها را با پیمایش cursor و حذف موارد تکراری برمی گرداند."""
        path = ENDPOINT_ARCHIVE if archive else ENDPOINT_RECENT
        cursor: Any = None
        seen: set[tuple[Any, Any]] = set()

        while True:
            params = {"cursor": cursor} if cursor not in (None, "") else None
            data = self._get(path, params=params)
            records = data.get("records") or []
            if not records:
                return

            for record in records:
                if not isinstance(record, dict):
                    continue
                key = (record.get("id"), record.get("taskId"))
                if key in seen:
                    continue
                seen.add(key)
                yield record

            if not data.get("hasMore"):
                return
            next_cursor = data.get("nextCursor")
            if not next_cursor or next_cursor == cursor:
                return
            cursor = next_cursor


# --------------------------------------------------------------------------- #
# استخراج و نام گذاری
# --------------------------------------------------------------------------- #
def make_label(text: str, max_len: int = 55) -> str:
    """متن دلخواه را به نام فایل فارسی و امن برای ویندوز تبدیل می کند."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return "track"

    label = next((line for line in lines if not line.startswith("[")), lines[0])
    label = re.sub(r"^#+\s*", "", label)
    label = INVALID_FILENAME_CHARS.sub("", label)
    label = re.sub(r"\s+", " ", label).strip(" .")

    if not label or label.upper() in WINDOWS_RESERVED_NAMES:
        label = "track"
    return label[:max_len].rstrip(" .") or "track"


def extract_audio_id(url: str) -> str:
    match = AUDIO_UUID_RE.search(url or "")
    return match.group(0).lower() if match else ""


def collect_tracks(records: Iterable[dict[str, Any]]) -> list[Track]:
    """رکوردهای API را به لیست Track تبدیل می کند.

    آهنگ هایی که لینک موقتشان منقضی شده هم وارد لیست می شوند تا اسکریپت
    با نگاه کردن به فایل وضعیت، متوجه شود که قبلاً دانلود شده اند.
    """
    tracks: list[Track] = []

    for record in records:
        if record.get("state") != "success":
            continue

        param_data = record.get("paramData") or {}
        fallback_prompt = param_data.get("prompt") or record.get("prompt") or ""
        record_title = param_data.get("title") or ""
        items = (record.get("sunoData") or {}).get("sunoData") or []

        for index, item in enumerate(items):
            if not isinstance(item, dict) or item.get("deleteFlag"):
                continue

            url = item.get("audioUrl") or ""
            audio_id = str(item.get("id") or "").strip() or extract_audio_id(url) or f"idx{index}"
            title = (item.get("title") or "").strip()
            if title.lower() in {"", "cls"}:
                title = record_title
            prompt = item.get("prompt") or fallback_prompt
            label = make_label(title or prompt)
            file_name = f"{record.get('id')}_{index + 1:02d}_{label}.mp3"

            tracks.append(
                Track(
                    key=f"{record.get('id')}:{audio_id}",
                    file_name=file_name,
                    record_id=record.get("id"),
                    audio_index=index,
                    title=title or record_title,
                    created=record.get("createTime") or "",
                    duration=item.get("duration"),
                    source_url=url,
                    prompt=prompt,
                    available=bool(url),
                )
            )

    return tracks


# --------------------------------------------------------------------------- #
# فایل وضعیت (جلوگیری از دانلود تکراری)
# --------------------------------------------------------------------------- #
def _repair_state_files(state: dict[str, dict[str, Any]], out_dir: Path) -> None:
    """اگر نام فایلی در وضعیت اشتباه باشد، آن را با فایل واقعی موجود جایگزین می کند."""
    used: dict[str, int] = {}
    for entry in state.values():
        record_id = str(entry.get("recordId") or "")
        path = out_dir / str(entry.get("file") or "")
        if path.exists() or not record_id:
            continue
        slot = used.get(record_id, 0)
        used[record_id] = slot + 1
        candidates = sorted(
            item.name
            for item in out_dir.glob("*.mp3")
            if f"_{record_id}_" in item.name or item.name.startswith(f"{record_id}_")
        )
        if slot < len(candidates):
            LOG.info("مسیر وضعیت اصلاح شد: %s -> %s", entry.get("file"), candidates[slot])
            entry["file"] = candidates[slot]
            entry["sizeBytes"] = (out_dir / candidates[slot]).stat().st_size


def load_state(out_dir: Path) -> dict[str, dict[str, Any]]:
    """وضعیت دانلود را بارگذاری می کند و در صورت نبود، از manifest قدیمی می سازد."""
    state_path = out_dir / STATE_FILE_NAME
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _repair_state_files(data, out_dir)
                return data
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("فایل وضعیت نامعتبر است (%s)، بازسازی می شود.", exc)

    state: dict[str, dict[str, Any]] = {}
    manifest_path = out_dir / MANIFEST_FILE_NAME
    if manifest_path.exists():
        try:
            entries = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            entries = []
        for entry in entries if isinstance(entries, list) else []:
            url = entry.get("sourceUrl") or ""
            audio_id = extract_audio_id(url)
            if not audio_id:
                continue
            key = f"{entry.get('recordId')}:{audio_id}"
            file_path = out_dir / str(entry.get("file") or "")
            size = file_path.stat().st_size if file_path.exists() else 0
            state[key] = {
                "file": file_path.name,
                "recordId": entry.get("recordId"),
                "audioIndex": 0,
                "title": entry.get("title", ""),
                "created": entry.get("created", ""),
                "duration": entry.get("duration"),
                "sizeBytes": size,
                "sourceUrl": url,
                "prompt": entry.get("prompt", ""),
                "downloadedAt": "migrated-from-manifest",
            }
        if state:
            LOG.info("%d آهنگ موجود از manifest قدیمی به فایل وضعیت منتقل شد.", len(state))
    return state


def _state_file_ok(entry: dict[str, Any], out_dir: Path, min_size: int) -> bool:
    path = out_dir / str(entry.get("file") or "")
    return path.exists() and path.stat().st_size >= min_size


def find_state_key(
    track: Track, state: dict[str, dict[str, Any]], out_dir: Path, min_size: int
) -> str | None:
    """وضعیت آهنگ را پیدا می کند.

    ابتدا با شناسه دقیق (recordId:audioId) و سپس با recordId به تنهایی؛
    دلیل دوم این است که وقتی لینک آهنگی منقضی می شود، audioId در API خالی
    می شود ولی فایل قبلاً روی دیسک ذخیره شده است.
    """
    entry = state.get(track.key)
    if entry and _state_file_ok(entry, out_dir, min_size):
        return track.key
    for key, candidate in state.items():
        if str(candidate.get("recordId")) == str(track.record_id) and _state_file_ok(candidate, out_dir, min_size):
            return key
    return None


def is_already_downloaded(track: Track, state: dict[str, dict[str, Any]], out_dir: Path, min_size: int) -> bool:
    return find_state_key(track, state, out_dir, min_size) is not None


# --------------------------------------------------------------------------- #
# دانلود
# --------------------------------------------------------------------------- #
_thread_local = threading.local()


def _audio_session() -> requests.Session:
    """Session مخصوص هر thread (requests.Session کاملاً thread-safe نیست)."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": DEFAULT_USER_AGENT, "Accept": "audio/mpeg,*/*"})
        _thread_local.session = session
    return session


def download_track(track: Track, out_dir: Path, cfg: Config) -> tuple[Track, str]:
    """یک آهنگ را دانلود می کند. خروجی: (Track به روز شده, وضعیت)."""
    if not track.available:
        raise DownloadError("لینک موقت منقضی شده است؛ آهنگ از قبل دانلود نشده است.")

    target = out_dir / track.file_name
    if target.exists() and target.stat().st_size >= cfg.min_size_bytes and not cfg.overwrite:
        return replace(track, size_bytes=target.stat().st_size), "exists"

    if cfg.dry_run:
        return track, "dry-run"

    partial = target.with_name(target.name + ".part")
    try:
        with _audio_session().get(track.source_url, stream=True, timeout=(10, cfg.timeout)) as response:
            if response.status_code == 404:
                raise DownloadError("لینک فایل منقضی شده است (404)")
            response.raise_for_status()
            with partial.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=cfg.chunk_size):
                    if chunk:
                        handle.write(chunk)

        size = partial.stat().st_size
        if size < cfg.min_size_bytes:
            raise DownloadError(f"فایل ناقص است ({size:,} بایت)")
        partial.replace(target)
        return replace(track, size_bytes=size), "downloaded"
    except requests.RequestException as exc:
        partial.unlink(missing_ok=True)
        raise DownloadError(f"خطای شبکه: {exc}") from exc
    except Exception:
        partial.unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------- #
# خروجی ها
# --------------------------------------------------------------------------- #
def write_outputs(state: dict[str, dict[str, Any]], out_dir: Path, *, dry_run: bool = False) -> None:
    if dry_run:
        return

    state_path = out_dir / STATE_FILE_NAME
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )

    entries = sorted(state.values(), key=lambda item: str(item.get("file", "")))
    manifest_path = out_dir / MANIFEST_FILE_NAME
    manifest_path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    total_bytes = sum(int(entry.get("sizeBytes") or 0) for entry in entries)
    lines = [f"تعداد آهنگ: {len(entries)}", f"حجم کل: {total_bytes / (1024 * 1024):.1f} MB", ""]
    for entry in entries:
        prompt = entry.get("prompt") or ""
        first_line = next((line.strip() for line in prompt.splitlines() if line.strip()), "")
        lines.append(
            f"{entry.get('file', '')}  |  {entry.get('created', '')}  |  {first_line}"
        )
    (out_dir / INDEX_FILE_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def resolve_token(cli_token: str | None = None) -> str:
    """انتخاب توکن: --token > MUSICHERO_TOKEN > token.txt > توکن پیش فرض."""
    if cli_token and cli_token.strip():
        return cli_token.strip()
    env_token = os.environ.get("MUSICHERO_TOKEN", "").strip()
    if env_token:
        return env_token
    token_file = Path(__file__).resolve().parent / TOKEN_FILE_NAME
    if token_file.exists():
        file_token = token_file.read_text(encoding="utf-8").strip()
        if file_token:
            return file_token
    return DEFAULT_TOKEN


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="دانلود آهنگ های حساب MusicHero.ai بدون تکرار",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "مثال:\n"
            "  python musichero_downloader.py\n"
            "  python musichero_downloader.py --dry-run\n"
            '  python musichero_downloader.py --token "..." -o ./songs --workers 6\n'
        ),
    )
    parser.add_argument(
        "--token",
        default=None,
        help="توکن دسترسی (پیش فرض: MUSICHERO_TOKEN سپس فایل token.txt)",
    )
    parser.add_argument(
        "-o", "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent / OUTPUT_FOLDER_NAME,
        help="پوشه مقصد",
    )
    parser.add_argument("--no-archive", action="store_true", help="آرشیو قدیمی بارگیری نشود")
    parser.add_argument("--overwrite", action="store_true", help="فایل های موجود دوباره دانلود شوند")
    parser.add_argument("--workers", type=int, default=4, help="تعداد دانلود همزمان (1 تا 16)")
    parser.add_argument("--timeout", type=float, default=60.0, help="زمان انتظار هر درخواست (ثانیه)")
    parser.add_argument("--retries", type=int, default=3, help="تعداد تلاش مجدد")
    parser.add_argument("--min-size", type=int, default=100_000, help="حداقل حجم معتبر فایل (بایت)")
    parser.add_argument("--dry-run", action="store_true", help="فقط لیست آهنگ ها را نشان دهد")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="سطح لاگ",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )

    cfg = Config(
        token=resolve_token(args.token),
        output_dir=args.output_dir.resolve(),
        include_archive=not args.no_archive,
        overwrite=args.overwrite,
        workers=max(1, min(args.workers, 16)),
        timeout=args.timeout,
        retries=args.retries,
        min_size_bytes=args.min_size,
        dry_run=args.dry_run,
    )

    try:
        with MusicHeroClient(cfg.token, timeout=cfg.timeout, retries=cfg.retries) as client:
            user = client.get_user_info()
            LOG.info("لاگین شد: %s (id=%s)", user.get("email") or "-", user.get("id") or "-")
            records = list(client.iter_records(archive=False))
            if cfg.include_archive:
                records.extend(client.iter_records(archive=True))
    except AuthenticationError as exc:
        LOG.error("احراز هویت ناموفق: %s", exc)
        return 2
    except MusicHeroError as exc:
        LOG.error("دریافت لیست آهنگ ها ناموفق: %s", exc)
        return 1

    tracks = collect_tracks(records)
    LOG.info("تعداد آهنگ های یافت شده در حساب: %d", len(tracks))
    if not tracks:
        LOG.warning("هیچ آهنگی پیدا نشد.")
        return 0

    if not cfg.dry_run:
        cfg.output_dir.mkdir(parents=True, exist_ok=True)

    state = load_state(cfg.output_dir)
    pending: list[Track] = []
    skipped = expired = 0

    for track in tracks:
        if is_already_downloaded(track, state, cfg.output_dir, cfg.min_size_bytes) and not cfg.overwrite:
            skipped += 1
            LOG.info("[skip] %s", track.file_name)
            continue
        if not track.available and not cfg.dry_run:
            expired += 1
            LOG.warning("[expired] %s — لینک منقضی و فایل محلی موجود نیست", track.file_name)
            continue
        pending.append(track)

    downloaded: list[Track] = []
    failed = 0
    if pending:
        with ThreadPoolExecutor(max_workers=cfg.workers) as pool:
            futures = {pool.submit(download_track, t, cfg.output_dir, cfg): t for t in pending}
            for future in as_completed(futures):
                track = futures[future]
                try:
                    updated, status = future.result()
                except DownloadError as exc:
                    failed += 1
                    LOG.error("[fail] %s: %s", track.file_name, exc)
                    continue
                downloaded.append(updated)
                state[track.key] = updated.state_entry()
                LOG.info("[%s] %s", status, track.file_name)

    write_outputs(state, cfg.output_dir, dry_run=cfg.dry_run)

    total_mb = sum(int(entry.get("sizeBytes") or 0) for entry in state.values()) / (1024 * 1024)
    LOG.info(
        "تمام شد: %d دانلود شد | %d ردشده (موجود) | %d منقضی | %d ناموفق | %.1f MB | پوشه: %s",
        len(downloaded), skipped, expired, failed, total_mb, cfg.output_dir,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
