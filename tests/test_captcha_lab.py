import base64
import queue
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import tkinter as tk
from tkinter import ttk

from captcha_lab import (
    AUTO_SAVE_DELAY_MS,
    COLORS,
    CaptchaLabApp,
    _format_file_size,
    _gregorian_to_jalali,
)
from ft_auto_uploader import (
    fingerprint,
    open_state,
    pending_downloads,
    process_file,
    stage_download,
)
from ft_runtime import (
    BrowserSession,
    RuntimeActivity,
    RuntimeLog,
    RuntimeResult,
    capture_captcha_bytes,
)
from ft_runtime import load_model as load_runtime_model
from ft_settings import load_settings


class LoginModelCompatibilityTest(unittest.TestCase):
    def test_prefers_lightweight_model(self):
        lightweight = object()
        with (
            patch("ft_runtime.load_lightweight_model", return_value=lightweight),
            patch("ft_runtime.load_keras_model") as keras,
        ):
            result = load_runtime_model(Path("model"))

        self.assertEqual(result, ("lightweight", lightweight))
        keras.assert_not_called()

    def test_falls_back_to_existing_keras_model(self):
        keras_model = object()
        with (
            patch("ft_runtime.load_lightweight_model", side_effect=FileNotFoundError),
            patch("ft_runtime.load_keras_model", return_value=keras_model) as keras,
        ):
            result = load_runtime_model(Path("model"))

        self.assertEqual(result, ("keras", keras_model))
        keras.assert_called_once_with(Path("model"))


class CaptchaCaptureTest(unittest.TestCase):
    def test_reads_original_data_url_without_screenshot(self):
        image_bytes = b"original-image"
        data_url = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
        page = Mock()
        image = page.locator.return_value.nth.return_value
        page.locator.return_value.count.return_value = 1
        image.is_visible.return_value = True
        image.bounding_box.return_value = {"width": 150, "height": 40}
        image.get_attribute.return_value = data_url

        self.assertEqual(capture_captcha_bytes(page, "img.captcha"), image_bytes)
        image.screenshot.assert_not_called()

    def test_uses_element_screenshot_for_non_data_url(self):
        page = Mock()
        image = page.locator.return_value.nth.return_value
        page.locator.return_value.count.return_value = 1
        image.is_visible.return_value = True
        image.bounding_box.return_value = {"width": 150, "height": 40}
        image.get_attribute.return_value = "/captcha/image"
        image.screenshot.return_value = b"screenshot"

        self.assertEqual(capture_captcha_bytes(page, "img.captcha"), b"screenshot")
        image.screenshot.assert_called_once_with(type="png")


class BatchCaptureTest(unittest.TestCase):
    def test_formats_activity_file_sizes_compactly(self):
        self.assertEqual(_format_file_size(None), "—")
        self.assertEqual(_format_file_size(0), "0 B")
        self.assertEqual(_format_file_size(2048), "2.0 KB")
        self.assertEqual(_format_file_size(3 * 1024 * 1024), "3.0 MB")

    def test_converts_visible_dates_to_jalali_at_nowruz_boundary(self):
        self.assertEqual(_gregorian_to_jalali(2026, 3, 20), (1404, 12, 29))
        self.assertEqual(_gregorian_to_jalali(2026, 3, 21), (1405, 1, 1))
        self.assertEqual(_gregorian_to_jalali(2026, 12, 1), (1405, 9, 10))

    def test_runtime_activity_keeps_optional_file_size_backward_compatible(self):
        legacy = RuntimeActivity("upload", "old.pdf", "موفق", "ثبت شد")
        sized = RuntimeActivity("download", "new.pdf", "موفق", "ذخیره شد", 2048)

        self.assertIsNone(legacy.size_bytes)
        self.assertEqual(sized.size_bytes, 2048)

    def test_runtime_log_keeps_optional_connection_state_backward_compatible(self):
        legacy = RuntimeLog("info", "message")

        self.assertIsNone(legacy.connection_state)

    def test_connection_state_uses_structured_log_field_instead_of_message(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.results = queue.Queue()
        app.results.put(RuntimeLog("info", "متن قابل تغییر", "checking"))
        app.results.put(RuntimeLog("success", "متن قابل تغییر", "connected"))
        app.results.put(RuntimeLog("warning", "متن قابل تغییر", "disconnected"))
        app.results.put(RuntimeLog("info", "نشست FT پایان یافته؛ متن قدیمی بدون وضعیت"))
        app._set_ft_connection = Mock()
        app._log = Mock()
        app.root = Mock()

        app._poll_results()

        self.assertEqual(
            app._set_ft_connection.call_args_list,
            [
                call("در حال بررسی", "متن قابل تغییر"),
                call("متصل", "متن قابل تغییر"),
                call("قطع", "متن قابل تغییر"),
            ],
        )

    def test_pargar_test_send_uses_visible_subject_and_body_fields(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.pargar_monitor = Mock()
        app.pargar_monitor.running = False
        app._pargar_test_send_pending = Mock(return_value=False)
        sender = {"Contactid": "sender"}
        receivers = [{"Contactid": "receiver", "text": "گیرنده"}]
        app._selected_pargar_contacts = Mock(return_value=(sender, receivers))
        client = object()
        app._pargar_client = Mock(return_value=client)
        app.pargar_test_subject = Mock(**{"get.return_value": "موضوع تست"})
        app.pargar_test_body = Mock(**{"get.return_value": "متن تست"})
        app.pargar_message_max_pages = Mock(**{"get.return_value": 3})
        app._log_pargar = Mock()
        app._submit_pargar = Mock()

        with (
            patch("captcha_lab.filedialog.askopenfilename", return_value="notice.zip"),
            patch("captcha_lab.messagebox.askyesno", return_value=True),
        ):
            app._send_pargar_test_zip()

        app.pargar_test_body.get.assert_called_once_with("1.0", "end-1c")
        app._submit_pargar.assert_called_once_with(
            "pargar_test_send", app.pargar_monitor.send_test_zip,
            Path("notice.zip"), client, sender, receivers,
            "متن تست", "موضوع تست", "متن تست", 3,
            success=app._show_pargar_test_sent,
        )

    def test_successful_start_opens_main_dashboard_tab(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app._after_login = Mock()
        app._set_ft_connection = Mock()
        app.notebook = Mock()
        app.dashboard_tab = object()
        app.auto_upload_enabled = Mock()
        app.auto_download_enabled = Mock()
        app._save_preferences = Mock()
        app._upload_folder = Mock()
        app._download_available = Mock()

        app._after_start("ورود موفق", "user", "password")

        app.notebook.select.assert_called_once_with(app.dashboard_tab)
        app._set_ft_connection.assert_called_once_with("متصل", "ورود موفق")
        app._upload_folder.assert_called_once_with(automatic=True)
        app._download_available.assert_called_once_with(automatic=True)

    def test_pargar_preflight_runs_before_connection_validation(self):
        from ft_settings import AppSettings

        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.queued_browser_tasks = set()
        app._current_settings = Mock(return_value=AppSettings(pargar_watch_dir="incoming"))
        app.pargar_monitor_status = Mock()
        app.pargar_monitor_enabled = Mock()
        app.pargar_start_button = Mock()
        app._submit_pargar = Mock()

        app._start_pargar_monitor()

        operation, function, folder = app._submit_pargar.call_args.args
        self.assertEqual(operation, "pargar_preflight")
        self.assertEqual(function.__name__, "inspect_pargar_folder")
        self.assertEqual(folder, Path("incoming"))
        self.assertIs(app._submit_pargar.call_args.kwargs["success"].__self__, app)
        app.pargar_monitor_enabled.set.assert_called_once_with(True)
        app.pargar_monitor_status.set.assert_called_once_with("در حال بررسی پوشه...")

    def test_pargar_monitor_checkbox_uses_existing_start_and_stop_actions(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.pargar_monitor_enabled = Mock()
        app._start_pargar_monitor = Mock()
        app._stop_pargar_monitor = Mock()

        app.pargar_monitor_enabled.get.return_value = True
        app._toggle_pargar_monitor()
        app._start_pargar_monitor.assert_called_once_with()

        app.pargar_monitor_enabled.get.return_value = False
        app._toggle_pargar_monitor()
        app._stop_pargar_monitor.assert_called_once_with()

    def test_failed_automatic_login_waits_for_manual_login(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        session.login = Mock(side_effect=RuntimeError("login failed"))
        session._open_page = Mock()
        session._ensure_file_manager = Mock()
        with session.executor:
            result = session.start_session("user", "password", "img", Path("model"), 0.3, 5)
        self.assertEqual(result, "ورود دستی تکمیل شد.")
        session._ensure_file_manager.assert_called_once_with(automatic_login=False)

    def test_expired_session_reauthenticates_before_continuing(self):
        from ft_settings import AppSettings
        session = BrowserSession(Path("profile") / "browser-profile", queue.Queue())
        session.page = Mock()
        session.page.is_closed.return_value = False
        session.login = Mock(return_value="ورود موفق")
        button = Mock()
        def require_login(page, timeout, handler):
            handler(button, timeout)
        with (
            session.executor,
            patch("ft_runtime.wait_for_file_manager", side_effect=require_login),
            patch("ft_runtime.load_settings", return_value=AppSettings()),
            patch("ft_runtime.load_credentials", return_value=("user", "password")),
        ):
            session._ensure_file_manager()
        session.login.assert_called_once()
        button.wait_for.assert_called_once_with(state="visible", timeout=10_000)
        connection_states = [
            item.connection_state
            for item in list(session.results.queue)
            if isinstance(item, RuntimeLog)
        ]
        self.assertEqual(connection_states, ["checking", "connected"])

    def test_download_api_rejects_html_and_redirects(self):
        html = Mock(ok=True, status=200, headers={"content-type": "text/html"})
        html.json.side_effect = ValueError("Expecting value")
        redirect = Mock(ok=False, status=302)

        for response, expected in [(html, "HTML"), (redirect, "HTTP 302")]:
            with self.subTest(status=response.status):
                with self.assertRaisesRegex(RuntimeError, expected):
                    BrowserSession._response_data(response, "دریافت گروه‌های فایل")

        redirect.json.assert_not_called()

    def test_batch_prediction_result_displays_exact_match_rate(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.results = queue.Queue()
        app.results.put(
            RuntimeResult(
                "predict_batch",
                "predict_batch",
                True,
                {"count": 2, "evaluated": 2, "matches": 1, "exact_match": 0.5},
            )
        )
        app.callbacks = {}
        app.upload_task_id = None
        app.download_task_id = None
        app.status = Mock()
        app._log = Mock()
        app.root = Mock()

        app._poll_results()

        message = "تست Batch تمام شد؛ 2 تصویر — تطبیق دقیق: 1 از 2 (50.0%)"
        app.status.set.assert_called_once_with(message)
        app._log.assert_called_once_with("success", message)

    def test_prepared_batch_predictions_open_keyboard_review(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.results = queue.Queue()
        app.results.put(
            RuntimeResult(
                "prepare_batch_review",
                "prepare_batch_review",
                True,
                {"count": 3, "batch_dir": "batch"},
            )
        )
        app.callbacks = {}
        app.upload_task_id = None
        app.download_task_id = None
        app.status = Mock()
        app._log = Mock()
        app._open_batch_review = Mock()
        app.root = Mock()

        app._poll_results()

        message = "پیشنهاد مدل برای 3 تصویر آماده شد؛ بازبینی را با Enter ادامه دهید."
        app.status.set.assert_called_once_with(message)
        app._log.assert_called_once_with("success", message)
        app._open_batch_review.assert_called_once_with(Path("batch"))

    def test_confirmed_review_label_is_saved_before_showing_next_image(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.batch_review_rows = [
            {"filename": "images/one.png", "label": "", "prediction": "12345"},
            {"filename": "images/two.png", "label": "", "prediction": "67890"},
        ]
        app.batch_review_index = 0
        app.batch_review_dir = Path("batch")
        app.batch_review_label = Mock(**{"get.return_value": "۱۲۳۴۵"})
        app.sequence_length = Mock(**{"get.return_value": 5})
        app._show_batch_review_row = Mock()

        with patch(
            "captcha_lab.save_batch_review_label", return_value="12345"
        ) as save:
            result = app._save_batch_review_and_advance()

        save.assert_called_once_with(
            Path("batch"), "images/one.png", "۱۲۳۴۵", 5
        )
        self.assertEqual(app.batch_review_rows[0]["label"], "12345")
        self.assertEqual(app.batch_review_index, 1)
        app._show_batch_review_row.assert_called_once_with()
        self.assertEqual(result, "break")

    def test_failed_ft_login_does_not_block_or_stop_pargar_monitor(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.results = queue.Queue()
        app.results.put(RuntimeResult("login-1", "login", False, "network error"))
        app.callbacks = {}
        app.active_tasks = {"login-1"}
        app.queued_browser_tasks = set()
        app.upload_task_id = None
        app.download_task_id = None
        app.status = Mock()
        app._log = Mock()
        app._sync_activity_status = Mock()
        app.pargar_monitor = Mock()
        app.root = Mock()

        with patch("captcha_lab.messagebox.showerror") as showerror:
            app._poll_results()

        showerror.assert_not_called()
        app.pargar_monitor.stop.assert_not_called()
        app.status.set.assert_any_call(
            "ورود FT ناموفق بود؛ پایش پرگار مستقل ادامه دارد."
        )
        app._log.assert_called_once_with("error", "login: network error")

    def test_upload_history_reports_each_status(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app._log = Mock()
        app.status = Mock()

        app._display_upload_history(
            [("report.pdf", "queued", 10), ("pending.pdf", "uploaded", 20)]
        )

        messages = [call.args[1] for call in app._log.call_args_list]
        self.assertIn("موفق: 1", messages[0])
        self.assertTrue(any("ارسال نهایی موفق" in message for message in messages))
        self.assertTrue(any("در انتظار اسکن" in message for message in messages))

    def test_auto_upload_uses_configured_interval_and_skips_overlap(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.root = Mock()
        app.closing = False
        app.auto_upload_suspended = False
        app.auto_upload_enabled = Mock()
        app.auto_upload_enabled.get.return_value = True
        app.upload_interval_seconds = Mock()
        app.upload_interval_seconds.get.return_value = 30
        app._upload_folder = Mock()

        app._auto_upload_tick()

        app._upload_folder.assert_called_once_with(automatic=True)
        app.root.after.assert_called_once_with(
            30_000, app._auto_upload_tick
        )

        app.upload_task_id = "upload-1"
        app._log = Mock()
        app.browser = Mock()
        app._upload_folder = CaptchaLabApp._upload_folder.__get__(app)
        app._upload_folder(automatic=True)
        app.browser.upload_folder.assert_not_called()

    def test_auto_download_uses_configured_interval_and_skips_overlap(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.root = Mock()
        app.closing = False
        app.auto_download_suspended = False
        app.auto_download_enabled = Mock()
        app.auto_download_enabled.get.return_value = True
        app.download_interval_seconds = Mock()
        app.download_interval_seconds.get.return_value = 30
        app._download_available = Mock()

        app._auto_download_tick()

        app._download_available.assert_called_once_with(automatic=True)
        app.root.after.assert_called_once_with(30_000, app._auto_download_tick)

        app.download_task_id = "download-1"
        app._environment_code = Mock(return_value="intranet")
        app.download_dir = Mock()
        app.browser = Mock()
        app._download_available = CaptchaLabApp._download_available.__get__(app)
        app._download_available(automatic=True)
        app.browser.download_available_files.assert_not_called()

    def test_automatic_download_error_suspends_download_polling_only(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.root = Mock()
        app.status = Mock()
        app._log = Mock()
        app.callbacks = {}
        app.results = queue.Queue()
        app.closing = False
        app._download_interval_ms = Mock(return_value=10_000)
        app._download_available = Mock()
        app.upload_task_id = "upload"
        app.download_task_id = "download"
        app.auto_upload_suspended = False
        app.auto_download_suspended = False
        app.auto_upload_enabled = Mock(**{"get.return_value": True})
        app.auto_download_enabled = Mock(**{"get.return_value": True})
        app.results.put(RuntimeResult("download", "auto_download_files", False, "network error"))
        app.results.put(RuntimeResult("upload", "auto_upload_folder", True, {
            "processed": 0, "failed": 2, "oversized": 0, "stopped": True,
        }))

        app._poll_results()
        app._auto_download_tick()

        self.assertIsNone(app.upload_task_id)
        self.assertIsNone(app.download_task_id)
        self.assertFalse(app.auto_upload_suspended)
        self.assertTrue(app.auto_download_suspended)
        app._download_available.assert_not_called()
        errors = [entry.args[1] for entry in app._log.call_args_list if entry.args[0] == "error"]
        self.assertEqual(errors, ["auto_download_files: network error"])

    def test_thinclient_test_mode_starts_and_repeats_downloads(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.root = Mock()
        app.closing = False
        app.auto_download_suspended = True
        app.auto_download_enabled = Mock()
        app.auto_download_enabled.get.return_value = False
        app.thinclient_test_download = Mock()
        app.thinclient_test_download.get.return_value = True
        app._environment_code = Mock(return_value="thinclient")
        app.download_dir = Mock()
        app.watch_dir = Mock()
        app.watch_dir.get.return_value = ""
        app.download_task_id = None
        app._download_interval_ms = Mock(return_value=10_000)
        app._log = Mock()
        app._save_preferences = Mock()
        app.browser = Mock()
        app._submit = Mock(return_value="download-1")
        destination = Path("downloads")

        with patch("captcha_lab._existing_directory", return_value=destination):
            app._toggle_test_download()
            app._auto_download_tick()
            app._submit.assert_called_once_with(
                "auto_download_files", app.browser.download_available_files,
                "thinclient", destination, None, True, app.download_cancelled,
                success=app._after_auto_download, announce=False,
            )
            app.download_task_id = None
            app._auto_download_tick()
            self.assertEqual(app._submit.call_count, 2)
            app.download_task_id = None
            app.thinclient_test_download.get.return_value = False
            app._auto_download_tick()
            self.assertEqual(app._submit.call_count, 2)

    def test_download_available_combines_listing_and_download(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        records = [{"remote_id": "file-1"}]
        expected = {"downloaded": 1, "skipped": 0, "failed": 0}
        session.list_downloadable_files = Mock(return_value=records)
        session.download_files = Mock(return_value=expected)
        try:
            actual = session.download_available_files(
                "intranet", Path("downloads"), Path("uploads")
            )
        finally:
            session.executor.shutdown(wait=False, cancel_futures=True)

        self.assertEqual(actual, expected)
        session.list_downloadable_files.assert_called_once_with("intranet")
        session.download_files.assert_called_once_with(
            records, Path("downloads"), "intranet", Path("uploads")
        )

    def test_stopping_queued_download_skips_listing(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        session.list_downloadable_files = Mock()
        cancelled = Mock()
        cancelled.is_set.return_value = True
        with session.executor:
            result = session.download_available_files(
                "thinclient", Path("downloads"), cancelled=cancelled,
            )
        session.list_downloadable_files.assert_not_called()
        self.assertEqual(result, {"downloaded": 0, "skipped": 0, "failed": 0})

    def test_only_confirmed_auto_login_is_saved(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.base_dir = Path("profile")
        app.credential_status = Mock()
        app._log = Mock()
        with patch("captcha_lab.save_credentials") as save:
            app._after_login("ورود قبلاً انجام شده است.", "user", "password")
            save.assert_not_called()
            app._after_login("ورود موفق", "user", "password")
            save.assert_called_once_with(app.base_dir, "user", "password")

    def test_save_entered_credentials_works_before_login(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.base_dir = Path("profile")
        app.username = Mock()
        app.username.get.return_value = "user"
        app.password = Mock()
        app.password.get.return_value = "password"
        app.credential_status = Mock()
        app._log = Mock()
        with patch("captcha_lab.save_credentials") as save:
            app._save_entered_credentials()
        save.assert_called_once_with(app.base_dir, "user", "password")
        app.credential_status.set.assert_called_once()

    def test_refresh_downloads_enables_thinclient_loopback_only_when_selected(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.download_task_id = None
        app.browser = Mock()
        app._submit = Mock(return_value="download-1")
        app._environment_code = Mock(return_value="thinclient")
        app.thinclient_test_download = Mock()
        app.thinclient_test_download.get.return_value = True

        app._refresh_downloads()

        app._submit.assert_called_once_with(
            "list_downloadable_files",
            app.browser.list_downloadable_files,
            "thinclient",
            15.0,
            True,
            success=app._display_download_files,
        )

    def test_download_folder_picker_falls_back_from_invalid_saved_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = CaptchaLabApp.__new__(CaptchaLabApp)
            app.base_dir = Path(temporary)
            app.download_dir = Mock()
            app.download_dir.get.return_value = str(Path(temporary) / "missing")
            app._save_preferences = Mock()

            with patch("captcha_lab.filedialog.askdirectory", return_value="") as choose:
                app._choose_download_folder()

        choose.assert_called_once_with(
            title="پوشه مقصد دانلود را انتخاب کنید",
            initialdir=temporary,
        )
        app.download_dir.set.assert_not_called()

    def test_upload_folder_can_be_opened_with_shared_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = CaptchaLabApp.__new__(CaptchaLabApp)
            app.watch_dir = Mock(**{"get.return_value": temporary})
            app._log = Mock()

            with patch("captcha_lab.os.startfile") as startfile:
                app._open_upload_folder()

        startfile.assert_called_once_with(Path(temporary).resolve())
        app._log.assert_called_once_with("success", "پوشه ورودی آپلود باز شد.")

    def test_open_folder_rejects_missing_directory(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.watch_dir = Mock(**{"get.return_value": "missing-folder"})
        app._log = Mock()

        with (
            patch("captcha_lab.os.startfile") as startfile,
            patch("captcha_lab.messagebox.showerror") as showerror,
        ):
            app._open_upload_folder()

        startfile.assert_not_called()
        message = "ابتدا پوشه ورودی آپلود معتبر انتخاب کنید."
        app._log.assert_called_once_with("error", message)
        showerror.assert_called_once_with("خطا", message)

    def test_selecting_upload_folder_explains_processing_rules(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = CaptchaLabApp.__new__(CaptchaLabApp)
            app.base_dir = Path(temporary)
            app.watch_dir = Mock(**{"get.return_value": ""})
            app.auto_upload_warning = "old"
            app._save_preferences = Mock(return_value=True)
            app._log = Mock()

            with (
                patch("captcha_lab.filedialog.askdirectory", return_value=temporary),
                patch("captcha_lab.messagebox.showinfo") as showinfo,
            ):
                app._choose_upload_folder()

        app.watch_dir.set.assert_called_once_with(temporary)
        self.assertIsNone(app.auto_upload_warning)
        self.assertIn("زیرپوشه‌ها", showinfo.call_args.args[1])
        self.assertIn("نتیجه صریحاً سالم", showinfo.call_args.args[1])

    def test_empty_upload_folder_is_not_treated_as_current_directory(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.upload_task_id = None
        app.watch_dir = Mock()
        app.watch_dir.get.return_value = ""
        app.max_files_per_run = Mock()
        app.max_files_per_run.get.return_value = 10
        app.max_file_size_mb = Mock()
        app.max_file_size_mb.get.return_value = 100
        app.browser = Mock()

        with patch("captcha_lab.messagebox.showerror") as showerror:
            app._upload_folder()

        showerror.assert_called_once_with("خطا", "ابتدا یک پوشه معتبر انتخاب کنید.")
        app.browser.upload_folder.assert_not_called()

    def test_collects_requested_images_and_refreshes_between_them(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = BrowserSession(Path(temporary) / "profile", queue.Queue())
            session.page = Mock()
            batch_dir = Path(temporary) / "batch"
            try:
                with patch("ft_runtime.capture_captcha_bytes", return_value=b"png") as capture:
                    result = session.collect_batch("img.captcha", batch_dir, 3, 0)
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

            self.assertEqual(result["count"], 3)
            self.assertEqual(capture.call_count, 3)
            self.assertEqual(session.page.reload.call_count, 2)
            self.assertEqual(len(list((batch_dir / "images").glob("*.png"))), 3)

    def test_waits_configured_delay_after_each_reload(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = BrowserSession(Path(temporary) / "profile", queue.Queue())
            session.page = Mock()
            batch_dir = Path(temporary) / "batch"
            try:
                with (
                    patch("ft_runtime.capture_captcha_bytes", return_value=b"png"),
                    patch.object(session.batch_cancelled, "wait", return_value=False) as wait,
                ):
                    session.collect_batch("img.captcha", batch_dir, 3, 2.5)
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

            self.assertEqual(wait.call_args_list, [call(2.5)] * 2)

    def test_stop_during_reload_delay_prevents_next_captcha_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = BrowserSession(Path(temporary) / "profile", queue.Queue())
            session.page = Mock()
            batch_dir = Path(temporary) / "batch"
            try:
                with (
                    patch("ft_runtime.capture_captcha_bytes", return_value=b"png") as capture,
                    patch.object(session.batch_cancelled, "wait", return_value=True),
                ):
                    result = session.collect_batch("img.captcha", batch_dir, 3, 5)
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

            self.assertEqual(result["count"], 1)
            self.assertEqual(capture.call_count, 1)
            session.page.reload.assert_called_once_with(wait_until="domcontentloaded")

    def test_repeated_open_reuses_one_browser_session(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        context = Mock()
        page = Mock()
        page.is_closed.return_value = False
        page.url = "about:blank"
        playwright = Mock()
        starter = Mock()
        starter.start.return_value = playwright
        playwright_module = types.ModuleType("playwright")
        sync_api_module = types.ModuleType("playwright.sync_api")
        sync_api_module.sync_playwright = Mock(return_value=starter)
        playwright_module.sync_api = sync_api_module
        try:
            with (
                patch.dict(
                    sys.modules,
                    {
                        "playwright": playwright_module,
                        "playwright.sync_api": sync_api_module,
                    },
                ),
                patch(
                    "ft_runtime.launch_persistent_session",
                    return_value=(context, page),
                ) as launch,
            ):
                session.open()
                session.open()
        finally:
            session.close()
            session.executor.shutdown(wait=False, cancel_futures=True)

        sync_api_module.sync_playwright.assert_called_once_with()
        launch.assert_called_once_with(playwright, Path("profile"))
        self.assertEqual(page.goto.call_count, 2)

    def test_failed_browser_launch_stops_playwright_before_retry(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        failed_playwright, retry_playwright = Mock(), Mock()
        sync_api = types.ModuleType("playwright.sync_api")
        starter = Mock()
        starter.start.side_effect = [failed_playwright, retry_playwright]
        sync_api.sync_playwright = Mock(return_value=starter)
        context, page = Mock(), Mock()
        page.url = "about:blank"

        with (
            patch.dict(sys.modules, {"playwright.sync_api": sync_api}),
            patch(
                "ft_runtime.launch_persistent_session",
                side_effect=[RuntimeError("Chromium launch failed"), (context, page)],
            ) as launch,
            session.executor as worker,
        ):
            try:
                with self.assertRaisesRegex(RuntimeError, "Chromium launch failed"):
                    worker.submit(session.open).result()
                failed_playwright.stop.assert_called_once_with()
                self.assertIsNone(session.playwright)
                self.assertIsNone(session.page)

                worker.submit(session.open).result()
                launch.assert_called_with(retry_playwright, Path("profile"))
                self.assertIs(session.page, page)
            finally:
                worker.submit(session.close).result()

    def test_reopens_browser_after_context_close(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        old_driver, new_driver = Mock(), Mock()
        new_context, new_page = Mock(), Mock()
        new_page.url = "about:blank"
        session.playwright = old_driver
        session.context = Mock()
        session.page = Mock()
        session._on_context_closed(session.context)
        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.sync_playwright = Mock()
        sync_api.sync_playwright.return_value.start.return_value = new_driver
        with (
            patch.dict(sys.modules, {"playwright.sync_api": sync_api}),
            patch("ft_runtime.launch_persistent_session", return_value=(new_context, new_page)),
            session.executor as worker,
        ):
            try:
                worker.submit(session.open).result()
                old_driver.stop.assert_called_once_with()
                self.assertIs(session.page, new_page)
                new_page.goto.assert_called_once()
            finally:
                worker.submit(session.close).result()

    def test_start_resumes_existing_ft_session_from_sign_in_prompt(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        session.context, session.page = Mock(), Mock()
        page = session.page
        page.is_closed.return_value = False
        page.url = "https://ft.nioc.ir/dargah/user/sign-in"
        page.get_by_text.return_value.is_visible.return_value = True
        page.goto.side_effect = lambda url, **_kwargs: setattr(page, "url", url)
        with (
            session.executor,
            patch("ft_runtime.load_model") as load,
        ):
            result = session.login("", "", "img", Path("model"), 0.3, 1)
        self.assertEqual(result, "ورود قبلاً انجام شده است.")
        self.assertTrue(page.goto.call_args.args[0].startswith("https://ft.nioc.ir/filemanager/"))
        page.goto.assert_called_once()
        load.assert_not_called()

    def test_manual_login_reuses_open_browser_page(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        session.context = Mock()
        session.page = Mock()
        session.page.is_closed.return_value = False
        session.page.url = "https://ft.nioc.ir/dargah/user/sign-in"
        session.page.get_by_text.return_value.is_visible.return_value = False
        try:
            message = session.manual_login()
        finally:
            session.executor.shutdown(wait=False, cancel_futures=True)

        session.page.goto.assert_called_once_with(
            "https://ft.nioc.ir/dargah/user/sign-in",
            wait_until="domcontentloaded",
        )
        self.assertIn("ورود دستی", message)

    def test_automatic_login_uses_configured_attempt_limit(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        session.context = Mock()
        session.page = Mock()
        session.page.is_closed.return_value = False
        session.page.url = "https://ft.nioc.ir/dargah/user/sign-in"
        session.page.get_by_text.return_value.is_visible.return_value = False
        session.page.wait_for_url.side_effect = RuntimeError("wrong captcha")
        try:
            with (
                patch("ft_runtime.load_model", return_value=object()),
                patch("ft_runtime.capture_captcha_bytes", return_value=b"captcha"),
                patch("ft_runtime.predict_image", return_value=("1234", 0.9)) as predict,
            ):
                with self.assertRaisesRegex(RuntimeError, "پس از 5 تلاش"):
                    session.login(
                        "username",
                        "password",
                        "img.captcha",
                        Path("model"),
                        0.3,
                        5,
                        2.5,
                    )
        finally:
            session.executor.shutdown(wait=False, cancel_futures=True)

        self.assertEqual(predict.call_count, 5)
        self.assertEqual(session.page.goto.call_count, 4)
        self.assertEqual(session.page.wait_for_timeout.call_args_list, [call(2500)] * 5)

    def test_low_confidence_captcha_is_filled_without_submission(self):
        session = BrowserSession(Path("profile"), queue.Queue())
        session.context, session.page = Mock(), Mock()
        session.page.is_closed.return_value = False
        session.page.url = "https://ft.nioc.ir/dargah/user/sign-in"
        session.page.get_by_text.return_value.is_visible.return_value = False
        captcha_input = Mock()
        session.page.locator.side_effect = [Mock(), Mock(), Mock(), captcha_input]
        with (
            session.executor,
            patch("ft_runtime.load_model"),
            patch("ft_runtime.capture_captcha_bytes"),
            patch("ft_runtime.predict_image", return_value=("0123", 0.2)),
        ):
            with self.assertRaisesRegex(RuntimeError, "پس از 1 تلاش"):
                session.login("username", "password", "img", Path("model"), 0.3, 1)
        captcha_input.fill.assert_called_once_with("0123")
        captcha_input.press.assert_not_called()
        session.page.wait_for_timeout.assert_not_called()
        session.page.reload.assert_not_called()

    def test_empty_upload_folder_finishes_without_database_work(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = BrowserSession(Path(temporary) / "profile", queue.Queue())
            session.page = Mock()
            session.context = Mock()
            try:
                with patch("ft_runtime.wait_for_file_manager") as wait:
                    result = session.upload_folder(Path(temporary), 5, 10)
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

            wait.assert_not_called()
            self.assertEqual(result, {"processed": 0, "failed": 0, "oversized": 0})

    def test_intranet_upload_uses_verified_root_listing(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            folder = base / "inbox"
            folder.mkdir()
            source = folder / "report.pdf"
            source.write_bytes(b"payload")
            session = BrowserSession(base / "profile", queue.Queue())
            session.page = Mock()
            session.context = Mock()
            listed = {
                "id": "remote-1", "groupId": "group-1", "parentId": None,
                "name": "__FT_IN__report", "extension": ".pdf",
                "size": 7, "directory": False,
            }

            def process(*args, **kwargs):
                self.assertEqual(kwargs["list_intranet_items"](), [listed])
                return "queued"

            try:
                with (
                    patch.object(session, "_ensure_file_manager"),
                    patch.object(
                        session, "_open_upload_root",
                        return_value=("group-1", {"items": [], "totalCount": 0}),
                    ) as open_root,
                    patch.object(
                        session, "_transfer_file_manager",
                        return_value=("https://ft.example/api/", {}),
                    ),
                    patch.object(session, "_file_manager_items", return_value=[listed]) as items,
                    patch("ft_runtime.process_file", side_effect=process) as process_mock,
                ):
                    result = session.upload_folder(folder, 0, 0, "intranet")
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

        self.assertEqual(result["processed"], 1)
        open_root.assert_called_once_with()
        items.assert_called_once_with(
            "https://ft.example/api/", {}, "group-1", None
        )
        process_mock.assert_called_once()

    def test_fava_folder_is_created_once_and_resolved_by_listing(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = BrowserSession(Path(temporary), queue.Queue(), use_fava=True)
            session.context = Mock()
            folder = {"id": "folder", "name": "فاوا", "directory": True}
            try:
                with (
                    patch.object(session, "_file_manager_items", side_effect=[[], [folder], [folder]]),
                    patch.object(session, "_response_data"),
                ):
                    self.assertEqual(session._fava_folder_id({}, "group", create=True), "folder")
                    self.assertEqual(session._fava_folder_id({}, "group", create=True), "folder")
                session.context.request.post.assert_called_once()
                self.assertEqual(
                    session.context.request.post.call_args.kwargs["data"],
                    {"name": "فاوا", "parentId": None, "GroupId": "group", "accessLevel": None},
                )
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

    def test_fava_cleanup_revalidates_preview_and_only_deletes_listed_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = BrowserSession(Path(temporary), queue.Queue(), use_fava=True)
            session.context = Mock()
            try:
                with (
                    patch.object(session, "_ensure_file_manager"),
                    patch.object(session, "_file_manager_headers", return_value={}),
                    patch.object(session, "_default_group_id", return_value="group"),
                    patch.object(session, "_fava_folder_id", return_value="folder"),
                    patch.object(session, "_file_manager_items") as items,
                    patch.object(session, "_response_data"),
                ):
                    records = [
                        {"id": "subfolder", "directory": True, "parentId": "folder"},
                        {"id": "file", "directory": False, "parentId": "folder"},
                    ]
                    items.return_value = records
                    preview = session.preview_fava_cleanup()
                    self.assertEqual(preview, ("group", "folder", ("file",)))
                    items.return_value = records[:1]
                    with self.assertRaises(RuntimeError):
                        session.delete_fava_files(preview)
                    session.context.request.delete.assert_not_called()
                    items.return_value = records
                    self.assertEqual(session.delete_fava_files(preview), 1)
                    self.assertEqual(
                        session.context.request.delete.call_args.kwargs["data"],
                        {"ids": ["file"], "groupId": "group"},
                    )
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

    def test_automatic_upload_skips_unchanged_failure_before_applying_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "inbox"
            folder.mkdir()
            first, second = (folder / name for name in ("a.zip", "b.zip"))
            first.write_bytes(b"bad")
            second.write_bytes(b"next")
            session = BrowserSession(Path(temporary) / "profile", queue.Queue())
            try:
                with (
                    patch.object(session, "_ensure_file_manager"),
                    patch("ft_runtime.process_file", side_effect=[RuntimeError("HTTP 400"), None, None]) as process,
                    patch("ft_runtime.monotonic", return_value=0) as clock,
                ):
                    session.upload_folder(folder, 1, 0, "thinclient", automatic=True)
                    session.upload_folder(folder, 1, 0, "thinclient", automatic=True)
                    clock.return_value = 180
                    session.upload_folder(folder, 1, 0, "thinclient", automatic=True)
                self.assertEqual([call.args[3] for call in process.call_args_list], [first, second, first])
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

    def test_upload_stops_only_after_two_consecutive_errors(self):
        scenarios = (
            ([Exception("first"), None, Exception("third"), None], 4, False),
            ([Exception("first"), Exception("second"), None], 2, True),
        )
        for side_effects, expected_calls, should_stop in scenarios:
            with self.subTest(should_stop=should_stop), tempfile.TemporaryDirectory() as temporary:
                folder = Path(temporary) / "inbox"
                folder.mkdir()
                for index in range(len(side_effects)):
                    (folder / f"{index}.pdf").write_bytes(b"data")
                results = queue.Queue()
                session = BrowserSession(Path(temporary) / "profile", results)
                session.page = Mock()
                session.page.is_closed.return_value = False
                session.context = Mock()
                try:
                    with (
                        patch("ft_runtime.wait_for_file_manager"),
                        patch("ft_runtime.process_file", side_effect=side_effects) as process,
                    ):
                        result = session.upload_folder(folder, 0, 0, "thinclient")
                finally:
                    session.executor.shutdown(wait=False, cancel_futures=True)

                self.assertEqual(process.call_count, expected_calls)
                self.assertEqual(result.get("stopped", False), should_stop)
                messages = [item.message for item in list(results.queue)]
                self.assertEqual(
                    any("دو ردیف پیاپی" in message for message in messages), should_stop
                )
                activities = [
                    item for item in list(results.queue)
                    if isinstance(item, RuntimeActivity)
                ]
                self.assertEqual(len(activities), expected_calls)
                self.assertTrue(all(item.service == "upload" for item in activities))

    def test_downloads_only_opposite_origin_and_blocks_reverse_upload(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            session = BrowserSession(base / "browser-profile", queue.Queue())
            session.page = Mock()
            session.context = Mock()
            groups = Mock(ok=True, status=200)
            groups.json.return_value = {
                "isSuccess": True,
                "data": [{"id": "group-1", "isDefault": True, "isDisabled": False}],
            }
            listing = Mock(ok=True, status=200)
            listing.json.return_value = {
                "isSuccess": True,
                "data": {
                    "totalCount": 3,
                    "items": [
                        {
                            "id": "remote-1",
                            "groupId": "group-1",
                            "name": "__FT_TC__report",
                            "extension": ".pdf",
                            "size": 7,
                            "directory": False,
                        },
                        {
                            "id": "remote-2",
                            "groupId": "group-1",
                            "name": "__FT_IN__local",
                            "extension": ".pdf",
                            "size": 7,
                            "directory": False,
                        },
                        {
                            "id": "remote-3",
                            "groupId": "group-1",
                            "name": "untagged",
                            "extension": ".pdf",
                            "size": 7,
                            "directory": False,
                        },
                    ],
                },
            }
            download = Mock(ok=True, status=200)
            download.body.return_value = b"payload"
            session.page.evaluate.return_value = "test-role"
            session.context.request.get.side_effect = [groups, download]
            session.context.request.put.return_value = listing
            destination = upload_dir = base / "shared"
            destination.mkdir()
            try:
                with patch.object(session, "_ensure_file_manager"):
                    records = session.list_downloadable_files("intranet")
                    result = session.download_files(
                        records, destination, "intranet", upload_dir
                    )
                connection = open_state(base / "state.db")
                try:
                    with patch("ft_auto_uploader._write_network_debug"):
                        reverse = process_file(
                            connection,
                            Mock(),
                            Mock(),
                            destination / "report.pdf",
                            upload_dir / "_uploaded",
                            1,
                            environment="intranet",
                        )
                finally:
                    connection.close()
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

        self.assertEqual([record["name"] for record in records], ["report.pdf"])
        self.assertEqual(
            session.context.request.get.call_args_list,
            [
                call("https://ft.nioc.ir/filemanager-api/api/v1/Group/GetAllUserGroups",
                     headers={}, max_redirects=0),
                call("https://ft.nioc.ir/filemanager-api/api/v1/File/DownloadFile",
                     headers={}, max_redirects=0,
                     params={"fileId": "remote-1", "groupId": "group-1"},
                     timeout=120_000),
            ],
        )
        listing_url, = session.context.request.put.call_args.args
        self.assertEqual(listing_url, "https://ft.nioc.ir/filemanager-api/api/v1/File/GetFilesAndFolders")
        self.assertEqual(session.context.request.put.call_args.kwargs["headers"], {})
        self.assertEqual(result, {"downloaded": 1, "skipped": 0, "failed": 0})
        self.assertEqual(reverse, "downloaded")

    def test_shared_folder_recovers_download_before_or_after_publication(self):
        for already_published in (False, True):
            with self.subTest(already_published=already_published), tempfile.TemporaryDirectory() as directory:
                base = Path(directory).resolve()
                shared = base / "shared"
                shared.mkdir()
                temporary = shared / "report.part"
                destination = shared / "report.pdf"
                temporary.write_bytes(b"downloaded content")
                file_hash = fingerprint(temporary)
                connection = open_state(base / "state.db")
                session = BrowserSession(base / "browser-profile", queue.Queue())
                session.list_downloadable_files = Mock(return_value=[])
                renamed_copy = shared / "renamed.pdf"
                renamed_copy.write_bytes(temporary.read_bytes())
                try:
                    stage_download(connection, "remote-1", file_hash, temporary, destination, "thinclient")
                    if already_published:
                        temporary.rename(destination)
                    with patch("ft_auto_uploader._write_network_debug"):
                        outcome = process_file(
                            connection, Mock(), Mock(), renamed_copy, shared / "_uploaded", 1,
                            environment="intranet",
                        )
                    self.assertEqual(outcome, "downloaded")
                    with patch.object(session, "_ensure_file_manager") as ensure_file_manager:
                        result = session.download_available_files("intranet", shared, shared)
                    ensure_file_manager.assert_not_called()
                    self.assertEqual(result, {"downloaded": 1, "skipped": 0, "failed": 0})
                    self.assertEqual(destination.read_bytes(), b"downloaded content")
                    self.assertFalse(temporary.exists())
                    self.assertEqual(pending_downloads(connection), [])
                    self.assertEqual(
                        connection.execute("SELECT remote_id FROM downloads").fetchall(),
                        [("remote-1",)],
                    )
                finally:
                    connection.close()
                    session.executor.shutdown(wait=False, cancel_futures=True)

    def test_recovering_download_preserves_conflicting_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            temporary = base / "report.part"
            destination = base / "report.pdf"
            temporary.write_bytes(b"downloaded content")
            destination.write_bytes(b"existing content")
            connection = open_state(base / "state.db")
            session = BrowserSession(base / "browser-profile", queue.Queue())
            try:
                stage_download(connection, "remote-1", fingerprint(temporary), temporary,
                               destination, "thinclient")
                result = session.download_files([], base, "intranet", base)
                self.assertEqual(result, {"downloaded": 0, "skipped": 0, "failed": 1})
                self.assertEqual(destination.read_bytes(), b"existing content")
                self.assertEqual(temporary.read_bytes(), b"downloaded content")
                self.assertEqual(len(pending_downloads(connection)), 1)
            finally:
                connection.close()
                session.executor.shutdown(wait=False, cancel_futures=True)

    def test_thinclient_loopback_downloads_its_own_uploaded_file_for_testing(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            session = BrowserSession(base / "browser-profile", queue.Queue())
            session.page = Mock()
            session.context = Mock()
            groups = Mock(ok=True, status=200)
            groups.json.return_value = {
                "isSuccess": True,
                "data": [{"id": "group-1", "isDefault": True, "isDisabled": False}],
            }
            listing = Mock(ok=True, status=200)
            listing.json.return_value = {
                "isSuccess": True,
                "data": {
                    "totalCount": 1,
                    "items": [
                        {
                            "id": "remote-1",
                            "groupId": "group-1",
                            "name": "__FT_TC__report",
                            "extension": ".pdf",
                            "size": 7,
                            "directory": False,
                        }
                    ],
                },
            }
            download = Mock(ok=True, status=200)
            download.body.return_value = b"payload"
            session.context.request.get.side_effect = [groups, download]
            session.context.request.put.return_value = listing
            destination = base / "downloads"
            upload_dir = base / "uploads"
            upload_dir.mkdir()
            try:
                with patch.object(session, "_ensure_file_manager"):
                    records = session.list_downloadable_files(
                        "thinclient", allow_same_origin=True
                    )
                    result = session.download_files(
                        records,
                        destination,
                        "thinclient",
                        upload_dir,
                        allow_same_origin=True,
                    )
                    downloaded_content = (destination / "report.pdf").read_bytes()
                    for _ in range(2):
                        skipped = session.download_files(
                            records, destination, "thinclient", allow_same_origin=True
                        )
                        self.assertEqual(skipped, {"downloaded": 0, "skipped": 1, "failed": 0})
                    listing_items = listing.json.return_value["data"]["items"]
                    listing_items[0]["id"] = "remote-2"
                    session.context.request.get.side_effect = [groups, download, download]
                    duplicates = session.list_downloadable_files(
                        "thinclient", allow_same_origin=True
                    )
                    for _ in range(2):
                        skipped = session.download_files(
                            duplicates, destination, "thinclient", allow_same_origin=True
                        )
                        self.assertEqual(skipped, {"downloaded": 0, "skipped": 1, "failed": 0})
                    emitted = []
                    while not session.results.empty():
                        emitted.append(session.results.get_nowait())
                    messages = [item.message for item in emitted]
                    self.assertEqual(messages.count("قبلاً دانلود شده و نادیده گرفته شد: report.pdf"), 1)
                    self.assertEqual(messages.count("محتوای تکراری دانلود نشد: report.pdf"), 1)
                    activities = [
                        item for item in emitted if isinstance(item, RuntimeActivity)
                    ]
                    self.assertEqual(
                        [(item.name, item.result) for item in activities],
                        [
                            ("report.pdf", "موفق"),
                            ("report.pdf", "تکراری"),
                            ("report.pdf", "تکراری"),
                        ],
                    )
            finally:
                session.executor.shutdown(wait=False, cancel_futures=True)

        self.assertEqual([record["name"] for record in records], ["report.pdf"])
        self.assertEqual(result, {"downloaded": 1, "skipped": 0, "failed": 0})
        self.assertEqual(downloaded_content, b"payload")


class CredentialPersistenceTest(unittest.TestCase):
    def test_auto_save_persists_only_non_sensitive_preferences(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.settings_save_pending = "pending"
        app._save_preferences = Mock(return_value=True)

        with (
            patch("captcha_lab.save_credentials") as save_ft,
            patch("captcha_lab.save_pargar_credentials") as save_pargar,
        ):
            self.assertTrue(app._save_changed_preferences())

        self.assertIsNone(app.settings_save_pending)
        save_ft.assert_not_called()
        save_pargar.assert_not_called()
        app._save_preferences.assert_called_once_with(announce=False)

    def test_auto_save_is_debounced_for_three_seconds(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.root = Mock()
        app.settings_save_pending = "previous"
        app.root.after.return_value = "next"

        app._schedule_preferences_save()

        app.root.after_cancel.assert_called_once_with("previous")
        app.root.after.assert_called_once_with(
            AUTO_SAVE_DELAY_MS, app._save_changed_preferences
        )
        self.assertEqual(app.settings_save_pending, "next")

    def test_successful_automatic_login_saves_credentials(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        app.base_dir = Path("app-data")
        app.credential_status = Mock()
        app._log = Mock()

        with patch("captcha_lab.save_credentials") as save:
            app._after_login("ورود موفق؛ CAPTCHA: 12345", "user", "password")

        save.assert_called_once_with(Path("app-data"), "user", "password")
        logged_messages = [call.args[1] for call in app._log.call_args_list]
        self.assertNotIn("password", " ".join(logged_messages))

    def test_unverified_existing_session_does_not_save_credentials(self):
        app = CaptchaLabApp.__new__(CaptchaLabApp)
        with patch("captcha_lab.save_credentials") as save:
            app._after_login("ورود قبلاً انجام شده است.", "user", "password")

        save.assert_not_called()


class OrganizationalUiTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        with patch("captcha_lab.app_data_dir", return_value=Path(self.temporary.name)):
            self.app = CaptchaLabApp(self.root)
        self.app._login = Mock()
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            if "_login" in str(self.root.tk.call("after", "info", callback)):
                self.root.after_cancel(callback)
        self.root.update_idletasks()

    def tearDown(self):
        self.app.browser.executor.shutdown(wait=False, cancel_futures=True)
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(callback)
        self.root.destroy()
        self.temporary.cleanup()

    def test_workflow_is_separated_into_named_tabs(self):
        names = [self.app.notebook.tab(tab, "text").strip() for tab in self.app.notebook.tabs()]
        self.assertEqual(
            names,
            [
                "کنترل‌پنل",
                "ورود",
                "آپلود",
                "دانلود",
                "اتصال/CAPTCHA",
                "آموزش",
                "گزارش",
                "پرگار",
                "لاگ پرگار",
                "تاریخچه پرگار",
            ],
        )
        self.assertEqual(self.app.upload_tab.master, self.app.notebook)
        self.assertEqual(self.app.download_tab.master, self.app.notebook)
        self.assertEqual(self.app.notebook.index("current"), 0)
        self.assertFalse(hasattr(self.app, "transfer_notebook"))

    def test_dashboard_uses_existing_start_and_stop_actions(self):
        with (
            patch.object(self.app, "_start_auto_upload") as start_upload,
            patch.object(self.app, "_stop_auto_upload") as stop_upload,
        ):
            self.app.auto_upload_enabled.set(False)
            self.app.auto_upload_suspended = True
            self.app._toggle_dashboard_upload()
            start_upload.assert_called_once_with()

            self.app.auto_upload_enabled.set(True)
            self.app.auto_upload_suspended = False
            self.app._toggle_dashboard_upload()
            stop_upload.assert_called_once_with()

    def test_dashboard_distinguishes_connected_disconnected_and_checking(self):
        items = self.app.dashboard_canvas_items["login"]
        for state in ("متصل", "قطع", "در حال بررسی"):
            with self.subTest(state=state):
                self.app.ft_connection_state.set(state)
                self.app._refresh_dashboard()
                self.assertEqual(items["state"].cget("text"), state)

    def test_dashboard_lists_structured_file_and_pargar_activity(self):
        self.app.results.put(RuntimeActivity(
            "upload", "report.pdf", "موفق", "ارسال تأیید و فایل بایگانی شد", 2048
        ))
        self.app.results.put(RuntimeActivity(
            "download", "response.zip", "موفق", "فایل در پوشه مقصد ذخیره شد", 4096
        ))
        self.app._poll_results()

        rows = self.app.dashboard_activity_tree.get_children()
        values = [self.app.dashboard_activity_tree.item(row, "values") for row in rows]
        self.assertEqual(values[0][1:4], ("دانلود", "response.zip", "موفق"))
        self.assertEqual(values[1][1:4], ("آپلود", "report.pdf", "موفق"))
        self.assertEqual(values[0][4], "4.0 KB")
        self.assertEqual(values[0][6], "↓")
        self.assertEqual(values[1][6], "↑")
        self.assertEqual(
            self.app.dashboard_activity_tree.item(rows[0], "tags"), ("success",)
        )
        self.assertIn("response.zip", self.app.dashboard_download_last.get())

    def test_dashboard_has_upload_and_download_folder_shortcuts(self):
        self.assertEqual(
            self.app.dashboard_open_upload_button.cget("text"),
            "بازکردن پوشه آپلود",
        )
        self.assertEqual(
            self.app.dashboard_open_download_button.cget("text"),
            "بازکردن پوشه دانلود",
        )
        self.assertTrue(self.app.dashboard_open_upload_button._tooltip_text)
        self.assertTrue(self.app.dashboard_open_download_button._tooltip_text)

    def test_dashboard_activity_keeps_only_fifty_latest_rows(self):
        for index in range(55):
            self.app._add_dashboard_activity(
                "upload", f"file-{index}.pdf", "موفق", "ثبت شد"
            )

        rows = self.app.dashboard_activity_tree.get_children()
        self.assertEqual(len(rows), 50)
        self.assertEqual(
            self.app.dashboard_activity_tree.item(rows[0], "values")[2],
            "file-54.pdf",
        )

    def test_dashboard_reports_folder_and_credential_readiness_without_secrets(self):
        folder = Path(self.temporary.name)
        self.app.watch_dir.set(str(folder))
        self.app.download_dir.set(str(folder))
        self.app.pargar_watch_dir.set(str(folder))
        self.app.environment_label.set("تین‌کلاینت")
        self.app.password.set("top-secret")
        self.app.ft_credentials_stored = True
        self.app.pargar_credentials_stored = True
        self.app._refresh_dashboard()

        readiness = self.app.dashboard_readiness.get()
        self.assertIn("● پوشه آپلود", readiness)
        self.assertIn("● پوشه دانلود", readiness)
        self.assertIn("● پوشه پرگار", readiness)
        self.assertNotIn("top-secret", readiness)

    def test_valid_form_changes_are_saved_automatically(self):
        self.assertEqual(load_settings(self.app.base_dir).captcha_submit_delay_seconds, 1.0)
        self.app.watch_dir.set("upload-folder")
        self.app.download_dir.set("download-folder")
        self.app.upload_interval_seconds.set(25)
        self.app.captcha_submit_delay_seconds.set(3.5)
        self.app.thinclient_test_download.set(True)
        self.app._save_changed_preferences()
        settings = load_settings(self.app.base_dir)
        self.assertEqual(settings.watch_dir, "upload-folder")
        self.assertEqual(settings.download_dir, "download-folder")
        self.assertEqual(settings.upload_interval_seconds, 25)
        self.assertEqual(settings.captcha_submit_delay_seconds, 3.5)
        self.assertTrue(settings.thinclient_test_download)

    def test_login_summary_distinguishes_modes_paths_and_secure_storage(self):
        self.app.watch_dir.set("C:/upload")
        self.app.download_dir.set("C:/download")
        self.app.pargar_watch_dir.set("C:/pargar")
        self.app.upload_interval_seconds.set(20)
        self.app.auto_download_enabled.set(True)
        self.app._refresh_configuration_summary()

        summary = self.app.configuration_summary.get()
        self.assertIn("C:/upload", summary)
        self.assertIn("هر 20 ثانیه", summary)
        self.assertIn("C:/download", summary)
        self.assertIn("C:/pargar", summary)
        self.assertEqual(self.app.username.trace_info(), [])
        button_texts = {
            child.cget("text") for child in self.app.login_settings_actions.winfo_children()
            if isinstance(child, ttk.Button)
        }
        self.assertIn("ذخیره تنظیمات غیرحساس", button_texts)
        self.assertIn("ذخیره امن نام کاربری و رمز", button_texts)

    def test_primary_fields_and_environment_combos_are_compact(self):
        self.assertEqual(int(self.app.username_entry.cget("width")), 24)
        self.assertEqual(int(self.app.password_entry.cget("width")), 24)
        self.assertEqual(int(self.app.upload_environment.cget("width")), 24)
        self.assertEqual(int(self.app.download_environment.cget("width")), 24)

    def test_status_bar_distinguishes_running_from_last_status(self):
        self.assertEqual(self.app.activity_status.get(), "آماده")
        self.assertEqual(self.app.status.get(), "آماده")
        self.assertEqual(self.app.status_progress.master.grid_size()[1], 4)

        task_id = "auto_download_files-1"
        self.app.queued_browser_tasks.add(task_id)
        self.app._mark_task_started(task_id)
        self.assertEqual(self.app.activity_status.get(), "در حال اجرا")
        self.assertEqual(self.app.current_work.get(), "1 کار در صف")

        self.app.queued_browser_tasks.remove(task_id)
        self.app._sync_activity_status()
        self.assertEqual(self.app.current_work.get(), "دانلود خودکار")
        self.assertEqual(self.app.status.get(), "آماده")

        self.app.active_tasks.clear()
        self.app._sync_activity_status()
        self.assertEqual(self.app.activity_status.get(), "آماده")

    def test_status_indicator_moves_during_work_and_resets_when_idle(self):
        progress = self.app.status_progress
        elapsed = tk.BooleanVar(self.root)
        self.app._mark_task_started("auto_download_files-1")
        self.root.after(160, elapsed.set, True)
        self.root.wait_variable(elapsed)
        self.assertGreater(float(progress["value"]), 0)

        self.app.active_tasks.clear()
        self.app._sync_activity_status()
        self.root.after(120, elapsed.set, False)
        self.root.wait_variable(elapsed)
        self.assertEqual(float(progress["value"]), 0)

    def test_window_close_minimizes_to_system_tray(self):
        with patch.object(self.app, "_ensure_tray_icon", return_value=True), patch.object(
            self.root, "withdraw"
        ) as withdraw:
            self.app._minimize_to_tray()

        withdraw.assert_called_once_with()
        self.assertFalse(self.app.closing)

    def test_exit_button_is_red_and_requests_full_exit(self):
        self.assertEqual(self.app.exit_button.cget("text"), "خروج")
        self.assertEqual(str(self.app.exit_button.cget("style")), "Exit.TButton")
        style = ttk.Style(self.root)
        self.assertEqual(style.lookup("Exit.TButton", "background"), COLORS["danger"])

    def test_confirmed_exit_saves_preferences_and_closes_browser(self):
        self.app.watch_dir.set("exit-upload-folder")
        with (
            patch("captcha_lab.messagebox.askyesno", return_value=True),
            patch.object(self.app.browser, "close") as close_browser,
            patch.object(self.root, "destroy") as destroy,
        ):
            self.app.exit_button.invoke()
            self.app.browser.executor.submit(lambda: None).result(timeout=5)
            self.app._poll_results()

        self.assertEqual(load_settings(self.app.base_dir).watch_dir, "exit-upload-folder")
        close_browser.assert_called_once_with()
        destroy.assert_called_once_with()

    def test_login_and_training_actions_are_grouped_in_topic_rows(self):
        expected_rows = {
            self.app.data_actions: {0: 3, 1: 1},
            self.app.training_actions: {0: 2},
            self.app.login_actions: {0: 2},
            self.app.login_settings_actions: {0: 3},
        }
        for frame, expected in expected_rows.items():
            with self.subTest(frame=str(frame)):
                buttons = [
                    child
                    for child in frame.winfo_children()
                    if isinstance(child, ttk.Button)
                ]
                actual = {}
                for button in buttons:
                    row = button.grid_info()["row"]
                    actual[row] = actual.get(row, 0) + 1
                self.assertEqual(actual, expected)

    def test_transfer_monitors_have_matching_start_stop_controls(self):
        for transfer in ("upload", "download", "pargar"):
            with self.subTest(transfer=transfer):
                start = getattr(self.app, f"{transfer}_start_button")
                stop = getattr(self.app, f"{transfer}_stop_button")
                self.assertEqual(start.cget("text"), "شروع خودکار")
                self.assertEqual(stop.cget("text"), "توقف خودکار")
                self.assertTrue(getattr(start, "_tooltip_text", ""))
                self.assertTrue(getattr(stop, "_tooltip_text", ""))

    def test_pargar_tab_scrolls_to_keep_test_send_fields_accessible(self):
        self.root.update_idletasks()
        self.assertIsNotNone(self.app.pargar_canvas.bbox("all"))
        self.assertTrue(self.app.pargar_test_subject.get())
        self.assertTrue(self.app.pargar_test_body.get("1.0", "end-1c").strip())
        self.assertEqual(self.app.pargar_message_max_pages.get(), 3)
        self.assertEqual(self.app._current_settings().pargar_message_max_pages, 3)

    def test_upload_and_download_monitor_controls_update_local_status(self):
        with patch.object(self.app, "_upload_folder") as upload:
            self.app._start_auto_upload()
            upload.assert_called_once_with(automatic=True)
        self.assertIn("فعال", self.app.upload_monitor_status.get())
        self.assertIn("disabled", self.app.upload_start_button.state())

        self.app.upload_task_id = None
        self.app._stop_auto_upload()
        self.assertEqual(self.app.upload_monitor_status.get(), "آپلود خودکار متوقف است.")
        self.assertFalse(self.app.auto_upload_enabled.get())
        self.assertIn("disabled", self.app.upload_stop_button.state())

        with patch.object(self.app, "_download_available") as download:
            self.app._start_auto_download()
            download.assert_called_once_with(automatic=True)
        self.assertIn("فعال", self.app.download_monitor_status.get())
        self.assertIn("disabled", self.app.download_start_button.state())

        self.app.download_task_id = None
        self.app._stop_auto_download()
        self.assertEqual(self.app.download_monitor_status.get(), "دانلود خودکار متوقف است.")
        self.assertFalse(self.app.auto_download_enabled.get())
        self.assertIn("disabled", self.app.download_stop_button.state())

    def test_every_action_button_has_a_tooltip(self):
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        buttons = [
            widget
            for widget in descendants(self.root)
            if isinstance(widget, ttk.Button)
        ]
        self.assertGreaterEqual(len(buttons), 15)
        self.assertTrue(all(getattr(button, "_tooltip_text", "") for button in buttons))

    def test_log_uses_professional_dark_palette(self):
        self.assertEqual(self.app.output.cget("background"), "#111827")
        self.assertEqual(self.app.output.tag_cget("success", "foreground"), "#6CE9A6")
        self.assertEqual(self.app.pargar_output.cget("background"), "#111827")

    def test_pargar_log_is_detailed_from_start_and_separate_from_general_output(self):
        initial = self.app.pargar_output.get("1.0", "end-1c")
        self.assertIn("لاگ پرگار آماده است", initial)
        self.assertIn("فاصله پایش", initial)
        self.assertIn("delivery_intent=pargar_auto", initial)

        self.app.results.put(RuntimeResult(
            "pargar-log", "pargar_log", True,
            {"level": "warning", "message": "پیام تشخیصی پرگار"},
        ))
        self.app._poll_results()

        pargar_text = self.app.pargar_output.get("1.0", "end-1c")
        general_text = self.app.output.get("1.0", "end-1c")
        self.assertIn("پیام تشخیصی پرگار", pargar_text)
        self.assertNotIn("پیام تشخیصی پرگار", general_text)

    def test_pargar_history_tab_is_read_only_and_separate(self):
        self.app._display_pargar_history([
            ("NOTICE-1", "C:/incoming/notice.zip", "sent", "MAIL-1", "موفق", 10),
            ("NOTICE-2", "C:/incoming/failed.zip", "failed", None, "خطا", 20),
        ])

        rows = self.app.pargar_history_tree.get_children()
        self.assertEqual(len(rows), 2)
        first = self.app.pargar_history_tree.item(rows[0], "values")
        second = self.app.pargar_history_tree.item(rows[1], "values")
        self.assertEqual(first[1:5], ("موفق", "NOTICE-1", "notice.zip", "MAIL-1"))
        self.assertEqual(second[1:5], ("ناموفق", "NOTICE-2", "failed.zip", "—"))
        self.assertEqual(str(self.app.pargar_history_tree.cget("selectmode")), "browse")
        self.assertEqual(self.app.status.get(), "تاریخچه پرگار: 2 رکورد")

    def test_pargar_notification_is_near_tray_and_closes_after_four_seconds(self):
        scheduled = {}
        original_after = self.root.after

        def capture_after(delay, callback=None, *args):
            if delay == 4000:
                scheduled["delay"] = delay
                scheduled["callback"] = callback
                return "pargar-notification-after"
            return original_after(delay, callback, *args)

        with patch.object(self.root, "after", side_effect=capture_after):
            self.app._show_pargar_sent_notification(
                {"filename": "notice.zip", "mail_id": "MAIL-1"}
            )

        notification = self.app.pargar_notification
        self.assertTrue(notification.winfo_exists())
        self.assertEqual(scheduled["delay"], 4000)
        self.assertGreaterEqual(notification.winfo_x(), 0)
        self.assertGreaterEqual(notification.winfo_y(), 0)
        row = self.app.dashboard_activity_tree.get_children()[0]
        values = self.app.dashboard_activity_tree.item(row, "values")
        self.assertEqual(values[1:4], ("پرگار", "notice.zip", "ارسال شد"))
        self.assertEqual(values[6], "✉")

        scheduled["callback"]()
        self.assertIsNone(self.app.pargar_notification)


class OfficeUiTest(unittest.TestCase):
    def test_office_mode_hides_training_and_captcha_tabs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = tk.Tk()
            root.withdraw()
            with patch("captcha_lab.app_data_dir", return_value=Path(temporary)):
                office = CaptchaLabApp(root, office_mode=True)
            try:
                names = [
                    office.notebook.tab(tab, "text").strip()
                    for tab in office.notebook.tabs()
                ]
                self.assertEqual(
                    names,
                    [
                        "کنترل‌پنل", "ورود", "آپلود", "دانلود", "گزارش",
                        "پرگار", "لاگ پرگار", "تاریخچه پرگار",
                    ],
                )
                self.assertIn("FT Office", root.title())
            finally:
                office.browser.executor.shutdown(wait=False, cancel_futures=True)
                for callback in root.tk.splitlist(root.tk.call("after", "info")):
                    root.after_cancel(callback)
                root.destroy()


if __name__ == "__main__":
    unittest.main()
