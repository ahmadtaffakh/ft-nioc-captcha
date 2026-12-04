"""Tkinter UI for collecting, labeling, training, and using FT CAPTCHA data."""

from __future__ import annotations

import io
import json
import os
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

from app_icon import apply_app_icon
from app_icon import icon_directory
from captcha_training import (
    import_labeled_batch,
    load_model,
    predict_batch,
    predict_image,
    read_batch_review_rows,
    read_labels,
    save_batch_review_label,
    save_labeled_sample,
    train_model,
)
from ft_browser import app_data_dir
from ft_runtime import (
    BrowserSession,
    DEFAULT_CAPTCHA_SELECTOR,
    RuntimeActivity,
    RuntimeLog,
    RuntimeResult,
    RuntimeStarted,
    capture_captcha_bytes,
)
from ft_settings import (
    APP_VERSION,
    OFFICE_VERSION,
    AppSettings,
    delete_credentials,
    delete_pargar_credentials,
    load_credentials,
    load_pargar_credentials,
    load_settings,
    save_credentials,
    save_pargar_credentials,
    save_settings,
)
from ft_pargar import (
    DEFAULT_MESSAGE,
    PargarClient,
    PargarError,
    PargarFolderMonitor,
    inspect_pargar_folder,
    list_pargar_history,
)


COLORS = {
    "background": "#F3F6FA",
    "surface": "#FFFFFF",
    "navy": "#17365D",
    "primary": "#245A92",
    "primary_active": "#1B4777",
    "text": "#1F2937",
    "muted": "#667085",
    "border": "#D0D5DD",
    "danger": "#B42318",
    "danger_active": "#912018",
    "success": "#15803D",
    "warning": "#D97706",
    "inactive": "#98A2B3",
    "log_background": "#111827",
    "log_text": "#E5E7EB",
}

AUTO_UPLOAD_INTERVAL_MS = 10_000
AUTO_SAVE_DELAY_MS = 3_000
UPLOAD_FOLDER_RULES = (
    "فقط فایل‌های مستقیم پوشه بررسی می‌شوند و زیرپوشه‌ها پیمایش نمی‌شوند.\n"
    "فایل‌های موقت .tmp، .part و .crdownload نادیده گرفته می‌شوند.\n"
    "فقط نتیجه صریحاً سالم اسکن به صف نهایی می‌رود و فایل موفق سپس به _uploaded منتقل می‌شود."
)
DOWNLOAD_FOLDER_RULES = (
    "فایل موجود بازنویسی نمی‌شود و دانلود تکراری بر اساس سابقه و SHA-256 کنترل می‌شود.\n"
    "فقط فایل‌های دارای منشأ معتبر و مطابق محیط اجرا دریافت می‌شوند."
)
PARGAR_FOLDER_RULES = (
    "فقط فایل‌های مستقیم پوشه بررسی می‌شوند و زیرپوشه‌ها پیمایش نمی‌شوند.\n"
    "فقط ZIP پایدار دارای CMF هم‌نام و delivery_intent=pargar_auto مجاز است.\n"
    "فایل‌های موقت و بسته‌های CAT-REQ، CAT-RSP و CAT-PKG رد می‌شوند."
)
ENVIRONMENT_LABELS = {
    "": "انتخاب نشده",
    "thinclient": "تین‌کلاینت",
    "intranet": "اینترانت",
}
ENVIRONMENT_CODES = {label: code for code, label in ENVIRONMENT_LABELS.items()}
TASK_LABELS = {
    "open": "بازکردن مرورگر",
    "close": "بستن مرورگر",
    "capture": "دریافت CAPTCHA",
    "refresh": "تازه‌سازی صفحه",
    "collect_batch": "دریافت گروهی CAPTCHA",
    "manual_login": "بازکردن صفحه ورود",
    "login": "ورود خودکار",
    "upload_folder": "آپلود فایل‌ها",
    "auto_upload_folder": "آپلود خودکار",
    "list_downloadable_files": "بروزرسانی فهرست دانلود",
    "download_files": "دانلود فایل‌های انتخابی",
    "download_available_files": "دانلود فایل‌های مجاز",
    "auto_download_files": "دانلود خودکار",
    "upload_history": "خواندن سابقه آپلود",
    "import_batch": "ورود نمونه‌ها",
    "train": "آموزش مدل",
    "predict": "پیش‌بینی CAPTCHA",
    "predict_batch": "آزمون مدل روی نمونه‌ها",
}


def _existing_directory(value: str) -> Path | None:
    if not value.strip():
        return None
    try:
        path = Path(value).expanduser()
        return path if path.is_dir() else None
    except OSError:
        return None


def _file_size(path) -> int | None:
    try:
        return Path(path).stat().st_size
    except (OSError, TypeError, ValueError):
        return None


def _format_file_size(size_bytes: int | None) -> str:
    if size_bytes is None or size_bytes < 0:
        return "—"
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return "—"


def _gregorian_to_jalali(year: int, month: int, day: int) -> tuple[int, int, int]:
    month_days = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    if year > 1600:
        jalali_year = 979
        year -= 1600
    else:
        jalali_year = 0
        year -= 621
    adjusted_year = year + 1 if month > 2 else year
    days = (
        365 * year
        + (adjusted_year + 3) // 4
        - (adjusted_year + 99) // 100
        + (adjusted_year + 399) // 400
        - 80
        + day
        + month_days[month - 1]
    )
    jalali_year += 33 * (days // 12053)
    days %= 12053
    jalali_year += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jalali_year += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jalali_month = 1 + days // 31
        jalali_day = 1 + days % 31
    else:
        jalali_month = 7 + (days - 186) // 30
        jalali_day = 1 + (days - 186) % 30
    return jalali_year, jalali_month, jalali_day


def _format_jalali_timestamp(timestamp: float | None = None) -> str:
    local = time.localtime(timestamp)
    year, month, day = _gregorian_to_jalali(
        local.tm_year, local.tm_mon, local.tm_mday
    )
    return (
        f"{year:04d}/{month:02d}/{day:02d} "
        f"{local.tm_hour:02d}:{local.tm_min:02d}:{local.tm_sec:02d}"
    )


def add_tooltip(widget, text: str, delay_ms: int = 500) -> None:
    """Attach a keyboard- and mouse-accessible tooltip to one Tk widget."""
    tooltip = None
    pending = None
    widget._tooltip_text = text

    def hide(_event=None):
        nonlocal tooltip, pending
        if pending is not None:
            widget.after_cancel(pending)
            pending = None
        if tooltip is not None:
            tooltip.destroy()
            tooltip = None

    def show():
        nonlocal tooltip, pending
        pending = None
        if tooltip is not None or not widget.winfo_exists():
            return
        tooltip = tk.Toplevel(widget)
        tooltip.wm_overrideredirect(True)
        tooltip.wm_attributes("-topmost", True)
        x = widget.winfo_rootx() + widget.winfo_width() - 12
        y = widget.winfo_rooty() + widget.winfo_height() + 6
        tooltip.wm_geometry(f"+{x}+{y}")
        tk.Label(
            tooltip,
            text=text,
            justify="right",
            background="#FFF8D6",
            foreground=COLORS["text"],
            relief="solid",
            borderwidth=1,
            padx=8,
            pady=5,
            font=("Tahoma", 9),
            wraplength=360,
        ).pack()

    def schedule(_event=None):
        nonlocal pending
        hide()
        pending = widget.after(delay_ms, show)

    widget.bind("<Enter>", schedule, add="+")
    widget.bind("<Leave>", hide, add="+")
    widget.bind("<FocusIn>", schedule, add="+")
    widget.bind("<FocusOut>", hide, add="+")
    widget.bind("<ButtonPress>", hide, add="+")


class CaptchaLabApp:
    transfers_paused = False
    def __init__(self, root: tk.Tk, *, office_mode: bool = False):
        self.root = root
        apply_app_icon(root)
        self.office_mode = office_mode
        self.version = OFFICE_VERSION if office_mode else APP_VERSION
        title = "FT Office" if office_mode else "آزمایشگاه CAPTCHA سامانه FT"
        self.root.title(f"{title} — نسخه {self.version}")
        self.root.geometry("980x720")
        self.root.minsize(860, 640)
        self.base_dir = app_data_dir()
        self.dataset_dir = self.base_dir / "captcha-data"
        self.batch_root = self.base_dir / "captcha-batches"
        self.model_dir = self.base_dir / "captcha-model"
        self.results = queue.Queue()
        self.callbacks = {}
        self.active_tasks = set()
        self.queued_browser_tasks = set()
        self.browser = BrowserSession(self.base_dir / "browser-profile", self.results, use_fava=True)
        self.pargar_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pargar-api")
        self.pargar_monitor = PargarFolderMonitor(
            self.base_dir,
            lambda level, message: self.results.put(
                RuntimeResult(
                    "pargar-log",
                    "pargar_log",
                    True,
                    {"level": level, "message": message},
                )
            ),
            on_sent=lambda path, mail_id: self.results.put(
                RuntimeResult(
                    "pargar-notification",
                    "pargar_sent",
                    True,
                    {
                        "filename": Path(path).name,
                        "mail_id": str(mail_id),
                        "size_bytes": _file_size(path),
                    },
                )
            ),
        )
        self.pargar_task_number = 0
        self.current_image = None
        self.preview_reference = None
        self.closing = False
        self.upload_task_id = None
        self.download_task_id = None
        self.auto_upload_suspended = True
        self.auto_upload_warning = None
        self.auto_download_suspended = True
        self.download_cancelled = threading.Event()
        self.auto_download_warning = None
        self.startup_warnings = []
        self.tray_icon = None

        try:
            settings = load_settings(self.base_dir)
        except ValueError as error:
            settings = AppSettings()
            self.startup_warnings.append(str(error))

        stored_username = ""
        stored_password = ""
        try:
            credentials = load_credentials(self.base_dir)
        except ValueError as error:
            self.startup_warnings.append(str(error))
        else:
            if credentials:
                stored_username, stored_password = credentials

        self.selector = tk.StringVar(value=settings.selector or DEFAULT_CAPTCHA_SELECTOR)
        self.label = tk.StringVar()
        self.sequence_length = tk.IntVar(value=settings.sequence_length)
        self.batch_count = tk.IntVar(value=settings.batch_count)
        self.reload_delay_seconds = tk.DoubleVar(value=settings.reload_delay_seconds)
        self.epochs = tk.IntVar(value=settings.epochs)
        self.minimum_confidence = tk.DoubleVar(value=settings.minimum_confidence)
        self.login_attempts = tk.IntVar(value=settings.login_attempts)
        self.captcha_submit_delay_seconds = tk.DoubleVar(value=settings.captcha_submit_delay_seconds)
        self.watch_dir = tk.StringVar(value=settings.watch_dir)
        self.max_files_per_run = tk.IntVar(value=settings.max_files_per_run)
        self.max_file_size_mb = tk.DoubleVar(value=settings.max_file_size_mb)
        self.auto_upload_enabled = tk.BooleanVar(value=settings.auto_upload_enabled)
        self.upload_interval_seconds = tk.IntVar(value=settings.upload_interval_seconds)
        self.upload_monitor_status = tk.StringVar(value="آپلود خودکار منتظر شروع نشست FT است.")
        self.environment_label = tk.StringVar(
            value=ENVIRONMENT_LABELS[settings.environment]
        )
        self.download_dir = tk.StringVar(value=settings.download_dir)
        self.auto_download_enabled = tk.BooleanVar(
            value=settings.auto_download_enabled
        )
        self.download_monitor_status = tk.StringVar(value="دانلود خودکار منتظر شروع نشست FT است.")
        self.thinclient_test_download = tk.BooleanVar(value=settings.thinclient_test_download)
        self.download_interval_seconds = tk.IntVar(
            value=settings.download_interval_seconds
        )
        self.pargar_base_url = tk.StringVar(value=settings.pargar_base_url)
        self.pargar_watch_dir = tk.StringVar(value=settings.pargar_watch_dir)
        self.pargar_message_template = tk.StringVar(value=settings.pargar_message_template or DEFAULT_MESSAGE)
        self.pargar_test_subject = tk.StringVar(value="ارسال آزمایشی پرگار")
        self.pargar_poll_seconds = tk.IntVar(value=settings.pargar_poll_seconds)
        self.pargar_message_max_pages = tk.IntVar(value=settings.pargar_message_max_pages)
        self.pargar_sender_json = tk.StringVar(value=settings.pargar_sender_json)
        self.pargar_recipients_json = tk.StringVar(value=settings.pargar_recipients_json)
        self.pargar_process_existing = tk.BooleanVar(value=settings.pargar_process_existing)
        self.pargar_username = tk.StringVar()
        self.pargar_token = tk.StringVar()
        self.pargar_credential_status = tk.StringVar(value="توکن پرگار ذخیره نشده است.")
        self.pargar_monitor_status = tk.StringVar(value="پایش متوقف است.")
        self.pargar_monitor_enabled = tk.BooleanVar(value=False)
        self.pargar_senders = []
        self.pargar_recipients = []
        self.pargar_sender_labels = {}
        self.pargar_recipient_labels = {}
        try:
            pargar_credentials = load_pargar_credentials(self.base_dir)
        except ValueError as error:
            self.startup_warnings.append(str(error))
        else:
            if pargar_credentials:
                self.pargar_username.set(pargar_credentials[0])
                self.pargar_token.set(pargar_credentials[1])
                self.pargar_credential_status.set("اطلاعات ورود پرگار با DPAPI ذخیره شده است.")
        self.remote_downloads = {}
        self.username = tk.StringVar(value=stored_username)
        self.password = tk.StringVar(value=stored_password)
        self.ft_credentials_stored = bool(stored_username)
        self.pargar_credentials_stored = bool(self.pargar_username.get())
        self.ft_connection_state = tk.StringVar(value="در حال بررسی")
        self.dashboard_login_last = tk.StringVar(value="هنوز نتیجه‌ای ثبت نشده است.")
        self.dashboard_upload_last = tk.StringVar(value="هنوز آپلودی ثبت نشده است.")
        self.dashboard_download_last = tk.StringVar(value="هنوز دانلودی ثبت نشده است.")
        self.dashboard_pargar_last = tk.StringVar(value="هنوز ارسالی ثبت نشده است.")
        self.dashboard_readiness = tk.StringVar()
        self.dashboard_canvases = {}
        self.dashboard_canvas_items = {}
        self.dashboard_animation_angle = 0
        self.dashboard_refresh_after = None
        self.pargar_test_filename = "ارسال آزمایشی"
        self.credential_status = tk.StringVar(
            value="اطلاعات ورود از ذخیرهٔ امن ویندوز بازیابی شد."
            if stored_username else "اطلاعات ورود هنوز ذخیره نشده است."
        )
        self.status = tk.StringVar(value="آماده")
        self.activity_status = tk.StringVar(value="آماده")
        self.current_work = tk.StringVar(value="—")
        self.configuration_summary = tk.StringVar()
        self.sample_count = tk.StringVar()

        self._build_ui()
        self.settings_save_pending = None
        for field in fields(AppSettings):
            variable = getattr(self, "environment_label" if field.name == "environment" else field.name)
            variable.trace_add("write", self._schedule_preferences_save)
            variable.trace_add("write", self._refresh_configuration_summary)
        self.pargar_monitor_status.trace_add("write", self._refresh_configuration_summary)
        self._refresh_configuration_summary()
        self._refresh_dashboard()
        if not self.startup_warnings:
            self._save_preferences(announce=False)
        for warning in self.startup_warnings:
            self._log("warning", warning)
        if stored_username:
            self._log("info", "اطلاعات ورود امن برای این حساب Windows بازیابی شد.")
        self._update_sample_count()
        self.root.after(100, self._poll_results)
        self.root.after(1000, self._refresh_pargar_monitor_ui)
        self.root.after(self._upload_interval_ms(), self._auto_upload_tick)
        self.root.after(self._download_interval_ms(), self._auto_download_tick)
        self.root.protocol("WM_DELETE_WINDOW", self._minimize_to_tray)
        self.root.after(250, self._login)

    def _build_ui(self):
        self._configure_styles()
        container = ttk.Frame(self.root, padding=(18, 14, 18, 10))
        container.pack(fill="both", expand=True)

        header = ttk.Frame(container, style="Header.TFrame", padding=(16, 12))
        header.pack(fill="x", pady=(0, 12))
        title_group = ttk.Frame(header, style="Header.TFrame")
        title_group.pack(side="right", fill="x", expand=True)
        ttk.Label(
            title_group,
            text=(
                "سامانه اداری انتقال فایل FT"
                if self.office_mode
                else "سامانه سازمانی مدیریت CAPTCHA و انتقال فایل FT"
            ),
            style="HeaderTitle.TLabel",
            anchor="e",
        ).pack(fill="x")
        ttk.Label(
            title_group,
            text=(
                "ورود خودکار، آپلود و دانلود فایل"
                if self.office_mode
                else "محیط کنترل، آموزش و آزمون ورود به سامانه"
            ),
            style="HeaderSubtitle.TLabel",
            anchor="e",
        ).pack(fill="x", pady=(3, 0))
        ttk.Label(
            header,
            text=f"نسخه {self.version}",
            style="VersionBadge.TLabel",
        ).pack(side="left", padx=(0, 12))
        self.exit_button = self._button(
            header,
            "خروج",
            self._exit_application,
            "برنامه و مرورگر را به‌طور کامل می‌بندد.",
            "Exit.TButton",
        )
        self.exit_button.pack(side="left")

        self.notebook = ttk.Notebook(container)
        self.dashboard_tab = ttk.Frame(self.notebook, padding=16)
        self.login_tab = ttk.Frame(self.notebook, padding=16)
        self.upload_tab = ttk.Frame(self.notebook, padding=16)
        self.download_tab = ttk.Frame(self.notebook, padding=16)
        self.pargar_tab = ttk.Frame(self.notebook, padding=16)
        self.pargar_log_tab = ttk.Frame(self.notebook, padding=16)
        self.pargar_history_tab = ttk.Frame(self.notebook, padding=16)
        self.browser_tab = ttk.Frame(self.notebook, padding=16)
        self.data_tab = ttk.Frame(self.notebook, padding=16)
        self.output_tab = ttk.Frame(self.notebook, padding=16)
        self.notebook.add(self.dashboard_tab, text="  کنترل‌پنل  ")
        self.notebook.add(self.login_tab, text="  ورود  ")
        self.notebook.add(self.upload_tab, text="  آپلود  ")
        self.notebook.add(self.download_tab, text="  دانلود  ")
        self._build_dashboard_tab()
        if not self.office_mode:
            self.notebook.add(self.browser_tab, text="  اتصال/CAPTCHA  ")
            self.notebook.add(self.data_tab, text="  آموزش  ")
        self.notebook.add(self.output_tab, text="  گزارش  ")
        self.notebook.add(self.pargar_tab, text="  پرگار  ")
        self.notebook.add(self.pargar_log_tab, text="  لاگ پرگار  ")
        self.notebook.add(self.pargar_history_tab, text="  تاریخچه پرگار  ")
        self.notebook.enable_traversal()

        if not self.office_mode:
            self._build_browser_tab()
            self._build_data_tab()
        self._build_login_tab()
        self._build_upload_tab()
        self._build_download_tab()
        self._build_pargar_tab()
        self._build_pargar_log_tab()
        self._build_pargar_history_tab()
        self._build_output_tab()

        status_bar = ttk.Frame(container, style="StatusBar.TFrame", padding=(10, 7))
        status_bar.pack(side="bottom", fill="x", pady=(10, 0))
        self.notebook.pack(fill="both", expand=True)
        status_bar.columnconfigure(1, weight=1)
        ttk.Label(
            status_bar, text="وضعیت اجرا:", style="StatusTitle.TLabel"
        ).grid(row=0, column=2, sticky="e")
        ttk.Label(
            status_bar,
            textvariable=self.activity_status,
            style="Activity.TLabel",
        ).grid(row=0, column=1, sticky="e", padx=8)
        self.status_progress = ttk.Progressbar(
            status_bar, style="Activity.Horizontal.TProgressbar",
            mode="indeterminate", length=80, maximum=24,
        )
        self.status_progress.grid(row=0, column=0, sticky="w")
        transfer_actions = ttk.Frame(status_bar)
        transfer_actions.grid(row=3, column=0, columnspan=3, sticky="e", pady=(5, 0))
        self.pause_transfers_button = self._button(
            transfer_actions, "توقف", self._pause_transfers,
            "آپلود و دانلود پس از پایان فایل جاری موقتاً متوقف می‌شوند.",
        )
        self.resume_transfers_button = self._button(
            transfer_actions, "شروع مجدد", self._resume_transfers,
            "پایش فعال آپلود و دانلود را از سر می‌گیرد.",
        )
        self.pause_transfers_button.grid(row=0, column=1, padx=4, sticky="ew")
        self.resume_transfers_button.grid(row=0, column=0, padx=4, sticky="ew")
        for column in (0, 1):
            transfer_actions.columnconfigure(column, weight=1, uniform="transfer_actions")
        self.resume_transfers_button.state(["disabled"])
        for row, title, value in (
            (1, "کار جاری:", self.current_work),
            (2, "آخرین پیام:", self.status),
        ):
            ttk.Label(status_bar, text=title, style="StatusTitle.TLabel").grid(
                row=row, column=2, sticky="e", pady=(3, 0)
            )
            ttk.Label(status_bar, textvariable=value, style="Status.TLabel", anchor="e").grid(
                row=row, column=0, columnspan=2, sticky="ew", padx=8, pady=(3, 0)
            )

    def _build_dashboard_tab(self):
        heading = ttk.Frame(self.dashboard_tab)
        heading.pack(fill="x", pady=(0, 8))
        ttk.Label(
            heading,
            text="کنترل‌پنل عملیات",
            font=("Tahoma", 15, "bold"),
            anchor="e",
        ).pack(fill="x")
        ttk.Label(
            heading,
            text="وضعیت زنده ورود و پایش‌های خودکار؛ برای شروع یا توقف روی کلید هر بخش کلیک کنید.",
            style="Muted.TLabel",
            anchor="e",
        ).pack(fill="x", pady=(4, 0))

        services = ttk.Frame(self.dashboard_tab)
        services.pack(fill="x")
        for column in range(4):
            services.columnconfigure(column, weight=1, uniform="dashboard_columns")

        cards = (
            ("login", "ورود به سامانه FT", self.dashboard_login_last, self._login),
            ("upload", "آپلود خودکار", self.dashboard_upload_last, self._toggle_dashboard_upload),
            ("download", "دانلود خودکار", self.dashboard_download_last, self._toggle_dashboard_download),
            ("pargar", "ارسال خودکار پرگار", self.dashboard_pargar_last, self._toggle_dashboard_pargar),
        )
        for index, (name, title, last_status, command) in enumerate(cards):
            self._build_dashboard_card(
                services, name, title, last_status, command,
                row=0, column=3 - index,
            )

        activity = ttk.LabelFrame(
            self.dashboard_tab,
            text="آخرین فعالیت‌های فایل و پیام",
            style="Card.TLabelframe",
            padding=(10, 7),
        )
        activity.pack(fill="both", pady=(6, 0))
        activity_actions = ttk.Frame(activity, style="Card.TFrame")
        activity_actions.pack(fill="x", pady=(0, 7))
        self.dashboard_open_upload_button = self._button(
            activity_actions,
            "بازکردن پوشه آپلود",
            self._open_upload_folder,
            "پوشه فعلی ورودی آپلود را در File Explorer باز می‌کند.",
        )
        self.dashboard_open_upload_button.pack(side="right", padx=(0, 5))
        self.dashboard_open_download_button = self._button(
            activity_actions,
            "بازکردن پوشه دانلود",
            self._open_download_folder,
            "پوشه فعلی مقصد دانلود را در File Explorer باز می‌کند.",
        )
        self.dashboard_open_download_button.pack(side="right", padx=5)
        self.dashboard_activity_tree = ttk.Treeview(
            activity,
            columns=(
                "time", "service", "name", "result", "size", "detail", "action"
            ),
            show="headings",
            height=6,
            selectmode="browse",
        )
        activity_scrollbar = ttk.Scrollbar(
            activity, orient="vertical", command=self.dashboard_activity_tree.yview
        )
        self.dashboard_activity_tree.configure(yscrollcommand=activity_scrollbar.set)
        for column, title, width, anchor in (
            ("time", "زمان", 125, "center"),
            ("service", "بخش", 65, "center"),
            ("name", "نام فایل/پیام", 175, "e"),
            ("result", "نتیجه", 95, "center"),
            ("size", "حجم", 75, "center"),
            ("detail", "توضیح", 260, "e"),
            ("action", "عملیات", 55, "center"),
        ):
            self.dashboard_activity_tree.heading(column, text=title)
            self.dashboard_activity_tree.column(column, width=width, anchor=anchor)
        for tag, background, foreground in (
            ("success", "#E8F7EE", "#126B3A"),
            ("error", "#FDECEC", "#9B1C1C"),
            ("warning", "#FFF4D6", "#8A4B08"),
            ("neutral", "#EEF2F6", "#475467"),
            ("active", "#E8F1FB", "#1F4F82"),
        ):
            self.dashboard_activity_tree.tag_configure(
                tag, background=background, foreground=foreground
            )
        activity_scrollbar.pack(side="left", fill="y")
        self.dashboard_activity_tree.pack(side="right", fill="both", expand=True)

        readiness = ttk.LabelFrame(
            self.dashboard_tab,
            text="آمادگی تنظیمات",
            style="Card.TLabelframe",
            padding=(14, 9),
        )
        readiness.pack(fill="x", pady=(12, 0))
        ttk.Label(
            readiness,
            textvariable=self.dashboard_readiness,
            style="Card.TLabel",
            anchor="e",
            justify="right",
        ).pack(fill="x")

    def _build_dashboard_card(self, parent, name, title, last_status, command, *, row, column):
        card = ttk.LabelFrame(
            parent, text=title, style="Card.TLabelframe", padding=(8, 7)
        )
        card.grid(row=row, column=column, sticky="nsew", padx=3, pady=3)
        control = ttk.Frame(card, style="Card.TFrame")
        control.pack(fill="x", pady=(0, 3))
        canvas = tk.Canvas(
            control, width=81, height=44, background=COLORS["surface"],
            highlightthickness=0, cursor="hand2",
        )
        canvas.pack(side="left", padx=(0, 8))
        shadow_left = canvas.create_oval(6, 9, 36, 39, fill="#B8C0CC", outline="")
        shadow_middle = canvas.create_rectangle(21, 9, 63, 39, fill="#B8C0CC", outline="")
        shadow_right = canvas.create_oval(48, 9, 78, 39, fill="#B8C0CC", outline="")
        track_left = canvas.create_oval(
            4, 5, 34, 35, fill=COLORS["inactive"], outline="#7C8798", width=1
        )
        track_middle = canvas.create_rectangle(
            19, 5, 61, 35, fill=COLORS["inactive"], outline=COLORS["inactive"]
        )
        track_right = canvas.create_oval(
            46, 5, 76, 35, fill=COLORS["inactive"], outline="#7C8798", width=1
        )
        track_highlight = canvas.create_line(19, 8, 61, 8, fill="#E4E7EC", width=2)
        knob_shadow = canvas.create_oval(10, 11, 34, 35, fill="#7C8798", outline="")
        knob = canvas.create_oval(
            7, 8, 31, 32, fill="#FFFFFF", outline="#D0D5DD", width=1
        )
        knob_highlight = canvas.create_arc(
            10, 10, 28, 25, start=20, extent=140, style="arc",
            outline="#FFFFFF", width=2,
        )
        status_group = ttk.Frame(control, style="Card.TFrame")
        status_group.pack(side="right", fill="x", expand=True)
        state = ttk.Label(
            status_group, text="در حال بررسی", style="Card.TLabel",
            anchor="e", width=11, font=("Tahoma", 9, "bold"),
        )
        state.pack(side="right", fill="x", expand=True)
        dot = tk.Label(
            status_group, text="●", background=COLORS["surface"],
            foreground=COLORS["warning"], font=("Tahoma", 11),
        )
        dot.pack(side="right", padx=(0, 6))
        canvas.bind("<Button-1>", lambda _event, action=command: action())
        add_tooltip(canvas, "برای شروع، توقف یا بررسی مجدد این بخش کلیک کنید.")
        self.dashboard_canvases[name] = canvas
        self.dashboard_canvas_items[name] = {
            "track": (track_left, track_middle, track_right),
            "track_shadow": (shadow_left, shadow_middle, shadow_right),
            "track_highlight": track_highlight,
            "knob_shadow": knob_shadow,
            "knob": knob,
            "knob_highlight": knob_highlight,
            "state": state,
            "dot": dot,
        }
        ttk.Label(
            card,
            textvariable=last_status,
            style="MutedCard.TLabel",
            anchor="center",
            justify="center",
            width=21,
            wraplength=158,
        ).pack(fill="x", pady=(4, 0))

    def _toggle_dashboard_upload(self):
        if self.auto_upload_enabled.get() and not self.auto_upload_suspended:
            self._stop_auto_upload()
        else:
            self._start_auto_upload()

    def _toggle_dashboard_download(self):
        if not self.auto_download_suspended and (
            self.auto_download_enabled.get() or self._same_origin_download_enabled()
        ):
            self._stop_auto_download()
        else:
            self._start_auto_download()

    def _toggle_dashboard_pargar(self):
        if self._pargar_preflight_pending():
            self._set_dashboard_last("pargar", "بررسی پوشه در حال انجام است؛ منتظر نتیجه بمانید.")
        elif self.pargar_monitor.running:
            self._stop_pargar_monitor()
        else:
            self._start_pargar_monitor()

    def _dashboard_service_states(self):
        upload_active = self.auto_upload_enabled.get() and not self.auto_upload_suspended
        download_active = not self.auto_download_suspended and (
            self.auto_download_enabled.get() or self._same_origin_download_enabled()
        )
        pargar_starting = self._pargar_preflight_pending()
        return {
            "login": {
                "متصل": ("متصل", COLORS["success"], True, False),
                "قطع": ("قطع", COLORS["danger"], False, False),
            }.get(
                self.ft_connection_state.get(),
                ("در حال بررسی", COLORS["warning"], None, True),
            ),
            "upload": (
                "در حال ارسال" if self.upload_task_id else "پایش فعال",
                COLORS["primary"], True, self.upload_task_id is not None,
            ) if upload_active else ("متوقف", COLORS["inactive"], False, False),
            "download": (
                "در حال دریافت" if self.download_task_id else "پایش فعال",
                COLORS["primary"], True, self.download_task_id is not None,
            ) if download_active else ("متوقف", COLORS["inactive"], False, False),
            "pargar": (
                "در حال بررسی" if pargar_starting else "پایش فعال",
                COLORS["warning"] if pargar_starting else COLORS["primary"],
                True, pargar_starting,
            ) if (self.pargar_monitor.running or pargar_starting) else (
                "خطا" if self.pargar_monitor_status.get() == "پایش شروع نشد." else "متوقف",
                COLORS["danger"] if self.pargar_monitor_status.get() == "پایش شروع نشد." else COLORS["inactive"],
                False, False,
            ),
        }

    def _refresh_dashboard(self):
        if self.closing or not self.root.winfo_exists():
            return
        self.dashboard_animation_angle = (self.dashboard_animation_angle + 12) % 360
        for name, (label, color, enabled, busy) in self._dashboard_service_states().items():
            canvas = self.dashboard_canvases.get(name)
            items = self.dashboard_canvas_items.get(name)
            if canvas is None or items is None:
                continue
            track_color = color if enabled is not False or name == "login" else "#98A2B3"
            shadow_color = {
                COLORS["primary"]: "#153E68",
                COLORS["success"]: "#0F5F31",
                COLORS["danger"]: "#7A271A",
                COLORS["warning"]: "#9A5B06",
                COLORS["inactive"]: "#667085",
            }.get(color, "#667085")
            highlight_color = {
                COLORS["primary"]: "#6F98C3",
                COLORS["success"]: "#55B878",
                COLORS["danger"]: "#E06A60",
                COLORS["warning"]: "#F6B94A",
                COLORS["inactive"]: "#D0D5DD",
            }.get(color, "#D0D5DD")
            for track in items["track"]:
                canvas.itemconfigure(track, fill=track_color, outline=track_color)
            for shadow in items["track_shadow"]:
                canvas.itemconfigure(shadow, fill=shadow_color)
            canvas.itemconfigure(items["track_highlight"], fill=highlight_color)
            if enabled is True:
                knob_coords = (50, 8, 74, 32)
                knob_shadow_coords = (53, 11, 77, 35)
                knob_highlight_coords = (53, 10, 71, 25)
            elif enabled is None:
                knob_coords = (29, 8, 53, 32)
                knob_shadow_coords = (32, 11, 56, 35)
                knob_highlight_coords = (32, 10, 50, 25)
            else:
                knob_coords = (7, 8, 31, 32)
                knob_shadow_coords = (10, 11, 34, 35)
                knob_highlight_coords = (10, 10, 28, 25)
            canvas.coords(items["knob"], *knob_coords)
            canvas.coords(items["knob_shadow"], *knob_shadow_coords)
            canvas.coords(items["knob_highlight"], *knob_highlight_coords)
            items["state"].configure(text=label, foreground=color)
            pulse = color
            if busy and (self.dashboard_animation_angle // 24) % 2:
                pulse = "#FBBF24"
            items["dot"].configure(foreground=pulse)

        def readiness(label, ready):
            return f"{'●' if ready else '○'} {label}"

        upload_ready = _existing_directory(self.watch_dir.get()) is not None
        download_ready = _existing_directory(self.download_dir.get()) is not None
        pargar_ready = _existing_directory(self.pargar_watch_dir.get()) is not None
        try:
            selected_sender = json.loads(self.pargar_sender_json.get() or "{}")
            selected_recipients = json.loads(self.pargar_recipients_json.get() or "[]")
            contacts_ready = bool(selected_sender and selected_recipients)
        except (TypeError, json.JSONDecodeError):
            contacts_ready = False
        self.dashboard_readiness.set(
            "    ".join((
                readiness("محیط اجرا", bool(self._environment_code())),
                readiness("پوشه آپلود", upload_ready),
                readiness("پوشه دانلود", download_ready),
                readiness("پوشه پرگار", pargar_ready),
            ))
            + "\n"
            + "    ".join((
                readiness("اطلاعات FT محفوظ", self.ft_credentials_stored),
                readiness("توکن پرگار محفوظ", self.pargar_credentials_stored),
                readiness("مخاطبان پرگار", contacts_ready),
            ))
        )
        self.dashboard_refresh_after = self.root.after(200, self._refresh_dashboard)

    @staticmethod
    def _dashboard_message(message):
        return f"{_format_jalali_timestamp()} — {message}"

    def _set_dashboard_last(self, service, message):
        variable = getattr(self, f"dashboard_{service}_last", None)
        if variable is not None:
            variable.set(self._dashboard_message(message))

    def _set_ft_connection(self, state, message=None):
        variable = getattr(self, "ft_connection_state", None)
        if variable is not None:
            variable.set(state)
        if message:
            self._set_dashboard_last("login", message)

    def _add_dashboard_activity(
        self, service, name, result, detail, size_bytes=None
    ):
        tree = getattr(self, "dashboard_activity_tree", None)
        if tree is None:
            return
        service_label, action = {
            "upload": ("آپلود", "↑"),
            "download": ("دانلود", "↓"),
            "pargar": ("پرگار", "✉"),
            "exchange": ("تبادل", "↔"),
        }.get(service, (service, "↔"))
        if result in {"موفق", "ارسال شد"}:
            tag = "success"
        elif result in {"خطا", "رد شد", "ردشده", "ناموفق"}:
            tag = "error"
        elif result in {"نامشخص", "نیازمند بررسی", "منتظر"}:
            tag = "warning"
        elif result in {"تکراری", "نادیده گرفته شد"}:
            tag = "neutral"
        else:
            tag = "active"
        tree.insert(
            "", 0,
            values=(
                _format_jalali_timestamp(),
                service_label,
                name,
                result,
                _format_file_size(size_bytes),
                detail,
                action,
            ),
            tags=(tag,),
        )
        rows = tree.get_children()
        for row in rows[50:]:
            tree.delete(row)

    def _configure_styles(self):
        self.root.configure(background=COLORS["background"])
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(".", font=("Tahoma", 10), foreground=COLORS["text"])
        style.configure("TFrame", background=COLORS["background"])
        style.configure("Card.TFrame", background=COLORS["surface"])
        style.configure("TLabel", background=COLORS["background"], foreground=COLORS["text"])
        style.configure("Header.TFrame", background=COLORS["navy"])
        style.configure(
            "HeaderTitle.TLabel",
            background=COLORS["navy"],
            foreground="#FFFFFF",
            font=("Tahoma", 13, "bold"),
        )
        style.configure(
            "HeaderSubtitle.TLabel",
            background=COLORS["navy"],
            foreground="#D7E3F1",
            font=("Tahoma", 9),
        )
        style.configure(
            "VersionBadge.TLabel",
            background="#DCE8F5",
            foreground=COLORS["navy"],
            font=("Tahoma", 9, "bold"),
            padding=(10, 5),
        )
        style.configure(
            "Card.TLabelframe",
            background=COLORS["surface"],
            bordercolor=COLORS["border"],
            relief="solid",
        )
        style.configure(
            "Card.TLabelframe.Label",
            background=COLORS["surface"],
            foreground=COLORS["navy"],
            font=("Tahoma", 10, "bold"),
        )
        style.configure("Card.TLabel", background=COLORS["surface"])
        style.configure(
            "MutedCard.TLabel",
            background=COLORS["surface"],
            foreground=COLORS["muted"],
            font=("Tahoma", 9),
        )
        style.configure(
            "Primary.TButton",
            background=COLORS["primary"],
            foreground="#FFFFFF",
            font=("Tahoma", 9, "bold"),
            padding=(14, 8),
            borderwidth=0,
        )
        style.map(
            "Primary.TButton",
            background=[("pressed", COLORS["primary_active"]), ("active", COLORS["primary_active"])],
        )
        style.configure(
            "Secondary.TButton",
            background="#E8EEF5",
            foreground=COLORS["navy"],
            font=("Tahoma", 9, "bold"),
            padding=(12, 8),
            borderwidth=0,
        )
        style.map("Secondary.TButton", background=[("active", "#D8E3EF")])
        style.configure(
            "Danger.TButton",
            background="#FEE4E2",
            foreground=COLORS["danger"],
            font=("Tahoma", 9, "bold"),
            padding=(12, 8),
            borderwidth=0,
        )
        style.map("Danger.TButton", background=[("active", "#FECDCA")])
        style.configure(
            "Exit.TButton",
            background=COLORS["danger"],
            foreground="#FFFFFF",
            font=("Tahoma", 9, "bold"),
            padding=(12, 8),
            borderwidth=0,
        )
        style.map(
            "Exit.TButton",
            background=[
                ("pressed", COLORS["danger_active"]),
                ("active", COLORS["danger_active"]),
            ],
            foreground=[("disabled", "#FFFFFF")],
        )
        style.configure("TNotebook", background=COLORS["background"], borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background="#E4EAF1",
            foreground=COLORS["muted"],
            font=("Tahoma", 9, "bold"),
            padding=(7, 8),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", COLORS["surface"]), ("active", "#DCE6F0")],
            foreground=[("selected", COLORS["navy"])],
        )
        style.configure("StatusBar.TFrame", background="#E8EEF5")
        style.configure(
            "Activity.Horizontal.TProgressbar",
            background=COLORS["primary"],
            troughcolor=COLORS["surface"],
        )
        style.configure(
            "StatusTitle.TLabel",
            background="#E8EEF5",
            foreground=COLORS["navy"],
            font=("Tahoma", 9, "bold"),
        )
        style.configure("Status.TLabel", background="#E8EEF5", foreground=COLORS["text"])
        style.configure(
            "Activity.TLabel",
            background="#E8EEF5",
            foreground=COLORS["primary"],
            font=("Tahoma", 9, "bold"),
        )
        style.configure(
            "StatusMuted.TLabel", background="#E8EEF5", foreground=COLORS["muted"]
        )

    def _button(self, parent, text, command, tooltip, style="Secondary.TButton"):
        button = ttk.Button(parent, text=text, command=command, style=style)
        add_tooltip(button, tooltip)
        return button

    def _build_monitor_controls(self, parent, status_variable, start_command, stop_command,
                                start_tooltip, stop_tooltip):
        controls = ttk.Frame(parent)
        ttk.Label(
            controls,
            textvariable=status_variable,
            anchor="e",
            font=("Tahoma", 9, "bold"),
        ).grid(row=0, column=2, sticky="ew", padx=(8, 4))
        start_button = self._button(
            controls, "شروع خودکار", start_command, start_tooltip, "Primary.TButton"
        )
        stop_button = self._button(
            controls, "توقف خودکار", stop_command, stop_tooltip
        )
        start_button.grid(row=0, column=1, sticky="ew", padx=4)
        stop_button.grid(row=0, column=0, sticky="ew", padx=4)
        controls.columnconfigure(2, weight=1)
        controls.columnconfigure((0, 1), weight=0, uniform="monitor_actions")
        stop_button.state(["disabled"])
        return controls, start_button, stop_button

    @staticmethod
    def _set_monitor_controls(status_variable, start_button, stop_button, active, message):
        status_variable.set(message)
        start_button.state(["disabled"] if active else ["!disabled"])
        stop_button.state(["!disabled"] if active else ["disabled"])

    def _update_transfer_monitor_ui(self, transfer, active, message):
        status_variable = getattr(self, f"{transfer}_monitor_status", None)
        start_button = getattr(self, f"{transfer}_start_button", None)
        stop_button = getattr(self, f"{transfer}_stop_button", None)
        if status_variable is not None and start_button is not None and stop_button is not None:
            self._set_monitor_controls(
                status_variable, start_button, stop_button, active, message
            )
        elif status_variable is not None:
            status_variable.set(message)

    def _refresh_configuration_summary(self, *_args):
        def value(variable, fallback="—"):
            try:
                current = variable.get()
            except tk.TclError:
                return fallback
            return current if str(current).strip() else fallback

        upload_mode = "خودکار" if self.auto_upload_enabled.get() else "دستی"
        download_mode = "خودکار" if self.auto_download_enabled.get() else "دستی"
        process_existing = "با فایل‌های موجود" if self.pargar_process_existing.get() else "فقط فایل‌های جدید"
        self.configuration_summary.set(
            f"محیط اجرا: {value(self.environment_label, 'تعیین نشده')}\n"
            f"آپلود — پوشه: {value(self.watch_dir)} | {upload_mode} | "
            f"هر {value(self.upload_interval_seconds)} ثانیه | "
            f"سقف: {value(self.max_files_per_run)} فایل، {value(self.max_file_size_mb)} MB\n"
            f"دانلود — پوشه: {value(self.download_dir)} | {download_mode} | "
            f"هر {value(self.download_interval_seconds)} ثانیه\n"
            f"پرگار — پوشه: {value(self.pargar_watch_dir)} | {process_existing} | "
            f"هر {value(self.pargar_poll_seconds)} ثانیه | {value(self.pargar_monitor_status)}"
        )

    def _build_browser_tab(self):
        connection = ttk.LabelFrame(
            self.browser_tab, text="اتصال به سامانه", style="Card.TLabelframe", padding=18
        )
        connection.pack(fill="x")
        ttk.Label(connection, text="Selector تصویر CAPTCHA", style="Card.TLabel").grid(
            row=0, column=0, sticky="e", padx=(10, 0)
        )
        selector_entry = ttk.Entry(connection, textvariable=self.selector, justify="left")
        selector_entry.grid(row=0, column=1, columnspan=3, sticky="ew", padx=10, pady=6)
        add_tooltip(selector_entry, "Selector عنصر تصویر CAPTCHA در صفحه ورود؛ در حالت عادی تغییر ندهید.")
        self._button(
            connection,
            "بازکردن مرورگر",
            self._open_browser,
            "مرورگر اختصاصی را با پروفایل ماندگار باز می‌کند.",
            "Primary.TButton",
        ).grid(row=1, column=1, padx=5, pady=10, sticky="ew")
        self._button(
            connection,
            "دریافت CAPTCHA",
            self._capture,
            "تصویر CAPTCHA فعلی را می‌خواند و در تب داده و آموزش نمایش می‌دهد.",
        ).grid(row=1, column=2, padx=5, pady=10, sticky="ew")
        self._button(
            connection,
            "تازه‌سازی صفحه",
            self._refresh,
            "صفحه ورود را Reload می‌کند تا CAPTCHA تازه ایجاد شود.",
        ).grid(row=1, column=3, padx=5, pady=10, sticky="ew")
        connection.columnconfigure(1, weight=2)
        connection.columnconfigure(2, weight=1)
        connection.columnconfigure(3, weight=1)

        batch = ttk.LabelFrame(
            self.browser_tab,
            text="دریافت خودکار CAPTCHA",
            style="Card.TLabelframe",
            padding=18,
        )
        batch.pack(fill="x", pady=(14, 0))
        ttk.Label(batch, text="تعداد تصاویر", style="Card.TLabel").grid(
            row=0, column=0, sticky="e", padx=8
        )
        count_input = ttk.Spinbox(
            batch, from_=1, to=10000, textvariable=self.batch_count, width=10, justify="center"
        )
        count_input.grid(row=0, column=1, sticky="w", padx=8, pady=8)
        add_tooltip(count_input, "تعداد CAPTCHAهایی که در Batch جاری دریافت می‌شوند.")
        ttk.Label(batch, text="تأخیر بعد از Reload (ثانیه)", style="Card.TLabel").grid(
            row=0, column=2, sticky="e", padx=8
        )
        delay_input = ttk.Spinbox(
            batch,
            from_=0,
            to=60,
            increment=0.5,
            textvariable=self.reload_delay_seconds,
            width=10,
            justify="center",
        )
        delay_input.grid(row=0, column=3, sticky="w", padx=8, pady=8)
        add_tooltip(delay_input, "فاصله بین Reload صفحه و خواندن CAPTCHA بعدی؛ مقدار مجاز صفر تا ۶۰ ثانیه.")
        self._button(
            batch,
            "شروع دریافت خودکار",
            self._collect_batch,
            "Batch جدید می‌سازد و CAPTCHAها را با تأخیر تعیین‌شده دریافت می‌کند.",
            "Primary.TButton",
        ).grid(row=1, column=2, padx=6, pady=10, sticky="ew")
        self._button(
            batch,
            "توقف عملیات",
            self.browser.cancel_batch,
            "دریافت خودکار را حتی در زمان انتظار بین Reloadها متوقف می‌کند.",
            "Danger.TButton",
        ).grid(row=1, column=3, padx=6, pady=10, sticky="ew")
        batch.columnconfigure(2, weight=1)
        batch.columnconfigure(3, weight=1)
        ttk.Label(
            self.browser_tab,
            text="مرورگر پس از بازشدن بین عملیات فعال می‌ماند و فقط هنگام خروج کامل بسته می‌شود.",
            style="MutedCard.TLabel",
        ).pack(anchor="e", pady=(12, 0))

    def _build_data_tab(self):
        labeling = ttk.LabelFrame(
            self.data_tab,
            text="پیش‌نمایش و برچسب‌گذاری",
            style="Card.TLabelframe",
            padding=18,
        )
        labeling.pack(fill="x")
        self.preview = ttk.Label(
            labeling,
            text="هنوز تصویری دریافت نشده است.",
            anchor="center",
            style="Card.TLabel",
        )
        self.preview.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(8, 18))
        ttk.Label(labeling, text="برچسب صحیح", style="Card.TLabel").grid(
            row=1, column=0, sticky="e", padx=8
        )
        label_entry = ttk.Entry(labeling, textvariable=self.label, width=20, justify="center")
        label_entry.grid(row=1, column=1, padx=8, pady=6)
        label_entry.bind("<Return>", lambda _event: self._save_sample())
        add_tooltip(label_entry, "عدد نمایش‌داده‌شده در CAPTCHA را با رقم فارسی یا انگلیسی وارد کنید.")
        ttk.Label(labeling, text="تعداد ارقام", style="Card.TLabel").grid(
            row=1, column=2, sticky="e", padx=8
        )
        length_input = ttk.Spinbox(
            labeling, from_=1, to=10, textvariable=self.sequence_length, width=8, justify="center"
        )
        length_input.grid(row=1, column=3, padx=8)
        add_tooltip(length_input, "طول دقیق رشته CAPTCHA در Dataset و مدل.")
        ttk.Label(labeling, textvariable=self.sample_count, style="Card.TLabel").grid(
            row=2, column=0, columnspan=4, sticky="e", padx=8, pady=(8, 2)
        )
        self.data_actions = ttk.Frame(labeling, style="Card.TFrame")
        self.data_actions.grid(
            row=3, column=0, columnspan=4, sticky="ew", pady=(8, 2)
        )
        self._button(
            self.data_actions,
            "ذخیره نمونه و برچسب",
            self._save_sample,
            "تصویر فعلی و برچسب معتبر را به Dataset اضافه می‌کند.",
            "Primary.TButton",
        ).grid(row=0, column=0, padx=5, sticky="ew")
        self._button(
            self.data_actions,
            "ورود Batch برچسب‌خورده",
            self._import_batch,
            "پوشه Batch تکمیل‌شده در Excel را اعتبارسنجی و وارد Dataset می‌کند.",
        ).grid(row=0, column=1, padx=5, sticky="ew")
        self._button(
            self.data_actions,
            "تست مدل روی Batch",
            self._predict_batch,
            "پیش‌بینی مدل را در ستون سوم labels.csv می‌نویسد و نرخ تطبیق را گزارش می‌کند.",
        ).grid(row=0, column=2, padx=5, sticky="ew")
        self._button(
            self.data_actions,
            "برچسب‌گذاری هوشمند و بازبینی",
            self._review_batch,
            "پیشنهاد مدل را نمایش می‌دهد؛ Enter برچسب را ذخیره و تصویر بعدی را باز می‌کند.",
            "Primary.TButton",
        ).grid(row=1, column=0, columnspan=3, padx=5, pady=(8, 0), sticky="ew")
        for column in range(3):
            self.data_actions.columnconfigure(column, weight=1, uniform="data_actions")
        labeling.columnconfigure(1, weight=1)
        labeling.columnconfigure(3, weight=1)

        training = ttk.LabelFrame(
            self.data_tab,
            text="آموزش و ارزیابی مدل",
            style="Card.TLabelframe",
            padding=18,
        )
        training.pack(fill="x", pady=(14, 0))
        ttk.Label(training, text="تعداد Epoch", style="Card.TLabel").grid(
            row=0, column=0, sticky="e", padx=8
        )
        epochs_input = ttk.Spinbox(
            training, from_=1, to=500, textvariable=self.epochs, width=10, justify="center"
        )
        epochs_input.grid(row=0, column=1, padx=8, pady=8)
        add_tooltip(epochs_input, "حداکثر دفعات آموزش؛ Early Stopping ممکن است زودتر آموزش را متوقف کند.")
        self.training_actions = ttk.Frame(training, style="Card.TFrame")
        self.training_actions.grid(
            row=1, column=0, columnspan=4, sticky="ew", pady=(10, 0)
        )
        self._button(
            self.training_actions,
            "آموزش مدل",
            self._train,
            "مدل را با Dataset فعلی آموزش می‌دهد و دقت اعتبارسنجی را گزارش می‌کند.",
            "Primary.TButton",
        ).grid(row=0, column=0, padx=5, sticky="ew")
        self._button(
            self.training_actions,
            "آزمون تصویر فعلی",
            self._predict_current,
            "مدل ذخیره‌شده را روی CAPTCHA فعلی اجرا می‌کند.",
        ).grid(row=0, column=1, padx=5, sticky="ew")
        for column in range(2):
            self.training_actions.columnconfigure(
                column, weight=1, uniform="training_actions"
            )
        training.columnconfigure(1, weight=1)

    def _build_login_tab(self):
        login = ttk.LabelFrame(
            self.login_tab,
            text="ورود به سامانه FT",
            style="Card.TLabelframe",
            padding=22,
        )
        login.pack(fill="x")
        ttk.Label(login, text="نام کاربری", style="Card.TLabel").grid(
            row=0, column=0, sticky="e", padx=8, pady=8
        )
        self.username_entry = ttk.Entry(
            login, textvariable=self.username, width=24, justify="left"
        )
        self.username_entry.grid(
            row=0, column=1, sticky="e", padx=8, pady=8
        )
        add_tooltip(self.username_entry, "نام کاربری سامانه؛ پس از ورود خودکار موفق می‌تواند امن ذخیره شود.")
        ttk.Label(login, text="رمز عبور", style="Card.TLabel").grid(
            row=1, column=0, sticky="e", padx=8, pady=8
        )
        self.password_entry = ttk.Entry(
            login, textvariable=self.password, show="●", width=24, justify="left"
        )
        self.password_entry.grid(
            row=1, column=1, sticky="e", padx=8, pady=8
        )
        for entry in (self.username_entry, self.password_entry):
            entry.bind("<Return>", lambda _event: self._login())
        add_tooltip(self.password_entry, "رمز در Log نمایش داده نمی‌شود و با Windows DPAPI محافظت می‌شود.")
        ttk.Label(login, text="حداقل اطمینان مدل", style="Card.TLabel").grid(
            row=2, column=0, sticky="e", padx=8, pady=8
        )
        confidence_input = ttk.Spinbox(
            login, from_=0.0, to=1.0, increment=0.05,
            textvariable=self.minimum_confidence, width=10, justify="center",
        )
        confidence_input.grid(row=2, column=1, sticky="w", padx=8, pady=8)
        add_tooltip(confidence_input, "حدس کم‌اطمینان در فیلد درج می‌شود و خودکار ارسال نمی‌شود.")
        ttk.Label(login, text="حداکثر تلاش ورود", style="Card.TLabel").grid(
            row=2, column=2, sticky="e", padx=8, pady=8
        )
        attempts_input = ttk.Spinbox(
            login,
            from_=1,
            to=20,
            textvariable=self.login_attempts,
            width=10,
            justify="center",
        )
        attempts_input.grid(row=2, column=3, sticky="w", padx=8, pady=8)
        add_tooltip(
            attempts_input,
            "حداکثر دفعات دریافت، تشخیص و ارسال CAPTCHA در ورود خودکار.",
        )
        ttk.Label(login, text="تأخیر ارسال CAPTCHA (ثانیه)", style="Card.TLabel").grid(
            row=3, column=0, sticky="e", padx=8, pady=8
        )
        submit_delay = ttk.Spinbox(
            login, from_=0, to=60, increment=1, width=10,
            textvariable=self.captcha_submit_delay_seconds, justify="center",
        )
        submit_delay.grid(row=3, column=1, sticky="w", padx=8, pady=8)
        add_tooltip(submit_delay, "فاصله بین درج حدس CAPTCHA و ارسال خودکار فرم؛ صفر تا ۶۰ ثانیه.")
        if self.office_mode:
            for child in login.grid_slaves():
                if int(child.grid_info()["row"]) in {2, 3}:
                    child.grid_remove()
            ttk.Label(
                login,
                text="تنظیمات پیش‌فرض ورود خودکار برای استفاده اداری اعمال می‌شود.",
                style="MutedCard.TLabel",
                anchor="e",
            ).grid(row=2, column=0, columnspan=4, sticky="ew", padx=8, pady=8)
        self.login_actions = ttk.Frame(login, style="Card.TFrame")
        self.login_actions.grid(
            row=4, column=0, columnspan=4, sticky="ew", pady=(10, 4)
        )
        self._button(
            self.login_actions,
            "ورود دستی",
            self._manual_login,
            "صفحه ورود را باز می‌کند تا اطلاعات و CAPTCHA را شخصاً وارد کنید.",
        ).grid(row=0, column=0, padx=5, sticky="ew")
        self._button(
            self.login_actions,
            "شروع",
            self._login,
            "با اطلاعات ورود وارد FT می‌شود و پایش‌های فعال انتقال را شروع می‌کند.",
            "Primary.TButton",
        ).grid(row=0, column=1, padx=5, sticky="ew")
        for column in range(2):
            self.login_actions.columnconfigure(
                column, weight=1, uniform="login_actions"
            )
        self.login_settings_actions = ttk.Frame(login, style="Card.TFrame")
        self.login_settings_actions.grid(
            row=5, column=0, columnspan=4, sticky="ew", pady=(4, 8)
        )
        self._button(
            self.login_settings_actions,
            "ذخیره تنظیمات غیرحساس",
            self._save_preferences,
            "فقط پوشه‌ها، بازه‌ها و گزینه‌های برنامه را ذخیره می‌کند؛ رمز و Token را ذخیره نمی‌کند.",
        ).grid(row=0, column=0, padx=5, sticky="ew")
        self._button(
            self.login_settings_actions,
            "پاک کردن اطلاعات ورود",
            self._forget_credentials,
            "Credential رمزگذاری‌شده را حذف و فیلدهای ورود را خالی می‌کند.",
            "Danger.TButton",
        ).grid(row=0, column=1, padx=5, sticky="ew")
        self._button(
            self.login_settings_actions,
            "ذخیره امن نام کاربری و رمز",
            self._save_entered_credentials,
            "نام کاربری و رمز فعلی را فوراً با Windows DPAPI ذخیره می‌کند.",
            "Primary.TButton",
        ).grid(row=0, column=2, padx=5, sticky="ew")
        for column in range(3):
            self.login_settings_actions.columnconfigure(
                column, weight=1, uniform="login_settings_actions"
            )
        ttk.Label(
            login,
            textvariable=self.credential_status,
            style="MutedCard.TLabel",
            anchor="e",
        ).grid(row=6, column=0, columnspan=4, sticky="ew", padx=8, pady=(8, 2))
        summary = ttk.LabelFrame(
            self.login_tab,
            text="خلاصه تنظیمات انتقال",
            style="Card.TLabelframe",
            padding=14,
        )
        summary.pack(fill="x", pady=(12, 0))
        ttk.Label(
            summary,
            textvariable=self.configuration_summary,
            style="Card.TLabel",
            anchor="e",
            justify="right",
            wraplength=900,
        ).pack(fill="x")
        ttk.Label(
            summary,
            text="اطلاعات ورود فقط با دکمه ذخیره امن یا پس از ورود خودکار موفق ذخیره می‌شود.",
            style="MutedCard.TLabel",
            anchor="e",
        ).pack(fill="x", pady=(8, 0))
        login.grid_anchor("e")

    def _build_pargar_tab(self):
        self.pargar_canvas = tk.Canvas(
            self.pargar_tab,
            background=COLORS["background"],
            highlightthickness=0,
            borderwidth=0,
        )
        pargar_scrollbar = ttk.Scrollbar(
            self.pargar_tab, orient="vertical", command=self.pargar_canvas.yview
        )
        self.pargar_canvas.configure(yscrollcommand=pargar_scrollbar.set)
        pargar_scrollbar.pack(side="left", fill="y")
        self.pargar_canvas.pack(side="right", fill="both", expand=True)
        content = ttk.Frame(self.pargar_canvas, padding=(8, 0, 8, 8))
        content_window = self.pargar_canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind(
            "<Configure>",
            lambda _event: self.pargar_canvas.configure(
                scrollregion=self.pargar_canvas.bbox("all")
            ),
        )
        self.pargar_canvas.bind(
            "<Configure>",
            lambda event: self.pargar_canvas.itemconfigure(content_window, width=event.width),
        )

        api = ttk.LabelFrame(content, text="اتصال پرگار", style="Card.TLabelframe", padding=12)
        api.pack(fill="x", pady=(0, 8))
        ttk.Label(api, text="نشانی پایه پرگار:").grid(row=0, column=3, sticky="e", padx=5, pady=4)
        url_entry = ttk.Entry(api, textvariable=self.pargar_base_url, justify="left")
        url_entry.grid(row=0, column=0, columnspan=3, sticky="ew", padx=5, pady=4)
        add_tooltip(url_entry, "نشانی سامانه تا مسیر Fonix، مانند https://server/Fonix")
        ttk.Label(api, text="نام کاربری:").grid(row=1, column=3, sticky="e", padx=5, pady=4)
        username_entry = ttk.Entry(
            api, textvariable=self.pargar_username, width=24, justify="left"
        )
        username_entry.grid(
            row=1, column=2, sticky="ew", padx=5, pady=4
        )
        add_tooltip(username_entry, "نام کاربری همان حسابی است که برای API Token پرگار استفاده می‌شود.")
        ttk.Label(api, text="API Token:").grid(row=1, column=1, sticky="e", padx=5, pady=4)
        token_entry = ttk.Entry(
            api, textvariable=self.pargar_token, show="*", width=24, justify="left"
        )
        token_entry.grid(
            row=1, column=0, sticky="ew", padx=5, pady=4
        )
        add_tooltip(token_entry, "توکن API در پرگار صادر می‌شود؛ این فیلد در تنظیمات عادی ذخیره نمی‌شود.")
        self._button(api, "راهنمای دریافت توکن", self._pargar_token_help,
                     "توکن طبق روال پرگار از کارپوشه دریافت می‌شود.").grid(row=2, column=3, padx=4, pady=4, sticky="ew")
        self._button(api, "ذخیره امن اطلاعات", self._save_pargar_secret,
                     "نام کاربری و توکن را با DPAPI ویندوز ذخیره می‌کند.").grid(row=2, column=2, padx=4, pady=4, sticky="ew")
        self._button(api, "تست اتصال و دریافت مخاطبین", self._test_pargar_connection,
                     "اعتبار توکن و دسترسی به فهرست فرستنده‌ها و گیرنده‌ها را بررسی می‌کند.",
                     "Primary.TButton").grid(row=2, column=0, columnspan=2, padx=4, pady=4, sticky="ew")
        ttk.Label(api, textvariable=self.pargar_credential_status, style="StatusMuted.TLabel").grid(
            row=3, column=0, columnspan=3, sticky="e", padx=5
        )
        self._button(api, "حذف اطلاعات ذخیره‌شده", self._forget_pargar_secret,
                     "نام کاربری و توکن ذخیره‌شده را از این رایانه حذف می‌کند.").grid(
            row=3, column=3, padx=4, pady=4, sticky="ew"
        )
        for column in range(4):
            api.columnconfigure(column, weight=1)

        paths = ttk.LabelFrame(content, text="پایش پوشه", style="Card.TLabelframe", padding=12)
        paths.pack(fill="x", pady=8)
        ttk.Label(paths, text="پوشه ورودی:").grid(row=0, column=2, sticky="e", padx=5)
        ttk.Entry(paths, textvariable=self.pargar_watch_dir, justify="left").grid(
            row=0, column=1, sticky="ew", padx=5, pady=4
        )
        self._button(paths, "انتخاب پوشه", self._browse_pargar_folder,
                     "پوشه‌ای را انتخاب کنید که فایل‌های جدید در آن قرار می‌گیرند.").grid(row=0, column=0, padx=5)
        ttk.Label(paths, text="فاصله پایش (ثانیه):").grid(row=1, column=2, sticky="e", padx=5)
        ttk.Spinbox(paths, from_=5, to=3600, textvariable=self.pargar_poll_seconds, width=8).grid(
            row=1, column=1, sticky="e", padx=5, pady=4
        )
        ttk.Checkbutton(paths, text="پردازش فایل‌های موجود هنگام شروع", variable=self.pargar_process_existing).grid(
            row=1, column=0, sticky="e", padx=5, pady=4
        )
        pargar_auto_check = ttk.Checkbutton(
            paths,
            text="پایش خودکار در این نشست",
            variable=self.pargar_monitor_enabled,
            command=self._toggle_pargar_monitor,
        )
        pargar_auto_check.grid(row=2, column=0, sticky="e", padx=5, pady=4)
        ttk.Label(paths, text="سقف متن (صفحه):").grid(row=2, column=2, sticky="e", padx=5)
        message_page_limit = ttk.Spinbox(
            paths, from_=1, to=100, textvariable=self.pargar_message_max_pages, width=8
        )
        message_page_limit.grid(row=2, column=1, sticky="e", padx=5, pady=4)
        add_tooltip(
            message_page_limit,
            "هر صفحه معادل ۲۰۰۰ نویسه است؛ متن بلندتر ارسال یا کوتاه نمی‌شود.",
        )
        add_tooltip(
            pargar_auto_check,
            "با فعال‌کردن، پایش پرگار شروع می‌شود؛ این انتخاب برای شروع خودکار برنامه ذخیره نمی‌شود.",
        )
        paths.columnconfigure(1, weight=1)

        contacts = ttk.LabelFrame(content, text="فرستنده و گیرندگان", style="Card.TLabelframe", padding=10)
        contacts.pack(fill="both", expand=True, pady=8)
        ttk.Label(contacts, text="فرستنده").grid(row=0, column=1, sticky="e", padx=4)
        ttk.Label(contacts, text="گیرندگان (چندانتخابی)").grid(row=0, column=0, sticky="e", padx=4)
        self.pargar_sender_list = tk.Listbox(contacts, height=5, exportselection=False)
        self.pargar_sender_list.grid(row=1, column=1, sticky="nsew", padx=4)
        self.pargar_recipient_list = tk.Listbox(contacts, height=5, selectmode="extended", exportselection=False)
        self.pargar_recipient_list.grid(row=1, column=0, sticky="nsew", padx=4)
        self.pargar_sender_list.bind("<<ListboxSelect>>", self._pargar_selection_changed)
        self.pargar_recipient_list.bind("<<ListboxSelect>>", self._pargar_selection_changed)
        contacts.columnconfigure(0, weight=1)
        contacts.columnconfigure(1, weight=1)
        contacts.rowconfigure(1, weight=1)
        search = ttk.Frame(contacts)
        search.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Label(search, text="نام گیرنده").pack(side="right", padx=4)
        self.pargar_recipient_search = ttk.Entry(search, justify="right")
        self.pargar_recipient_search.pack(side="right", fill="x", expand=True, padx=4)
        self._button(search, "جست‌وجوی گیرنده", self._test_pargar_connection,
                     "نام گیرنده را در پرگار جست‌وجو کنید. کادر خالی، مخاطبان منتخب را نشان می‌دهد.").pack(side="right")

        message = ttk.LabelFrame(content, text="ارسال آزمایشی", style="Card.TLabelframe", padding=10)
        message.pack(fill="x", pady=8)
        ttk.Label(message, text="موضوع:").grid(row=0, column=2, sticky="e", padx=4, pady=4)
        subject_entry = ttk.Entry(message, textvariable=self.pargar_test_subject, justify="right")
        subject_entry.grid(row=0, column=0, columnspan=2, sticky="ew", padx=4, pady=4)
        add_tooltip(subject_entry, "موضوعی که فقط برای ارسال آزمایشی واقعی استفاده می‌شود.")
        ttk.Label(message, text="متن:").grid(row=1, column=2, sticky="ne", padx=4, pady=4)
        self.pargar_test_body = scrolledtext.ScrolledText(
            message, height=3, wrap="word", font=("Tahoma", 9), padx=6, pady=4
        )
        self.pargar_test_body.grid(row=1, column=0, columnspan=2, sticky="ew", padx=4, pady=4)
        self.pargar_test_body.insert(
            "1.0", "این پیام برای بررسی ارسال آزمایشی پرگار ارسال شده است."
        )
        add_tooltip(self.pargar_test_body, "متن پیام آزمایشی؛ محتوای CMF و ارسال خودکار را تغییر نمی‌دهد.")
        self._button(
            message,
            "ارسال آزمایشی ZIP",
            self._send_pargar_test_zip,
            "ZIP معتبر دارای CMF را پس از تأیید نهایی برای مخاطبان منتخب ارسال می‌کند.",
            "Primary.TButton",
        ).grid(row=2, column=0, sticky="ew", padx=4, pady=(6, 2))
        message.columnconfigure((0, 1), weight=1)

        actions, self.pargar_start_button, self.pargar_stop_button = self._build_monitor_controls(
            content,
            self.pargar_monitor_status,
            self._start_pargar_monitor,
            self._stop_pargar_monitor,
            "ارسال خودکار فایل‌های پایدار و جدید را آغاز می‌کند.",
            "پایش پوشه پرگار را پس از پایان عملیات جاری متوقف می‌کند.",
        )
        actions.pack(fill="x", pady=(4, 0))

    def _pargar_selection_changed(self, _event=None):
        if not self.pargar_sender_labels and not self.pargar_recipient_labels:
            return
        self._persist_pargar_contacts()
        self._save_preferences(announce=False)

    def _forget_pargar_secret(self):
        try:
            removed = delete_pargar_credentials(self.base_dir)
        except OSError as error:
            self._log_pargar("error", f"حذف اطلاعات پرگار انجام نشد: {error}")
            return
        self.pargar_username.set("")
        self.pargar_token.set("")
        self.pargar_credentials_stored = False
        self.pargar_credential_status.set("اطلاعات پرگار از حافظه محلی حذف شد.")
        self._log_pargar("warning" if removed else "info", "اطلاعات ورود پرگار حذف شد." if removed else "اطلاعات ذخیره‌شده‌ای برای حذف وجود نداشت.")

    def _pargar_token_help(self):
        messagebox.showinfo(
            "دریافت API Token پرگار",
            "در کارپوشه پرگار وارد شوید، روی نام کاربری خود کلیک کنید و گزینه صدور توکن را بزنید. "
            "پس از واردکردن نام کاربری، گذرواژه و مدت اعتبار، توکن نمایش‌داده‌شده را در این صفحه وارد و ذخیره کنید. "
            "صدور خودکار توکن در وب‌سرویس مستند نشده است.",
        )

    def _save_pargar_secret(self):
        try:
            save_pargar_credentials(self.base_dir, self.pargar_username.get(), self.pargar_token.get())
        except (OSError, RuntimeError, ValueError) as error:
            self._log_pargar("error", f"ذخیره اطلاعات پرگار انجام نشد: {error}")
            messagebox.showerror("خطا", str(error))
            return
        self.pargar_credential_status.set("نام کاربری و توکن پرگار با DPAPI ویندوز ذخیره شدند.")
        self.pargar_credentials_stored = True
        self._log_pargar("success", "اطلاعات ورود پرگار به‌صورت محافظت‌شده ذخیره شد.")

    def _pargar_client(self):
        return PargarClient(
            self.pargar_base_url.get(), self.pargar_username.get(), self.pargar_token.get()
        )

    def _submit_pargar(self, operation, function, *args, success=None):
        self.pargar_task_number += 1
        task_id = f"{operation}-{self.pargar_task_number}"
        self.callbacks[task_id] = success
        self.queued_browser_tasks.add(task_id)
        self._mark_task_started(task_id)
        self._log_pargar("info", f"شروع عملیات پرگار: {operation}")
        future = self.pargar_executor.submit(function, *args)
        def completed(done):
            try:
                payload = done.result()
                result = RuntimeResult(task_id, operation, True, payload)
            except Exception as error:
                result = RuntimeResult(task_id, operation, False, str(error))
            self.results.put(result)
        future.add_done_callback(completed)

    def _test_pargar_connection(self):
        try:
            client = self._pargar_client()
        except (ValueError, PargarError) as error:
            messagebox.showerror("تنظیمات پرگار", str(error))
            return
        search = self.pargar_recipient_search.get().strip()

        def check():
            client.test_connection()
            senders = client.candidates(sender=True)
            recipients = client.candidates(search=search) if search else client.candidates()
            return senders, recipients
        self._submit_pargar("pargar_connection_test", check, success=self._show_pargar_candidates)

    def _show_pargar_candidates(self, payload):
        self.pargar_senders, self.pargar_recipients = payload
        self.pargar_sender_list.delete(0, "end")
        self.pargar_recipient_list.delete(0, "end")
        self.pargar_sender_labels.clear()
        self.pargar_recipient_labels.clear()
        sender_saved = None
        recipients_saved = set()
        try:
            sender_saved = json.loads(self.pargar_sender_json.get()) if self.pargar_sender_json.get() else None
            recipients_saved = {
                str(item.get("Contactid") or item.get("ContactId"))
                for item in json.loads(self.pargar_recipients_json.get())
            }
        except (TypeError, json.JSONDecodeError, AttributeError):
            pass
        saved_sender_id = str((sender_saved or {}).get("Contactid") or (sender_saved or {}).get("ContactId") or "")
        for index, item in enumerate(self.pargar_senders):
            label = str(item.get("text") or item.get("Name") or item.get("id") or "مخاطب بدون عنوان")
            self.pargar_sender_list.insert("end", label)
            contact_id = str(item.get("Contactid") or item.get("ContactId") or "")
            self.pargar_sender_labels[index] = item
            if contact_id and contact_id == saved_sender_id:
                self.pargar_sender_list.selection_set(index)
        for index, item in enumerate(self.pargar_recipients):
            label = str(item.get("text") or item.get("Name") or item.get("id") or "مخاطب بدون عنوان")
            self.pargar_recipient_list.insert("end", label)
            self.pargar_recipient_labels[index] = item
            contact_id = str(item.get("Contactid") or item.get("ContactId") or "")
            if contact_id and contact_id in recipients_saved:
                self.pargar_recipient_list.selection_set(index)
        self._log_pargar("success", f"اتصال پرگار برقرار شد؛ {len(self.pargar_senders)} فرستنده و {len(self.pargar_recipients)} گیرنده دریافت شد.")
        self.status.set("فهرست مخاطبین پرگار دریافت شد.")

    def _browse_pargar_folder(self):
        if self._choose_folder(self.pargar_watch_dir, "انتخاب پوشه ورودی پرگار"):
            self._log_pargar("info", f"قواعد پوشه انتخاب‌شده:\n{PARGAR_FOLDER_RULES}")
            messagebox.showinfo("قواعد پایش پرگار", PARGAR_FOLDER_RULES)

    def _send_pargar_test_zip(self):
        title = "ارسال آزمایشی ZIP"
        if self.pargar_monitor.running or self._pargar_test_send_pending():
            messagebox.showinfo(title, "ابتدا صبر کنید تا پایش یا ارسال فعلی پایان یابد.")
            return
        try:
            sender, receivers = self._selected_pargar_contacts()
            if not sender or not receivers:
                raise ValueError("یک فرستنده و حداقل یک گیرنده انتخاب کنید.")
            client = self._pargar_client()
            max_message_pages = self.pargar_message_max_pages.get()
            if not 1 <= max_message_pages <= 100:
                raise ValueError("سقف متن پیام پرگار باید بین ۱ تا ۱۰۰ صفحه باشد.")
        except (tk.TclError, ValueError, PargarError) as error:
            messagebox.showerror(title, str(error))
            return
        subject = self.pargar_test_subject.get().strip()
        body = self.pargar_test_body.get("1.0", "end-1c").strip()
        if not subject or not body:
            messagebox.showerror(title, "موضوع و متن ارسال آزمایشی نباید خالی باشند.")
            return
        selected = filedialog.askopenfilename(title=title, filetypes=[("ZIP", "*.zip")])
        if not selected:
            return
        path = Path(selected)
        self.pargar_test_size_bytes = _file_size(path)
        recipients = ", ".join(str(item.get("text") or item.get("Name") or item.get("id"))
                               for item in receivers)
        if not messagebox.askyesno(
            title,
            f"موضوع: {subject}\nفایل {path.name} واقعاً برای این گیرندگان ارسال شود؟\n{recipients}",
        ):
            return
        self._log_pargar(
            "info", f"ارسال آزمایشی تأیید شد؛ فایل: {path.name}، تعداد گیرندگان: {len(receivers)}"
        )
        self.pargar_test_filename = path.name
        self._submit_pargar(
            "pargar_test_send", self.pargar_monitor.send_test_zip,
            path, client, sender, receivers, body, subject, body,
            max_message_pages,
            success=self._show_pargar_test_sent,
        )

    def _show_pargar_test_sent(self, mail_id):
        message = f"پیام آزمایشی پرگار ارسال شد. شناسه پیام {mail_id}"
        self._add_dashboard_activity(
            "pargar", getattr(self, "pargar_test_filename", "ارسال آزمایشی"),
            "ارسال شد", f"شناسه پیام: {mail_id}",
            getattr(self, "pargar_test_size_bytes", None),
        )
        self._set_dashboard_last("pargar", message)
        self._log_pargar("success", message)
        self.status.set(message)

    def _show_pargar_sent_notification(self, payload):
        self._add_dashboard_activity(
            "pargar", payload["filename"], "ارسال شد",
            f"شناسه پیام: {payload['mail_id']}",
            payload.get("size_bytes"),
        )
        self._set_dashboard_last(
            "pargar", f"ارسال {payload['filename']} با شناسه {payload['mail_id']}"
        )
        current = getattr(self, "pargar_notification", None)
        if current is not None and current.winfo_exists():
            current.destroy()

        notification = tk.Toplevel(self.root)
        self.pargar_notification = notification
        notification.overrideredirect(True)
        notification.attributes("-topmost", True)
        notification.configure(background="#166534")

        frame = tk.Frame(notification, background="#166534", padx=14, pady=10)
        frame.pack(fill="both", expand=True)
        tk.Label(
            frame, text="ارسال به پرگار با موفقیت انجام شد", background="#166534",
            foreground="white", font=("Tahoma", 10, "bold"), anchor="e",
        ).pack(fill="x")
        tk.Label(
            frame,
            text=f"{payload['filename']}\nشناسه پیام: {payload['mail_id']}",
            background="#166534", foreground="white", font=("Tahoma", 9),
            anchor="e", justify="right",
        ).pack(fill="x", pady=(5, 0))

        notification.update_idletasks()
        x = notification.winfo_screenwidth() - notification.winfo_width() - 16
        y = notification.winfo_screenheight() - notification.winfo_height() - 64
        notification.geometry(f"+{max(0, x)}+{max(0, y)}")

        def close_notification():
            if notification.winfo_exists():
                notification.destroy()
            if self.pargar_notification is notification:
                self.pargar_notification = None

        self.root.after(4000, close_notification)

    def _pargar_test_send_pending(self):
        return any(task.startswith("pargar_test_send-") for task in self.queued_browser_tasks)

    def _pargar_preflight_pending(self):
        return any(task.startswith("pargar_preflight-") for task in self.queued_browser_tasks)

    def _selected_pargar_contacts(self):
        sender_selection = self.pargar_sender_list.curselection()
        receiver_selection = self.pargar_recipient_list.curselection()
        sender = self.pargar_sender_labels.get(sender_selection[0]) if sender_selection else None
        receivers = [self.pargar_recipient_labels[index] for index in receiver_selection]
        return sender, receivers

    def _persist_pargar_contacts(self):
        sender, receivers = self._selected_pargar_contacts()
        def compact(item):
            if not item:
                return {}
            return {
                "Contactid": item.get("Contactid") or item.get("ContactId"),
                "id": item.get("id"),
                "text": item.get("text") or item.get("Name"),
                "IsGroup": item.get("IsGroup"),
            }
        self.pargar_sender_json.set(json.dumps(compact(sender), ensure_ascii=False))
        self.pargar_recipients_json.set(json.dumps([compact(item) for item in receivers], ensure_ascii=False))
        return sender, receivers

    def _start_pargar_monitor(self):
        if self._pargar_test_send_pending() or self._pargar_preflight_pending():
            messagebox.showinfo("شروع پایش پرگار", "ابتدا صبر کنید تا عملیات جاری پرگار پایان یابد.")
            return
        try:
            settings = self._current_settings()
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("شروع پایش پرگار", str(error))
            self.pargar_monitor_enabled.set(False)
            return
        self.pargar_monitor_enabled.set(True)
        self.pargar_monitor_status.set("در حال بررسی پوشه...")
        self.pargar_start_button.state(["disabled"])
        self._submit_pargar(
            "pargar_preflight", inspect_pargar_folder, Path(settings.pargar_watch_dir),
            success=self._after_pargar_preflight,
        )

    def _after_pargar_preflight(self, summary):
        self._set_dashboard_last(
            "pargar", f"بررسی پوشه: {summary['ready']} آماده، {summary['rejected']} ردشده"
        )
        self._log_pargar(
            "success" if summary["ready"] else "warning",
            f"بررسی پوشه پرگار: {summary['zip_files']} فایل ZIP؛ "
            f"آماده ارسال: {summary['ready']}، ردشده: {summary['rejected']}",
        )
        for reason, count in summary["reasons"].items():
            self._log_pargar("warning", f"ردشده ({count} فایل): {reason}")
        try:
            settings = self._current_settings()
            sender, receivers = self._persist_pargar_contacts()
            if not sender or not receivers:
                raise ValueError("یک فرستنده و حداقل یک گیرنده انتخاب کنید.")
            client = self._pargar_client()
            if not self._save_preferences(announce=False):
                self.pargar_monitor_enabled.set(False)
                return
            save_pargar_credentials(self.base_dir, self.pargar_username.get(), self.pargar_token.get())
            self.pargar_credentials_stored = True
            self.pargar_monitor.start(
                folder=Path(settings.pargar_watch_dir), client=client, sender=sender,
                receivers=receivers, template=settings.pargar_message_template,
                interval=settings.pargar_poll_seconds, process_existing=settings.pargar_process_existing,
                max_message_pages=settings.pargar_message_max_pages,
            )
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("شروع پایش پرگار", str(error))
            self.pargar_monitor_enabled.set(False)
            self.pargar_monitor_status.set("پایش شروع نشد.")
            return
        self.pargar_monitor_status.set("پایش فعال است.")
        self.pargar_start_button.state(["disabled"])
        self.pargar_stop_button.state(["!disabled"])

    def _stop_pargar_monitor(self):
        self.pargar_monitor_enabled.set(False)
        self.pargar_monitor.stop()
        self.pargar_monitor_status.set("در حال توقف...")
        self.pargar_stop_button.state(["disabled"])

    def _toggle_pargar_monitor(self):
        if self.pargar_monitor_enabled.get():
            self._start_pargar_monitor()
        else:
            self._stop_pargar_monitor()

    def _refresh_pargar_monitor_ui(self):
        if not self.pargar_monitor.running and not self._pargar_preflight_pending():
            self.pargar_monitor_enabled.set(False)
            self.pargar_monitor_status.set("پایش متوقف است.")
            self.pargar_start_button.state(["!disabled"])
            self.pargar_stop_button.state(["disabled"])
        self.root.after(1000, self._refresh_pargar_monitor_ui)

    def _build_pargar_history_tab(self):
        toolbar = ttk.Frame(self.pargar_history_tab)
        toolbar.pack(fill="x", pady=(0, 10))
        ttk.Label(
            toolbar, text="تاریخچه مستقل ارسال به پرگار", font=("Tahoma", 10, "bold")
        ).pack(side="right")
        self._button(
            toolbar,
            "به‌روزرسانی تاریخچه",
            self._load_pargar_history,
            "آخرین وضعیت پیام‌های ثبت‌شده در State پرگار را نمایش می‌دهد.",
        ).pack(side="left")
        self._button(
            toolbar,
            "پاک کردن سوابق پرگار",
            self._clear_pargar_history,
            "سوابق فعلی را از تاریخچه پنهان می‌کند و کنترل ارسال تکراری را حفظ می‌کند.",
            "Danger.TButton",
        ).pack(side="left", padx=8)

        columns = ("updated_at", "status", "notice_id", "source", "mail_id", "detail")
        self.pargar_history_tree = ttk.Treeview(
            self.pargar_history_tab, columns=columns, show="headings", selectmode="browse"
        )
        headings = {
            "updated_at": "زمان",
            "status": "وضعیت",
            "notice_id": "شناسه ابلاغیه",
            "source": "فایل ZIP",
            "mail_id": "شناسه پیام",
            "detail": "جزئیات",
        }
        widths = {
            "updated_at": 135, "status": 90, "notice_id": 170,
            "source": 220, "mail_id": 120, "detail": 260,
        }
        for column in columns:
            self.pargar_history_tree.heading(column, text=headings[column], anchor="center")
            self.pargar_history_tree.column(column, width=widths[column], anchor="center")
        scrollbar = ttk.Scrollbar(
            self.pargar_history_tab, orient="vertical", command=self.pargar_history_tree.yview
        )
        self.pargar_history_tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="left", fill="y")
        self.pargar_history_tree.pack(fill="both", expand=True)

    def _load_pargar_history(self):
        self._submit_pargar(
            "pargar_history", list_pargar_history, self.base_dir,
            success=self._display_pargar_history,
        )

    def _clear_pargar_history(self):
        self._submit_pargar(
            "pargar_history", lambda: list_pargar_history(self.base_dir, clear=True),
            success=self._display_pargar_history,
        )

    def _display_pargar_history(self, records):
        labels = {
            "sent": "موفق",
            "sending": "در حال ارسال",
            "failed": "ناموفق",
            "ambiguous": "نیازمند بررسی",
        }
        for item in self.pargar_history_tree.get_children():
            self.pargar_history_tree.delete(item)
        for notice_id, source_path, status, mail_id, detail, updated_at in records:
            changed_at = _format_jalali_timestamp(updated_at)
            self.pargar_history_tree.insert(
                "", "end", values=(
                    changed_at,
                    labels.get(status, status),
                    notice_id or "—",
                    Path(source_path).name,
                    mail_id or "—",
                    detail or "—",
                ),
            )
        self.status.set(f"تاریخچه پرگار: {len(records)} رکورد")

    def _build_pargar_log_tab(self):
        toolbar = ttk.Frame(self.pargar_log_tab)
        toolbar.pack(fill="x", pady=(0, 10))
        ttk.Label(
            toolbar,
            text="لاگ مستقل و تشخیصی پرگار",
            font=("Tahoma", 10, "bold"),
        ).pack(side="right")
        self._button(
            toolbar,
            "کپی لاگ پرگار",
            self._copy_pargar_log,
            "همه پیام‌های تشخیصی پرگار را در Clipboard کپی می‌کند.",
        ).pack(side="left")
        self._button(
            toolbar,
            "پاک کردن نمایش",
            self._clear_pargar_log,
            "فقط متن قابل‌مشاهده لاگ پرگار را پاک می‌کند و State را تغییر نمی‌دهد.",
            "Danger.TButton",
        ).pack(side="left", padx=8)
        self.pargar_output = self._create_log_widget(
            self.pargar_log_tab,
            "این خروجی فقط رویدادهای پرگار را نشان می‌دهد و اطلاعات ورود در آن ثبت نمی‌شود.",
        )
        folder = self.pargar_watch_dir.get().strip() or "تنظیم نشده"
        existing = "بله" if self.pargar_process_existing.get() else "خیر"
        self._log_pargar("info", "لاگ پرگار آماده است؛ Token و نام کاربری ثبت نمی‌شوند.")
        self._log_pargar(
            "info",
            f"پوشه پایش: {folder} | فاصله پایش: {self.pargar_poll_seconds.get()} ثانیه | "
            f"پردازش فایل‌های موجود: {existing}",
        )
        self._log_pargar(
            "info",
            "قواعد فعال: فقط ZIP پایدار با CMF هم‌نام و delivery_intent=pargar_auto بررسی می‌شود.",
        )

    def _create_log_widget(self, parent, tooltip):
        output = scrolledtext.ScrolledText(
            parent,
            wrap="word",
            state="disabled",
            font=("Tahoma", 10),
            background=COLORS["log_background"],
            foreground=COLORS["log_text"],
            insertbackground="#FFFFFF",
            selectbackground="#365C8D",
            selectforeground="#FFFFFF",
            relief="flat",
            borderwidth=0,
            padx=14,
            pady=12,
        )
        output.pack(fill="both", expand=True)
        output.tag_configure("info", foreground="#7CC4FF")
        output.tag_configure("success", foreground="#6CE9A6")
        output.tag_configure("warning", foreground="#FEC84B")
        output.tag_configure("error", foreground="#FDA29B")
        add_tooltip(output, tooltip)
        return output

    def _build_output_tab(self):
        toolbar = ttk.Frame(self.output_tab)
        toolbar.pack(fill="x", pady=(0, 10))
        ttk.Label(
            toolbar,
            text="گزارش زمان‌دار عملیات",
            font=("Tahoma", 10, "bold"),
        ).pack(side="right")
        self._button(
            toolbar,
            "کپی کل خروجی",
            self._copy_log,
            "همه پیام‌ها را برای ارسال به پشتیبانی یا ایجنت در Clipboard کپی می‌کند.",
        ).pack(side="left")
        self._button(
            toolbar,
            "گزارش آپلودها",
            self._load_upload_history,
            "سوابق قابل‌نمایش را با تفکیک وضعیت نشان می‌دهد.",
        ).pack(side="left", padx=8)
        self._button(
            toolbar,
            "پاک کردن سوابق آپلود",
            self._clear_upload_history,
            "سوابق فعلی را از گزارش پنهان می‌کند و کنترل ارسال تکراری را حفظ می‌کند.",
            "Danger.TButton",
        ).pack(side="left", padx=8)
        self._button(
            toolbar,
            "پاک کردن نمایش",
            self._clear_log,
            "فقط متن قابل‌مشاهده را پاک می‌کند و اثری بر فایل‌ها یا تنظیمات ندارد.",
            "Danger.TButton",
        ).pack(side="left", padx=8)
        self.output = self._create_log_widget(
            self.output_tab,
            "متن خروجی قابل انتخاب و کپی است؛ رمز عبور هرگز در این بخش ثبت نمی‌شود.",
        )
        self._log("info", "برنامه آماده است؛ مرورگر در تمام عملیات باز می‌ماند.")

    def _load_upload_history(self):
        self._submit(
            "upload_history",
            self.browser.upload_history,
            success=self._display_upload_history,
        )

    def _clear_upload_history(self):
        self._submit(
            "upload_history",
            lambda: self.browser.upload_history(clear=True),
            success=self._display_upload_history,
        )

    def _display_upload_history(self, records):
        labels = {
            "queued": "ارسال نهایی موفق",
            "uploaded": "در انتظار اسکن",
            "rejected": "ردشده",
            "unknown": "نتیجه نامشخص",
        }
        counts = {status: 0 for status in labels}
        for _, status, _ in records:
            counts[status] = counts.get(status, 0) + 1
        self._log(
            "info",
            "گزارش کل سوابق — "
            f"موفق: {counts['queued']}، در انتظار اسکن: {counts['uploaded']}، "
            f"ردشده: {counts['rejected']}، نامشخص: {counts['unknown']}",
        )
        if not records:
            self._log("info", "هنوز سابقه‌ای ثبت نشده است.")
        for source_path, status, updated_at in records:
            changed_at = _format_jalali_timestamp(updated_at)
            self._log(
                "success" if status == "queued" else "warning",
                f"{changed_at} | {labels.get(status, status)} | {source_path}",
            )
        self.status.set(f"گزارش {len(records)} سابقه نمایش داده شد.")

    def _build_upload_tab(self):
        upload = ttk.LabelFrame(
            self.upload_tab,
            text="انتخاب و انتقال فایل‌ها",
            style="Card.TLabelframe",
            padding=22,
        )
        upload.pack(fill="x")
        ttk.Label(upload, text="محیط اجرا", style="Card.TLabel").grid(
            row=0, column=0, sticky="e", padx=8, pady=10
        )
        self.upload_environment = ttk.Combobox(
            upload,
            textvariable=self.environment_label,
            values=list(ENVIRONMENT_LABELS.values()),
            state="readonly",
            width=24,
            justify="right",
        )
        self.upload_environment.grid(row=0, column=1, sticky="e", padx=8, pady=10)
        self.upload_environment.bind("<<ComboboxSelected>>", lambda _event: self._save_preferences(False))
        add_tooltip(self.upload_environment, "محیط نامشخص اجازه آپلود یا دانلود نمی‌دهد.")
        ttk.Label(upload, text="پوشه ورودی", style="Card.TLabel").grid(
            row=1, column=0, sticky="e", padx=8, pady=10
        )
        folder_entry = ttk.Entry(upload, textvariable=self.watch_dir, justify="left")
        folder_entry.grid(row=1, column=1, columnspan=2, sticky="ew", padx=8, pady=10)
        add_tooltip(folder_entry, "فقط فایل‌های ریشه این پوشه بررسی می‌شوند؛ زیرپوشه‌ها نادیده گرفته می‌شوند.")
        folder_actions = ttk.Frame(upload, style="Card.TFrame")
        folder_actions.grid(row=1, column=3, padx=6, pady=10, sticky="ew")
        folder_actions.columnconfigure((0, 1), weight=1, uniform="upload_folder")
        self._button(
            folder_actions,
            "انتخاب پوشه",
            self._choose_upload_folder,
            "پوشه حاوی فایل‌های آماده ارسال را انتخاب می‌کند.",
        ).grid(row=0, column=1, padx=(3, 0), sticky="ew")
        self._button(
            folder_actions,
            "بازکردن پوشه",
            self._open_upload_folder,
            "پوشه ورودی فعلی آپلود را در File Explorer باز می‌کند.",
        ).grid(row=0, column=0, padx=(0, 3), sticky="ew")
        ttk.Label(upload, text="حداکثر فایل در هر اجرا", style="Card.TLabel").grid(
            row=2, column=0, sticky="e", padx=8, pady=10
        )
        count_input = ttk.Spinbox(
            upload,
            from_=0,
            to=10000,
            textvariable=self.max_files_per_run,
            width=12,
            justify="center",
        )
        count_input.grid(row=2, column=1, sticky="w", padx=8, pady=10)
        add_tooltip(count_input, "صفر یعنی بدون محدودیت تعداد؛ فایل‌ها به ترتیب نام پردازش می‌شوند.")
        ttk.Label(upload, text="حداکثر حجم هر فایل (MB)", style="Card.TLabel").grid(
            row=2, column=2, sticky="e", padx=8, pady=10
        )
        size_input = ttk.Spinbox(
            upload,
            from_=0,
            to=100000,
            increment=1,
            textvariable=self.max_file_size_mb,
            width=12,
            justify="center",
        )
        size_input.grid(row=2, column=3, sticky="w", padx=8, pady=10)
        add_tooltip(size_input, "صفر یعنی بدون محدودیت حجم؛ فایل‌های بزرگ‌تر Skip و در خروجی گزارش می‌شوند.")
        self._button(
            upload,
            "آپلود فایل‌های پوشه",
            self._upload_folder,
            "فایل‌های مجاز را آپلود، نتیجه اسکن را بررسی و موارد موفق را در _uploaded بایگانی می‌کند.",
            "Primary.TButton",
        ).grid(row=3, column=3, padx=6, pady=18, sticky="ew")
        auto_upload = ttk.Checkbutton(
            upload,
            text="آپلود خودکار",
            variable=self.auto_upload_enabled,
            command=self._toggle_auto_upload,
        )
        auto_upload.grid(row=3, column=0, padx=8, pady=18, sticky="e")
        add_tooltip(auto_upload, "هنگام اجرای Upload قبلی، اجرای جدید شروع نمی‌شود.")
        ttk.Label(upload, text="بازه بررسی (ثانیه)", style="Card.TLabel").grid(
            row=3, column=1, sticky="e", padx=8, pady=18
        )
        interval_input = ttk.Spinbox(
            upload,
            from_=5,
            to=3600,
            textvariable=self.upload_interval_seconds,
            width=10,
            justify="center",
        )
        interval_input.grid(row=3, column=2, sticky="w", padx=8, pady=18)
        add_tooltip(
            interval_input,
            "فاصله بررسی خودکار فایل‌های قابل آپلود؛ مقدار مجاز ۵ تا ۳۶۰۰ ثانیه.",
        )
        monitor_controls, self.upload_start_button, self.upload_stop_button = self._build_monitor_controls(
            upload,
            self.upload_monitor_status,
            self._start_auto_upload,
            self._stop_auto_upload,
            "آپلود خودکار را فعال می‌کند و یک چرخه را بلافاصله آغاز می‌کند.",
            "پایش آپلود را پس از پایان فایل یا چرخه جاری متوقف می‌کند.",
        )
        monitor_controls.grid(row=4, column=0, columnspan=4, sticky="ew", padx=8, pady=(4, 8))
        ttk.Label(
            upload,
            text="فایل‌های موقت نادیده گرفته می‌شوند. فقط نتیجه صریحاً سالم به مرحله نهایی ارسال می‌شود.",
            style="MutedCard.TLabel",
            anchor="e",
        ).grid(row=5, column=0, columnspan=4, sticky="ew", padx=8, pady=(8, 2))
        upload.columnconfigure(1, weight=1)
        upload.columnconfigure(2, weight=1)
        upload.columnconfigure(3, weight=1)

    def _build_download_tab(self):
        card = ttk.LabelFrame(
            self.download_tab,
            text="دانلود کنترل‌شده بین دو محیط",
            style="Card.TLabelframe",
            padding=18,
        )
        card.pack(fill="both", expand=True)
        ttk.Label(card, text="محیط اجرا", style="Card.TLabel").grid(
            row=0, column=0, sticky="e", padx=8, pady=8
        )
        self.download_environment = ttk.Combobox(
            card,
            textvariable=self.environment_label,
            values=list(ENVIRONMENT_LABELS.values()),
            state="readonly",
            width=24,
            justify="right",
        )
        self.download_environment.grid(row=0, column=1, sticky="e", padx=8, pady=8)
        self.download_environment.bind("<<ComboboxSelected>>", lambda _event: self._save_preferences(False))
        ttk.Label(card, text="پوشه مقصد", style="Card.TLabel").grid(
            row=1, column=0, sticky="e", padx=8, pady=8
        )
        destination = ttk.Entry(card, textvariable=self.download_dir, justify="left")
        destination.grid(row=1, column=1, sticky="ew", padx=8, pady=8)
        folder_actions = ttk.Frame(card, style="Card.TFrame")
        folder_actions.grid(row=1, column=2, padx=6, pady=8, sticky="ew")
        folder_actions.columnconfigure((0, 1), weight=1, uniform="download_folder")
        self._button(
            folder_actions,
            "انتخاب پوشه",
            self._choose_download_folder,
            "پوشه محلی دریافت فایل‌ها را انتخاب می‌کند.",
        ).grid(row=0, column=1, padx=(3, 0), sticky="ew")
        self._button(
            folder_actions,
            "بازکردن پوشه",
            self._open_download_folder,
            "پوشه مقصد فعلی دانلود را در File Explorer باز می‌کند.",
        ).grid(row=0, column=0, padx=(0, 3), sticky="ew")
        controls = ttk.Frame(card)
        controls.grid(row=3, column=0, columnspan=3, sticky="ew", padx=8, pady=8)
        self._button(
            controls,
            "بروزرسانی فهرست",
            self._refresh_downloads,
            "فقط فایل‌های دارای نشان محیط مقابل را نمایش می‌دهد.",
        ).pack(side="right", padx=4)
        auto_download = ttk.Checkbutton(
            card,
            text="دانلود خودکار",
            variable=self.auto_download_enabled,
            command=self._toggle_auto_download,
        )
        auto_download.grid(row=2, column=0, sticky="e", padx=8, pady=8)
        add_tooltip(
            auto_download,
            "در بازه تعیین‌شده همه فایل‌های مجاز محیط مقابل را دانلود می‌کند.",
        )
        ttk.Label(card, text="بازه بررسی (ثانیه)", style="Card.TLabel").grid(
            row=2, column=1, sticky="e", padx=8, pady=8
        )
        interval_input = ttk.Spinbox(
            card,
            from_=5,
            to=3600,
            textvariable=self.download_interval_seconds,
            width=10,
            justify="center",
        )
        interval_input.grid(row=2, column=2, sticky="w", padx=8, pady=8)
        add_tooltip(
            interval_input,
            "فاصله بررسی خودکار فایل‌های قابل دانلود؛ مقدار مجاز ۵ تا ۳۶۰۰ ثانیه.",
        )
        self._button(
            controls,
            "دانلود انتخاب‌شده‌ها",
            self._download_selected,
            "فایل‌های انتخابی را بدون بازنویسی فایل موجود دانلود می‌کند.",
            "Primary.TButton",
        ).pack(side="right", padx=4)
        test_download = ttk.Checkbutton(
            controls,
            text="حالت تست: دانلود فایل آپلودشده همین تین‌کلاینت",
            variable=self.thinclient_test_download,
            command=self._toggle_test_download,
        )
        test_download.pack(side="left", padx=4)
        add_tooltip(
            test_download,
            "روی تین‌کلاینت دانلود خودکار را شروع می‌کند و فایل‌های دارای نشان تین‌کلاینت را هم می‌گیرد.",
        )
        download_actions = ttk.Frame(card, style="Card.TFrame")
        download_actions.grid(row=6, column=0, columnspan=3, sticky="e", padx=8, pady=(0, 6))
        self._button(
            download_actions, "حذف فایل‌های ابری فاوا", self._preview_fava_cleanup,
            "تعداد فایل‌های مستقیم پوشه فاوا را در تین‌کلاینت پیش از حذف نشان می‌دهد.",
            "Danger.TButton",
        ).grid(row=0, column=0, sticky="ew", padx=4)
        monitor_controls, self.download_start_button, self.download_stop_button = self._build_monitor_controls(
            card,
            self.download_monitor_status,
            self._start_auto_download,
            self._stop_auto_download,
            "دانلود خودکار را فعال می‌کند و یک چرخه را بلافاصله آغاز می‌کند.",
            "پایش دانلود را پس از پایان فایل یا چرخه جاری متوقف می‌کند.",
        )
        monitor_controls.grid(row=7, column=0, columnspan=3, sticky="ew", padx=8, pady=(2, 6))
        self.download_tree = ttk.Treeview(
            card,
            columns=("name", "size", "origin"),
            show="headings",
            selectmode="extended",
            height=12,
        )
        self.download_tree.heading("name", text="نام فایل")
        self.download_tree.heading("size", text="حجم")
        self.download_tree.heading("origin", text="منشأ")
        self.download_tree.column("name", width=480, anchor="e")
        self.download_tree.column("size", width=110, anchor="center")
        self.download_tree.column("origin", width=110, anchor="center")
        self.download_tree.grid(row=4, column=0, columnspan=3, sticky="nsew", padx=8, pady=8)
        ttk.Label(
            card,
            text="دانلود فایل‌های همین تین‌کلاینت فقط در حالت تست مجاز است. فایل باید نشان منشأ داشته باشد.",
            style="MutedCard.TLabel",
            anchor="e",
        ).grid(row=5, column=0, columnspan=3, sticky="ew", padx=8, pady=6)
        card.columnconfigure(1, weight=1)
        card.rowconfigure(4, weight=1)

    def _environment_code(self) -> str:
        return ENVIRONMENT_CODES.get(self.environment_label.get(), "")

    def _same_origin_download_enabled(self) -> bool:
        return (
            self._environment_code() == "thinclient"
            and self.thinclient_test_download.get()
        )

    def _choose_download_folder(self):
        if self._choose_folder(
            self.download_dir,
            "پوشه مقصد دانلود را انتخاب کنید",
        ):
            self._log("info", f"قواعد پوشه دانلود:\n{DOWNLOAD_FOLDER_RULES}")
            messagebox.showinfo("قواعد دانلود", DOWNLOAD_FOLDER_RULES)

    def _open_download_folder(self):
        self._open_folder(self.download_dir, "مقصد دانلود")

    def _open_upload_folder(self):
        self._open_folder(self.watch_dir, "ورودی آپلود")

    def _open_folder(self, variable, label):
        folder = _existing_directory(variable.get())
        if folder is None:
            message = f"ابتدا پوشه {label} معتبر انتخاب کنید."
        else:
            try:
                os.startfile(folder.resolve())
            except OSError as error:
                message = f"بازکردن پوشه {label} ناموفق بود: {error}"
            else:
                message = f"پوشه {label} باز شد."
                self._log("success", message)
                return True
        self._log("error", message)
        messagebox.showerror("خطا", message)
        return False

    def _choose_folder(self, variable, title: str) -> bool:
        initial = _existing_directory(variable.get())
        if initial is None:
            initial = _existing_directory(str(self.base_dir)) or Path.home()
        try:
            selected = filedialog.askdirectory(title=title, initialdir=str(initial))
        except tk.TclError as error:
            messagebox.showerror("خطا", f"باز کردن پنجره انتخاب پوشه ناموفق بود: {error}")
            return False
        if not selected:
            return False
        variable.set(selected)
        self._save_preferences(announce=False)
        return True

    def _refresh_downloads(self):
        environment = self._environment_code()
        if not environment:
            messagebox.showerror("خطا", "ابتدا محیط اجرا را مشخص کنید.")
            return
        if self.download_task_id is not None:
            return
        arguments = (environment,)
        if self._same_origin_download_enabled():
            arguments = (environment, 15.0, True)
        self.download_task_id = self._submit(
            "list_downloadable_files",
            self.browser.list_downloadable_files,
            *arguments,
            success=self._display_download_files,
        )

    def _display_download_files(self, records):
        self.remote_downloads = {record["remote_id"]: record for record in records}
        for item in self.download_tree.get_children():
            self.download_tree.delete(item)
        for record in records:
            size = f"{record['size'] / 1024:.1f} KB"
            origin = ENVIRONMENT_LABELS.get(record["origin"], record["origin"])
            self.download_tree.insert(
                "", "end", iid=record["remote_id"], values=(record["name"], size, origin)
            )
        self.status.set(f"{len(records)} فایل قابل دانلود پیدا شد.")

    def _preview_fava_cleanup(self):
        if self._environment_code() != "thinclient":
            messagebox.showerror("خطا", "حذف فایل‌های ابری فاوا فقط در تین‌کلاینت در دسترس است.")
            return
        self._submit(
            "preview_fava_cleanup", self.browser.preview_fava_cleanup,
            success=self._confirm_fava_cleanup,
        )

    def _confirm_fava_cleanup(self, preview):
        count = len(preview[2])
        if not count:
            message = "فایلی برای حذف در پوشه ابری فاوا پیدا نشد."
            self.status.set(message)
            self._log("info", message)
            return
        if messagebox.askyesno(
            "تأیید حذف فایل‌های ابری",
            f"آیا {count} فایل داخل پوشه ابری فاوا حذف شوند؟",
            parent=self.root,
        ) and self._environment_code() == "thinclient":
            self._submit(
                "delete_fava_files", self.browser.delete_fava_files, preview,
                success=self._after_fava_cleanup,
            )

    def _after_fava_cleanup(self, count):
        message = f"{count} فایل از پوشه ابری فاوا حذف شد."
        self.status.set(message)
        self._log("success", message)

    def _download_selected(self):
        if self.transfers_paused:
            return
        environment = self._environment_code()
        if not environment:
            messagebox.showerror("خطا", "ابتدا محیط اجرا را مشخص کنید.")
            return
        destination = _existing_directory(self.download_dir.get())
        if destination is None:
            messagebox.showerror("خطا", "ابتدا پوشه مقصد معتبر انتخاب کنید.")
            return
        selected = [
            self.remote_downloads[item]
            for item in self.download_tree.selection()
            if item in self.remote_downloads
        ]
        if not selected:
            messagebox.showerror("خطا", "حداقل یک فایل را انتخاب کنید.")
            return
        if self.download_task_id is not None:
            return
        self.download_cancelled = threading.Event()
        self.download_task_id = self._submit(
            "download_files",
            self.browser.download_files,
            selected,
            destination,
            environment,
            Path(self.watch_dir.get()).expanduser() if self.watch_dir.get() else None,
            self._same_origin_download_enabled(),
            self.download_cancelled,
            success=self._after_download,
        )

    def _after_download(self, result):
        message = (
            f"دانلود تمام شد؛ موفق: {result['downloaded']}، "
            f"تکراری: {result['skipped']}، خطا: {result['failed']}"
        )
        self.status.set(message)
        self._set_dashboard_last("download", message)
        self._log("success" if not result["failed"] else "warning", message)

    def _pause_transfers(self):
        self.transfers_paused = True
        self.browser.transfers_paused.set()
        self.pause_transfers_button.state(["disabled"])
        self.resume_transfers_button.state(["!disabled"])
        message = "آپلود و دانلود پس از پایان فایل جاری متوقف می‌شوند."
        self.status.set(message)
        self._log("info", message)
        self._sync_activity_status()

    def _resume_transfers(self):
        self.transfers_paused = False
        self.browser.transfers_paused.clear()
        self.pause_transfers_button.state(["!disabled"])
        self.resume_transfers_button.state(["disabled"])
        message = "توقف موقت آپلود و دانلود برداشته شد."
        self.status.set(message)
        self._log("info", message)
        self._sync_activity_status()
        if self.auto_upload_enabled.get() and not self.auto_upload_suspended:
            self._upload_folder(automatic=True)
        if not self.auto_download_suspended and (
            self.auto_download_enabled.get() or self._same_origin_download_enabled()
        ):
            self._download_available(automatic=True)

    def _upload_interval_ms(self):
        try:
            seconds = self.upload_interval_seconds.get()
        except tk.TclError:
            seconds = AUTO_UPLOAD_INTERVAL_MS // 1000
        return max(5, min(3600, seconds)) * 1000

    def _download_interval_ms(self):
        try:
            seconds = self.download_interval_seconds.get()
        except tk.TclError:
            seconds = 10
        return max(5, min(3600, seconds)) * 1000

    def _toggle_auto_download(self):
        self.auto_download_suspended = False
        self.auto_download_warning = None
        self._save_preferences(announce=False)
        enabled = self.auto_download_enabled.get()
        state = "فعال" if enabled else "غیرفعال"
        self._update_transfer_monitor_ui(
            "download", enabled,
            f"دانلود خودکار {state} است.",
        )
        self._log("info", f"دانلود خودکار {state} شد.")

    def _toggle_test_download(self):
        if self._same_origin_download_enabled():
            self._log("info", "دانلود خودکار در حالت تست فعال شد.")
            self._start_auto_download()

    def _start_auto_download(self):
        if not self._same_origin_download_enabled():
            self.auto_download_enabled.set(True)
        self.auto_download_suspended = False
        self.auto_download_warning = None
        self._update_transfer_monitor_ui(
            "download", True, "دانلود خودکار فعال است؛ در حال شروع چرخه..."
        )
        self._log("info", "دانلود خودکار شروع شد.")
        self._download_available(automatic=True)

    def _stop_auto_download(self):
        self.auto_download_enabled.set(False)
        self.auto_download_suspended = True
        message = (
            "دانلود خودکار پس از پایان چرخه جاری متوقف می‌شود."
            if self.download_task_id is not None
            else "دانلود خودکار متوقف است."
        )
        self._update_transfer_monitor_ui("download", False, message)
        self._log("info", message)

    def _auto_download_tick(self):
        if self.closing:
            return
        self.root.after(self._download_interval_ms(), self._auto_download_tick)
        if not self.auto_download_suspended and (
            self.auto_download_enabled.get() or self._same_origin_download_enabled()
        ):
            self._download_available(automatic=True)

    def _download_available(self, automatic=False):
        if self.transfers_paused:
            return
        if self.download_task_id is not None:
            return
        environment = self._environment_code()
        destination = _existing_directory(self.download_dir.get())
        warning = None
        if not environment:
            warning = "ابتدا محیط اجرا را مشخص کنید."
        elif destination is None:
            warning = "ابتدا پوشه مقصد معتبر انتخاب کنید."
        if warning:
            if automatic:
                self._update_transfer_monitor_ui(
                    "download", True, f"دانلود خودکار منتظر است: {warning}"
                )
                if self.auto_download_warning != warning:
                    self._log("warning", f"دانلود خودکار منتظر است: {warning}")
                    self.auto_download_warning = warning
            else:
                messagebox.showerror("خطا", warning)
            return
        self.auto_download_warning = None
        self._save_preferences(announce=False)
        self.download_cancelled = threading.Event()
        if automatic:
            self._update_transfer_monitor_ui(
                "download", True, "چرخه دانلود خودکار در حال اجرا است."
            )
        self.download_task_id = self._submit(
            "auto_download_files" if automatic else "download_available_files",
            self.browser.download_available_files,
            environment,
            destination,
            Path(self.watch_dir.get()).expanduser() if self.watch_dir.get() else None,
            self._same_origin_download_enabled(),
            self.download_cancelled,
            success=self._after_auto_download if automatic else self._after_download,
            announce=not automatic,
        )

    def _after_auto_download(self, result):
        active = not self.auto_download_suspended and (
            self.auto_download_enabled.get() or self._same_origin_download_enabled()
        )
        if not active:
            self._update_transfer_monitor_ui(
                "download", False, "دانلود خودکار متوقف است."
            )
        if not result["downloaded"] and not result["failed"]:
            if active:
                self._update_transfer_monitor_ui(
                    "download", True, "دانلود خودکار فعال است؛ فایل جدیدی پیدا نشد."
                )
            self._set_dashboard_last("download", "فایل جدیدی برای دانلود پیدا نشد.")
            return
        message = (
            f"دانلود خودکار تمام شد؛ موفق: {result['downloaded']}، "
            f"تکراری: {result['skipped']}، خطا: {result['failed']}"
        )
        self.status.set(message)
        self._set_dashboard_last("download", message)
        if active:
            self._update_transfer_monitor_ui(
                "download", True,
                f"دانلود خودکار فعال است؛ موفق: {result['downloaded']}، خطا: {result['failed']}",
            )
        self._log("success" if not result["failed"] else "warning", message)

    def _choose_upload_folder(self):
        if self._choose_folder(
            self.watch_dir,
            "پوشه فایل‌های قابل آپلود را انتخاب کنید",
        ):
            self.auto_upload_warning = None
            self._log("info", f"قواعد پوشه آپلود:\n{UPLOAD_FOLDER_RULES}")
            messagebox.showinfo("قواعد پایش آپلود", UPLOAD_FOLDER_RULES)

    def _toggle_auto_upload(self):
        self.auto_upload_suspended = False
        self.auto_upload_warning = None
        self._save_preferences(announce=False)
        enabled = self.auto_upload_enabled.get()
        state = "فعال" if enabled else "غیرفعال"
        self._update_transfer_monitor_ui(
            "upload", enabled,
            f"آپلود خودکار {state} است.",
        )
        self._log("info", f"آپلود خودکار {state} شد.")

    def _start_auto_upload(self):
        self.auto_upload_enabled.set(True)
        self.auto_upload_suspended = False
        self.auto_upload_warning = None
        self._update_transfer_monitor_ui(
            "upload", True, "آپلود خودکار فعال است؛ در حال شروع چرخه..."
        )
        self._log("info", "آپلود خودکار شروع شد.")
        self._upload_folder(automatic=True)

    def _stop_auto_upload(self):
        self.auto_upload_enabled.set(False)
        self.auto_upload_suspended = True
        message = (
            "آپلود خودکار پس از پایان چرخه جاری متوقف می‌شود."
            if self.upload_task_id is not None
            else "آپلود خودکار متوقف است."
        )
        self._update_transfer_monitor_ui("upload", False, message)
        self._log("info", message)

    def _auto_upload_tick(self):
        if self.closing:
            return
        self.root.after(self._upload_interval_ms(), self._auto_upload_tick)
        if self.auto_upload_enabled.get() and not self.auto_upload_suspended:
            self._upload_folder(automatic=True)

    def _upload_folder(self, automatic=False):
        if self.transfers_paused:
            return
        if self.upload_task_id is not None:
            if not automatic:
                self._log("info", "یک عملیات آپلود در حال اجرا است؛ درخواست تکراری نادیده گرفته شد.")
            return
        try:
            folder = _existing_directory(self.watch_dir.get())
            max_files = self.max_files_per_run.get()
            max_size = self.max_file_size_mb.get()
        except tk.TclError:
            if not automatic:
                messagebox.showerror("خطا", "محدودیت تعداد و حجم باید عددی باشند.")
            return
        if folder is None:
            if automatic:
                warning = str(folder)
                self._update_transfer_monitor_ui(
                    "upload", True, "آپلود خودکار منتظر انتخاب پوشه معتبر است."
                )
                if self.auto_upload_warning != warning:
                    self._log("warning", "آپلود خودکار منتظر انتخاب یک پوشه معتبر است.")
                    self.auto_upload_warning = warning
            else:
                messagebox.showerror("خطا", "ابتدا یک پوشه معتبر انتخاب کنید.")
            return
        if max_files < 0 or max_size < 0:
            if not automatic:
                messagebox.showerror("خطا", "محدودیت تعداد و حجم نباید منفی باشد.")
            return
        environment = self._environment_code()
        if not environment:
            if automatic:
                self._update_transfer_monitor_ui(
                    "upload", True, "آپلود خودکار منتظر تعیین محیط اجرا است."
                )
                if self.auto_upload_warning != "environment":
                    self._log("warning", "آپلود خودکار تا تعیین محیط اجرا متوقف است.")
                    self.auto_upload_warning = "environment"
            else:
                messagebox.showerror("خطا", "ابتدا محیط اجرا را مشخص کنید.")
            return
        self.auto_upload_warning = None
        if not automatic:
            self.auto_upload_suspended = False
        self._save_preferences(announce=False)
        if not automatic:
            self.notebook.select(self.output_tab)
        operation = "auto_upload_folder" if automatic else "upload_folder"

        def upload():
            return self.browser.upload_folder(
                folder, max_files, max_size, environment, automatic=automatic
            )

        if automatic:
            self._update_transfer_monitor_ui(
                "upload", True, "چرخه آپلود خودکار در حال اجرا است."
            )
        self.upload_task_id = self._submit(
            operation,
            upload,
            announce=not automatic,
        )

    def _log(self, level, message):
        self._write_log(self.output, level, message)

    def _log_pargar(self, level, message):
        self._write_log(self.pargar_output, level, message)

    @staticmethod
    def _write_log(output, level, message):
        timestamp = time.strftime("%H:%M:%S")
        output.configure(state="normal")
        output.insert("end", f"[{timestamp}] {message}\n", level)
        output.configure(state="disabled")
        output.see("end")

    def _copy_log(self):
        self._copy_widget_log(self.output, "کل خروجی کپی شد.")

    def _copy_pargar_log(self):
        self._copy_widget_log(self.pargar_output, "لاگ پرگار کپی شد.")

    def _copy_widget_log(self, output, message):
        text = output.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status.set(message)

    def _clear_log(self):
        self._clear_widget_log(self.output)

    def _clear_pargar_log(self):
        self._clear_widget_log(self.pargar_output)

    @staticmethod
    def _clear_widget_log(output):
        output.configure(state="normal")
        output.delete("1.0", "end")
        output.configure(state="disabled")

    def _current_settings(self):
        try:
            settings = AppSettings(
                selector=self.selector.get(),
                sequence_length=self.sequence_length.get(),
                batch_count=self.batch_count.get(),
                reload_delay_seconds=self.reload_delay_seconds.get(),
                epochs=self.epochs.get(),
                minimum_confidence=self.minimum_confidence.get(),
                login_attempts=self.login_attempts.get(),
                captcha_submit_delay_seconds=self.captcha_submit_delay_seconds.get(),
                watch_dir=self.watch_dir.get(),
                max_files_per_run=self.max_files_per_run.get(),
                max_file_size_mb=self.max_file_size_mb.get(),
                auto_upload_enabled=self.auto_upload_enabled.get(),
                upload_interval_seconds=self.upload_interval_seconds.get(),
                environment=self._environment_code(),
                download_dir=self.download_dir.get(),
                auto_download_enabled=self.auto_download_enabled.get(),
                thinclient_test_download=self.thinclient_test_download.get(),
                download_interval_seconds=self.download_interval_seconds.get(),
                pargar_base_url=self.pargar_base_url.get().strip(),
                pargar_watch_dir=self.pargar_watch_dir.get().strip(),
                pargar_message_template=self.pargar_message_template.get(),
                pargar_poll_seconds=self.pargar_poll_seconds.get(),
                pargar_message_max_pages=self.pargar_message_max_pages.get(),
                pargar_sender_json=self.pargar_sender_json.get(),
                pargar_recipients_json=self.pargar_recipients_json.get(),
                pargar_process_existing=self.pargar_process_existing.get(),
            )
            settings.validate()
        except (tk.TclError, ValueError) as error:
            raise ValueError(str(error) or "مقادیر تنظیمات معتبر نیستند.") from error
        return settings

    def _save_preferences(self, announce=True):
        try:
            save_settings(self.base_dir, self._current_settings())
        except (OSError, ValueError) as error:
            if announce:
                self._log("error", f"ذخیره تنظیمات ناموفق بود: {error}")
                messagebox.showerror("خطا", str(error))
            return False
        if announce:
            self.status.set("تنظیمات ذخیره شد.")
            self._log("success", "تنظیمات غیرحساس ذخیره شد.")
        return True

    def _schedule_preferences_save(self, *_args):
        if self.settings_save_pending is not None:
            self.root.after_cancel(self.settings_save_pending)
        self.settings_save_pending = self.root.after(AUTO_SAVE_DELAY_MS, self._save_changed_preferences)

    def _save_changed_preferences(self):
        self.settings_save_pending = None
        return self._save_preferences(announce=False)

    def _forget_credentials(self):
        if not messagebox.askyesno(
            "پاک کردن اطلاعات ورود",
            "نام کاربری و رمز ذخیره‌شده از این حساب Windows پاک شود؟",
        ):
            return
        try:
            removed = delete_credentials(self.base_dir)
        except OSError as error:
            self._log("error", f"پاک کردن اطلاعات ورود ناموفق بود: {error}")
            messagebox.showerror("خطا", str(error))
            return
        self.username.set("")
        self.password.set("")
        self.ft_credentials_stored = False
        self.credential_status.set("اطلاعات ورود از ذخیرهٔ امن ویندوز پاک شد.")
        message = "اطلاعات ورود ذخیره‌شده پاک شد." if removed else "اطلاعات ورودی ذخیره نشده بود."
        self.status.set(message)
        self._log("warning" if removed else "info", message)

    def _submit(self, operation_name, operation, *args, success=None, announce=True):
        if announce:
            self.status.set("عملیات در حال اجرا است...")
            self._log("info", f"شروع عملیات: {operation_name}")
        task_id = self.browser.submit(operation_name, operation, *args)
        self.callbacks[task_id] = success
        self.queued_browser_tasks.add(task_id)
        self._mark_task_started(task_id)
        return task_id

    def _mark_task_started(self, task_id):
        if not hasattr(self, "active_tasks"):
            self.active_tasks = set()
        self.active_tasks.add(task_id)
        self._sync_activity_status()

    def _sync_activity_status(self):
        if not hasattr(self, "activity_status"):
            return
        active = getattr(self, "active_tasks", set())
        queued = getattr(self, "queued_browser_tasks", set())
        busy = bool(active)
        if busy:
            self.activity_status.set("در حال اجرا")
        elif self.transfers_paused:
            self.activity_status.set("آپلود و دانلود متوقف")
        else:
            self.activity_status.set("آماده")
        if hasattr(self, "current_work"):
            running = active - queued
            labels = [TASK_LABELS.get(task.rsplit("-", 1)[0], task) for task in sorted(running)]
            if queued:
                labels.append(f"{len(queued)} کار در صف")
            self.current_work.set("، ".join(labels) or "—")
        if not hasattr(self, "status_progress"):
            return
        if busy:
            self.status_progress.start(40)
        else:
            self.status_progress.stop()

    def _open_browser(self):
        self._submit("open", self.browser.open)

    def _capture(self):
        self._submit("capture", self.browser.capture, self.selector.get(), success=self._show_image)

    def _refresh(self):
        self._submit("refresh", self.browser.refresh)

    def _manual_login(self):
        self._set_ft_connection("در حال بررسی", "صفحه ورود دستی در حال بازشدن است.")
        self._submit(
            "manual_login", self.browser.manual_login, success=self._after_manual_login
        )

    def _after_manual_login(self, message):
        if message.startswith("نشست فعال"):
            self._set_ft_connection("متصل", message)
        else:
            self._set_dashboard_last("login", message)

    def _collect_batch(self):
        try:
            count = self.batch_count.get()
            reload_delay = self.reload_delay_seconds.get()
        except tk.TclError:
            messagebox.showerror("خطا", "تعداد Batch و تأخیر Reload باید عددی باشند.")
            return
        if not 1 <= count <= 10000:
            messagebox.showerror("خطا", "تعداد Batch باید بین ۱ و ۱۰۰۰۰ باشد.")
            return
        if not 0 <= reload_delay <= 60:
            messagebox.showerror("خطا", "تأخیر Reload باید بین صفر و ۶۰ ثانیه باشد.")
            return
        self._save_preferences(announce=False)
        batch_dir = self.batch_root / f"batch-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1000:03d}"
        self._submit(
            "collect_batch",
            self.browser.collect_batch,
            self.selector.get(),
            batch_dir,
            count,
            reload_delay,
        )

    def _show_image(self, image_bytes):
        from PIL import Image, ImageTk

        self.current_image = image_bytes
        with Image.open(io.BytesIO(image_bytes)) as image:
            preview = image.convert("RGB")
            preview.thumbnail((500, 120), Image.Resampling.LANCZOS)
            self.preview_reference = ImageTk.PhotoImage(preview)
        self.preview.configure(image=self.preview_reference, text="")
        self.label.set("")
        self.notebook.select(self.data_tab)

    def _save_sample(self):
        try:
            path = save_labeled_sample(
                self.dataset_dir,
                self.current_image,
                self.label.get(),
                self.sequence_length.get(),
            )
        except Exception as error:
            messagebox.showerror("خطا", str(error))
            return
        self.status.set(f"نمونه ذخیره شد: {path.name}")
        self._log("success", f"نمونه ذخیره شد: {path.name}")
        self.current_image = None
        self.preview.configure(image="", text="نمونه ذخیره شد؛ CAPTCHA بعدی را دریافت کنید.")
        self.preview_reference = None
        self.label.set("")
        self._update_sample_count()

    def _update_sample_count(self):
        try:
            count = len(read_labels(self.dataset_dir))
        except Exception as error:
            self.sample_count.set(f"خطای dataset: {error}")
        else:
            self.sample_count.set(f"تعداد نمونه‌های برچسب‌خورده: {count}")

    def _import_batch(self):
        selected = filedialog.askdirectory(
            title="پوشه Batch برچسب‌خورده را انتخاب کنید",
            initialdir=str(self.batch_root),
        )
        if not selected:
            return
        try:
            sequence_length = self.sequence_length.get()
        except tk.TclError:
            messagebox.showerror("خطا", "تعداد ارقام باید عدد صحیح باشد.")
            return

        def work():
            try:
                count = import_labeled_batch(
                    Path(selected), self.dataset_dir, sequence_length
                )
                self.results.put(RuntimeResult("import_batch", "import_batch", True, count))
            except Exception as error:
                self.results.put(
                    RuntimeResult("import_batch", "import_batch", False, str(error))
                )

        self.status.set("در حال ورود Batch...")
        self._mark_task_started("import_batch")
        threading.Thread(target=work, daemon=True).start()

    def _train(self):
        if not messagebox.askyesno(
            "آموزش مدل",
            "آموزش ممکن است چند دقیقه طول بکشد. ادامه می‌دهید؟",
        ):
            return
        try:
            sequence_length = self.sequence_length.get()
            epochs = self.epochs.get()
        except tk.TclError:
            messagebox.showerror("خطا", "تعداد ارقام و Epoch باید عدد صحیح باشند.")
            return
        self.status.set("مدل در حال آموزش است...")
        self._mark_task_started("train")

        def work():
            try:
                result = train_model(
                    self.dataset_dir,
                    self.model_dir,
                    sequence_length,
                    epochs,
                )
                self.results.put(RuntimeResult("train", "train", True, result))
            except Exception as error:
                self.results.put(RuntimeResult("train", "train", False, str(error)))

        threading.Thread(target=work, daemon=True).start()

    def _predict_current(self):
        if not self.current_image:
            messagebox.showerror("خطا", "ابتدا یک CAPTCHA دریافت کنید.")
            return
        image_bytes = bytes(self.current_image)

        def work():
            try:
                prediction = predict_image(image_bytes, load_model(self.model_dir))
                self.results.put(RuntimeResult("predict", "predict", True, prediction))
            except Exception as error:
                self.results.put(RuntimeResult("predict", "predict", False, str(error)))

        self.status.set("در حال پیش‌بینی...")
        self._mark_task_started("predict")
        threading.Thread(target=work, daemon=True).start()

    def _predict_batch(self):
        selected = filedialog.askdirectory(
            title="پوشه Batch را انتخاب کنید",
            initialdir=str(self.batch_root),
        )
        if not selected:
            return

        def work():
            try:
                result = predict_batch(Path(selected), self.model_dir)
                self.results.put(
                    RuntimeResult("predict_batch", "predict_batch", True, result)
                )
            except Exception as error:
                self.results.put(
                    RuntimeResult("predict_batch", "predict_batch", False, str(error))
                )

        self.status.set("در حال تست مدل روی Batch...")
        self._mark_task_started("predict_batch")
        threading.Thread(target=work, daemon=True).start()

    def _review_batch(self):
        selected = filedialog.askdirectory(
            title="پوشه Batch برای برچسب‌گذاری را انتخاب کنید",
            initialdir=str(self.batch_root),
        )
        if not selected:
            return

        def work():
            try:
                result = predict_batch(Path(selected), self.model_dir)
                self.results.put(
                    RuntimeResult(
                        "prepare_batch_review", "prepare_batch_review", True, result
                    )
                )
            except Exception as error:
                self.results.put(
                    RuntimeResult(
                        "prepare_batch_review",
                        "prepare_batch_review",
                        False,
                        str(error),
                    )
                )

        self.status.set("در حال آماده‌سازی پیشنهادهای مدل برای بازبینی...")
        self._mark_task_started("prepare_batch_review")
        threading.Thread(target=work, daemon=True).start()

    def _open_batch_review(self, batch_dir: Path):
        try:
            sequence_length = self.sequence_length.get()
            rows = read_batch_review_rows(batch_dir, sequence_length)
        except Exception as error:
            messagebox.showerror("خطا", str(error))
            return

        previous_window = getattr(self, "batch_review_window", None)
        if previous_window is not None and previous_window.winfo_exists():
            previous_window.destroy()

        self.batch_review_dir = Path(batch_dir)
        self.batch_review_rows = rows
        self.batch_review_index = next(
            (index for index, row in enumerate(rows) if not row["label"]), 0
        )
        self.batch_review_label = tk.StringVar()
        self.batch_review_progress = tk.StringVar()

        window = tk.Toplevel(self.root)
        self.batch_review_window = window
        window.title("بازبینی سریع برچسب‌های CAPTCHA")
        window.geometry("720x380")
        window.minsize(620, 340)
        window.transient(self.root)
        window.protocol("WM_DELETE_WINDOW", self._close_batch_review)

        container = ttk.Frame(window, padding=18)
        container.pack(fill="both", expand=True)
        ttk.Label(
            container,
            textvariable=self.batch_review_progress,
            anchor="e",
        ).pack(fill="x", pady=(0, 10))
        self.batch_review_image = ttk.Label(
            container,
            text="در حال نمایش تصویر...",
            anchor="center",
        )
        self.batch_review_image.pack(fill="both", expand=True, pady=(0, 12))

        ttk.Label(
            container,
            text="برچسب صحیح (پیشنهاد مدل از قبل درج شده است)",
            anchor="e",
        ).pack(fill="x")
        self.batch_review_entry = ttk.Entry(
            container,
            textvariable=self.batch_review_label,
            justify="center",
            font=("Segoe UI", 18, "bold"),
        )
        self.batch_review_entry.pack(fill="x", pady=(6, 12))
        self.batch_review_entry.bind(
            "<Return>", self._save_batch_review_and_advance
        )
        self.batch_review_entry.bind(
            "<KP_Enter>", self._save_batch_review_and_advance
        )

        actions = ttk.Frame(container)
        actions.pack(fill="x")
        ttk.Button(
            actions,
            text="قبلی",
            command=self._show_previous_batch_review,
        ).pack(side="right", expand=True, fill="x", padx=(0, 4))
        ttk.Button(
            actions,
            text="تأیید و بعدی (Enter)",
            command=self._save_batch_review_and_advance,
            style="Primary.TButton",
        ).pack(side="right", expand=True, fill="x", padx=4)
        ttk.Button(
            actions,
            text="بستن",
            command=self._close_batch_review,
        ).pack(side="right", expand=True, fill="x", padx=(4, 0))
        self._show_batch_review_row()

    def _show_batch_review_row(self):
        from PIL import Image, ImageTk

        row = self.batch_review_rows[self.batch_review_index]
        with Image.open(row["image_path"]) as image:
            preview = image.convert("RGB")
            preview.thumbnail((640, 170), Image.Resampling.LANCZOS)
            self.batch_review_image_reference = ImageTk.PhotoImage(preview)
        self.batch_review_image.configure(
            image=self.batch_review_image_reference,
            text="",
        )
        self.batch_review_label.set(row["label"] or row["prediction"])
        confirmed = sum(bool(item["label"]) for item in self.batch_review_rows)
        self.batch_review_progress.set(
            f"تصویر {self.batch_review_index + 1} از {len(self.batch_review_rows)} — "
            f"ذخیره‌شده: {confirmed} — {Path(row['filename']).name}"
        )
        self.batch_review_entry.focus_set()
        self.batch_review_entry.selection_range(0, tk.END)

    def _save_batch_review_and_advance(self, _event=None):
        row = self.batch_review_rows[self.batch_review_index]
        try:
            normalized = save_batch_review_label(
                self.batch_review_dir,
                row["filename"],
                self.batch_review_label.get(),
                self.sequence_length.get(),
            )
        except Exception as error:
            messagebox.showerror("برچسب نامعتبر", str(error))
            return "break"

        row["label"] = normalized
        if self.batch_review_index + 1 >= len(self.batch_review_rows):
            messagebox.showinfo(
                "بازبینی کامل شد",
                "همه تصاویر این Batch بازبینی و در labels.csv ذخیره شدند.",
            )
            self._close_batch_review()
            return "break"

        self.batch_review_index += 1
        self._show_batch_review_row()
        return "break"

    def _show_previous_batch_review(self):
        if self.batch_review_index > 0:
            self.batch_review_index -= 1
            self._show_batch_review_row()

    def _close_batch_review(self):
        window = getattr(self, "batch_review_window", None)
        if window is not None and window.winfo_exists():
            window.destroy()
        self.batch_review_window = None
        self.batch_review_image_reference = None

    def _login(self):
        if any(task.startswith("login-") for task in self.active_tasks):
            return
        try:
            minimum_confidence = self.minimum_confidence.get()
            login_attempts = self.login_attempts.get()
            submit_delay = self.captcha_submit_delay_seconds.get()
        except tk.TclError:
            messagebox.showerror("خطا", "اطمینان و تعداد تلاش ورود باید عددی باشند.")
            return
        if not 0 <= minimum_confidence <= 1:
            messagebox.showerror("خطا", "حداقل اطمینان باید بین صفر و یک باشد.")
            return
        if not 1 <= login_attempts <= 20:
            messagebox.showerror("خطا", "تعداد تلاش ورود باید بین ۱ و ۲۰ باشد.")
            return
        if not 0 <= submit_delay <= 60:
            messagebox.showerror("خطا", "تأخیر ارسال CAPTCHA باید بین صفر و ۶۰ ثانیه باشد.")
            return
        self._save_preferences(announce=False)
        self._set_ft_connection("در حال بررسی", "بررسی و ورود به FT آغاز شد.")
        username, password = self.username.get(), self.password.get()
        self._submit(
            "login",
            self.browser.start_session,
            username,
            password,
            self.selector.get(),
            self.model_dir,
            minimum_confidence,
            login_attempts,
            submit_delay,
            success=lambda message: self._after_start(message, username, password),
        )

    def _after_start(self, message, username, password):
        self._set_ft_connection("متصل", message)
        self._after_login(message, username, password)
        self.notebook.select(self.dashboard_tab)
        self.auto_upload_suspended = False
        self.auto_download_suspended = False
        self.auto_upload_enabled.set(True)
        self.auto_download_enabled.set(True)
        self._update_transfer_monitor_ui(
            "upload", True, "آپلود خودکار فعال است؛ در حال شروع چرخه..."
        )
        self._update_transfer_monitor_ui(
            "download", True, "دانلود خودکار فعال است؛ در حال شروع چرخه..."
        )
        self._save_preferences(announce=False)
        self._upload_folder(automatic=True)
        self._download_available(automatic=True)

    def _after_login(self, message, username, password):
        if not message.startswith("ورود موفق"):
            return
        self._store_credentials(username, password)

    def _save_entered_credentials(self):
        self._store_credentials(self.username.get(), self.password.get())

    def _store_credentials(self, username, password) -> bool:
        try:
            save_credentials(self.base_dir, username, password)
        except (OSError, RuntimeError, ValueError) as error:
            self.credential_status.set("ذخیرهٔ امن اطلاعات ورود ناموفق بود.")
            self._log("error", f"ذخیره امن اطلاعات ورود ناموفق بود: {error}")
            messagebox.showerror("خطا", str(error))
            return False
        self.credential_status.set("نام کاربری و رمز با Windows DPAPI ذخیره شدند.")
        self.ft_credentials_stored = True
        self._log("success", "نام کاربری و رمز به‌صورت امن برای این حساب Windows ذخیره شد.")
        return True

    def _poll_results(self):
        while True:
            try:
                result = self.results.get_nowait()
            except queue.Empty:
                break
            if isinstance(result, RuntimeActivity):
                self._add_dashboard_activity(
                    result.service,
                    result.name,
                    result.result,
                    result.detail,
                    result.size_bytes,
                )
                self._set_dashboard_last(
                    result.service, f"{result.name}: {result.result} — {result.detail}"
                )
                continue
            if isinstance(result, RuntimeLog):
                if result.message.startswith("نشست FT پایان یافته"):
                    self._set_ft_connection("در حال بررسی", result.message)
                elif result.message.startswith("ورود مجدد انجام شد"):
                    self._set_ft_connection("متصل", result.message)
                elif result.message.startswith("ورود لازم است"):
                    self._set_ft_connection("قطع", result.message)
                self._log(result.level, result.message)
                continue
            if isinstance(result, RuntimeStarted):
                self.queued_browser_tasks.discard(result.task_id)
                self._sync_activity_status()
                continue
            if result.operation == "pargar_log":
                self._log_pargar(
                    result.payload.get("level", "info"),
                    result.payload.get("message", ""),
                )
                continue
            task_id = result.task_id
            operation = result.operation
            succeeded = result.succeeded
            payload = result.payload
            callback = self.callbacks.pop(task_id, None)
            if hasattr(self, "active_tasks"):
                self.queued_browser_tasks.discard(task_id)
                self.active_tasks.discard(task_id)
                self._sync_activity_status()
            if task_id == self.upload_task_id:
                self.upload_task_id = None
            if task_id == self.download_task_id:
                self.download_task_id = None
            if operation == "close":
                self.browser.executor.shutdown(wait=False, cancel_futures=True)
                self.root.destroy()
                return
            if not succeeded:
                self.status.set("عملیات ناموفق بود.")
                logger = self._log_pargar if operation.startswith("pargar_") else self._log
                logger("error", f"{operation}: {payload}")
                if operation == "auto_download_files":
                    self.auto_download_suspended = True
                    message = "پایش دانلود خودکار به‌دلیل خطا متوقف شد."
                    self.status.set(message)
                    self._update_transfer_monitor_ui("download", False, message)
                    self._set_dashboard_last("download", message)
                elif operation == "login":
                    self._set_ft_connection("قطع", f"ورود ناموفق: {payload}")
                    self.status.set("ورود FT ناموفق بود؛ پایش پرگار مستقل ادامه دارد.")
                elif operation == "auto_upload_folder":
                    active = self.auto_upload_enabled.get() and not self.auto_upload_suspended
                    self._update_transfer_monitor_ui(
                        "upload", active,
                        "آپلود خودکار فعال است؛ چرخه قبلی ناموفق بود."
                        if active else "آپلود خودکار متوقف است.",
                    )
                    self._set_dashboard_last("upload", f"چرخه آپلود ناموفق بود: {payload}")
                elif operation.startswith("pargar_"):
                    self._set_dashboard_last("pargar", f"عملیات ناموفق بود: {payload}")
                elif operation == "manual_login":
                    self._set_ft_connection("قطع", f"ورود دستی ناموفق بود: {payload}")
                    messagebox.showerror("خطا", payload)
                elif operation != "auto_upload_folder":
                    messagebox.showerror("خطا", payload)
                continue
            if callback:
                callback(payload)
            if operation in {
                "list_downloadable_files",
                "download_files",
                "download_available_files",
                "auto_download_files",
            }:
                pass
            elif operation == "collect_batch":
                state = "کامل شد" if payload["count"] == payload["requested"] else "متوقف شد"
                message = f"Batch {state}؛ {payload['count']} تصویر: {payload['batch_dir']}"
                self.status.set(message)
                self._log("success" if state == "کامل شد" else "warning", message)
            elif operation == "import_batch":
                self._update_sample_count()
                message = f"{payload} نمونه از Batch وارد Dataset شد."
                self.status.set(message)
                self._log("success", message)
            elif operation == "train":
                message = (
                    f"آموزش تمام شد؛ {payload['samples']} نمونه، "
                    f"دقت کامل اعتبارسنجی: {payload['exact_match']:.1%}"
                )
                self.status.set(message)
                self._log("success", message)
            elif operation == "predict":
                text, confidence = payload
                message = f"تشخیص: {text} — حداقل اطمینان: {confidence:.1%}"
                self.status.set(message)
                self._log("success", message)
            elif operation == "predict_batch":
                if payload["exact_match"] is None:
                    comparison = "نرخ تطبیق قابل محاسبه نیست؛ ستون label خالی است"
                else:
                    comparison = (
                        f"تطبیق دقیق: {payload['matches']} از {payload['evaluated']} "
                        f"({payload['exact_match']:.1%})"
                    )
                message = (
                    f"تست Batch تمام شد؛ {payload['count']} تصویر — {comparison}"
                )
                self.status.set(message)
                self._log("success", message)
            elif operation == "prepare_batch_review":
                message = (
                    f"پیشنهاد مدل برای {payload['count']} تصویر آماده شد؛ "
                    "بازبینی را با Enter ادامه دهید."
                )
                self.status.set(message)
                self._log("success", message)
                self._open_batch_review(Path(payload["batch_dir"]))
            elif operation == "upload_history":
                pass
            elif operation == "pargar_history":
                pass
            elif operation == "pargar_sent":
                self._show_pargar_sent_notification(payload)
            elif operation in {"upload_folder", "auto_upload_folder"}:
                if payload.get("downloaded_only") or (
                    operation == "auto_upload_folder" and not any(payload.values())
                ):
                    if operation == "auto_upload_folder":
                        active = self.auto_upload_enabled.get() and not self.auto_upload_suspended
                        self._update_transfer_monitor_ui(
                            "upload", active,
                            "آپلود خودکار فعال است؛ فایل جدیدی پیدا نشد."
                            if active else "آپلود خودکار متوقف است.",
                        )
                    self._set_dashboard_last("upload", "فایل جدیدی برای آپلود پیدا نشد.")
                    continue
                message = (
                    f"اجرای آپلود تمام شد؛ پردازش: {payload['processed']}، "
                    f"خطا: {payload['failed']}، عبور از سقف حجم: {payload['oversized']}"
                )
                if payload.get("stopped"):
                    message += " — چرخه پس از دو خطای پیاپی پایان یافت"
                    if operation == "auto_upload_folder":
                        message += "؛ پایش در نوبت بعد ادامه دارد"
                self.status.set(message)
                self._set_dashboard_last("upload", message)
                if operation == "auto_upload_folder":
                    active = self.auto_upload_enabled.get() and not self.auto_upload_suspended
                    self._update_transfer_monitor_ui(
                        "upload", active,
                        f"آپلود خودکار فعال است؛ پردازش: {payload['processed']}، خطا: {payload['failed']}"
                        if active else "آپلود خودکار متوقف است.",
                    )
                self._log("success" if payload["failed"] == 0 else "warning", message)
            elif isinstance(payload, str):
                self.status.set(payload)
                self._log("success", payload)
            else:
                self.status.set("عملیات با موفقیت انجام شد.")
                self._log("success", f"عملیات {operation} با موفقیت انجام شد.")
        self.root.after(100, self._poll_results)

    def _create_tray_icon(self):
        import pystray
        from PIL import Image

        assets = icon_directory()
        icon_path = assets / "ft-legal-transfer.png"
        if not icon_path.is_file():
            icon_path = assets / "ft-legal-transfer.ico"
        with Image.open(icon_path) as source:
            image = source.copy()
        return pystray.Icon(
            "ft-nioc-captcha",
            image,
            "FT Office" if self.office_mode else "FT CAPTCHA",
            pystray.Menu(
                pystray.MenuItem(
                    "نمایش برنامه",
                    lambda _icon, _item: self.root.after(0, self._show_from_tray),
                    default=True,
                ),
                pystray.MenuItem(
                    "خروج",
                    lambda _icon, _item: self.root.after(0, self._exit_application),
                ),
            ),
        )

    def _ensure_tray_icon(self) -> bool:
        if self.tray_icon is not None:
            return True
        try:
            self.tray_icon = self._create_tray_icon()
            self.tray_icon.run_detached()
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            self.tray_icon = None
            self._log("warning", f"ایجاد آیکن کنار ساعت ناموفق بود: {error}")
            return False
        return True

    def _minimize_to_tray(self):
        if self.closing:
            return
        if self._ensure_tray_icon():
            self.root.withdraw()
        else:
            self.root.iconify()

    def _show_from_tray(self):
        if self.closing:
            return
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def _exit_application(self):
        if self.closing:
            return
        if not messagebox.askyesno(
            "خروج از برنامه",
            "مرورگر بین عملیات باز می‌ماند. با خروج کامل از برنامه، مرورگر هم بسته می‌شود. ادامه می‌دهید؟",
        ):
            return
        self._save_preferences(announce=False)
        self.pargar_monitor.stop()
        self.pargar_executor.shutdown(wait=False, cancel_futures=True)
        self.closing = True
        if self.tray_icon is not None:
            self.tray_icon.stop()
            self.tray_icon = None
        self.browser.cancel_batch()
        self.status.set("در حال بستن مرورگر...")
        self._log("warning", "در حال بستن برنامه و مرورگر...")
        self._submit("close", self.browser.close, announce=False)


def main() -> None:
    root = tk.Tk()
    CaptchaLabApp(root)
    root.mainloop()


def portable_self_test() -> int:
    """Exercise frozen ML, Tk, and bundled Playwright dependencies."""
    import base64
    from io import BytesIO

    from PIL import Image
    from playwright.sync_api import sync_playwright
    from pystray import Icon

    from captcha_training import build_model

    Icon("ft-tray-self-test", Image.new("RGB", (16, 16)))

    model = build_model(5)
    if model.output_shape != (None, 5, 10):
        raise RuntimeError(f"Unexpected model output shape: {model.output_shape}")

    buffer = BytesIO()
    Image.new("RGB", (150, 40), (120, 190, 140)).save(buffer, format="PNG")
    expected = buffer.getvalue()
    data_url = "data:image/png;base64," + base64.b64encode(expected).decode("ascii")
    with sync_playwright() as playwright:
        portable_browser = Path(getattr(sys, "_MEIPASS", "")) / "portable-chrome" / "chrome.exe"
        browser_options = {"headless": True}
        if portable_browser.is_file():
            browser_options["executable_path"] = str(portable_browser)
        browser = playwright.chromium.launch(**browser_options)
        page = browser.new_page()
        page.set_content(
            f'<img class="captcha" width="150" height="40" src="{data_url}">'
        )
        actual = capture_captcha_bytes(page, "img.captcha")
        browser.close()
    if actual != expected:
        raise RuntimeError("Bundled browser did not return the original CAPTCHA bytes.")

    root = tk.Tk()
    root.withdraw()
    root.update_idletasks()
    root.destroy()
    if getattr(sys, "frozen", False):
        bundle = load_model(Path(sys._MEIPASS) / "captcha-model")
        predict_image(expected, bundle)
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        raise SystemExit(portable_self_test())
    main()
