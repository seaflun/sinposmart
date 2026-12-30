from __future__ import annotations

import sys
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PACKAGE = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包"
sys.path.insert(0, str(PACKAGE))


def notice(number="100"):
    return {"key": number, "noticeId": number, "date": "115-10-21",
            "subject": "測試通報", "sender": "測試員", "isUnread": True,
            "contentUrl": f"https://oa.tyfd.gov.tw/bulletin/bulletin_content.php?id={number}"}


def snapshot(records=(), page=1, pages=1, total=None, **changes):
    value = {"origin": "https://oa.tyfd.gov.tw", "account": "新坡分隊/新坡分隊公務信箱(公務信箱)",
             "accountCount": 1, "login": False, "filtered": True, "ajaxActive": 0,
             "loading": False, "page": page, "pages": pages,
             "total": len(records) if total is None else total,
             "dateRows": len(records), "records": list(records)}
    value.update(changes)
    return value


class FakeDriver:
    def __init__(self, pages=None):
        self.pages = pages or [snapshot()]
        self.index = 0
        self.current_url = "about:blank"
        self.gets = []
        self.refresh_calls = 0
        self.async_calls = []
        self.quit_calls = 0
        self.login_inputs = {}
        self.on_next = None
        self.on_get = None
        self.on_refresh = None
        self.fetch_result = {"ok": True, "content": " 第一行\n第二行 "}

    def get(self, url):
        self.gets.append(url)
        self.current_url = url
        self.index = 0
        if self.on_get:
            self.on_get(self)

    def refresh(self):
        self.refresh_calls += 1
        self.index = 0
        if self.on_refresh:
            self.on_refresh(self)

    def execute_script(self, script, *args):
        if "notice:snapshot" in script:
            return self.pages[self.index]
        raise AssertionError("Unexpected script")

    def execute_async_script(self, script, *args):
        self.async_calls.append((script, args))
        return self.fetch_result

    def find_elements(self, by, selector):
        if selector in ("#login_name", "#password"):
            return [self.login_inputs[selector]] if selector in self.login_inputs else []
        if selector == "a[title='下一頁']":
            owner = self

            class Next:
                def click(self):
                    if owner.on_next:
                        owner.on_next()
                    else:
                        owner.index += 1

            return [Next()]
        return []

    def set_page_load_timeout(self, _value):
        pass

    def set_script_timeout(self, _value):
        pass

    def quit(self):
        self.quit_calls += 1


class NoticeBrowserTests(unittest.TestCase):
    def test_overtime_lookup_without_notice_job_cannot_pause_scheduled_collection(self):
        from datetime import datetime
        from app_core.login_verifier import LoginVerificationError, notice_otp_confirmation
        from app_core.notice_collection_browser import NoticeBrowser, OA_LOGIN_URL
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired

        driver = FakeDriver([snapshot(login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", OA_LOGIN_URL)
        with tempfile.TemporaryDirectory() as directory, patch("app_core.login_verifier.run_oa_login") as login:
            root = Path(directory)
            guard = NoticeLoginGuard(root)
            guard.record_expiry("2027-02-01")
            original = guard.path.read_bytes()
            login.side_effect = LoginVerificationError("challenge", reason_code="mfa_required")
            lookup = NoticeBrowser(root, driver_factory=lambda: driver, now_factory=lambda: datetime(2026, 12, 30))
            with self.assertRaises(NoticeLoginRequired):
                lookup._scan_with_login("synthetic", read_filter=2, date_range=("115-12-30", "115-12-30"))
            self.assertEqual(guard.path.read_bytes(), original)
            login.assert_not_called()

            # A real challenge in the owning job must still stop further submissions.
            owner = NoticeBrowser(root, driver_factory=lambda: driver, now_factory=lambda: datetime(2026, 12, 30))
            with notice_otp_confirmation(lambda: True, lambda: True):
                with self.assertRaises(NoticeLoginRequired):
                    owner.scan_unread("synthetic")
            login.assert_called_once()
            self.assertEqual(guard.status(datetime(2026, 12, 30))["code"], "mfa_required")

    def test_oa_mfa_stops_notice_retries_without_a_password_rejection(self):
        from datetime import datetime
        from app_core.login_verifier import LoginVerificationError
        from app_core.notice_collection_browser import NoticeBrowser, OA_LOGIN_URL
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired

        driver = FakeDriver([snapshot(login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", OA_LOGIN_URL)
        submissions = []

        def login(_driver, _account, _password, **options):
            options["before_submit"]()
            submissions.append(1)
            raise LoginVerificationError("private error", reason_code="mfa_required")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for _ in range(2):
                browser = NoticeBrowser(root, driver_factory=lambda: driver, login_runner=login)
                with self.assertRaises(NoticeLoginRequired) as caught:
                    browser.scan_unread("synthetic-password")
                self.assertEqual(caught.exception.code, "mfa_required")
                self.assertIn("二階段認證", str(caught.exception))
                self.assertNotIn("private error", str(caught.exception))
            self.assertTrue(NoticeLoginGuard(root).status(datetime(2026, 12, 28))["paused"])
            self.assertEqual(submissions, [1])

    def test_navigation_diagnostic_identifies_step_and_allowlisted_failure_without_raw_text(self):
        from selenium.common.exceptions import TimeoutException, WebDriverException
        from app_core.notice_collection_service import NoticeCollectionError
        cases = (
            (TimeoutException("private-password https://private.invalid/?token=x"), "TimeoutException", "", True),
            (WebDriverException("net::ERR_NAME_NOT_RESOLVED https://private.invalid/?token=x"),
             "WebDriverException", "ERR_NAME_NOT_RESOLVED", False),
            (RuntimeError("net::ERR_PRIVATE_PASSWORD private-password"), "other", "", False),
        )
        for step in ("get", "refresh"):
            for failure, kind, net_code, timeout in cases:
                with self.subTest(step=step, kind=kind):
                    driver = FakeDriver()
                    setattr(driver, "on_" + step, Mock(side_effect=failure))
                    with self.assertRaises(NoticeCollectionError) as caught:
                        self.browser(driver).scan_unread("private-password")
                    self.assertEqual(caught.exception.code, "list_navigation_failed")
                    context = caught.exception.page_context
                    self.assertEqual(context["navigation_step"], step)
                    self.assertEqual(context["exception_type"], kind)
                    self.assertEqual(context["net_error_code"], net_code)
                    self.assertEqual(context["page_load_timeout"], timeout)
                    raw = json.dumps(context)
                    for secret in ("private-password", "private.invalid", "token=x", "ERR_PRIVATE_PASSWORD"):
                        self.assertNotIn(secret, raw)
                    self.assertEqual(driver.quit_calls, 0)
                    self.assertEqual(driver.async_calls, [])

    def test_third_failed_collection_closes_driver_and_next_round_builds_one_replacement(self):
        from datetime import datetime
        from selenium.common.exceptions import TimeoutException
        from app_core.notice_collection_browser import NoticeBrowser
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        first, replacement = FakeDriver(), FakeDriver()
        first.get = Mock(side_effect=TimeoutException("synthetic timeout"))
        def set_replacement_filter(driver):
            driver.pages = [snapshot(readFilter=2, dateFrom="115-10-29", dateTo="115-10-31")
                            if "is_read=2" in driver.current_url else snapshot()]
        replacement.on_get = set_replacement_filter
        factory, login = Mock(side_effect=[first, replacement]), Mock()
        with tempfile.TemporaryDirectory() as directory:
            browser = NoticeBrowser(Path(directory), driver_factory=factory, login_runner=login, login_guard=False)
            service = NoticeCollectionService(Path(directory), browser=browser)
            guard = service.login_guard
            for index in range(3):
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 31, 10, index * 3))
                factory.assert_called_once()
                self.assertEqual(first.get.call_count, index + 1)
                self.assertEqual(first.quit_calls, int(index == 2))
            self.assertEqual(service.collect("synthetic-password", datetime(2026, 10, 31, 10, 9)).status, "success")
            self.assertEqual(factory.call_count, 2)
            self.assertEqual(replacement.quit_calls, 0)
            self.assertIs(service.login_guard, guard)
            login.assert_not_called()

    def test_list_timeout_identifies_blocked_checks_without_private_page_data(self):
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver([snapshot([notice("private-id")], filtered=False, ajaxActive=1,
                                      password="synthetic-private-password")])
        driver.on_get = lambda current: setattr(current, "current_url", current.current_url + "&token=private-token")
        with self.assertRaises(NoticeCollectionError) as caught:
            self.browser(driver).scan_unread("synthetic-private-password")
        self.assertEqual(caught.exception.code, "list_wait_timeout")
        context = caught.exception.page_context
        self.assertEqual(set(context["blocked_checks"]), {"filtered", "ajax_active"})
        self.assertEqual(context["row_count"], 1)
        self.assertEqual(context["origin_class"], "expected")
        self.assertEqual(context["url_class"], "expected")
        self.assertEqual(context["expected_page"], 1)
        self.assertEqual(context["expected_filter"], 0)
        raw = json.dumps(context, ensure_ascii=False)
        for private in ("private-id", "private-token", "synthetic-private-password", "測試通報", "https://"):
            self.assertNotIn(private, raw)
        self.assertEqual(driver.async_calls, [])

    def test_origin_diagnostic_distinguishes_opaque_and_foreign_without_relaxing_identity(self):
        from app_core.notice_collection_service import NoticeCollectionError
        for origin, kind in (("null", "opaque"), ("https://private.invalid", "other")):
            with self.subTest(origin=origin):
                driver = FakeDriver([snapshot(origin=origin)])
                login = Mock()
                with self.assertRaises(NoticeCollectionError) as caught:
                    self.browser(driver, login_runner=login).scan_unread("synthetic-private-password")
                self.assertEqual(caught.exception.code, "origin_mismatch")
                self.assertEqual(caught.exception.page_context["origin_class"], kind)
                self.assertEqual(caught.exception.page_context["blocked_checks"], ["origin_class"])
                self.assertNotIn("private.invalid", json.dumps(caught.exception.page_context))
                login.assert_not_called()
                self.assertEqual(driver.async_calls, [])

    def test_navigation_diagnostic_keeps_owned_browser_and_omits_raw_exception(self):
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver()
        driver.on_get = Mock(side_effect=TimeoutError("synthetic-private-password https://private.invalid/?token=x"))
        factory, login = Mock(return_value=driver), Mock()
        from app_core.notice_collection_browser import NoticeBrowser
        browser = NoticeBrowser(PACKAGE, driver_factory=factory, login_runner=login, login_guard=False)
        with self.assertRaises(NoticeCollectionError) as caught:
            browser.scan_unread("synthetic-private-password")
        self.assertEqual(caught.exception.code, "list_navigation_failed")
        self.assertEqual(caught.exception.page_context["blocked_checks"], ["navigation"])
        self.assertEqual(caught.exception.page_context["url_class"], "expected")
        self.assertNotIn("synthetic-private-password", json.dumps(caught.exception.page_context))
        self.assertEqual(driver.quit_calls, 0)
        factory.assert_called_once()
        login.assert_not_called()

    def test_browser_startup_stage_reaches_safe_notice_code_without_login_attempt(self):
        from app_core.notice_collection_browser import NoticeBrowser
        from app_core.notice_collection_service import NoticeCollectionError
        from duty_rehearsal import CHROME_STARTUP_STAGE_MESSAGES, DutyBrowserStartupError

        codes = {"queue_wait": "browser_startup_waiting", "driver_resolution": "browser_driver_resolution_timeout",
                 "driver_service_start": "browser_driver_service_timeout", "session_create": "browser_session_create_timeout",
                 "startup_unknown": "browser_startup_timeout"}
        for stage, code in codes.items():
            with self.subTest(stage=stage):
                error = DutyBrowserStartupError(category="startup_timeout", attempts=int(stage != "queue_wait"),
                                               profiles_pruned=0, startup_stage=stage, in_progress=True)
                login = Mock()
                browser = NoticeBrowser(PACKAGE, login_guard=False, driver_factory=Mock(side_effect=error), login_runner=login)
                with self.assertRaises(NoticeCollectionError) as caught:
                    browser.scan_unread("synthetic-private-password")
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(str(caught.exception), CHROME_STARTUP_STAGE_MESSAGES[stage])
                self.assertNotIn("synthetic-private-password", str(caught.exception))
                login.assert_not_called()

    def test_guarded_success_saves_date_and_cookie_cannot_bypass_cutoff(self):
        from datetime import datetime, timezone, timedelta
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired, NoticeCollectionService
        from app_core.notice_collection_browser import NoticeBrowser, OA_LOGIN_URL
        now = datetime(2026, 10, 31, 23, 58, tzinfo=timezone(timedelta(hours=8)))
        driver = FakeDriver([snapshot(login=True)])
        def navigate(current):
            if current.pages[0].get("login"):
                current.current_url = OA_LOGIN_URL
        driver.on_get = navigate
        expiry = "2026-11-01"
        def login(current, account, password, **options):
            options["before_submit"]()
            options["password_expiry_callback"](expiry)
            current.pages = [snapshot()]
            current.current_url = "https://oa.tyfd.gov.tw/index.php"
        with tempfile.TemporaryDirectory() as temporary:
            guard = NoticeLoginGuard(Path(temporary))
            browser = NoticeBrowser(Path(temporary), driver_factory=lambda: driver, login_runner=login,
                now_factory=lambda: now)
            self.assertEqual(browser.scan_unread("synthetic-password"), [])
            self.assertEqual(guard.status(now)["expiry_date"], expiry)
            now += timedelta(minutes=1)
            before = len(driver.gets)
            with self.assertRaises(NoticeLoginRequired):
                browser.scan_unread("synthetic-password")
            self.assertEqual(len(driver.gets), before)
            expiry = "2027-02-01"
            driver.pages = [snapshot(login=True)]
            service = NoticeCollectionService(Path(temporary), browser=browser, now_factory=lambda: now)
            service.verify_login("synthetic-new-password")
            self.assertFalse(service.login_protection(now)["paused"])
            self.assertEqual(service.login_protection(now)["expiry_date"], expiry)
            self.assertFalse(browser._verifying_password)

    def test_authenticated_list_timeout_keeps_next_poll_eligible(self):
        from datetime import datetime
        from app_core.notice_collection_browser import NoticeBrowser, OA_LOGIN_URL
        from app_core.notice_collection_service import NoticeCollectionError, NoticeLoginGuard, NoticeLoginRequired, TAIPEI

        now = datetime(2026, 11, 27, 12, 57, tzinfo=TAIPEI)
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed), tempfile.TemporaryDirectory() as temporary:
                driver = FakeDriver([snapshot(login=True)])
                driver.on_get = lambda current: (
                    setattr(current, "current_url", OA_LOGIN_URL) if current.pages[0]["login"] else None
                )
                account = {} if confirmed else {"accountCount": 0}

                def login(current, _account, _password, **options):
                    self.assertEqual(options["submit_limit"], 1)
                    options["before_submit"]()
                    options["password_expiry_callback"]("2026-12-01")
                    current.pages = [snapshot(loading=True, ajaxActive=1, page=None, **account)]

                runner = Mock(side_effect=login)
                guard = NoticeLoginGuard(Path(temporary))
                browser = NoticeBrowser(Path(temporary), driver_factory=lambda: driver, login_runner=runner,
                                       login_guard=guard, now_factory=lambda: now, wait_seconds=0)
                with self.assertRaises(NoticeCollectionError) as failure:
                    browser.scan_unread("synthetic-password")
                self.assertEqual(failure.exception.code, "list_wait_timeout" if confirmed else "account_mismatch")
                self.assertEqual(guard.status(now)["paused"], not confirmed)
                if confirmed:
                    self.assertEqual(guard.status(now)["expiry_date"], "2026-12-01")
                    driver.pages = [snapshot()]
                    self.assertEqual(browser.scan_unread("synthetic-password"), [])
                else:
                    with self.assertRaises(NoticeLoginRequired):
                        browser.scan_unread("synthetic-password")
                runner.assert_called_once()
                self.assertEqual(driver.async_calls, [])

    def test_guard_keeps_pre_submit_ocr_failure_retryable_without_an_account_submission(self):
        from datetime import datetime
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired
        from app_core.notice_collection_browser import NoticeBrowser, OA_LOGIN_URL
        from app_core.login_verifier import LoginVerificationError
        driver = FakeDriver([snapshot(login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", OA_LOGIN_URL)
        login = Mock(side_effect=LoginVerificationError("辨識元件失敗", reason_code="oa_captcha_ocr_failed"))
        with tempfile.TemporaryDirectory() as temporary:
            guard = NoticeLoginGuard(Path(temporary))
            browser = NoticeBrowser(Path(temporary), driver_factory=lambda: driver, login_runner=login,
                login_guard=guard, now_factory=lambda: datetime(2026, 10, 27, 12))
            with self.assertRaises(NoticeLoginRequired):
                browser.scan_unread("synthetic-password")
            self.assertFalse(guard.status(datetime(2026, 10, 27, 12))["paused"])
            self.assertFalse(guard.path.exists())

    def test_guarded_login_stops_after_one_rejection_across_browser_restart(self):
        from datetime import datetime, timezone, timedelta
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired
        from app_core.notice_collection_browser import NoticeBrowser, OA_LOGIN_URL
        from app_core.login_verifier import LoginVerificationError
        now = datetime(2026, 10, 27, 12, tzinfo=timezone(timedelta(hours=8)))
        driver = FakeDriver([snapshot(login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", OA_LOGIN_URL)
        def rejected(current, account, password, *, attempts, submit_limit, before_submit, password_expiry_callback):
            self.assertEqual(submit_limit, 1)
            before_submit()
            raise LoginVerificationError("合成帳密錯誤", reason_code="oa_credentials_rejected")
        login = Mock(side_effect=rejected)
        with tempfile.TemporaryDirectory() as temporary:
            guard = NoticeLoginGuard(Path(temporary))
            browser = NoticeBrowser(Path(temporary), driver_factory=lambda: driver, login_runner=login,
                login_guard=guard, now_factory=lambda: now)
            with self.assertRaises(NoticeLoginRequired):
                browser.scan_unread("synthetic-password")
            self.assertTrue(guard.status(now)["paused"])
            factory = Mock(return_value=driver)
            restarted = NoticeBrowser(Path(temporary), driver_factory=factory, login_runner=login,
                login_guard=NoticeLoginGuard(Path(temporary)), now_factory=lambda: now)
            with self.assertRaises(NoticeLoginRequired):
                restarted.scan_unread("synthetic-password")
            factory.assert_not_called()
            login.assert_called_once()

    def browser(self, driver, **kwargs):
        from app_core.notice_collection_browser import NoticeBrowser
        kwargs.setdefault("login_guard", False)
        return NoticeBrowser(PACKAGE, driver_factory=lambda: driver,
                             wait_seconds=0.03, poll_seconds=0.001, **kwargs)

    def test_publication_window_includes_already_read_notices_and_checks_server_filter(self):
        from datetime import date
        record = {**notice("7427992"), "date": "115-10-24", "isUnread": False}
        driver = FakeDriver([snapshot([record], readFilter=2, dateFrom="115-10-23", dateTo="115-10-25")])
        driver.fetch_result = {"ok": True, "noticeId": "7427992", "publishedAt": "115-10-24 22:30:00"}
        result = self.browser(driver).scan_recent("synthetic", date(2026, 10, 23), date(2026, 10, 25))
        self.assertEqual(result[0]["publishedAt"], "2026-10-24T22:30:00+08:00")
        self.assertFalse(result[0]["isUnread"])
        self.assertIn("start_date=115-10-23", driver.gets[-1])
        self.assertIn("is_read=2", driver.gets[-1])
        self.assertEqual([args[0] for _script, args in driver.async_calls], ["publication"])

    def test_recent_scan_rejects_stale_unread_grid_and_never_reads_an_unread_detail(self):
        from datetime import date
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver([snapshot()])
        with self.assertRaises(NoticeCollectionError):
            self.browser(driver).scan_recent("synthetic", date(2026, 10, 23), date(2026, 10, 25))
        self.assertEqual(driver.async_calls, [])
        driver = FakeDriver([snapshot([notice()], readFilter=2, dateFrom="115-10-21", dateTo="115-10-25")])
        result = self.browser(driver).scan_recent("synthetic", date(2026, 10, 21), date(2026, 10, 25))
        self.assertTrue(result[0]["isUnread"])
        self.assertEqual(driver.async_calls, [])

    def test_empty_unread_filter_returns_without_content_requests(self):
        driver = FakeDriver()
        self.assertEqual(self.browser(driver).scan_unread("synthetic"), [])
        self.assertIn("is_read=0", driver.gets[-1])
        self.assertEqual(driver.async_calls, [])

    def test_scan_start_identity_and_invalid_url_codes_reach_safe_failure_reports(self):
        from datetime import datetime, timedelta
        from app_core.notice_collection_browser import NoticeBrowser
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService

        cases = (
            ("browser_start_failed", None),
            ("origin_mismatch", FakeDriver([snapshot(origin="https://private.invalid")])),
            ("account_mismatch", FakeDriver([snapshot(account="private account")])),
            ("notice_url_invalid", FakeDriver([snapshot([{**notice(),
                "contentUrl": "https://private.invalid/path?token=synthetic-password"}])])),
        )
        for code, driver in cases:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                factory = (Mock(side_effect=RuntimeError("private path synthetic-password")) if driver is None
                           else Mock(return_value=driver))
                browser = NoticeBrowser(Path(directory), driver_factory=factory)
                service = NoticeCollectionService(Path(directory), browser=browser)
                now = datetime(2026, 10, 24, 12)
                with self.assertRaises(NoticeCollectionError) as caught:
                    service.collect("synthetic-password", now)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(service.last_result.error_code, code)
                report = service.report_parts("synthetic-run", "failed", now,
                    next_check=now + timedelta(minutes=3), result=service.last_result)[0]
                self.assertEqual(report["error_code"], code)
                self.assertIsNone(report["unread_count"])
                self.assertNotIn("private", json.dumps(report))
                self.assertNotIn("synthetic-password", json.dumps(report))
                if driver is not None:
                    self.assertEqual(driver.async_calls, [])

    def test_repeated_scan_reloads_document_to_discover_new_unread_notice(self):
        driver = FakeDriver([snapshot()])
        server_pages = [snapshot()]
        driver.on_refresh = lambda current: setattr(current, "pages", list(server_pages))
        browser = self.browser(driver)
        self.assertEqual(browser.scan_unread("synthetic"), [])

        server_pages[:] = [snapshot([notice("101")])]
        self.assertEqual(driver.pages[0]["records"], [])
        result = browser.scan_unread("synthetic")

        self.assertEqual([row["key"] for row in result], ["101"])
        self.assertEqual(driver.async_calls, [])

    def test_collects_every_unread_page_and_preserves_identity(self):
        driver = FakeDriver([snapshot([notice("100")], 1, 2, 2),
                             snapshot([notice("101")], 2, 2, 2)])
        result = self.browser(driver).scan_unread("synthetic")
        self.assertEqual([row["key"] for row in result], ["100", "101"])
        self.assertEqual(driver.async_calls, [])

    def test_foreign_account_fails_before_content_or_mark_read(self):
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver([snapshot([notice()], account="其他帳號")])
        with self.assertRaises(NoticeCollectionError):
            self.browser(driver).scan_unread("synthetic")
        self.assertEqual(driver.async_calls, [])

    def test_expired_session_reopens_fixed_login_page_then_reloads_unread(self):
        from app_core.notice_collection_browser import OA_LOGIN_URL, UNREAD_URL
        driver = FakeDriver([snapshot(account="", accountCount=0, sessionExpired=True)])
        authenticated = False

        def on_get(current):
            if current.current_url == UNREAD_URL and not authenticated:
                current.current_url = "https://oa.tyfd.gov.tw/sess_exceed.php"

        def login(current, account, password, *, attempts):
            nonlocal authenticated
            self.assertEqual(current.current_url, OA_LOGIN_URL)
            self.assertEqual((account, attempts), ("tyfd01214", 3))
            authenticated = True
            current.pages = [snapshot()]

        driver.on_get = on_get
        self.assertEqual(self.browser(driver, login_runner=login).scan_unread("synthetic-password"), [])
        self.assertTrue(authenticated)
        self.assertEqual(driver.gets, [UNREAD_URL, OA_LOGIN_URL, UNREAD_URL])
        self.assertEqual(driver.async_calls, [])

    def test_expired_session_login_redirect_is_rechecked_before_credentials(self):
        from app_core.notice_collection_browser import OA_LOGIN_URL, UNREAD_URL
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver([snapshot(account="", accountCount=0, sessionExpired=True)])

        def on_get(current):
            current.current_url = ("https://oa.tyfd.gov.tw/sess_exceed.php"
                                   if current.current_url == UNREAD_URL else "https://example.invalid/login.php")

        driver.on_get = on_get
        login = Mock()
        with self.assertRaises(NoticeCollectionError):
            self.browser(driver, login_runner=login).scan_unread("synthetic-password")
        self.assertEqual(driver.gets, [UNREAD_URL, OA_LOGIN_URL])
        login.assert_not_called()
        self.assertEqual(driver.async_calls, [])

    def test_shared_oa_login_session_timeout_never_reports_success(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        from tests.test_civilpower_attendance import OALoginTests
        driver, elements, wait = OALoginTests().make_login()
        driver.find_elements.side_effect = lambda *args: (
            [] if driver.current_url.endswith("/sess_exceed.php") else [elements["login_name"]])
        elements["loginBtn"].click.side_effect = lambda: setattr(
            driver, "current_url", "https://oa.tyfd.gov.tw/sess_exceed.php")
        recognizer = Mock()
        recognizer.classification.return_value = "abcd"
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                self.assertRaisesRegex(LoginVerificationError, "作業逾時.*重新登入") as caught:
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer, attempts=3)
        elements["loginBtn"].click.assert_called_once()
        driver.get.assert_called_once_with("https://oa.tyfd.gov.tw/login.php")
        self.assertNotIn("synthetic-password", str(caught.exception))

    def test_timeout_after_login_keeps_safe_message_and_stops_this_cycle(self):
        from app_core.login_verifier import OASessionExpiredError
        from app_core.notice_collection_service import NoticeLoginRequired
        driver = FakeDriver([snapshot(login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", "https://oa.tyfd.gov.tw/login.php")
        login = Mock(side_effect=OASessionExpiredError("入口網作業逾時，請重新登入。"))
        with self.assertRaisesRegex(NoticeLoginRequired, "作業逾時") as caught:
            self.browser(driver, login_runner=login).scan_unread("synthetic-password")
        login.assert_called_once_with(driver, "tyfd01214", "synthetic-password", attempts=3)
        self.assertNotIn("synthetic-password", str(caught.exception))
        self.assertEqual(driver.async_calls, [])

    def test_foreign_login_redirect_cannot_receive_saved_credentials(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeLoginRequired
        driver = FakeDriver([snapshot(origin="https://example.com", login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", "https://example.com/login.php")
        user, password = Mock(), Mock()
        user.get_attribute.return_value = password.get_attribute.return_value = ""
        driver.login_inputs = {"#login_name": user, "#password": password}
        driver.find_elements = Mock(wraps=driver.find_elements)
        with self.assertRaises(NoticeCollectionError) as error:
            self.browser(driver).scan_unread("synthetic")
        self.assertNotIsInstance(error.exception, NoticeLoginRequired)
        driver.find_elements.assert_not_called()
        user.send_keys.assert_not_called()
        password.send_keys.assert_not_called()

    def test_auto_login_cannot_start_from_foreign_site(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeLoginRequired
        driver = FakeDriver([snapshot(origin="https://example.com", login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", "https://example.com/login.php")
        login = Mock()
        browser = self.browser(driver, login_runner=login)
        user, password = Mock(), Mock()
        user.get_attribute.return_value = password.get_attribute.return_value = ""
        driver.login_inputs = {"#login_name": user, "#password": password}
        driver.find_elements = Mock(wraps=driver.find_elements)
        with self.assertRaises(NoticeCollectionError) as error:
            browser.scan_unread("synthetic")
        self.assertNotIsInstance(error.exception, NoticeLoginRequired)
        login.assert_not_called()
        driver.find_elements.assert_not_called()
        user.send_keys.assert_not_called()
        password.send_keys.assert_not_called()

    def test_login_prefill_requires_the_oa_login_path(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeLoginRequired
        driver = FakeDriver([snapshot(login=True)])
        user, password = Mock(), Mock()
        user.get_attribute.return_value = password.get_attribute.return_value = ""
        driver.login_inputs = {"#login_name": user, "#password": password}
        driver.find_elements = Mock(wraps=driver.find_elements)
        with self.assertRaises(NoticeCollectionError) as error:
            self.browser(driver).scan_unread("synthetic")
        self.assertNotIsInstance(error.exception, NoticeLoginRequired)
        driver.find_elements.assert_not_called()
        user.send_keys.assert_not_called()
        password.send_keys.assert_not_called()

    def test_stale_filtered_grid_is_never_accepted(self):
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver([snapshot([notice()], filtered=False)])
        with self.assertRaises(NoticeCollectionError):
            self.browser(driver).scan_unread("synthetic")

    def test_incomplete_or_repeated_page_fails_closed(self):
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver([snapshot([notice()], 1, 2, 2)])
        driver.on_next = lambda: None
        with self.assertRaises(NoticeCollectionError):
            self.browser(driver).scan_unread("synthetic")

    def test_content_is_requested_only_explicitly_and_never_marks_read(self):
        driver = FakeDriver([snapshot([notice()])])
        browser = self.browser(driver)
        browser.scan_unread("synthetic")
        self.assertEqual(browser.read_content(notice()), "第一行\n第二行")
        self.assertEqual(len(driver.async_calls), 1)
        self.assertIn("bulletin_content.php", driver.async_calls[0][1][1])
        self.assertNotIn("action=bulletin_read", driver.async_calls[0][1][1])

    def test_image_only_content_keeps_image_payload_and_rejects_bad_bytes(self):
        import base64
        driver = FakeDriver([snapshot([notice()])])
        browser = self.browser(driver)
        browser.scan_unread("synthetic")
        image = {"mimeType": "image/png", "data": base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode(),
                 "width": 900, "height": 640}
        driver.fetch_result = {"ok": True, "content": "", "images": [image]}
        result = browser.read_content(notice())
        self.assertEqual(result["content"], "【圖片內文：1 張】")
        self.assertEqual(result["images"][0]["data"], image["data"])
        self.assertEqual(len(result["images"][0]["sha256"]), 64)
        driver.fetch_result["images"][0]["data"] = "invalid"
        from app_core.notice_collection_service import NoticeCollectionError
        with self.assertRaises(NoticeCollectionError):
            browser.read_content(notice())

    def test_mixed_content_returns_only_text(self):
        driver = FakeDriver([snapshot([notice()])])
        browser = self.browser(driver)
        browser.scan_unread("synthetic")
        driver.fetch_result = {"ok": True, "content": "文字內容", "images": [{"data": "ignored"}]}
        self.assertEqual(browser.read_content(notice()), "文字內容")

    def test_foreign_content_url_never_transmits_credentials(self):
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver([snapshot([notice()])])
        browser = self.browser(driver)
        browser.scan_unread("synthetic")
        for url in ("https://example.com/bulletin/bulletin_content.php?id=100",
                    "https://oa.tyfd.gov.tw/bulletin/bulletin_content.php?id=101",
                    "https://oa.tyfd.gov.tw/login.php?id=100"):
            with self.subTest(url=url), self.assertRaises(NoticeCollectionError):
                browser.read_content({**notice(), "contentUrl": url})
        self.assertEqual(driver.async_calls, [])

    def test_mark_read_requires_server_readback_not_css_change(self):
        driver = FakeDriver([snapshot([notice()])])
        browser = self.browser(driver)
        browser.scan_unread("synthetic")
        driver.pages = [snapshot()]
        self.assertEqual(browser.mark_read([notice()]), ["100"])
        self.assertIn("action=bulletin_read", driver.async_calls[0][1][1])
        self.assertGreaterEqual(len(driver.gets), 2)

    def test_mark_read_reloads_document_before_confirming_server_state(self):
        driver = FakeDriver([snapshot([notice()])])
        server_pages = [snapshot([notice()])]
        driver.on_refresh = lambda current: setattr(current, "pages", list(server_pages))
        original_fetch = driver.execute_async_script

        def mark_on_server(script, *args):
            response = original_fetch(script, *args)
            self.assertEqual(args[0], "mark")
            server_pages[:] = [snapshot()]
            return response

        driver.execute_async_script = mark_on_server
        browser = self.browser(driver)
        browser.scan_unread("synthetic")

        self.assertEqual(browser.mark_read([notice()]), ["100"])
        self.assertEqual(driver.pages[0]["records"], [])

    def test_mark_read_keeps_unconfirmed_rows_out_of_result(self):
        driver = FakeDriver([snapshot([notice()])])
        browser = self.browser(driver)
        browser.scan_unread("synthetic")
        self.assertEqual(browser.mark_read([notice()]), [])

    def test_expired_session_automatically_logs_in_then_reloads_unread(self):
        driver = FakeDriver([snapshot(login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", "https://oa.tyfd.gov.tw/login.php")
        def complete_login(current, account, password, *, attempts):
            self.assertEqual((account, password, attempts), ("tyfd01214", "synthetic", 3))
            current.pages = [snapshot()]
            current.on_get = None
        login = Mock(side_effect=complete_login)
        browser = self.browser(driver, login_runner=login)
        self.assertEqual(browser.scan_unread("synthetic"), [])
        login.assert_called_once()
        self.assertEqual(len(driver.gets), 2)
        self.assertEqual(driver.async_calls, [])
        self.assertEqual(driver.quit_calls, 0)

    def test_session_exceeded_page_opens_canonical_login_before_reauthenticating(self):
        from app_core.notice_collection_browser import OA_LOGIN_URL, UNREAD_URL

        driver = FakeDriver([snapshot(login=False, accountCount=0, account="")])

        def navigate(current):
            if current.current_url == UNREAD_URL:
                current.current_url = "https://oa.tyfd.gov.tw/sess_exceed.php#bulletin/bulletin.php?action=bulletin_list&is_read=0"
            elif current.current_url == OA_LOGIN_URL:
                current.pages = [snapshot(login=True, accountCount=0, account="")]

        def complete_login(current, account, password, *, attempts):
            self.assertEqual(current.current_url, OA_LOGIN_URL)
            self.assertEqual((account, password, attempts), ("tyfd01214", "synthetic", 3))
            current.pages = [snapshot()]
            current.on_get = None

        driver.on_get = navigate
        login = Mock(side_effect=complete_login)
        browser = self.browser(driver, login_runner=login)
        self.assertEqual(browser.scan_unread("synthetic"), [])
        self.assertEqual(driver.gets, [UNREAD_URL, OA_LOGIN_URL, UNREAD_URL])
        login.assert_called_once()
        self.assertEqual(driver.async_calls, [])

    def test_foreign_session_exceeded_page_cannot_trigger_login(self):
        from app_core.notice_collection_browser import UNREAD_URL
        from app_core.notice_collection_service import NoticeCollectionError, NoticeLoginRequired

        driver = FakeDriver([snapshot(origin="https://example.com", login=False, accountCount=0, account="")])
        driver.on_get = lambda current: setattr(current, "current_url", "https://example.com/sess_exceed.php")
        login = Mock()
        with self.assertRaises(NoticeCollectionError) as error:
            self.browser(driver, login_runner=login).scan_unread("synthetic")
        self.assertNotIsInstance(error.exception, NoticeLoginRequired)
        self.assertEqual(driver.gets, [UNREAD_URL])
        login.assert_not_called()

    def test_session_exceeded_login_redirect_must_stay_on_allowed_oa_login(self):
        from app_core.notice_collection_browser import OA_LOGIN_URL, UNREAD_URL
        from app_core.notice_collection_service import NoticeCollectionError, NoticeLoginRequired

        driver = FakeDriver([snapshot(login=False, accountCount=0, account="")])

        def navigate(current):
            current.current_url = ("https://oa.tyfd.gov.tw/sess_exceed.php"
                                   if current.current_url == UNREAD_URL else "https://example.com/login.php")

        driver.on_get = navigate
        login = Mock()
        with self.assertRaises(NoticeCollectionError) as error:
            self.browser(driver, login_runner=login).scan_unread("synthetic")
        self.assertNotIsInstance(error.exception, NoticeLoginRequired)
        self.assertEqual(driver.gets, [UNREAD_URL, OA_LOGIN_URL])
        login.assert_not_called()

    def test_unknown_same_origin_page_is_not_treated_as_session_exceeded(self):
        from app_core.notice_collection_browser import UNREAD_URL
        from app_core.notice_collection_service import NoticeCollectionError, NoticeLoginRequired

        driver = FakeDriver([snapshot(login=False, accountCount=0, account="")])
        driver.on_get = lambda current: setattr(current, "current_url", "https://oa.tyfd.gov.tw/unexpected.php")
        login = Mock()
        with self.assertRaises(NoticeCollectionError) as error:
            self.browser(driver, login_runner=login).scan_unread("synthetic")
        self.assertNotIsInstance(error.exception, NoticeLoginRequired)
        self.assertEqual(driver.gets, [UNREAD_URL])
        login.assert_not_called()

    def test_daily_browser_options_are_actually_headless(self):
        from app_core.notice_collection_browser import NoticeBrowser
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"LOCALAPPDATA": directory}), \
                patch("duty_rehearsal.create_webdriver_chrome_with_timeout") as create, \
                patch("duty_rehearsal.prune_stale_duty_browser_profiles") as prune:
            browser = NoticeBrowser(PACKAGE, login_guard=False)
            browser._create_driver()
        options = create.call_args.args[0]
        self.assertIn("--headless=new", options.arguments)
        self.assertTrue(any(a.startswith("--user-data-dir=") for a in options.arguments))
        self.assertEqual([a for a in options.arguments if a.startswith("--window-size=")][-1], "--window-size=1120,800")
        self.assertEqual(options.experimental_options["prefs"], {
            "credentials_enable_service": False, "profile.password_manager_enabled": False})
        prune.assert_not_called()

    def test_notice_driver_delegates_startup_to_shared_builder(self):
        from app_core.notice_collection_browser import NoticeBrowser

        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"LOCALAPPDATA": directory}), \
                patch("duty_rehearsal.build_driver", return_value=FakeDriver()) as build, \
                patch("duty_rehearsal.create_webdriver_chrome_with_timeout", side_effect=AssertionError("unexpected direct startup")):
            browser = NoticeBrowser(PACKAGE, login_guard=False)
            self.assertIs(browser._create_driver(), build.return_value)
            self.assertEqual(browser._profile_dir, Path(directory) / "SinpoSmart/notice_browser_profiles")
            build.assert_called_once_with(headless=True, profile_root=browser._profile_dir,
                prune_profiles=False, write_diagnostics=False, option_arguments=("--window-size=1120,800",),
                preferences={"credentials_enable_service": False, "profile.password_manager_enabled": False})

    def test_shared_startup_retry_recovers_with_new_owned_profiles_and_preserves_legacy_profile(self):
        import duty_rehearsal
        from selenium.common.exceptions import SessionNotCreatedException
        from app_core.notice_collection_browser import NoticeBrowser

        driver, options = FakeDriver(), []
        cleanup = duty_rehearsal.cleanup_duty_browser_profile

        def safe_cleanup(profile, *, root=None, terminate_processes=False):
            cleanup(profile, root=root, terminate_processes=False)

        def create(option):
            options.append(option)
            if len(options) == 1:
                raise SessionNotCreatedException("Chrome instance exited synthetic-private-detail")
            return driver

        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"LOCALAPPDATA": directory}), \
                patch("duty_rehearsal.chrome_start_attempts", return_value=2), \
                patch("duty_rehearsal.create_webdriver_chrome_with_timeout", side_effect=create) as start, \
                patch("duty_rehearsal.time.sleep"), \
                patch("duty_rehearsal.cleanup_duty_browser_profile", side_effect=safe_cleanup) as cleaned, \
                patch("duty_rehearsal.prune_stale_duty_browser_profiles") as prune, \
                patch("duty_rehearsal._write_duty_browser_startup_diagnostic") as diagnostic:
            root = Path(directory) / "SinpoSmart"
            legacy = root / "notice_browser_profile/keep.txt"
            other = root / "notice_browser_profiles/duty_gui_other/keep.txt"
            for path in (legacy, other):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("keep", encoding="utf-8")
            browser = NoticeBrowser(PACKAGE, login_guard=False)
            self.assertEqual(browser.scan_unread("synthetic-password"), [])
            self.assertEqual(browser.scan_unread("synthetic-password"), [])
            self.assertEqual(start.call_count, 2)  # The successful driver is reused by the next scan.
            profiles = [Path(next(a.split("=", 1)[1] for a in option.arguments if a.startswith("--user-data-dir=")))
                        for option in options]
            self.assertNotEqual(profiles[0], profiles[1])
            self.assertTrue(all(path.parent == root / "notice_browser_profiles" for path in profiles))
            self.assertFalse(profiles[0].exists())
            self.assertTrue(profiles[1].is_dir())
            self.assertEqual(driver.async_calls, [])
            browser.close()
            browser.close()
            self.assertEqual(driver.quit_calls, 1)
            self.assertEqual([call.args[0] for call in cleaned.call_args_list], profiles)
            self.assertFalse(profiles[1].exists())
            self.assertEqual(legacy.read_text(encoding="utf-8"), "keep")
            self.assertEqual(other.read_text(encoding="utf-8"), "keep")
            prune.assert_not_called()
            diagnostic.assert_not_called()

    def test_shared_startup_retry_stops_after_two_attempts_without_leaking_details(self):
        import duty_rehearsal
        from selenium.common.exceptions import SessionNotCreatedException
        from app_core.notice_collection_browser import NoticeBrowser
        from app_core.notice_collection_service import NoticeCollectionError

        cleanup = duty_rehearsal.cleanup_duty_browser_profile

        def safe_cleanup(profile, *, root=None, terminate_processes=False):
            cleanup(profile, root=root, terminate_processes=False)

        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"LOCALAPPDATA": directory}), \
                patch("duty_rehearsal.chrome_start_attempts", return_value=2), \
                patch("duty_rehearsal.create_webdriver_chrome_with_timeout",
                      side_effect=SessionNotCreatedException("synthetic-private-detail")) as start, \
                patch("duty_rehearsal.time.sleep"), \
                patch("duty_rehearsal.cleanup_duty_browser_profile", side_effect=safe_cleanup) as cleaned:
            browser = NoticeBrowser(PACKAGE, login_guard=False)
            with self.assertRaises(NoticeCollectionError) as caught:
                browser.scan_unread("synthetic-password")
            self.assertEqual(caught.exception.code, "browser_start_failed")
            self.assertNotIn("synthetic-private-detail", str(caught.exception))
            self.assertNotIn("synthetic-password", str(caught.exception))
            self.assertEqual(start.call_count, 2)
            profiles = [call.args[0] for call in cleaned.call_args_list]
            self.assertEqual(len(set(profiles)), 2)
            self.assertTrue(all(path.parent == browser._profile_dir and not path.exists() for path in profiles))
            self.assertIsNone(browser._driver)

    def test_force_verification_rebuilds_a_fresh_profile_and_uses_new_password(self):
        from app_core.notice_collection_browser import NoticeBrowser
        old, fresh = FakeDriver(), FakeDriver([snapshot(login=True)])
        fresh.on_get = lambda current: setattr(current, "current_url", "https://oa.tyfd.gov.tw/login.php")
        factory = Mock(side_effect=[old, fresh])
        def complete_login(current, account, password, *, attempts):
            current.pages = [snapshot()]
            current.on_get = None
        login = Mock(side_effect=complete_login)
        browser = NoticeBrowser(PACKAGE, login_guard=False, driver_factory=factory, login_runner=login)
        self.assertEqual(browser.scan_unread("old-synthetic"), [])
        previous_profile = browser._profile_dir
        browser.begin_login_verification("new-synthetic")
        self.assertEqual(old.quit_calls, 1)
        self.assertNotEqual(browser._profile_dir, previous_profile)
        self.assertEqual(browser.scan_unread("new-synthetic"), [])
        self.assertEqual(login.call_args.args[2], "new-synthetic")
        self.assertEqual(factory.call_count, 2)

    def test_failed_automatic_login_is_bounded_and_does_not_open_another_driver(self):
        from app_core.notice_collection_service import NoticeLoginRequired
        driver = FakeDriver([snapshot(login=True)])
        driver.on_get = lambda current: setattr(current, "current_url", "https://oa.tyfd.gov.tw/login.php")
        login = Mock(side_effect=RuntimeError("synthetic-password must never be included"))
        browser = self.browser(driver, login_runner=login)
        with self.assertRaises(NoticeLoginRequired) as error:
            browser.scan_unread("synthetic-password")
        self.assertNotIn("synthetic-password", str(error.exception))
        self.assertEqual(login.call_args.kwargs, {"attempts": 3})
        self.assertEqual(driver.quit_calls, 0)

    def test_missing_password_does_not_start_a_browser(self):
        from app_core.notice_collection_service import NoticeLoginRequired
        factory = Mock()
        from app_core.notice_collection_browser import NoticeBrowser
        browser = NoticeBrowser(PACKAGE, login_guard=False, driver_factory=factory)
        with self.assertRaises(NoticeLoginRequired):
            browser.scan_unread("")
        factory.assert_not_called()

    def test_closed_browser_is_recreated_on_next_cycle(self):
        from selenium.common.exceptions import InvalidSessionIdException
        from app_core.notice_collection_service import NoticeCollectionError
        from app_core.notice_collection_browser import NoticeBrowser
        first, second = FakeDriver(), FakeDriver()
        first.get = Mock(side_effect=InvalidSessionIdException())
        factory = Mock(side_effect=[first, second])
        browser = NoticeBrowser(PACKAGE, login_guard=False, driver_factory=factory)
        with self.assertRaises(NoticeCollectionError):
            browser.scan_unread("synthetic")
        self.assertEqual(browser.scan_unread("synthetic"), [])
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(first.quit_calls, 1)

    def test_temporary_navigation_timeout_does_not_start_another_browser(self):
        from selenium.common.exceptions import TimeoutException
        from app_core.notice_collection_service import NoticeCollectionError
        from app_core.notice_collection_browser import NoticeBrowser
        driver = FakeDriver()
        driver.get = Mock(side_effect=[TimeoutException(), None])
        factory = Mock(return_value=driver)
        browser = NoticeBrowser(PACKAGE, login_guard=False, driver_factory=factory)
        with self.assertRaises(NoticeCollectionError):
            browser.scan_unread("synthetic")
        self.assertEqual(browser.scan_unread("synthetic"), [])
        self.assertEqual(factory.call_count, 1)

    def test_refresh_timeout_fails_closed_without_starting_another_browser(self):
        from selenium.common.exceptions import TimeoutException
        from app_core.notice_collection_service import NoticeCollectionError
        from app_core.notice_collection_browser import NoticeBrowser
        driver = FakeDriver()
        driver.refresh = Mock(side_effect=[TimeoutException(), None])
        factory = Mock(return_value=driver)
        browser = NoticeBrowser(PACKAGE, login_guard=False, driver_factory=factory)

        with self.assertRaises(NoticeCollectionError):
            browser.scan_unread("synthetic")
        self.assertEqual(driver.async_calls, [])
        self.assertEqual(browser.scan_unread("synthetic"), [])
        self.assertEqual(factory.call_count, 1)

    def test_closed_browser_during_refresh_is_recreated_on_next_cycle(self):
        from selenium.common.exceptions import InvalidSessionIdException
        from app_core.notice_collection_service import NoticeCollectionError
        from app_core.notice_collection_browser import NoticeBrowser
        first, second = FakeDriver(), FakeDriver()
        first.refresh = Mock(side_effect=InvalidSessionIdException())
        factory = Mock(side_effect=[first, second])
        browser = NoticeBrowser(PACKAGE, login_guard=False, driver_factory=factory)

        with self.assertRaises(NoticeCollectionError):
            browser.scan_unread("synthetic")
        self.assertEqual(first.async_calls, [])
        self.assertEqual(browser.scan_unread("synthetic"), [])
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(first.quit_calls, 1)

    def test_authenticated_session_needs_no_login_attempt_or_visible_browser(self):
        driver = FakeDriver()
        login = Mock()
        browser = self.browser(driver, login_runner=login)
        self.assertEqual(browser.scan_unread("synthetic"), [])
        login.assert_not_called()

    def test_cancel_and_close_do_not_leave_owned_driver_running(self):
        from app_core.notice_collection_service import NoticeCollectionError
        driver = FakeDriver()
        browser = self.browser(driver)
        with self.assertRaises(NoticeCollectionError):
            browser.scan_unread("synthetic", cancel=lambda: True)
        self.assertEqual(driver.gets, [])
        browser.scan_unread("synthetic")
        browser.close()
        browser.close()
        self.assertEqual(driver.quit_calls, 1)

    @unittest.skipUnless(shutil.which("node"), "Node is unavailable for the DOM bridge fixture")
    def test_dom_fixture_parses_metadata_and_rejects_old_filter_grid(self):
        script = r"""
const fs = require('fs');
const run = new Function(fs.readFileSync(process.argv[1], 'utf8'));
const state = {filter:0, empty:false, dated:false};
const date = {innerText:'115-10-21',getAttribute:name=>name==='rowspan'?'2':null};
const link = {style:{fontWeight:'bold'},getAttribute:()=>"javascript:changeForm('bulletin_read&id=100');"};
const frame = {src:'https://oa.tyfd.gov.tw/bulletin/bulletin_content.php?id=100'};
const detail = {tagName:'TR',innerText:'',querySelector:s=>s==='iframe'?frame:null,
  querySelectorAll:s=>s==='td'?[]:[]};
const row = {nextElementSibling:detail,innerText:'公告人員：測試隊/測試員',
  querySelectorAll:s=>s==='td'?[{innerText:'',getAttribute:()=>null},date,
    {innerText:'電子通報 download\n 測試主旨\n公告對象全體',getAttribute:()=>null}]:[link]};
const account = {childNodes:[{nodeType:3,textContent:' 新坡分隊/新坡分隊公務信箱(公務信箱) '}]};
const pager = {getAttribute:()=>`changeForm('bulletin_list&is_read=${state.filter}&list_condition=all${state.dated?'&start_date=115-10-21&end_date=115-10-25':''}');`};
global.location={origin:'https://oa.tyfd.gov.tw',pathname:'/module_page.php',hash:'#bulletin/bulletin.php?action=bulletin_list&is_read=0&list_condition=all'};
global.window={location:global.location,jQuery:{active:0}};
global.document={body:{innerText:''},querySelector:s=>state.dated&&s==='input#start_date'?{value:'115-10-21'}:state.dated&&s==='input#end_date'?{value:'115-10-25'}:null,querySelectorAll:s=>{
  if(s==='.user-menu .user-details')return [account];
  if(s==='p')return [{innerText:`第1/1頁 共${state.empty?0:1}筆`}];
  if(s==='tr')return state.empty?[]:[row,detail];
  if(s.startsWith('a[title='))return [pager];
  return [];
}};
const result=run('snapshot',null);
row.innerText='公告人員：第三救災救護大隊/測試員';
const longUnit=run('snapshot',null).records[0].publisher;
row.innerText='公告人員：救災救護指揮中心 測試甲';
const spacedUnit=run('snapshot',null).records[0].publisher;
row.innerText='公告人員：測試隊/測試員';
state.filter=2;
const stale=run('snapshot',null);
state.filter=0;state.empty=true;
const empty=run('snapshot',null);
global.location.pathname='/sess_exceed.php';
const sessionExpired=run('snapshot',null).sessionExpired;
global.location.pathname='/module_page.php';
global.location.hash='#bulletin/bulletin.php?action=bulletin_list&is_read=2&start_date=115-10-21&end_date=115-10-25';
state.filter=2;state.empty=false;state.dated=true;link.style.fontWeight='100';
const recent=run('snapshot',null);
state.dated=false;
const missingDate=run('snapshot',null);
console.log(JSON.stringify({result,longUnit,spacedUnit,staleFiltered:stale.filtered,empty,sessionExpired,recent,missingDate}));
"""
        asset = PACKAGE / "app_core" / "notice_collection_dom.js"
        completed = subprocess.run([shutil.which("node"), "-e", script, str(asset)],
                                   capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["longUnit"], "第三救災救護大隊/測試員")
        self.assertEqual(result["spacedUnit"], "救災救護指揮中心 測試甲")
        self.assertEqual((result["recent"]["readFilter"], result["recent"]["dateFrom"], result["recent"]["dateTo"]),
                         (2, "115-10-21", "115-10-25"))
        self.assertFalse(result["recent"]["records"][0]["isUnread"])
        self.assertEqual(result["missingDate"]["dateFrom"], "")
        self.assertTrue(result["result"]["filtered"])
        self.assertEqual(result["result"]["records"], [{**notice(), "subject": "測試主旨", "publisher": "測試隊/測試員"}])
        self.assertFalse(result["staleFiltered"])
        self.assertEqual((result["empty"]["total"], result["empty"]["records"]), (0, []))
        self.assertFalse(result["result"]["sessionExpired"])
        self.assertTrue(result["sessionExpired"])

    @unittest.skipUnless(shutil.which("node"), "Node is unavailable for the DOM bridge fixture")
    def test_dom_only_downloads_images_when_no_text_and_rejects_foreign_sources(self):
        script = r"""
const fs = require('fs');
const run = new Function(fs.readFileSync(process.argv[1], 'utf8'));
const url = 'https://oa.tyfd.gov.tw/bulletin/bulletin_content.php?id=7450965';
const account = {childNodes:[{nodeType:3,textContent:'新坡分隊/新坡分隊公務信箱(公務信箱)'}]};
global.window = {location:{origin:'https://oa.tyfd.gov.tw'},setTimeout,clearTimeout};
global.document = {querySelector:()=>null,querySelectorAll:s=>s === '.user-menu .user-details' ? [account] : []};
let content = '混合文字', source = '/download_file.php?fixture=1', downloads = 0, fail = false, large = false;
const img = {getAttribute:()=>source};
const target = {get textContent(){return content;},querySelectorAll:s=>s==='img'?[img]:[]};
global.DOMParser = class {parseFromString(){return {querySelector:s=>s==='div[style*="word-break"]'?target:null};}};
global.fetch = async address => {
  if (address === url) return {ok:true,url,text:async()=>'<div></div>'};
  downloads++;
  return {ok:!fail,blob:async()=>new Blob([new Uint8Array([137,80,78,71,13,10,26,10])],
    {type:'application/octet-stream'})};
};
global.createImageBitmap = async()=>({width:large?3508:900,height:large?2492:640,close(){}});
global.document.createElement = () => ({getContext:()=>({fillRect(){},drawImage(){}}),
  toBlob:callback=>callback(new Blob([new Uint8Array([255,216,255])],{type:'image/jpeg'}))});
global.FileReader = class {readAsDataURL(){this.result='data:image/png;base64,iVBORw0KGgo=';this.onload();}};
const read = ()=>new Promise(resolve=>run('content',url,resolve));
(async()=>{
  const mixed=await read(); const mixedDownloads=downloads;
  content='\n\n'; const onlyImage=await read();
  large=true; const resized=await read(); large=false;
  source='https://foreign.invalid/image.png'; const foreign=await read();
  source='/download_file.php?fixture=1'; fail=true; const failed=await read();
  console.log(JSON.stringify({mixed,mixedDownloads,onlyImage,resized,foreign,failed,downloads}));
})();
"""
        completed = subprocess.run([shutil.which("node"), "-e", script,
                                   str(PACKAGE / "app_core" / "notice_collection_dom.js")],
                                  capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["mixed"], {"ok": True, "content": "混合文字"})
        self.assertEqual(result["mixedDownloads"], 0)
        self.assertEqual(result["onlyImage"]["images"][0]["width"], 900)
        resized = result["resized"]["images"][0]
        self.assertLessEqual(resized["width"] * resized["height"], 1000000)
        self.assertEqual(resized["mimeType"], "image/jpeg")
        self.assertFalse(result["foreign"]["ok"])
        self.assertFalse(result["failed"]["ok"])
        self.assertEqual(result["downloads"], 3)

    def test_dom_content_requires_notice_container_before_accepting_text(self):
        script = r"""
const fs = require('fs');
const run = new Function(fs.readFileSync(process.argv[1], 'utf8'));
const url = 'https://oa.tyfd.gov.tw/bulletin/bulletin_content.php?id=100';
const account = {childNodes:[{nodeType:3,textContent:'新坡分隊/新坡分隊公務信箱(公務信箱)'}]};
global.window = {location:{origin:'https://oa.tyfd.gov.tw'},setTimeout,clearTimeout};
global.document = {querySelector:()=>null,querySelectorAll:s=>
  s === '.user-menu .user-details' ? [account] : []};
let container = null;
const body = {textContent:'系統發生錯誤，請稍後再試',querySelectorAll:()=>[]};
global.DOMParser = class {parseFromString() {return {body,querySelector:s=>
  s === 'div[style*="word-break"]' ? container : null};}};
let responseUrl = url;
global.fetch = async () => ({ok:true,url:responseUrl,text:async()=>'<html></html>'});
const fetchContent = () => new Promise(resolve=>run('content',url,resolve));
(async () => {
  const errorPage = await fetchContent();
  container = {textContent:' 第一行\n第二行 ',querySelectorAll:()=>[]};
  const notice = await fetchContent();
  container = {textContent:'附件：值勤注意事項.pdf',querySelectorAll:()=>[]};
  const attachment = await fetchContent();
  responseUrl = 'https://oa.tyfd.gov.tw/sess_exceed.php';
  const expired = await fetchContent();
  console.log(JSON.stringify({errorPage,notice,attachment,expired}));
})();
"""
        asset = PACKAGE / "app_core" / "notice_collection_dom.js"
        completed = subprocess.run([shutil.which("node"), "-e", script, str(asset)],
                                   capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertFalse(result["errorPage"]["ok"])
        self.assertEqual(result["notice"], {"ok": True, "content": "第一行\n第二行"})
        self.assertEqual(result["attachment"], {"ok": True, "content": "附件：值勤注意事項.pdf"})
        self.assertEqual(result["expired"], {"ok": False, "login": True})


if __name__ == "__main__":
    unittest.main()
