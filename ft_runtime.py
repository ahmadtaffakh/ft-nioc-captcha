"""Long-lived browser runtime for FT desktop operations."""

from __future__ import annotations

import hashlib
import itertools
import os
import queue
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any, Callable

UPLOAD_RETRY_DELAY_SECONDS = 180

from captcha_inference import (
    load_model as load_lightweight_model,
    predict_image as predict_lightweight_image,
)
from captcha_training import (
    decode_image_data_url,
    load_model as load_keras_model,
    predict_image as predict_keras_image,
    save_unlabeled_batch_sample,
)
from ft_auto_uploader import (
    FILE_MANAGER_URL,
    clear_upload_history,
    complete_pending_download,
    downloaded_fingerprint_exists,
    downloaded_remote_id_exists,
    fingerprint,
    list_upload_history,
    list_candidate_files,
    opposite_environment,
    open_state,
    parse_transfer_name,
    pending_downloads,
    process_file,
    select_files_for_run,
    stage_download,
    unwrap_transfer_content,
    validate_environment,
    wait_for_file_manager,
)
from ft_browser import launch_persistent_session
from ft_settings import load_credentials, load_settings


LOGIN_URL = "https://ft.nioc.ir/dargah/user/sign-in"
FILE_MANAGER_PREFIX = "https://ft.nioc.ir/filemanager/"
DEFAULT_CAPTCHA_SELECTOR = "img[src^='data:image/']"
USERNAME_SELECTOR = "div.itc-card__content > div > div:nth-of-type(1) input"
PASSWORD_SELECTOR = "div.itc-card__content > div > div:nth-of-type(2) input"
CAPTCHA_INPUT_SELECTOR = "div.itc-card__content > div > div:nth-of-type(3) input:visible"
FILE_MANAGER_API = "https://ft.nioc.ir/webapi/api/v1/"
INTRANET_FILE_MANAGER_API = "https://ft.nioc.ir/filemanager-api/api/v1/"


def load_model(model_dir: Path):
    """Prefer the office model while preserving existing Keras installations."""
    try:
        return "lightweight", load_lightweight_model(model_dir)
    except FileNotFoundError:
        return "keras", load_keras_model(model_dir)


def predict_image(image_bytes: bytes, model_bundle) -> tuple[str, float]:
    model_type, bundle = model_bundle
    if model_type == "lightweight":
        return predict_lightweight_image(image_bytes, bundle)
    if model_type == "keras":
        return predict_keras_image(image_bytes, bundle)
    raise RuntimeError("نوع مدل CAPTCHA پشتیبانی نمی‌شود.")


@dataclass(frozen=True)
class RuntimeResult:
    """Result of one serialized browser operation."""

    task_id: str
    operation: str
    succeeded: bool
    payload: Any


@dataclass(frozen=True)
class RuntimeStarted:
    task_id: str


@dataclass(frozen=True)
class RuntimeLog:
    """One live log entry emitted by a background operation."""

    level: str
    message: str
    connection_state: str | None = None


@dataclass(frozen=True)
class RuntimeActivity:
    """One structured per-file transfer event for the UI dashboard."""

    service: str
    name: str
    result: str
    detail: str
    size_bytes: int | None = None

    @property
    def message(self) -> str:
        """Keep queue consumers that only inspect log text backward-compatible."""
        return f"{self.name}: {self.result} — {self.detail}"


def _captcha_locator(page, preferred_selector: str):
    """Find a visible CAPTCHA image, preferring the configured selector."""
    if preferred_selector:
        preferred = page.locator(preferred_selector)
        for index in range(preferred.count()):
            candidate = preferred.nth(index)
            if candidate.is_visible():
                box = candidate.bounding_box()
                if box and box["width"] >= 60 and box["height"] >= 20:
                    return candidate

    candidates = page.locator("img")
    best = None
    best_score = -1
    for index in range(candidates.count()):
        candidate = candidates.nth(index)
        if not candidate.is_visible():
            continue
        box = candidate.bounding_box()
        if not box:
            continue
        width, height = box["width"], box["height"]
        if not (60 <= width <= 400 and 20 <= height <= 140):
            continue
        aspect = width / max(height, 1)
        if not 1.4 <= aspect <= 8:
            continue
        src = candidate.get_attribute("src") or ""
        score = 10 if src.startswith("data:image/") else 0
        score += 5 if "captcha" in src.lower() else 0
        score += aspect
        if score > best_score:
            best, best_score = candidate, score
    if best is None:
        raise RuntimeError("تصویر CAPTCHA پیدا نشد؛ selector را اصلاح کنید.")
    return best


def capture_captcha_bytes(page, selector: str) -> bytes:
    """Read original data-URL bytes, falling back to an element screenshot."""
    image = _captcha_locator(page, selector)
    image.wait_for(state="visible", timeout=15_000)
    src = image.get_attribute("src") or ""
    if src.startswith("data:image/"):
        try:
            return decode_image_data_url(src)
        except ValueError:
            pass
    return image.screenshot(type="png")


class BrowserSession:
    """Serialize all synchronous Playwright access on one browser thread."""

    def __init__(
        self, profile_dir: Path,
        results: queue.Queue[RuntimeResult | RuntimeLog | RuntimeStarted | RuntimeActivity],
        *, use_fava: bool = False,
    ):
        self.use_fava = use_fava
        self.profile_dir = Path(profile_dir)
        self.results = results
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ft-browser")
        self.playwright = None
        self.context = None
        self.context_closed = False
        self.page = None
        self.batch_cancelled = threading.Event()
        self._task_numbers = itertools.count(1)
        self.transfers_paused = threading.Event()
        self._upload_failures: dict[
            tuple[Path, str], dict[Path, tuple[tuple[int, int], float]]
        ] = {}
        self._reported_downloads: set[str] = set()
        self._reported_download_skips: set[str] = set()

    def submit(self, operation: str, function: Callable, *args) -> str:
        task_id = f"{operation}-{next(self._task_numbers)}"
        def run():
            self.results.put(RuntimeStarted(task_id))
            return function(*args)

        future = self.executor.submit(run)

        def completed(done):
            try:
                result = RuntimeResult(task_id, operation, True, done.result())
            except Exception as error:
                result = RuntimeResult(task_id, operation, False, str(error))
            self.results.put(result)

        future.add_done_callback(completed)
        return task_id

    def _emit(
        self, level: str, message: str, connection_state: str | None = None
    ) -> None:
        self.results.put(RuntimeLog(level, message, connection_state))

    def _emit_activity(
        self,
        service: str,
        name: str,
        result: str,
        detail: str,
        size_bytes: int | None = None,
    ) -> None:
        self.results.put(RuntimeActivity(service, name, result, detail, size_bytes))

    def _ensure_file_manager(self, login_timeout_minutes: float = 15.0, *, automatic_login=True) -> None:
        if self.page is None or self.context_closed or self.page.is_closed():
            self.open()

        def manual_login(upload_button, timeout_ms):
            if automatic_login:
                try:
                    settings = load_settings(self.profile_dir.parent)
                    credentials = load_credentials(self.profile_dir.parent)
                    if credentials:
                        self._emit(
                            "info",
                            "نشست FT پایان یافته؛ ورود مجدد خودکار در حال انجام است.",
                            "checking",
                        )
                        self.login(
                            *credentials, settings.selector,
                            self.profile_dir.parent / "captcha-model",
                            settings.minimum_confidence, settings.login_attempts,
                            settings.captcha_submit_delay_seconds,
                        )
                        upload_button.wait_for(state="visible", timeout=10_000)
                        self._emit(
                            "success",
                            "ورود مجدد انجام شد؛ عملیات ادامه می‌یابد.",
                            "connected",
                        )
                        return
                except Exception:
                    self._emit("warning", "ورود مجدد خودکار تکمیل نشد.")
            self._emit(
                "warning",
                "ورود لازم است؛ ورود دستی را در مرورگر کامل کنید.",
                "disconnected",
            )
            upload_button.wait_for(state="visible", timeout=timeout_ms)

        wait_for_file_manager(
            self.page,
            int(login_timeout_minutes * 60_000),
            manual_login,
        )

    def open(self):
        self._open_page()
        try:
            self.page.goto(LOGIN_URL, wait_until="domcontentloaded")
        except Exception:
            if not self.context_closed and not self.page.is_closed():
                raise
            self._open_page()
            self.page.goto(LOGIN_URL, wait_until="domcontentloaded")
        self._resume_file_manager()
        return "مرورگر باز شد و برای عملیات بعدی باز می‌ماند."

    def _resume_file_manager(self) -> bool:
        if self.page.url.split("?", 1)[0] == LOGIN_URL:
            return_to_portal = self.page.get_by_text("بازگشت به درگاه", exact=True)
            username = self.page.locator(USERNAME_SELECTOR)
            return_to_portal.or_(username).first.wait_for(state="visible", timeout=10_000)
            if return_to_portal.is_visible():
                self.page.goto(FILE_MANAGER_URL, wait_until="domcontentloaded")
                if not self.page.url.startswith(FILE_MANAGER_PREFIX):
                    raise RuntimeError("نشست فعال FT به مدیریت فایل منتقل نشد.")
        if not self.page.url.startswith(FILE_MANAGER_PREFIX):
            return False
        self.page.locator("button.mr-5").first.wait_for(state="visible", timeout=10_000)
        return self.page.url.startswith(FILE_MANAGER_PREFIX)

    def _open_page(self):
        if self.context_closed:
            self.close()
        if self.context is None:
            from playwright.sync_api import sync_playwright

            self.playwright = sync_playwright().start()
            try:
                self.context, self.page = launch_persistent_session(
                    self.playwright, self.profile_dir
                )
                self.context.on("close", self._on_context_closed)
            except Exception:
                # A failed launch can leave the Sync API's loop active on this worker.
                try:
                    self.close()
                except Exception as cleanup_error:
                    self._emit("warning", f"توقف Playwright ناموفق بود: {cleanup_error}")
                raise
        elif self.page.is_closed():
            try:
                self.page = self.context.new_page()
            except Exception:
                if not self.context_closed:
                    raise
                self.close()
                self._open_page()

    def _on_context_closed(self, _context):
        self.context_closed = True

    def manual_login(self):
        self.open()
        if self.page.url.startswith(FILE_MANAGER_PREFIX):
            return "نشست فعال FT بازیابی شد و مدیریت فایل باز است."
        return "صفحه ورود دستی باز شد؛ اطلاعات ورود و CAPTCHA را در مرورگر وارد کنید."

    def capture(self, selector: str):
        if self.page is None:
            raise RuntimeError("ابتدا مرورگر را باز کنید.")
        return capture_captcha_bytes(self.page, selector)

    def refresh(self):
        if self.page is None:
            raise RuntimeError("ابتدا مرورگر را باز کنید.")
        self.page.reload(wait_until="domcontentloaded")
        return "CAPTCHA تازه دریافت شد."

    def collect_batch(
        self,
        selector: str,
        batch_dir: Path,
        count: int,
        reload_delay_seconds: float = 0.0,
    ):
        if self.page is None:
            raise RuntimeError("ابتدا مرورگر را باز کنید.")
        if count < 1:
            raise ValueError("تعداد نمونه باید حداقل یک باشد.")
        if not 0 <= reload_delay_seconds <= 60:
            raise ValueError("تأخیر Reload باید بین صفر و ۶۰ ثانیه باشد.")
        self.batch_cancelled.clear()
        collected = 0
        for index in range(1, count + 1):
            if self.batch_cancelled.is_set():
                break
            image_bytes = capture_captcha_bytes(self.page, selector)
            save_unlabeled_batch_sample(batch_dir, image_bytes, index)
            collected += 1
            if index < count and not self.batch_cancelled.is_set():
                self.page.reload(wait_until="domcontentloaded")
                if self.batch_cancelled.wait(reload_delay_seconds):
                    break
        return {"count": collected, "requested": count, "batch_dir": str(batch_dir)}

    def cancel_batch(self):
        self.batch_cancelled.set()

    def start_session(self, username, password, selector, model_dir,
                      minimum_confidence, max_attempts, captcha_submit_delay_seconds=1.0):
        try:
            return self.login(username, password, selector, model_dir,
                              minimum_confidence, max_attempts, captcha_submit_delay_seconds)
        except Exception as error:
            self._emit("warning", f"ورود خودکار انجام نشد: {error}")
            self._emit("warning", "مرورگر برای ورود دستی باز است؛ ورود را در FT تکمیل کنید.")
            self._open_page()
            self._ensure_file_manager(automatic_login=False)
            return "ورود دستی تکمیل شد."

    def login(
        self,
        username: str,
        password: str,
        selector: str,
        model_dir: Path,
        minimum_confidence: float,
        max_attempts: int,
        captcha_submit_delay_seconds: float = 1.0,
    ):
        if not 1 <= max_attempts <= 20:
            raise ValueError("تعداد تلاش ورود باید بین ۱ و ۲۰ باشد.")
        if not 0 <= captcha_submit_delay_seconds <= 60:
            raise ValueError("تأخیر ارسال CAPTCHA باید بین صفر و ۶۰ ثانیه باشد.")
        if self.context is None or self.context_closed or self.page.is_closed():
            self.open()
        try:
            self.page.evaluate("() => true")
        except Exception:
            if not self.context_closed and not self.page.is_closed():
                raise
            self.open()
        if self.page.url.split("?", 1)[0] != LOGIN_URL and not self.page.url.startswith(FILE_MANAGER_PREFIX):
            self.open()
        if self._resume_file_manager():
            return "ورود قبلاً انجام شده است."
        if not username or not password:
            raise ValueError("نام کاربری و رمز عبور را وارد کنید.")
        model_bundle = load_model(model_dir)
        last_prediction = None
        for attempt in range(1, max_attempts + 1):
            if attempt > 1 and self._resume_file_manager():
                return "ورود قبلاً انجام شده است."
            self.page.locator(USERNAME_SELECTOR).fill(username)
            self.page.locator(PASSWORD_SELECTOR).fill(password)
            image_bytes = capture_captcha_bytes(self.page, selector)
            prediction, confidence = predict_image(image_bytes, model_bundle)
            last_prediction = f"{prediction} ({confidence:.1%})"
            captcha_input = self.page.locator(CAPTCHA_INPUT_SELECTOR)
            captcha_input.fill(prediction)
            if confidence < minimum_confidence:
                self._emit("warning", f"تلاش {attempt} از {max_attempts}: اطمینان CAPTCHA پایین بود؛ فرم ارسال نشد.")
                if attempt < max_attempts:
                    self.page.reload(wait_until="domcontentloaded")
                continue
            if captcha_submit_delay_seconds:
                self.page.wait_for_timeout(captcha_submit_delay_seconds * 1000)
            captcha_input.press("Enter")
            try:
                self.page.wait_for_url("https://ft.nioc.ir/filemanager/**", timeout=10_000)
                return f"ورود موفق؛ CAPTCHA: {last_prediction}"
            except Exception:
                if attempt < max_attempts:
                    self.page.goto(LOGIN_URL, wait_until="domcontentloaded")
        raise RuntimeError(
            f"ورود پس از {max_attempts} تلاش موفق نشد؛ "
            f"آخرین تشخیص: {last_prediction}"
        )

    def upload_folder(
        self,
        folder: Path,
        max_files: int,
        max_file_size_mb: float,
        environment: str = "",
        scan_timeout_minutes: float = 30.0,
        login_timeout_minutes: float = 15.0,
        *,
        automatic: bool = False,
    ):
        if self.transfers_paused.is_set():
            return {"processed": 0, "failed": 0, "oversized": 0}
        folder = Path(folder)
        if not folder.is_dir():
            raise ValueError("پوشه انتخاب‌شده وجود ندارد.")
        if max_files < 0 or max_file_size_mb < 0:
            raise ValueError("محدودیت تعداد و حجم نباید منفی باشد.")
        candidates = list_candidate_files(folder)
        signatures = {}
        for path in candidates:
            stat = path.stat()
            signatures[path] = (stat.st_size, stat.st_mtime_ns)
        failure_key = (folder.resolve(), environment)
        now = monotonic()
        failures = {
            path: (signature, retry_at)
            for path, (signature, retry_at) in self._upload_failures.get(failure_key, {}).items()
            if signatures.get(path) == signature and now < retry_at
        }
        self._upload_failures[failure_key] = failures
        selected, oversized = select_files_for_run(
            [path for path in candidates if not automatic or path not in failures],
            max_files,
            int(max_file_size_mb * 1024 * 1024),
        )
        for path in oversized:
            self._emit("warning", f"به‌دلیل عبور از سقف حجم رد شد: {path.name}")
            self._emit_activity(
                "upload",
                path.name,
                "رد شد",
                "بیش از سقف حجم مجاز",
                signatures[path][0],
            )
        if not selected:
            return {"processed": 0, "failed": 0, "oversized": len(oversized)}

        validate_environment(environment)
        self._ensure_file_manager(login_timeout_minutes)
        intranet_upload_items = None
        upload_group_id = None
        upload_parent_id = None
        if environment == "intranet" and not self.use_fava:
            upload_group_id, _ = self._open_upload_root()
        if self.use_fava:
            group_id = None
            try:
                api_base, headers = self._transfer_file_manager(environment)
                root_items = None
                if environment == "intranet":
                    group_id, root = self._open_upload_root()
                    if root.get("totalCount", 0) <= len(root["items"]):
                        root_items = root["items"]
                else:
                    group_id = self._default_group_id(api_base, headers)
                folder_id = self._fava_folder_id(
                    headers, group_id, create=True, api_base=api_base, root_items=root_items
                )
                self._open_fava_folder(folder_id, group_id)
                if environment == "intranet":
                    upload_group_id, upload_parent_id = group_id, folder_id
            except Exception as error:
                self._emit("warning", f"پوشه فاوا در دسترس نیست. آپلود از ریشه ادامه می‌یابد. {error}")
                if environment == "intranet":
                    if group_id is None or self.page.url != FILE_MANAGER_URL:
                        upload_group_id, _ = self._open_upload_root()
                    else:
                        upload_group_id = group_id
                    upload_parent_id = None
                elif self.page.url != FILE_MANAGER_URL:
                    self.page.goto(FILE_MANAGER_URL, wait_until="domcontentloaded")
                self._ensure_file_manager(login_timeout_minutes)
                if self.page.url != FILE_MANAGER_URL:
                    raise RuntimeError("مسیر ریشه مدیریت فایل برای آپلود قابل تأیید نیست.")

        if environment == "intranet":
            api_base, headers = self._transfer_file_manager(environment)

            def intranet_upload_items():
                items = list(
                    self._file_manager_items(
                        api_base, headers, upload_group_id, upload_parent_id
                    )
                )
                if any(
                    str(item.get("groupId") or upload_group_id) != str(upload_group_id)
                    or (item.get("parentId") or None) != upload_parent_id
                    for item in items
                ):
                    raise RuntimeError("فهرست پوشه مقصد آپلود اینترانت قابل تأیید نیست.")
                return items

        connection = open_state(self.profile_dir.parent / "state.db")
        failed = 0
        processed = 0
        already_downloaded = 0
        consecutive_failures = 0
        stopped = False
        try:
            for path in selected:
                if self.transfers_paused.is_set():
                    break
                processed += 1
                try:
                    outcome = process_file(
                        connection,
                        self.context,
                        self.page,
                        path,
                        folder / "_uploaded",
                        scan_timeout_minutes * 60,
                        self._emit,
                        environment,
                        reported_downloads=self._reported_downloads,
                        list_intranet_items=intranet_upload_items,
                    )
                    activity_result, activity_detail = {
                        "queued": ("موفق", "ارسال تأیید و فایل بایگانی شد"),
                        "downloaded": ("نادیده گرفته شد", "فایل قبلاً از محیط مقابل دانلود شده است"),
                        "upload_pending": ("نیازمند بررسی", "نتیجه آپلود قبلی قطعی نیست"),
                        "queue_pending": ("نیازمند بررسی", "ثبت صف نهایی قطعی نیست"),
                        "rejected": ("رد شد", "اسکن فایل را رد کرد"),
                        "unknown": ("نامشخص", "نتیجه اسکن قطعی نیست"),
                        "unsupported": ("رد شد", "پسوند فایل در FT مجاز نیست"),
                        "timeout": ("منتظر", "مهلت انتظار اسکن پایان یافت"),
                    }.get(outcome, (str(outcome), "نتیجه پردازش فایل"))
                    self._emit_activity(
                        "upload",
                        path.name,
                        activity_result,
                        activity_detail,
                        signatures[path][0],
                    )
                    if outcome == "downloaded":
                        already_downloaded += 1
                    if outcome in {"downloaded", "upload_pending", "queue_pending", "rejected", "unknown", "unsupported"}:
                        failures[path] = (signatures[path], float('inf'))
                    elif outcome == 'timeout':
                        failures[path] = (signatures[path], monotonic() + UPLOAD_RETRY_DELAY_SECONDS)
                    else:
                        failures.pop(path, None)
                    consecutive_failures = 0
                except Exception as error:
                    failures[path] = (signatures[path], monotonic() + UPLOAD_RETRY_DELAY_SECONDS)
                    failed += 1
                    consecutive_failures += 1
                    self._emit("error", f"خطا برای {path.name}: {error}")
                    self._emit_activity(
                        "upload", path.name, "خطا", str(error), signatures[path][0]
                    )
                    if consecutive_failures == 2:
                        stopped = True
                        self._emit(
                            "error",
                            "دو ردیف پیاپی خطا دادند؛ ادامه ثبت متوقف شد.",
                        )
                        break
        finally:
            connection.close()
        result = {
            "processed": processed,
            "failed": failed,
            "oversized": len(oversized),
        }
        if stopped:
            result["stopped"] = True
        if processed and processed == already_downloaded and not oversized:
            result["downloaded_only"] = True
        return result

    @staticmethod
    def _response_data(response, operation: str):
        if 300 <= response.status < 400:
            raise RuntimeError(
                f"{operation} به مسیر دیگری هدایت شد (HTTP {response.status}). "
                "وضعیت ورود به مدیریت فایل FT را بررسی کنید."
            )
        if not response.ok:
            raise RuntimeError(f"{operation} با HTTP {response.status} ناموفق بود.")
        try:
            payload = response.json()
        except ValueError:
            content_type = response.headers.get("content-type", "").lower()
            detail = "صفحهٔ HTML" if content_type.startswith("text/html") else "پاسخ خالی یا نامعتبر"
            raise RuntimeError(
                f"{operation} به‌جای JSON، {detail} برگرداند (HTTP {response.status}). "
                "وضعیت ورود و مسیر API مدیریت فایل FT را بررسی کنید."
            ) from None
        if not isinstance(payload, dict):
            raise RuntimeError(f"ساختار پاسخ JSON برای {operation} معتبر نیست.")
        if payload.get("isSuccess") is not True:
            raise RuntimeError(payload.get("message") or f"{operation} ناموفق بود.")
        return payload.get("data")

    def _file_manager_headers(self) -> dict[str, str]:
        role = self.page.evaluate(
            """() => location.origin === 'https://ft.nioc.ir'
                ? sessionStorage.getItem('unitRoleCode') : null"""
        )
        return {"X-Role": role} if isinstance(role, str) and role else {}

    def _default_group_id(self, api_base: str, headers: dict[str, str]) -> str:
        groups = self._response_data(
            self.context.request.get(
                api_base + "Group/GetAllUserGroups", headers=headers, max_redirects=0
            ),
            "دریافت گروه‌های فایل",
        )
        groups = groups if isinstance(groups, list) else []
        enabled = [group for group in groups if group.get("isDisabled") is not True]
        selected = next((group for group in enabled if group.get("isDefault") is True), None)
        if selected is None and len(enabled) == 1:
            selected = enabled[0]
        if not selected or not selected.get("id"):
            raise RuntimeError("گروه پیش‌فرض و یکتای مدیریت فایل مشخص نیست.")
        return str(selected["id"])

    def _file_manager_items(self, api_base, headers, group_id, parent_id=None):
        page_index = 1
        while True:
            query = {
                "pageSize": 100, "pageIndex": page_index, "WithThumbnail": False,
                "groupId": group_id, "SortBy": 0, "SortDirection": 0,
            }
            if parent_id is not None:
                query["parentId"] = parent_id
            data = self._response_data(
                self.context.request.put(
                    api_base + "File/GetFilesAndFolders", headers=headers,
                    max_redirects=0, data=query,
                ),
                "دریافت فهرست فایل‌ها",
            )
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise RuntimeError("پاسخ فهرست فایل‌ها معتبر نیست.")
            yield from data["items"]
            if page_index * query["pageSize"] >= int(data.get("totalCount") or 0):
                return
            page_index += 1

    def _open_upload_root(self):
        return self._open_upload_listing(FILE_MANAGER_URL)

    def _open_fava_folder(self, folder_id: str, group_id: str) -> None:
        folder_url = f"{FILE_MANAGER_URL.rsplit('/', 1)[0]}/{folder_id}"
        self._open_upload_listing(folder_url, folder_id, group_id)

    def _open_upload_listing(self, url, folder_id=None, group_id=None):
        listing_urls = {
            base + "File/GetFilesAndFolders"
            for base in (FILE_MANAGER_API, INTRANET_FILE_MANAGER_API)
        }

        def lists_target_folder(response):
            request = response.request
            if response.url not in listing_urls or request.method != "PUT":
                return False
            body = request.post_data_json
            return (
                isinstance(body, dict)
                and (body.get("parentId") or None) == folder_id
                and isinstance(body.get("groupId"), str)
                and bool(body["groupId"])
                and (group_id is None or body["groupId"] == group_id)
            )

        with self.page.expect_response(lists_target_folder, timeout=8_000) as listing:
            self.page.goto(url, wait_until="domcontentloaded")
        data = self._response_data(listing.value, "باز کردن فهرست مدیریت فایل")
        if self.page.url != url or not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise RuntimeError("باز شدن مسیر مدیریت فایل قابل تأیید نیست.")
        return listing.value.request.post_data_json["groupId"], data

    def _fava_folder_id(self, headers, group_id, *, create, api_base=FILE_MANAGER_API, root_items=None):
        def find(items):
            matches = [
                item for item in items if item.get("name") == "فاوا"
            ]
            if not matches:
                return None
            if len(matches) != 1 or matches[0].get("directory") is not True or not matches[0].get("id"):
                raise RuntimeError("پوشه فاوا در گروه فعال یکتا و معتبر نیست.")
            return str(matches[0]["id"])

        if root_items is None:
            root_items = self._file_manager_items(api_base, headers, group_id)
        folder_id = find(root_items)
        if folder_id is None and create:
            self._response_data(
                self.context.request.post(
                    api_base + "File/AddNewFolder", headers=headers, max_redirects=0,
                    data={"name": "فاوا", "parentId": None, "GroupId": group_id, "accessLevel": None},
                ),
                "ساخت پوشه فاوا",
            )
            folder_id = find(self._file_manager_items(api_base, headers, group_id))
            if folder_id is None:
                raise RuntimeError("شناسه پوشه فاوا پس از ساخت پیدا نشد.")
        return folder_id

    def _transfer_file_manager(self, environment):
        if environment == "intranet":
            return INTRANET_FILE_MANAGER_API, {}
        return FILE_MANAGER_API, self._file_manager_headers()

    def _download_items(self, api_base, headers, group_id):
        root_items = list(self._file_manager_items(api_base, headers, group_id))
        yield from ((item, False) for item in root_items)
        if not self.use_fava:
            return
        try:
            folder_id = self._fava_folder_id(
                headers, group_id, create=False, api_base=api_base, root_items=root_items
            )
            if folder_id is None:
                self._emit("warning", "پوشه فاوا پیدا نشد. دانلود از ریشه ادامه می‌یابد.")
                return
            items = list(self._file_manager_items(api_base, headers, group_id, folder_id))
            if any(item.get("parentId") != folder_id for item in items):
                raise RuntimeError("مسیر موارد پوشه فاوا قابل تأیید نیست.")
        except Exception as error:
            self._emit("warning", f"پوشه فاوا در دسترس نیست. دانلود از ریشه ادامه می‌یابد. {error}")
            return
        yield from ((item, True) for item in items)

    def list_downloadable_files(
        self,
        environment: str,
        login_timeout_minutes: float = 15.0,
        allow_same_origin: bool = False,
    ) -> list[dict]:
        expected_origin = opposite_environment(environment)
        allowed_origins = {expected_origin}
        if allow_same_origin and environment == "thinclient":
            allowed_origins.add(environment)
        self._ensure_file_manager(login_timeout_minutes)
        api_base, headers = self._transfer_file_manager(environment)
        group_id = self._default_group_id(api_base, headers)
        records = []
        for item, _ in self._download_items(api_base, headers, group_id):
            if item.get("directory") is True:
                continue
            remote_name = f"{item.get('name') or ''}{item.get('extension') or ''}"
            parsed = parse_transfer_name(remote_name)
            if not parsed or parsed[0] not in allowed_origins:
                continue
            remote_id = item.get("id")
            item_group_id = item.get("groupId") or group_id
            if not remote_id or not item_group_id:
                continue
            records.append(
                {
                    "remote_id": str(remote_id),
                    "group_id": str(item_group_id),
                    "remote_name": remote_name,
                    "name": parsed[1],
                    "size": int(item.get("size") or 0),
                    "origin": parsed[0],
                }
            )
        return records

    def preview_fava_cleanup(self):
        self._ensure_file_manager()
        headers = self._file_manager_headers()
        group_id = self._default_group_id(FILE_MANAGER_API, headers)
        folder_id = self._fava_folder_id(headers, group_id, create=False)
        ids = set()
        if folder_id:
            for item in self._file_manager_items(FILE_MANAGER_API, headers, group_id, folder_id):
                if item.get("directory") is True:
                    continue
                if item.get("directory") is not False or not item.get("id") or item.get("parentId") != folder_id:
                    raise RuntimeError("نوع یا مسیر یکی از موارد پوشه فاوا قابل تأیید نیست.")
                ids.add(str(item["id"]))
        return group_id, folder_id, tuple(sorted(ids))

    def delete_fava_files(self, preview):
        if self.preview_fava_cleanup() != preview:
            raise RuntimeError("محتویات فاوا تغییر کرده است. پیش‌نمایش را دوباره بگیرید.")
        group_id, _, ids = preview
        headers = self._file_manager_headers()
        deleted = 0
        for file_id in ids:
            try:
                self._response_data(
                    self.context.request.delete(
                        FILE_MANAGER_API + "File", headers=headers, max_redirects=0,
                        data={"ids": [file_id], "groupId": group_id},
                    ),
                    "حذف فایل از فاوا",
                )
            except Exception as error:
                raise RuntimeError(f"حذف پس از تأیید {deleted} فایل متوقف شد. {error}") from error
            deleted += 1
        return deleted

    @staticmethod
    def _unused_destination(folder: Path, name: str) -> Path:
        destination = folder / name
        counter = 1
        while destination.exists():
            destination = folder / f"{Path(name).stem}.{counter}{Path(name).suffix}"
            counter += 1
        return destination

    @staticmethod
    def _publish_download(temporary: Path, destination: Path, file_hash: str) -> None:
        if destination.exists():
            if fingerprint(destination) != file_hash:
                raise FileExistsError(f"نام مقصد دانلود اشغال شده است: {destination.name}")
            temporary.unlink(missing_ok=True)
            return
        if fingerprint(temporary) != file_hash:
            raise ValueError("محتوای فایل موقت با سابقه دانلود تطابق ندارد.")
        if os.name == "nt":
            os.rename(temporary, destination)
        else:
            os.link(temporary, destination)
            temporary.unlink()

    def _recover_downloads(self, connection, destination_dir: Path) -> tuple[int, int]:
        recovered = failed = 0
        for remote_id, file_hash, source, target, origin in pending_downloads(connection):
            destination = Path(target)
            if destination.parent != destination_dir:
                continue
            try:
                size_bytes = Path(source).stat().st_size
            except OSError:
                size_bytes = None
            try:
                self._publish_download(Path(source), destination, file_hash)
                complete_pending_download(connection, remote_id, file_hash, destination, origin)
            except Exception as error:
                failed += 1
                self._emit("error", f"بازیابی دانلود {destination.name} ناموفق بود: {error}")
                self._emit_activity(
                    "download",
                    destination.name,
                    "خطا",
                    f"بازیابی ناموفق: {error}",
                    size_bytes,
                )
            else:
                recovered += 1
                self._emit("success", f"دانلود بازیابی شد: {destination.name}")
                self._emit_activity(
                    "download",
                    destination.name,
                    "موفق",
                    "دانلود نیمه‌تمام بازیابی شد",
                    size_bytes,
                )
        return recovered, failed

    def download_files(
        self,
        records: list[dict],
        destination_dir: Path,
        environment: str,
        upload_dir: Path | None = None,
        allow_same_origin: bool = False,
        cancelled: threading.Event | None = None,
    ) -> dict:
        if self.transfers_paused.is_set():
            return {"downloaded": 0, "skipped": 0, "failed": 0}
        expected_origin = opposite_environment(environment)
        allowed_origins = {expected_origin}
        if allow_same_origin and environment == "thinclient":
            allowed_origins.add(environment)
        destination_dir = Path(destination_dir).resolve()
        destination_dir.mkdir(parents=True, exist_ok=True)
        with closing(open_state(self.profile_dir.parent / "state.db")) as connection:
            downloaded, failed = self._recover_downloads(connection, destination_dir)
        if not records:
            return {"downloaded": downloaded, "skipped": 0, "failed": failed}
        self._ensure_file_manager()
        api_base, headers = self._transfer_file_manager(environment)
        download_targets = None
        if self.use_fava:
            active_group = self._default_group_id(api_base, headers)
            download_targets = {
                (str(item.get("groupId") or active_group), str(item["id"])): in_fava
                for item, in_fava in self._download_items(api_base, headers, active_group)
                if item.get("directory") is not True and item.get("id")
            }
        connection = open_state(self.profile_dir.parent / "state.db")
        skipped = 0
        try:
            for record in records:
                if self.transfers_paused.is_set() or (cancelled is not None and cancelled.is_set()):
                    break
                display_name = str(
                    record.get("name") or record.get("remote_name") or "فایل نامشخص"
                )
                try:
                    raw_size = record.get("size")
                    size_bytes = int(raw_size) if raw_size is not None else None
                except (TypeError, ValueError):
                    size_bytes = None
                try:
                    parsed = parse_transfer_name(str(record.get("remote_name") or ""))
                    if not parsed or parsed[0] not in allowed_origins:
                        raise ValueError("منشأ فایل با محیط مقابل تطابق ندارد.")
                    if parsed[1] != record.get("name"):
                        raise ValueError("نام فایل دانلودی معتبر نیست.")
                    remote_id = str(record.get("remote_id") or "")
                    group_id = str(record.get("group_id") or "")
                    if not remote_id or not group_id:
                        raise ValueError("شناسه فایل دانلودی ناقص است.")
                    target = (group_id, remote_id)
                    if download_targets is not None and target not in download_targets:
                        raise ValueError("فایل در فهرست تأییدشده مدیریت فایل پیدا نشد.")
                    if downloaded_remote_id_exists(connection, remote_id):
                        skipped += 1
                        if remote_id not in self._reported_download_skips:
                            self._reported_download_skips.add(remote_id)
                            self._emit("info", f"قبلاً دانلود شده و نادیده گرفته شد: {parsed[1]}")
                            self._emit_activity(
                                "download",
                                parsed[1],
                                "تکراری",
                                "قبلاً با همین شناسه دانلود شده است",
                                size_bytes,
                            )
                        continue
                    endpoint = "File/DownloadFile"
                    if environment == "thinclient" and download_targets and download_targets[target]:
                        endpoint = "File/DownloadFileStream"
                    response = self.context.request.get(
                        api_base + endpoint,
                        headers=headers,
                        max_redirects=0,
                        params={"fileId": remote_id, "groupId": group_id},
                        timeout=120_000,
                    )
                    if not response.ok:
                        raise RuntimeError(f"دانلود با HTTP {response.status} ناموفق بود.")
                    content = unwrap_transfer_content(record["remote_name"], parsed[1], response.body())
                    file_hash = hashlib.sha256(content).hexdigest()
                    if downloaded_fingerprint_exists(connection, file_hash):
                        skipped += 1
                        if remote_id not in self._reported_download_skips:
                            self._reported_download_skips.add(remote_id)
                            self._emit("info", f"محتوای تکراری دانلود نشد: {parsed[1]}")
                            self._emit_activity(
                                "download",
                                parsed[1],
                                "تکراری",
                                "محتوای یکسان قبلاً دریافت شده است",
                                len(content),
                            )
                        continue
                    destination = self._unused_destination(destination_dir, parsed[1])
                    temporary = None
                    try:
                        with tempfile.NamedTemporaryFile(
                            dir=destination_dir, suffix=".part", delete=False
                        ) as stream:
                            temporary = Path(stream.name)
                            stream.write(content)
                            stream.flush()
                            os.fsync(stream.fileno())
                        stage_download(connection, remote_id, file_hash, temporary, destination, parsed[0])
                        staged_path = temporary
                        temporary = None
                    finally:
                        if temporary is not None:
                            temporary.unlink(missing_ok=True)
                    self._publish_download(staged_path, destination, file_hash)
                    complete_pending_download(
                        connection,
                        remote_id,
                        file_hash,
                        destination,
                        parsed[0],
                    )
                    downloaded += 1
                    self._emit("success", f"دانلود شد: {destination.name}")
                    self._emit_activity(
                        "download",
                        destination.name,
                        "موفق",
                        "فایل در پوشه مقصد ذخیره شد",
                        len(content),
                    )
                except Exception as error:
                    failed += 1
                    self._emit("error", f"دانلود ناموفق بود: {error}")
                    self._emit_activity(
                        "download", display_name, "خطا", str(error), size_bytes
                    )
        finally:
            connection.close()
        return {"downloaded": downloaded, "skipped": skipped, "failed": failed}

    def download_available_files(
        self,
        environment: str,
        destination_dir: Path,
        upload_dir: Path | None = None,
        allow_same_origin: bool = False,
        cancelled: threading.Event | None = None,
    ) -> dict:
        empty = {"downloaded": 0, "skipped": 0, "failed": 0}
        if self.transfers_paused.is_set() or (cancelled is not None and cancelled.is_set()):
            return empty
        if allow_same_origin:
            records = self.list_downloadable_files(
                environment, allow_same_origin=True
            )
        else:
            records = self.list_downloadable_files(environment)
        if cancelled is not None and cancelled.is_set():
            return empty
        if cancelled is not None:
            return self.download_files(
                records, destination_dir, environment, upload_dir,
                allow_same_origin=allow_same_origin, cancelled=cancelled,
            )
        if allow_same_origin:
            return self.download_files(
                records,
                destination_dir,
                environment,
                upload_dir,
                allow_same_origin=True,
            )
        return self.download_files(records, destination_dir, environment, upload_dir)

    def upload_history(self, *, clear=False):
        connection = open_state(self.profile_dir.parent / "state.db")
        try:
            if clear:
                return clear_upload_history(connection)
            return list_upload_history(connection)
        finally:
            connection.close()

    def close(self):
        context, self.context = self.context, None
        playwright, self.playwright = self.playwright, None
        self.page = None
        try:
            if context is not None and not self.context_closed:
                context.close()
        finally:
            self.context_closed = False
            if playwright is not None:
                playwright.stop()

