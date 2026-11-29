"""Watch a folder and upload stable files through an authenticated FT browser session.

First run:
    pip install -r requirements.txt
    python -m playwright install chromium
    python ft_auto_uploader.py --watch-dir "C:\\FT-Inbox"

The browser profile is kept under LOCALAPPDATA.  Login and CAPTCHA entry remain
manual; no username or password is stored by this program.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
from contextlib import contextmanager, nullcontext
from io import BytesIO
from pathlib import Path, PureWindowsPath

from ft_browser import app_data_dir, launch_persistent_session


BASE_URL = "https://ft.nioc.ir/"
FILE_MANAGER_URL = (
    BASE_URL + "filemanager/app/files/00000000-0000-0000-0000-000000000000"
)
QUARANTINE_URL = BASE_URL + "sarp-api/api/Scan/GetAllQuarantinedFilesList"
QUEUE_URL = BASE_URL + "sarp-api/api/Scan/QueueForUploadFileFromQuarantineToSaman"
UPLOAD_RESPONSE_SUFFIX = "/sarp-api/api/Scan/UploadFile"
INTRANET_UPLOAD_RESPONSE_SUFFIX = "/filemanager-api/api/v1/File/AddCustomFile"
TEMP_SUFFIXES = {".crdownload", ".part", ".tmp"}
NETWORK_DEBUG_NAME = "last-upload-network.console.txt"


class UnsupportedUploadError(RuntimeError):
    """FT explicitly rejected this file's extension before upload."""

TRANSFER_PREFIXES = {
    "thinclient": "__FT_TC__",
    "intranet": "__FT_IN__",
}
CMF_TRANSFER_PREFIXES = {
    "thinclient": "__FT_TC_CMF__",
    "intranet": "__FT_IN_CMF__",
}
ZIP_TRANSFER_PREFIXES = {
    "thinclient": "__FT_TC_ZIP__",
    "intranet": "__FT_IN_ZIP__",
}
ZIP_TRANSFER_SUFFIXES = {".req", ".rsp", ".json", ".har", ".exe"}
RESERVED_TRANSFER_PREFIXES = (
    *TRANSFER_PREFIXES.values(),
    *CMF_TRANSFER_PREFIXES.values(),
    *ZIP_TRANSFER_PREFIXES.values(),
)


def validate_environment(environment: str) -> str:
    if environment not in TRANSFER_PREFIXES:
        raise ValueError("محیط اجرا باید صریحاً «تین‌کلاینت» یا «اینترانت» باشد.")
    return environment


def opposite_environment(environment: str) -> str:
    validate_environment(environment)
    return "intranet" if environment == "thinclient" else "thinclient"


def tagged_transfer_name(name: str, environment: str) -> str:
    validate_environment(environment)
    if Path(name).name != name or not name:
        raise ValueError("نام فایل برای انتقال معتبر نیست.")
    if name.startswith(RESERVED_TRANSFER_PREFIXES):
        raise ValueError("نام فایل از نشان رزروشده انتقال استفاده می‌کند.")
    if Path(name).suffix.lower() == ".cmf":
        return CMF_TRANSFER_PREFIXES[environment] + str(Path(name).with_suffix(".txt"))
    if Path(name).suffix.lower() in ZIP_TRANSFER_SUFFIXES:
        return ZIP_TRANSFER_PREFIXES[environment] + name + ".zip"
    return TRANSFER_PREFIXES[environment] + name


def parse_transfer_name(name: str) -> tuple[str, str] | None:
    if Path(name).name != name:
        return None
    transfer_types = (
        (TRANSFER_PREFIXES, ""),
        (CMF_TRANSFER_PREFIXES, ".txt"),
        (ZIP_TRANSFER_PREFIXES, ".zip"),
    )
    for prefixes, wrapper in transfer_types:
        for environment, prefix in prefixes.items():
            if not name.startswith(prefix):
                continue
            original = name[len(prefix) :]
            if wrapper:
                if len(original) <= len(wrapper) or not original.endswith(wrapper):
                    return None
                original = original[:-len(wrapper)]
                if wrapper == ".txt":
                    original += ".cmf"
                elif Path(original).suffix.lower() not in ZIP_TRANSFER_SUFFIXES:
                    return None
            if (
                not original
                or original in {".", ".."}
                or Path(original).name != original
                or any(character in original for character in '/\\:<>"|?*\x00')
                or (wrapper == ".zip" and PureWindowsPath(original).is_reserved())
                or original.startswith(RESERVED_TRANSFER_PREFIXES)
            ):
                return None
            return environment, original
    return None


def unwrap_transfer_content(remote_name: str, original_name: str, content: bytes) -> bytes:
    if not remote_name.startswith(tuple(ZIP_TRANSFER_PREFIXES.values())):
        return content
    with zipfile.ZipFile(BytesIO(content)) as archive:
        entries = archive.infolist()
        if len(entries) != 1:
            raise ValueError("بسته انتقال باید دقیقاً یک فایل داشته باشد.")
        entry = entries[0]
        if (
            entry.orig_filename != original_name
            or entry.compress_type != zipfile.ZIP_STORED
            or entry.file_size != entry.compress_size
            or entry.file_size > len(content)
            or ((entry.external_attr >> 16) & 0o170000) not in {0, 0o100000}
        ):
            raise ValueError("محتوای بسته انتقال معتبر نیست.")
        return archive.read(entry)


@contextmanager
def staged_transfer_path(path: Path, environment: str):
    path = Path(path)
    tagged_name = tagged_transfer_name(path.name, environment)
    staging_dir = Path(tempfile.mkdtemp(prefix=".ft-transfer-", dir=path.parent))
    staged = staging_dir / tagged_name
    try:
        if path.suffix.lower() in ZIP_TRANSFER_SUFFIXES:
            with zipfile.ZipFile(staged, "w") as archive:
                archive.write(path, arcname=path.name)
        else:
            try:
                os.link(path, staged)
            except OSError:
                shutil.copy2(path, staged)
        yield staged
    finally:
        staged.unlink(missing_ok=True)
        try:
            staging_dir.rmdir()
        except OSError:
            pass


def _network_debug_path() -> Path:
    return app_data_dir() / NETWORK_DEBUG_NAME


def _write_network_debug(text: str, *, reset: bool = False) -> None:
    """Best-effort diagnostic output; it must never affect an upload."""
    try:
        path = _network_debug_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w" if reset else "a", encoding="utf-8", newline="\n") as stream:
            stream.write(text.rstrip() + "\n\n")
    except OSError as error:
        print(f"هشدار: فایل دستورات شبکه نوشته نشد: {error}")


def _response_logging_lines() -> list[str]:
    return [
        "  const responseText = await response.text();",
        "  console.log('HTTP status:', response.status);",
        "  console.log('Response body:', responseText);",
    ]


def _build_upload_console_script(url: str, field_name: str = "file") -> str:
    """Build a replayable upload without persisting cookies or file bytes."""
    selector = "#main-page-blank > input"
    return "\n".join(
        [
            "// Upload: run while signed in to ft.nioc.ir.",
            "(async () => {",
            f"  const existingInput = document.querySelector({json.dumps(selector)});",
            "  let file = existingInput?.files?.[0];",
            "  if (!file) {",
            "    file = await new Promise((resolve, reject) => {",
            "      const picker = document.createElement('input');",
            "      picker.type = 'file';",
            "      picker.onchange = () => picker.files?.[0] ? resolve(picker.files[0]) : reject(new Error('No file selected'));",
            "      picker.click();",
            "    });",
            "  }",
            "  const body = new FormData();",
            f"  body.append({json.dumps(field_name)}, file, file.name);",
            f"  const response = await fetch({json.dumps(url)}, {{",
            "    method: 'POST',",
            "    credentials: 'include',",
            "    headers: {'accept': 'application/json, text/plain, */*'},",
            "    body,",
            "  });",
            *_response_logging_lines(),
            "})().catch((error) => console.error('Request failed:', error));",
        ]
    )


def _build_api_console_script(
    title: str, url: str, method: str, payload: dict | None = None
) -> str:
    headers = "{'accept': 'application/json, text/plain, */*'"
    headers += ", 'content-type': 'application/json'}" if payload is not None else "}"
    lines = [
        f"// {title}: run while signed in to ft.nioc.ir.",
        "(async () => {",
        f"  const response = await fetch({json.dumps(url)}, {{",
        f"    method: {json.dumps(method)},",
        "    credentials: 'include',",
        f"    headers: {headers},",
    ]
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        lines.append(f"    body: JSON.stringify({body}),")
    lines.extend(
        [
            "  });",
            *_response_logging_lines(),
            "})().catch((error) => console.error('Request failed:', error));",
        ]
    )
    return "\n".join(lines)


def _multipart_file_field(request) -> str:
    try:
        body = request.post_data_buffer or b""
        match = re.search(
            br'content-disposition:\s*form-data;\s*name="([^"]+)";\s*filename=',
            body,
            re.IGNORECASE,
        )
        if match:
            return match.group(1).decode("utf-8", errors="replace")
    except Exception:
        pass
    return "file"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Upload files placed in a watched folder.")
    parser.add_argument("--watch-dir", required=True, type=Path)
    parser.add_argument(
        "--environment",
        required=True,
        choices=tuple(TRANSFER_PREFIXES),
        help="Origin environment used for strict cross-environment transfer rules.",
    )
    parser.add_argument("--stable-seconds", type=float, default=5.0)
    parser.add_argument("--poll-seconds", type=float, default=3.0)
    parser.add_argument("--scan-timeout-minutes", type=float, default=30.0)
    parser.add_argument("--login-timeout-minutes", type=float, default=15.0)
    parser.add_argument(
        "--max-files-per-run",
        type=int,
        default=0,
        help="Maximum files per cycle; 0 means unlimited.",
    )
    parser.add_argument(
        "--max-file-size-mb",
        type=float,
        default=0.0,
        help="Maximum size of each file in MiB; 0 means unlimited.",
    )
    parser.add_argument(
        "--run-once",
        action="store_true",
        help="Process one stable-file cycle and exit.",
    )
    return parser.parse_args()


def list_candidate_files(folder: Path) -> list[Path]:
    return [
        path
        for path in sorted(Path(folder).iterdir())
        if path.is_file() and path.suffix.lower() not in TEMP_SUFFIXES
    ]


def find_ready_files(
    folder: Path,
    observations: dict[Path, tuple[int, int, float]],
    stable_seconds: float,
    now: float | None = None,
) -> list[Path]:
    """Return files whose size and modification time stayed unchanged long enough."""
    now = time.monotonic() if now is None else now
    current_paths = set()
    ready = []

    for path in list_candidate_files(folder):
        current_paths.add(path)
        stat = path.stat()
        previous = observations.get(path)
        signature = (stat.st_size, stat.st_mtime_ns)

        if previous and previous[:2] == signature:
            if now - previous[2] >= stable_seconds:
                ready.append(path)
        else:
            observations[path] = (*signature, now)

    for missing in set(observations) - current_paths:
        observations.pop(missing, None)
    return ready


def select_files_for_run(
    paths: list[Path], max_files: int = 0, max_size_bytes: int = 0
) -> tuple[list[Path], list[Path]]:
    """Apply optional count and size limits while preserving path order."""
    if max_files < 0 or max_size_bytes < 0:
        raise ValueError("محدودیت تعداد و حجم نباید منفی باشد.")
    oversized = [path for path in paths if max_size_bytes and path.stat().st_size > max_size_bytes]
    accepted = [path for path in paths if path not in oversized]
    if max_files:
        accepted = accepted[:max_files]
    return accepted, oversized


def _report(emit, level: str, message: str) -> None:
    if emit is None:
        print(message)
    else:
        emit(level, message)


def fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def open_state(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS uploads (
            fingerprint TEXT PRIMARY KEY,
            source_path TEXT NOT NULL,
            scan_file_id TEXT,
            status TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS downloads (
            remote_id TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL UNIQUE,
            destination_path TEXT NOT NULL,
            origin_environment TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS hidden_upload_history (fingerprint TEXT PRIMARY KEY)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_downloads (
            remote_id TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL UNIQUE,
            temporary_path TEXT NOT NULL,
            destination_path TEXT NOT NULL,
            origin_environment TEXT NOT NULL
        )
        """
    )
    return connection


def save_state(
    connection: sqlite3.Connection,
    file_hash: str,
    source_path: Path,
    scan_file_id: str | None,
    status: str,
) -> None:
    connection.execute(
        """
        INSERT INTO uploads (fingerprint, source_path, scan_file_id, status, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(fingerprint) DO UPDATE SET
            source_path=excluded.source_path,
            scan_file_id=excluded.scan_file_id,
            status=excluded.status,
            updated_at=excluded.updated_at
        """,
        (file_hash, str(source_path), scan_file_id, status, int(time.time())),
    )
    connection.commit()


def list_upload_history(connection: sqlite3.Connection) -> list[tuple[str, str, int]]:
    return connection.execute(
        """
        SELECT source_path, status, updated_at
        FROM uploads
        WHERE fingerprint NOT IN (SELECT fingerprint FROM hidden_upload_history)
        ORDER BY updated_at DESC, source_path
        """
    ).fetchall()


def clear_upload_history(connection: sqlite3.Connection) -> list[tuple[str, str, int]]:
    with connection:
        connection.execute(
            "INSERT OR IGNORE INTO hidden_upload_history SELECT fingerprint FROM uploads"
        )
    return list_upload_history(connection)


def downloaded_fingerprint_exists(connection: sqlite3.Connection, file_hash: str) -> bool:
    return (
        connection.execute(
            """
            SELECT 1 FROM downloads WHERE fingerprint = ?
            UNION ALL SELECT 1 FROM pending_downloads WHERE fingerprint = ?
            """,
            (file_hash, file_hash),
        ).fetchone()
        is not None
    )


def downloaded_remote_id_exists(connection: sqlite3.Connection, remote_id: str) -> bool:
    return (
        connection.execute(
            """
            SELECT 1 FROM downloads WHERE remote_id = ?
            UNION ALL SELECT 1 FROM pending_downloads WHERE remote_id = ?
            """,
            (remote_id, remote_id),
        ).fetchone()
        is not None
    )


def stage_download(
    connection: sqlite3.Connection,
    remote_id: str,
    file_hash: str,
    temporary_path: Path,
    destination_path: Path,
    origin_environment: str,
) -> None:
    validate_environment(origin_environment)
    with connection:
        connection.execute(
            """
            INSERT INTO pending_downloads (
                remote_id, fingerprint, temporary_path, destination_path, origin_environment
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (remote_id, file_hash, str(temporary_path), str(destination_path), origin_environment),
        )


def pending_downloads(connection: sqlite3.Connection) -> list[tuple[str, str, str, str, str]]:
    return connection.execute(
        """
        SELECT remote_id, fingerprint, temporary_path, destination_path, origin_environment
        FROM pending_downloads
        """
    ).fetchall()


def save_download_state(
    connection: sqlite3.Connection,
    remote_id: str,
    file_hash: str,
    destination_path: Path,
    origin_environment: str,
) -> None:
    validate_environment(origin_environment)
    connection.execute(
        """
        INSERT INTO downloads (
            remote_id, fingerprint, destination_path, origin_environment, updated_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(remote_id) DO UPDATE SET
            fingerprint=excluded.fingerprint,
            destination_path=excluded.destination_path,
            origin_environment=excluded.origin_environment,
            updated_at=excluded.updated_at
        """,
        (
            remote_id,
            file_hash,
            str(destination_path),
            origin_environment,
            int(time.time()),
        ),
    )
    connection.commit()


def complete_pending_download(
    connection: sqlite3.Connection,
    remote_id: str,
    file_hash: str,
    destination_path: Path,
    origin_environment: str,
) -> None:
    with connection:
        connection.execute(
            "DELETE FROM pending_downloads WHERE remote_id = ?", (remote_id,)
        )
        save_download_state(connection, remote_id, file_hash, destination_path, origin_environment)


def scan_result(item: dict) -> str:
    """Fail closed: only explicit clean results are accepted."""
    if item.get("fileScanState") == "SendingToSaman" or item.get("isEnqueued") is True:
        return "queued"

    antivirus_results = item.get("avResults") or []
    if (
        item.get("isRejected") is True
        or item.get("isInfected") is True
        or any(result.get("wasInfected") is True for result in antivirus_results)
    ):
        return "rejected"

    if item.get("isFinished") is not True or item.get("fileScanState") != "Finished":
        return "pending"

    explicitly_clean = (
        item.get("isInfected") is False
        and item.get("isRejected") is False
        and bool(antivirus_results)
        and all(result.get("wasInfected") is False for result in antivirus_results)
    )
    return "clean" if explicitly_clean else "unknown"


def archive_file(path: Path, archive_dir: Path) -> Path:
    archive_dir.mkdir(exist_ok=True)
    destination = archive_dir / path.name
    counter = 1
    while destination.exists():
        destination = archive_dir / f"{path.stem}.{counter}{path.suffix}"
        counter += 1
    return Path(shutil.move(str(path), str(destination)))


def wait_for_manual_login(upload_button, login_timeout_ms: int) -> None:
    print("ورود لازم است؛ لطفاً در مرورگر وارد شوید و CAPTCHA را دستی وارد کنید.")
    upload_button.wait_for(state="visible", timeout=login_timeout_ms)


def wait_for_file_manager(page, login_timeout_ms: int, login_handler=None) -> None:
    upload_button = page.locator("button.mr-5").first
    if "/filemanager/" not in page.url:
        page.goto(FILE_MANAGER_URL, wait_until="domcontentloaded")
    try:
        upload_button.wait_for(state="visible", timeout=10_000)
    except Exception:
        handler = login_handler or wait_for_manual_login
        handler(upload_button, login_timeout_ms)


def upload_file(page, path: Path, environment: str, *, staged_path: Path | None = None) -> str:
    try:
        return _upload_file(page, path, environment, staged_path=staged_path)
    except Exception as upload_error:
        cancel = None
        try:
            cancel = page.locator("div.v-dialog:visible").get_by_role(
                "button", name="انصراف", exact=True
            )
            if cancel.count() == 1 and cancel.is_visible():
                cancel.click(timeout=5_000)
                cancel.wait_for(state="hidden", timeout=5_000)
        except Exception as cleanup_error:
            if cancel is not None and not cancel.is_visible():
                raise upload_error from None
            raise RuntimeError(
                f"خطای اصلی آپلود ({type(upload_error).__name__}): {upload_error}\n"
                f"خطای بستن پنجرهٔ آپلود ({type(cleanup_error).__name__}): {cleanup_error}"
            ) from upload_error
        raise


def _upload_file(page, path: Path, environment: str, *, staged_path: Path | None = None) -> str:
    staging = nullcontext(staged_path) if staged_path else staged_transfer_path(path, environment)
    with staging as staged:
        with page.expect_file_chooser(timeout=10_000) as file_chooser_info:
            page.locator("button.mr-5").first.click()
        file_chooser_info.value.set_files(str(staged))

        responses = []
        upload_suffixes = (UPLOAD_RESPONSE_SUFFIX,)
        if environment == "intranet":
            upload_suffixes += (INTRANET_UPLOAD_RESPONSE_SUFFIX,)

        def uploaded(response):
            if (
                response.request.method == "POST"
                and response.url.split("?", 1)[0].endswith(upload_suffixes)
            ):
                responses.append(response)

        page.on("response", uploaded)
        try:
            confirmation_name = (
                re.compile(r"^(?:بارگ[ذز]ار[یي]|اسکن)$")
                if environment == "intranet"
                else "اسکن"
            )
            page.locator("div.v-dialog:visible").get_by_role(
                "button", name=confirmation_name, exact=True
            ).click()
            deadline = time.monotonic() + 120
            rejected = page.get_by_text(re.compile(r"پسوند\s+فایل.*مجاز\s+نمی\s*باشد")).first
            while not responses:
                if rejected.is_visible():
                    raise UnsupportedUploadError("پسوند فایل در FT مجاز نیست.")
                if time.monotonic() >= deadline:
                    raise RuntimeError("مهلت دریافت پاسخ آپلود FT تمام شد.")
                page.wait_for_timeout(200)
        finally:
            page.remove_listener("response", uploaded)

    response = responses[0]
    request = response.request
    _write_network_debug(
        _build_upload_console_script(request.url, _multipart_file_field(request))
    )
    if not response.ok:
        raise RuntimeError(f"Upload failed with HTTP {response.status}")
    payload = response.json()
    if response.url.split("?", 1)[0].endswith(INTRANET_UPLOAD_RESPONSE_SUFFIX):
        if not isinstance(payload, dict) or payload.get("isSuccess") is not True:
            raise RuntimeError("سرویس اینترانت موفقیت آپلود را تأیید نکرد.")
        return tagged_transfer_name(path.name, environment)
    scan_file_id = payload.get("scanFileId")
    if not scan_file_id:
        raise RuntimeError("Upload response did not contain scanFileId")
    return scan_file_id


def wait_for_scan(request_context, scan_file_id: str, timeout_seconds: float) -> tuple[str, dict | None]:
    _write_network_debug(_build_api_console_script("Scan status", QUARANTINE_URL, "GET"))
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = request_context.get(QUARANTINE_URL)
        if not response.ok:
            raise RuntimeError(f"Scan status failed with HTTP {response.status}")
        item = next(
            (candidate for candidate in response.json().get("items", []) if candidate.get("id") == scan_file_id),
            None,
        )
        if item:
            result = scan_result(item)
            if result != "pending":
                return result, item
        time.sleep(3)
    return "timeout", None


def queue_clean_file(request_context, item: dict) -> None:
    group_id = item.get("groupId")
    scan_file_id = item.get("id")
    if not group_id or not scan_file_id:
        raise RuntimeError("Scan result is missing groupId or id")
    _write_network_debug(
        _build_api_console_script(
            "Queue clean file",
            QUEUE_URL,
            "POST",
            {"groupId": group_id, "scanFileId": scan_file_id},
        )
    )
    response = request_context.post(
        QUEUE_URL,
        data={"groupId": group_id, "scanFileId": scan_file_id},
    )
    if not response.ok or response.json().get("isSuccess") is not True:
        raise RuntimeError(f"Queue request failed with HTTP {response.status}")


def confirm_intranet_upload(
    list_items,
    previous_ids: set[str],
    remote_name: str,
    expected_size: int,
    *,
    attempts: int = 10,
    delay_seconds: float = 1.0,
) -> str:
    for attempt in range(attempts):
        matches = []
        for item in list_items():
            remote_id = str(item.get("id") or "")
            listed_name = f"{item.get('name') or ''}{item.get('extension') or ''}"
            if (
                remote_id
                and remote_id not in previous_ids
                and item.get("directory") is False
                and listed_name == remote_name
                and int(item.get("size") or 0) == expected_size
            ):
                matches.append(remote_id)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise RuntimeError("بیش از یک فایل جدید مطابق در فهرست اینترانت پیدا شد.")
        if attempt + 1 < attempts:
            time.sleep(delay_seconds)
    raise RuntimeError("فایل جدید در فهرست پوشه اینترانت تأیید نشد.")


def process_file(
    connection,
    context,
    page,
    path: Path,
    archive_dir: Path,
    scan_timeout: float,
    emit=None,
    environment: str = "",
    *,
    reported_downloads: set[str] | None = None,
    list_intranet_items=None,
) -> str:
    validate_environment(environment)
    _write_network_debug(
        "// Network commands for the latest FT upload.\n"
        "// Paste one JavaScript block at a time into the browser DevTools Console.",
        reset=True,
    )
    file_hash = fingerprint(path)
    if downloaded_fingerprint_exists(connection, file_hash):
        if reported_downloads is None or file_hash not in reported_downloads:
            _report(
                emit,
                "warning",
                f"فایل قبلاً از محیط مقابل دانلود شده و دوباره آپلود نمی‌شود: {path.name}",
            )
            if reported_downloads is not None:
                reported_downloads.add(file_hash)
        return "downloaded"
    row = connection.execute(
        "SELECT scan_file_id, status FROM uploads WHERE fingerprint = ?", (file_hash,)
    ).fetchone()

    if row and row[1] == "queued":
        archived = archive_file(path, archive_dir)
        _report(emit, "success", f"قبلاً ارسال شده؛ بایگانی شد: {archived.name}")
        return "queued"
    if row and row[1] in {"rejected", "unknown", "unsupported", "upload_pending"}:
        _report(emit, "warning", f"نتیجه قبلی «{row[1]}» است؛ رد شد: {path.name}")
        return row[1]

    scan_file_id = row[0] if row else None
    if not scan_file_id:
        previous_intranet_ids = None
        if environment == "intranet" and list_intranet_items is not None:
            previous_intranet_ids = {
                str(item.get("id"))
                for item in list_intranet_items()
                if item.get("id")
            }
        claim = connection.execute(
            """
            INSERT OR IGNORE INTO uploads (fingerprint, source_path, status, updated_at)
            VALUES (?, ?, 'upload_pending', ?)
            """,
            (file_hash, str(path), int(time.time())),
        )
        connection.commit()
        if claim.rowcount != 1:
            return "upload_pending"
        try:
            if environment == "intranet" and path.suffix.lower() in ZIP_TRANSFER_SUFFIXES:
                with staged_transfer_path(path, environment) as staged:
                    expected_size = staged.stat().st_size
                    scan_file_id = upload_file(page, path, environment, staged_path=staged)
            else:
                scan_file_id = upload_file(page, path, environment)
                if environment == "intranet":
                    expected_size = path.stat().st_size
        except UnsupportedUploadError:
            save_state(connection, file_hash, path, "", "unsupported")
            _report(emit, "warning", f"پسوند فایل در FT مجاز نیست؛ از فایل عبور شد: {path.name}")
            return "unsupported"
        if environment == "intranet":
            if list_intranet_items is None or previous_intranet_ids is None:
                raise RuntimeError("فهرست پوشه برای تأیید آپلود اینترانت در دسترس نیست.")
            remote_id = confirm_intranet_upload(
                list_intranet_items,
                previous_intranet_ids,
                scan_file_id,
                expected_size,
            )
            save_state(connection, file_hash, path, remote_id, "queued")
            archived = archive_file(path, archive_dir)
            _report(emit, "success", f"آپلود در فهرست اینترانت تأیید و بایگانی شد: {archived.name}")
            return "queued"
        save_state(connection, file_hash, path, scan_file_id, "uploaded")
        _report(emit, "info", f"آپلود شد و در انتظار اسکن است: {path.name}")

    result, item = wait_for_scan(context.request, scan_file_id, scan_timeout)
    if result == "clean":
        claim = connection.execute(
            "UPDATE uploads SET status = 'queue_pending', updated_at = ? "
            "WHERE fingerprint = ? AND status = 'uploaded'",
            (int(time.time()), file_hash),
        )
        connection.commit()
        if claim.rowcount != 1:
            _report(emit, "warning", f"ثبت قبلی در صف نیازمند بررسی است: {path.name}")
            return "queue_pending"
        queue_clean_file(context.request, item)
        save_state(connection, file_hash, path, scan_file_id, "queued")
        archived = archive_file(path, archive_dir)
        _report(emit, "success", f"ارسال و بایگانی شد: {archived.name}")
    elif result == "queued":
        save_state(connection, file_hash, path, scan_file_id, "queued")
        archived = archive_file(path, archive_dir)
        _report(emit, "success", f"ارسال قبلی تأیید و بایگانی شد: {archived.name}")
    elif result in {"rejected", "unknown"}:
        save_state(connection, file_hash, path, scan_file_id, result)
        _report(emit, "error", f"به‌دلیل نتیجه اسکن «{result}» منتقل نشد: {path.name}")
    else:
        _report(emit, "warning", f"مهلت انتظار اسکن تمام شد؛ در اجرای بعد ادامه می‌یابد: {path.name}")
    return result


def main() -> int:
    args = parse_args()
    if args.max_files_per_run < 0 or args.max_file_size_mb < 0:
        raise SystemExit("محدودیت تعداد و حجم نباید منفی باشد.")
    watch_dir = args.watch_dir.resolve()
    watch_dir.mkdir(parents=True, exist_ok=True)
    archive_dir = watch_dir / "_uploaded"

    app_data = app_data_dir()
    app_data.mkdir(parents=True, exist_ok=True)
    connection = open_state(app_data / "state.db")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright نصب نیست؛ ابتدا pip install -r requirements.txt را اجرا کنید.")
        return 2

    observations: dict[Path, tuple[int, int, float]] = {}
    oversized_reported: dict[Path, tuple[int, int]] = {}
    with sync_playwright() as playwright:
        context, page = launch_persistent_session(
            playwright, app_data / "browser-profile"
        )
        wait_for_file_manager(page, int(args.login_timeout_minutes * 60_000))
        print(f"پایش پوشه آغاز شد: {watch_dir}")

        try:
            cycle_started = time.monotonic()
            consecutive_failures = 0
            stop_after_errors = False
            while True:
                ready = find_ready_files(watch_dir, observations, args.stable_seconds)
                selected, oversized = select_files_for_run(
                    ready,
                    args.max_files_per_run,
                    int(args.max_file_size_mb * 1024 * 1024),
                )
                for path in oversized:
                    stat = path.stat()
                    signature = (stat.st_size, stat.st_mtime_ns)
                    if oversized_reported.get(path) != signature:
                        print(f"به‌دلیل عبور از سقف حجم رد شد: {path.name}")
                        oversized_reported[path] = signature
                for missing in set(oversized_reported) - set(ready):
                    oversized_reported.pop(missing, None)
                for path in selected:
                    try:
                        process_file(
                            connection,
                            context,
                            page,
                            path,
                            archive_dir,
                            args.scan_timeout_minutes * 60,
                            environment=args.environment,
                        )
                        observations.pop(path, None)
                        consecutive_failures = 0
                    except Exception as error:
                        consecutive_failures += 1
                        print(f"خطا برای {path.name}: {error}")
                        if consecutive_failures == 2:
                            print("دو ردیف پیاپی خطا دادند؛ برنامه خارج می‌شود.")
                            stop_after_errors = True
                            break
                if stop_after_errors:
                    break
                if args.run_once and time.monotonic() - cycle_started >= args.stable_seconds:
                    break
                time.sleep(args.poll_seconds)
        except KeyboardInterrupt:
            print("پایش متوقف شد.")
        finally:
            context.close()
            connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
