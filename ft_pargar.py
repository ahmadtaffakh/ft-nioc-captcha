"""Parghar messaging API and isolated, fail-closed folder monitor."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path


TEMP_SUFFIXES = (".tmp", ".part", ".crdownload")
DEFAULT_MESSAGE = "فایل «{filename}» جهت بررسی ارسال می‌شود."
CATALOG_PREFIX = "CAT-PKG--"
PARGAR_CHARS_PER_PAGE = 2_000


class PargarError(RuntimeError):
    pass


class AmbiguousSendError(PargarError):
    """The request may have reached Pargar; automatic retry is unsafe."""


class PargarClient:
    def __init__(self, base_url: str, username: str, token: str, timeout: int = 30):
        self.base_url = base_url.strip().rstrip("/")
        self.username = username.strip()
        self.token = token.strip()
        self.timeout = timeout
        parsed = urllib.parse.urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise PargarError("نشانی پرگار باید با http:// یا https:// شروع شود.")
        if not self.username or not self.token:
            raise PargarError("نام کاربری و API Token پرگار را وارد کنید.")
        self._base_path = parsed.path.rstrip("/")
        if self._base_path.casefold().endswith("/mailbox.api"):
            self._base_path = self._base_path.rsplit("/", 1)[0]
        self._origin = f"{parsed.scheme}://{parsed.netloc}"
        raw = f"{self.username}:{self.token}".encode("utf-8")
        self._authorization = "Basic " + base64.b64encode(raw).decode("ascii")

    def _url(self, relative: str, params: dict | None = None) -> str:
        url = self._origin + self._base_path + "/" + relative.lstrip("/")
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return url

    def _get_json(self, relative: str, params: dict | None = None):
        request = urllib.request.Request(
            self._url(relative, params), headers={"Authorization": self._authorization, "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                payload = json.loads(raw.decode("utf-8-sig")) if raw else {}
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise PargarError("احراز هویت پرگار ناموفق بود؛ نام کاربری یا توکن را بررسی کنید.") from error
            endpoint = urllib.parse.urlsplit(request.full_url).path
            raise PargarError(f"پرگار برای مسیر {endpoint} پاسخ HTTP {error.code} برگرداند.") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise PargarError(f"ارتباط با پرگار برقرار نشد: {error}") from error
        except (UnicodeError, json.JSONDecodeError) as error:
            raise PargarError("پاسخ پرگار قابل‌خواندن نیست.") from error
        if isinstance(payload, dict) and payload.get("Succeeded") is False:
            raise PargarError(str(payload.get("Message") or "پرگار درخواست را نپذیرفت."))
        return payload

    def test_connection(self) -> None:
        self._get_json("inf.Api/v0/Authentication/Authenticate")

    def candidates(self, *, sender: bool = False, search: str = "") -> list[dict]:
        relative = (
            "Mailbox.api/v0/messages/GetCurrentUserSenderContacts"
            if sender else "Mailbox.api/v0/messages/MessageReceivingCandidates"
        )
        page = 0
        results = []
        while page < 100:
            payload = self._get_json(
                relative, {"searchText" if sender else "searchterm": search.strip(), "pageSize": 100, "pageNum": page}
            )
            entities = payload.get("Entities", []) if isinstance(payload, dict) else []
            if not isinstance(entities, list):
                raise PargarError("ساختار فهرست مخاطبین پرگار معتبر نیست.")
            results.extend(item for item in entities if isinstance(item, dict))
            if len(entities) < 100 or len(results) >= int(payload.get("TotalCount", len(results))):
                break
            page += 1
        return results

    @staticmethod
    def _participant(contact: dict) -> dict:
        contact_id = contact.get("Contactid") or contact.get("ContactId")
        if not contact_id:
            raise PargarError("یکی از مخاطبین شناسه ContactId ندارد؛ انتخاب را تازه‌سازی کنید.")
        return {"ContactId": str(contact_id)}

    def send_file(self, path: Path, sender: dict, receivers: list[dict], message_template: str,
                  expected_sha256: str | None = None, *, subject: str | None = None,
                  body: str | None = None) -> dict:
        path = Path(path)
        if not path.is_file() or path.suffix.lower() in TEMP_SUFFIXES:
            raise PargarError("فایل ورودی معتبر یا کامل نیست.")
        if not receivers:
            raise PargarError("حداقل یک گیرنده انتخاب کنید.")
        message = {
            "Subject": path.name if subject is None else subject,
            "TextBody": message_template.replace("{filename}", path.name) if body is None else body,
            "RedirectLink": None,
            "Sender": self._participant(sender),
            "Receivers": [self._participant(item) for item in receivers],
            "CcReceivers": [], "BccReceivers": [], "Priority": 0,
            "Privacy": 0, "ReferenceNumber": None,
        }
        handle = tempfile.NamedTemporaryFile(prefix="pargar-", suffix=".zip", delete=False)
        temporary_zip = Path(handle.name)
        handle.close()
        attachment = temporary_zip
        try:
            if path.suffix.lower() == ".zip":
                if expected_sha256:
                    digest = hashlib.sha256()
                    with path.open("rb") as source, temporary_zip.open("wb") as target:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            target.write(chunk)
                            digest.update(chunk)
                    if digest.hexdigest() != expected_sha256:
                        raise PargarError("محتوای فایل ZIP هنگام آماده‌سازی تغییر کرد؛ ارسال انجام نشد.")
                else:
                    shutil.copyfile(path, temporary_zip)
            else:
                with zipfile.ZipFile(temporary_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    archive.write(path, arcname=path.name)
                if expected_sha256:
                    digest = hashlib.sha256()
                    with zipfile.ZipFile(temporary_zip) as archive, archive.open(path.name) as source:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            digest.update(chunk)
                    if digest.hexdigest() != expected_sha256:
                        raise PargarError("محتوای فایل هنگام آماده‌سازی تغییر کرد؛ ارسال انجام نشد.")
            zip_name = path.name if path.suffix.lower() == ".zip" else path.name + ".zip"
            return self._send_multipart(message, attachment, zip_name)
        finally:
            if temporary_zip:
                try:
                    temporary_zip.unlink(missing_ok=True)
                except OSError:
                    pass

    def _send_multipart(self, message: dict, attachment: Path, upload_name: str) -> dict:
        boundary = "----FTPargar" + os.urandom(18).hex()
        filename = upload_name
        mime = "application/zip"
        safe_filename = filename.encode("ascii", "replace").decode("ascii").replace('"', "_")
        encoded_filename = urllib.parse.quote(filename.encode("utf-8"), safe="")
        prefix = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"Message\"\r\n"
            "Content-Type: application/json; charset=utf-8\r\n\r\n"
        ).encode("ascii") + json.dumps(message, ensure_ascii=False).encode("utf-8") + (
            f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"Attachments\"; "
            f"filename=\"{safe_filename}\"; filename*=UTF-8''{encoded_filename}\r\n"
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("ascii")
        suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
        parsed = urllib.parse.urlsplit(self._url("Mailbox.api/v0/messages/sendmail"))
        connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        connection = connection_type(parsed.hostname, parsed.port, timeout=self.timeout)
        request_started = False
        try:
            connection.putrequest("POST", urllib.parse.urlunsplit(("", "", parsed.path, parsed.query, "")))
            connection.putheader("Authorization", self._authorization)
            connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            connection.putheader("Content-Length", str(len(prefix) + attachment.stat().st_size + len(suffix)))
            connection.putheader("Accept", "application/json")
            connection.endheaders()
            request_started = True
            connection.send(prefix)
            with attachment.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    connection.send(chunk)
            connection.send(suffix)
            response = connection.getresponse()
            raw = response.read()
            if response.status == 401:
                raise PargarError("احراز هویت پرگار ناموفق بود؛ نام کاربری یا توکن را بررسی کنید.")
            if response.status < 200 or response.status >= 300:
                raise AmbiguousSendError(f"پاسخ ارسال پرگار HTTP {response.status} بود؛ ارسال را بررسی کنید.")
            try:
                payload = json.loads(raw.decode("utf-8-sig"))
            except (UnicodeError, json.JSONDecodeError) as error:
                raise AmbiguousSendError("پاسخ ارسال پرگار نامعتبر است؛ از ارسال دوباره خودداری شد.") from error
            if not isinstance(payload, dict) or payload.get("Succeeded") is not True or not payload.get("MailId"):
                raise AmbiguousSendError("تأیید قطعی ارسال از پرگار دریافت نشد؛ از ارسال دوباره خودداری شد.")
            return payload
        except AmbiguousSendError:
            raise
        except PargarError:
            raise
        except Exception as error:
            if request_started:
                raise AmbiguousSendError("ارتباط هنگام ارسال قطع شد؛ ممکن است پیام ثبت شده باشد. ارسال خودکار تکرار نمی‌شود.") from error
            raise PargarError(f"ارسال به پرگار آغاز نشد: {error}") from error
        finally:
            connection.close()


def fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_pargar_body_length(body: str, max_pages: int) -> None:
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= 100:
        raise PargarError("سقف متن پیام پرگار باید بین ۱ تا ۱۰۰ صفحه باشد.")
    max_chars = max_pages * PARGAR_CHARS_PER_PAGE
    actual_chars = len(body)
    if actual_chars > max_chars:
        raise PargarError(
            f"طول متن پیام پرگار {actual_chars} نویسه است و از سقف {max_chars} نویسه "
            f"({max_pages} صفحه × {PARGAR_CHARS_PER_PAGE}) بیشتر است؛ ارسال انجام نشد."
        )


def _prepare_pargar_candidate(path: Path) -> dict:
    """Validate one Eblaghyar ZIP and return its CMF-owned Pargar fields."""
    path = Path(path)
    if path.suffix.lower() != ".zip":
        raise PargarError("فقط بسته ZIP ابلاغیار قابل ارسال به پرگار است.")
    if path.name.startswith(CATALOG_PREFIX):
        raise PargarError("بسته CAT-PKG فقط متعلق به کاتالوگ است و به پرگار ارسال نمی‌شود.")

    manifest_path = path.with_suffix(".cmf")
    if not manifest_path.is_file():
        raise PargarError("CMF هم‌نام بسته ZIP وجود ندارد؛ ارسال انجام نشد.")
    try:
        manifest_text = manifest_path.read_text(encoding="utf-8-sig")
        manifest = json.loads(manifest_text)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PargarError(f"CMF قابل‌خواندن نیست: {error}") from error
    if not isinstance(manifest, dict):
        raise PargarError("ساختار CMF معتبر نیست.")

    intent = manifest.get("delivery_intent")
    if intent == "catalog_response":
        raise PargarError("این بسته فقط پاسخ کاتالوگ است و به پرگار ارسال نمی‌شود.")
    if intent != "pargar_auto":
        raise PargarError("delivery_intent در CMF باید دقیقاً pargar_auto باشد.")

    notice_id = manifest.get("notice_id")
    package = manifest.get("package")
    consumers = manifest.get("consumers")
    pargar = consumers.get("pargar") if isinstance(consumers, dict) else None
    if not isinstance(notice_id, str) or not notice_id.strip():
        raise PargarError("notice_id معتبر در CMF وجود ندارد.")
    if not isinstance(package, dict) or not isinstance(pargar, dict):
        raise PargarError("بخش package یا consumers.pargar در CMF معتبر نیست.")
    if package.get("filename") != path.name:
        raise PargarError("نام package در CMF با نام ZIP تطبیق ندارد.")
    if pargar.get("attachment") != path.name:
        raise PargarError("نام consumers.pargar.attachment با نام ZIP تطبیق ندارد.")

    expected_size = package.get("size")
    expected_hash = package.get("sha256")
    if isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size < 0:
        raise PargarError("اندازه package در CMF معتبر نیست.")
    if path.stat().st_size != expected_size:
        raise PargarError("اندازه ZIP با package داخل CMF تطبیق ندارد.")
    if not isinstance(expected_hash, str) or len(expected_hash) != 64:
        raise PargarError("SHA-256 بسته در CMF معتبر نیست.")
    digest = fingerprint(path)
    if digest != expected_hash.lower():
        raise PargarError("SHA-256 بسته با package داخل CMF تطبیق ندارد.")

    subject = pargar.get("subject")
    body = pargar.get("body")
    if not isinstance(subject, str) or not subject.strip():
        raise PargarError("موضوع معتبر در consumers.pargar.subject وجود ندارد.")
    if not isinstance(body, str) or not body.strip():
        raise PargarError("متن معتبر در consumers.pargar.body وجود ندارد.")
    return {
        "notice_id": notice_id.strip(),
        "sha256": digest,
        "subject": subject,
        "body": body,
    }


def inspect_pargar_folder(folder: Path) -> dict:
    """Read and validate top-level Pargar ZIP candidates without changing state."""
    folder = Path(folder)
    if not folder.is_dir():
        raise PargarError("پوشه انتخاب‌شده وجود ندارد یا قابل‌دسترسی نیست.")
    summary = {"zip_files": 0, "ready": 0, "rejected": 0, "reasons": {}}
    try:
        paths = list(folder.iterdir())
    except OSError as error:
        raise PargarError(f"خواندن پوشه پرگار ممکن نیست: {error}") from error
    for path in paths:
        if (
            not path.is_file()
            or path.is_symlink()
            or path.suffix.lower() != ".zip"
            or path.name.lower().endswith(TEMP_SUFFIXES)
        ):
            continue
        summary["zip_files"] += 1
        try:
            _prepare_pargar_candidate(path)
        except (OSError, PargarError) as error:
            detail = str(error)
            summary["rejected"] += 1
            summary["reasons"][detail] = summary["reasons"].get(detail, 0) + 1
        else:
            summary["ready"] += 1
    return summary


def list_pargar_history(data_dir: Path, *, clear=False) -> list[tuple]:
    """Return Pargar-only delivery history, newest first."""
    database_path = Path(data_dir) / "pargar-state.sqlite3"
    if not database_path.is_file():
        return []
    db = _state_db(database_path)
    try:
        if clear:
            with db:
                db.execute("INSERT OR IGNORE INTO hidden_pargar_history SELECT hash FROM messages")
        return list(db.execute(
            "SELECT notice_id,source_path,status,mail_id,detail,updated_at "
            "FROM messages WHERE hash NOT IN (SELECT hash FROM hidden_pargar_history) "
            "ORDER BY updated_at DESC"
        ))
    finally:
        db.close()


def _state_db(path: Path):
    connection = sqlite3.connect(path, timeout=15)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS messages (hash TEXT PRIMARY KEY, source_path TEXT NOT NULL, "
        "status TEXT NOT NULL, mail_id TEXT, detail TEXT, updated_at REAL NOT NULL)"
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
    if "notice_id" not in columns:
        connection.execute("ALTER TABLE messages ADD COLUMN notice_id TEXT")
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS messages_notice_hash "
        "ON messages(notice_id, hash) WHERE notice_id IS NOT NULL"
    )
    connection.execute("CREATE TABLE IF NOT EXISTS hidden_pargar_history (hash TEXT PRIMARY KEY)")
    connection.commit()
    return connection


class PargarFolderMonitor:
    """Serially watch one folder; no recursion and no automatic ambiguous retry."""

    def __init__(self, data_dir: Path, emit, on_sent=None):
        self.data_dir = Path(data_dir)
        self.emit = emit
        self.on_sent = on_sent
        self._stop = threading.Event()
        self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, *, folder: Path, client: PargarClient, sender: dict, receivers: list[dict],
              template: str, interval: int, process_existing: bool = False,
              max_message_pages: int = 3):
        if self.running:
            raise PargarError("پایش پوشه پرگار از قبل فعال است.")
        folder = Path(folder)
        if not folder.is_dir():
            raise PargarError("پوشه انتخاب‌شده وجود ندارد یا قابل‌دسترسی نیست.")
        if not receivers or not sender:
            raise PargarError("فرستنده و حداقل یک گیرنده را انتخاب کنید.")
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(
                folder, client, sender, receivers, template, max(5, int(interval)),
                process_existing, max_message_pages,
            ),
            daemon=True, name="pargar-folder-monitor",
        )
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _notify_sent(self, path, mail_id):
        if self.on_sent is None:
            return
        try:
            self.on_sent(path, mail_id)
        except Exception as error:
            self.emit("warning", f"اعلان ارسال پرگار نمایش داده نشد: {error}")

    def send_test_zip(
        self, path, client, sender, receivers, message, subject=None, body=None,
        max_message_pages=3,
    ):
        if path.suffix.lower() != ".zip" or not zipfile.is_zipfile(path):
            raise PargarError("یک فایل ZIP معتبر انتخاب کنید.")
        delivery = _prepare_pargar_candidate(path)
        if subject is not None:
            subject = str(subject).strip()
            if not subject:
                raise PargarError("موضوع ارسال آزمایشی خالی است.")
        if body is not None:
            body = str(body).strip()
            if not body:
                raise PargarError("متن ارسال آزمایشی خالی است.")
        digest = delivery["sha256"]
        self.data_dir.mkdir(parents=True, exist_ok=True)
        db = _state_db(self.data_dir / "pargar-state.sqlite3")
        try:
            with db:
                claim = db.execute(
                    "INSERT INTO messages(hash,source_path,status,updated_at,notice_id) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(hash) DO UPDATE SET source_path=excluded.source_path, "
                    "status=excluded.status, updated_at=excluded.updated_at WHERE messages.status='failed' "
                    "AND messages.notice_id=excluded.notice_id",
                    (digest, str(path), "sending", time.time(), delivery["notice_id"]),
                )
                if not claim.rowcount:
                    raise PargarError("این فایل قبلاً ارسال شده یا وضعیت ارسال قبلی آن نیاز به بررسی دارد.")
            try:
                selected_body = delivery["body"] if body is None else body
                _validate_pargar_body_length(selected_body, max_message_pages)
                result = client.send_file(
                    path, sender, receivers, message, expected_sha256=digest,
                    subject=delivery["subject"] if subject is None else subject,
                    body=selected_body,
                )
            except Exception as error:
                status = "ambiguous" if isinstance(error, AmbiguousSendError) else "failed"
                with db:
                    db.execute(
                        "UPDATE messages SET status=?,detail=?,updated_at=? WHERE hash=?",
                        (status, str(error), time.time(), digest),
                    )
                raise
            mail_id = str(result["MailId"])
            with db:
                db.execute("UPDATE messages SET status='sent',mail_id=?,updated_at=? WHERE hash=?",
                           (mail_id, time.time(), digest))
            self._notify_sent(path, mail_id)
            return mail_id
        finally:
            db.close()

    def _run(
        self, folder, client, sender, receivers, template, interval, process_existing,
        max_message_pages=3,
    ):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        db = _state_db(self.data_dir / "pargar-state.sqlite3")
        rows = list(db.execute("SELECT notice_id,hash,status FROM messages"))
        known_deliveries = {
            (notice_id, digest) for notice_id, digest, status in rows
            if notice_id and status in {"sent", "ambiguous", "sending"}
        }
        settled_deliveries = set(known_deliveries)
        retry_deliveries = {
            (notice_id, digest) for notice_id, digest, status in rows
            if notice_id and status == "failed"
        }
        baseline = {}
        if not process_existing:
            try:
                for path in folder.iterdir():
                    if path.is_file() and not path.is_symlink():
                        stat = path.stat()
                        baseline[str(path.resolve())] = (stat.st_size, stat.st_mtime_ns)
            except OSError as error:
                self.emit("error", f"خواندن پوشه پرگار ممکن نیست: {error}")
                db.close()
                return
        self.emit("info", f"پایش پرگار فعال شد: {folder}")
        stable = {}
        settled_signatures = {}
        rejected_signatures = {}
        try:
            while not self._stop.is_set():
                try:
                    paths = list(folder.iterdir())
                except OSError as error:
                    self.emit("error", f"خطای دسترسی به پوشه؛ پایش متوقف شد: {error}")
                    return
                seen_keys = set()
                for path in paths:
                    if not path.is_file() or path.is_symlink() or path.name.lower().endswith(TEMP_SUFFIXES):
                        continue
                    if path.suffix.lower() != ".zip":
                        continue
                    key = str(path)
                    validation_signature = None
                    try:
                        stat = path.stat()
                        signature = (stat.st_size, stat.st_mtime_ns)
                        key = str(path.resolve())
                        seen_keys.add(key)
                        if settled_signatures.get(key) == signature:
                            continue
                        settled_signatures.pop(key, None)
                        manifest_path = path.with_suffix(".cmf")
                        try:
                            manifest_stat = manifest_path.stat()
                            manifest_signature = (
                                manifest_stat.st_size,
                                manifest_stat.st_mtime_ns,
                            )
                        except FileNotFoundError:
                            manifest_signature = None
                        validation_signature = (signature, manifest_signature)
                        cached_rejection = rejected_signatures.get(key)
                        if (
                            cached_rejection
                            and cached_rejection[0] != validation_signature
                        ):
                            rejected_signatures.pop(key, None)
                            cached_rejection = None
                        delivery = None
                        if baseline.get(key) == signature and not process_existing:
                            if cached_rejection:
                                self.emit(
                                    "error", f"{path.name}: {cached_rejection[1]}"
                                )
                                continue
                            delivery = _prepare_pargar_candidate(path)
                            identity = (delivery["notice_id"], delivery["sha256"])
                            if identity not in retry_deliveries:
                                if identity in settled_deliveries:
                                    settled_signatures[key] = signature
                                continue
                        prior = stable.get(key)
                        if prior and prior[0] == signature:
                            stable[key] = (signature, prior[1] + 1)
                        else:
                            stable[key] = (signature, 1)
                        if stable[key][1] < 2:
                            continue
                        if cached_rejection:
                            self.emit("error", f"{path.name}: {cached_rejection[1]}")
                            stable.pop(key, None)
                            continue
                        delivery = delivery or _prepare_pargar_candidate(path)
                        digest = delivery["sha256"]
                        identity = (delivery["notice_id"], digest)
                        if identity in known_deliveries:
                            if identity in settled_deliveries:
                                settled_signatures[key] = signature
                            stable.pop(key, None)
                            continue
                        claim = db.execute(
                            "INSERT INTO messages(hash,source_path,status,updated_at,notice_id) "
                            "VALUES(?,?,?,?,?) ON CONFLICT(hash) DO UPDATE SET "
                            "source_path=excluded.source_path,status=excluded.status,"
                            "updated_at=excluded.updated_at WHERE messages.status='failed' "
                            "AND messages.notice_id=excluded.notice_id",
                            (digest, str(path), "sending", time.time(), delivery["notice_id"]),
                        )
                        db.commit()
                        if not claim.rowcount:
                            self.emit("error", f"{path.name}: این notice_id و SHA-256 قبلاً ثبت شده است.")
                            stable.pop(key, None)
                            continue
                        self.emit("info", f"در حال ارسال: {path.name}")
                        try:
                            _validate_pargar_body_length(delivery["body"], max_message_pages)
                            result = client.send_file(
                                path, sender, receivers, template, expected_sha256=digest,
                                subject=delivery["subject"], body=delivery["body"],
                            )
                        except AmbiguousSendError as error:
                            status, detail, mail_id = "ambiguous", str(error), None
                        except Exception as error:
                            status, detail, mail_id = "failed", str(error), None
                        else:
                            status, detail, mail_id = "sent", "ارسال و شناسه پیام تأیید شد.", str(result["MailId"])
                        db.execute(
                            "UPDATE messages SET status=?,mail_id=?,detail=?,updated_at=? WHERE hash=?",
                            (status, mail_id, detail, time.time(), digest),
                        )
                        db.commit()
                        known_deliveries.add(identity)
                        retry_deliveries.discard(identity)
                        if status in {"sent", "ambiguous"}:
                            settled_deliveries.add(identity)
                            settled_signatures[key] = signature
                        level = "success" if status == "sent" else "error"
                        suffix = f" (شناسه پیام: {mail_id})" if mail_id else ""
                        self.emit(level, f"{path.name}: {detail}{suffix}")
                        if status == "sent":
                            self._notify_sent(path, mail_id)
                        stable.pop(key, None)
                    except (OSError, PargarError) as error:
                        if (
                            isinstance(error, PargarError)
                            and not isinstance(error.__cause__, OSError)
                            and validation_signature is not None
                        ):
                            rejected_signatures[key] = (
                                validation_signature,
                                str(error),
                            )
                        self.emit("error", f"{path.name}: {error}")
                        stable.pop(key, None)
                for cache in (stable, settled_signatures, rejected_signatures):
                    for missing_key in set(cache) - seen_keys:
                        cache.pop(missing_key, None)
                self._stop.wait(interval)
        finally:
            db.close()
            self.emit("info", "پایش پرگار متوقف شد.")

