# -*- coding: utf-8 -*-
from __future__ import annotations

import sys
import tempfile
import unittest
import json
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch


PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包"
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))


class FakeBrowser:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.recent_rows = []
        self.events = []

    def scan_unread(self, password, cancel=None):
        self.events.append("scan")
        return self.rows

    def scan_recent(self, password, start_date, end_date, cancel=None):
        return self.recent_rows

    def begin_login_verification(self, password):
        self.events.append("begin_login_verification")

    def read_content(self, record, cancel=None):
        self.events.append("read:" + record["key"])
        return "有效通報內文"

    def mark_read(self, records, cancel=None):
        self.events.append("mark:" + ",".join(row["key"] for row in records))
        return [row["key"] for row in records]

    def close(self):
        self.events.append("close")


def notice(key, date="115-10-21"):
    return {"key": str(key), "noticeId": str(key), "date": date,
            "subject": "測試主旨", "sender": "測試單位", "isUnread": True}


def write_response(payload, written, *, handled=None, errors=0):
    return {"status": "success", "requestId": payload["requestId"],
            "result": {"writtenKeys": list(written), "handledKeys": list(handled or written),
                       "success": len(written), "errors": errors,
                       "signingResults": [{"key": row["key"],
                           "status": "confirmed" if row.get("responsibility", {}).get("status") == "confirmed" else "unknown",
                           "recipient": row.get("responsibility", {}).get("name", "")
                               if row.get("responsibility", {}).get("status") == "confirmed" else ""}
                           for row in payload.get("records", []) if row["key"] in written]}}


class NoticeLoginProtectionTests(unittest.TestCase):
    def test_transient_guard_read_recovers_only_after_valid_record_returns(self):
        from app_core.notice_collection_service import NoticeLoginGuard
        at = datetime(2026, 12, 30, 2, 30)
        with tempfile.TemporaryDirectory() as directory:
            guard = NoticeLoginGuard(Path(directory))
            guard.record_expiry("2027-02-01")
            before = guard.path.read_bytes()
            with patch.object(Path, "read_text", side_effect=PermissionError("sharing violation")):
                self.assertEqual(guard.status(at)["code"], "oa_login_guard_unavailable")
            with patch.object(Path, "stat", side_effect=FileNotFoundError()):
                self.assertTrue(guard.status(at)["paused"])
            self.assertFalse(guard.status(at)["paused"])
            self.assertEqual(guard.path.read_bytes(), before)
            guard.pause("oa_account_locked")
            with patch.object(Path, "stat", side_effect=PermissionError()):
                self.assertTrue(guard.status(at)["paused"])
            self.assertEqual(guard.status(at)["code"], "oa_account_locked")

    def test_failed_guard_write_does_not_resume_from_previous_valid_file(self):
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired
        with tempfile.TemporaryDirectory() as directory:
            guard = NoticeLoginGuard(Path(directory))
            guard.record_expiry("2027-02-01")
            with patch.object(Path, "replace", side_effect=PermissionError()):
                with self.assertRaises(NoticeLoginRequired):
                    guard.pause("oa_account_locked")
            self.assertEqual(guard.status(datetime(2026, 12, 30))["code"], "oa_login_guard_unavailable")

    def test_permission_error_is_not_treated_as_a_missing_guard(self):
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired
        with tempfile.TemporaryDirectory() as directory:
            guard = NoticeLoginGuard(Path(directory))
            with patch.object(Path, "stat", side_effect=PermissionError("synthetic")):
                self.assertTrue(guard.status(datetime(2026, 10, 27))["paused"])
                with self.assertRaises(NoticeLoginRequired):
                    guard.begin_attempt(datetime(2026, 10, 27), verification=True)

    def test_expiry_cutoff_handles_year_boundary_and_utc(self):
        from app_core.notice_collection_service import NoticeLoginGuard
        with tempfile.TemporaryDirectory() as directory:
            guard = NoticeLoginGuard(Path(directory))
            guard.record_expiry("2027-01-01")
            self.assertFalse(guard.status(datetime(2026, 12, 31, 15, 58, 59, tzinfo=timezone.utc))["paused"])
            self.assertTrue(guard.status(datetime(2026, 12, 31, 15, 59, tzinfo=timezone.utc))["paused"])

    def test_saved_new_password_verifies_while_expired_and_failed_verification_stays_paused(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeLoginRequired
        at = datetime(2026, 11, 1, 0, tzinfo=timezone(timedelta(hours=8)))
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            service = NoticeCollectionService(Path(directory), browser=browser, now_factory=lambda: at)
            service.login_guard.record_expiry("2026-11-01")
            self.assertTrue(service.login_protection(at)["paused"])
            service.verify_login("synthetic-new-password")
            self.assertFalse(service.login_protection(at)["paused"])
            self.assertEqual(browser.events, ["begin_login_verification", "scan"])
            service.login_guard.pause()
            browser.scan_unread = Mock(side_effect=NoticeLoginRequired("合成錯誤", code="oa_credentials_rejected"))
            with self.assertRaises(NoticeLoginRequired):
                service.verify_login("synthetic-wrong-password")
            restarted = NoticeCollectionService(Path(directory), browser=browser, now_factory=lambda: at)
            self.assertTrue(restarted.login_protection(at)["paused"])
            self.assertTrue(restarted.login_protection(at - timedelta(hours=1))["paused"])
            before = browser.scan_unread.call_count
            with self.assertRaises(NoticeLoginRequired):
                restarted.collect("synthetic-wrong-password", at)
            self.assertEqual(browser.scan_unread.call_count, before)

    def test_expiry_cutoff_blocks_collection_even_with_a_live_cookie_and_after_restart(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeLoginRequired
        at = datetime(2026, 10, 31, 23, 58, 59, tzinfo=timezone(timedelta(hours=8)))
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            service = NoticeCollectionService(Path(directory), browser=browser, now_factory=lambda: at)
            service.login_guard.record_expiry("2026-11-01")
            self.assertFalse(service.login_protection(at)["paused"])
            at += timedelta(seconds=1)
            with self.assertRaises(NoticeLoginRequired):
                service.collect("synthetic-password", at)
            self.assertEqual(browser.events, [])
            restarted = NoticeCollectionService(Path(directory), browser=browser, now_factory=lambda: at)
            self.assertTrue(restarted.login_protection(at)["paused"])
            self.assertIn("10/31 23:59", restarted.login_protection(at)["message"])

    def test_unconfirmed_submission_is_durable_and_only_verified_new_password_clears_it(self):
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired
        at = datetime(2026, 10, 31, 23, 58, tzinfo=timezone(timedelta(hours=8)))
        with tempfile.TemporaryDirectory() as directory:
            guard = NoticeLoginGuard(Path(directory))
            guard.record_expiry("2026-11-01")
            guard.begin_attempt(at)
            guard = NoticeLoginGuard(Path(directory))
            with self.assertRaises(NoticeLoginRequired):
                guard.require_allowed(at)
            guard.begin_attempt(at + timedelta(minutes=2), verification=True)
            guard.record_expiry("2027-02-01", pending=True)
            guard.finish_attempt(at + timedelta(minutes=2), verification=True)
            self.assertFalse(guard.status(at + timedelta(minutes=2))["paused"])
            self.assertEqual(guard.status(at)["expiry_date"], "2027-02-01")
            self.assertNotIn("synthetic-password", guard.path.read_text(encoding="utf-8"))

    def test_corrupt_or_unwritable_guard_fails_closed_without_discarding_the_file(self):
        from app_core.notice_collection_service import NoticeLoginGuard, NoticeLoginRequired
        at = datetime(2026, 10, 31, 12, tzinfo=timezone(timedelta(hours=8)))
        with tempfile.TemporaryDirectory() as directory:
            guard = NoticeLoginGuard(Path(directory))
            with patch.object(Path, "replace", side_effect=OSError("synthetic")):
                with self.assertRaises(NoticeLoginRequired):
                    guard.begin_attempt(at)
            guard.path.write_text("{bad", encoding="utf-8")
            self.assertTrue(guard.status(at)["paused"])
            with self.assertRaises(NoticeLoginRequired):
                guard.begin_attempt(at, verification=True)
            self.assertEqual(guard.path.read_text(encoding="utf-8"), "{bad")


class NoticeCollectionTests(unittest.TestCase):
    def test_late_login_signs_only_original_receipts_inside_verified_window(self):
        from app_core.notice_collection_service import NoticeCollectionService

        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            calls = []

            def post(payload):
                calls.append(payload)
                return {"status": "success", "signingResults": [
                    {"key": row["key"], "recipient": "接班乙", "status": "confirmed"}
                    for row in payload["records"]]}

            service = NoticeCollectionService(Path(directory), browser=browser, poster=post)
            start = datetime.fromisoformat("2026-10-21T23:55:00+08:00")
            login = start + timedelta(minutes=10)
            timestamps = {"1": start - timedelta(seconds=1), "2": start, "3": login,
                          "4": start + timedelta(minutes=1), "5": start + timedelta(minutes=2)}
            for key, received in timestamps.items():
                service._state["collected"][key] = received.isoformat()
                service._state["confirmed"][key] = {"signing_state": "unknown", "signed_by": "", "read_state": "confirmed"}
            service._state["confirmed"]["4"].update(signing_state="confirmed", signed_by="已簽甲")
            service._state["confirmed"]["5"]["notice_date"] = "115-10-10"
            browser.recent_rows = [{**notice(key), "isUnread": False,
                                    "publishedAt": "2026-10-21T08:00:00+08:00"} for key in ("1", "2", "3", "4")]
            proof = {"schema_version": 1, "status": "confirmed", "actorNo": "25", "name": "接班乙",
                     "role": "隊員", "capturedAt": login.isoformat(), "handoffSlotAt": start.isoformat(),
                     "evidenceKey": "a" * 64, "backfillFrom": start.isoformat()}
            result = service.collect("synthetic", login + timedelta(minutes=1), signing_backfill=proof)
            self.assertEqual(result.written_keys, [])
            self.assertEqual(result.backfilled_signing_keys, ["2", "5"])
            self.assertEqual([payload["action"] for payload in calls], ["supplementSignatures"])
            self.assertEqual([(row["key"], row["date"]) for row in calls[0]["records"]],
                             [("2", "115-10-21"), ("5", "115-10-10")])
            self.assertEqual(service._state["confirmed"]["4"]["signed_by"], "已簽甲")
            self.assertEqual(service._state["collected"]["2"], start.isoformat())
            report = service.report_parts("test-run", "success", result.checked_at,
                                          next_check=result.checked_at + timedelta(minutes=1), result=result)[0]
            self.assertEqual(report["new_count"], 0)
            self.assertTrue(any(row["received_at"] == start.isoformat() and row["signed_by"] == "接班乙"
                                for row in report["records"]))
            service.collect("synthetic", login + timedelta(minutes=2), signing_backfill=proof)
            self.assertEqual(len(calls), 1)

    def test_three_consecutive_scan_failures_close_browser_without_retry_or_changing_receipts(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        browser = FakeBrowser()
        browser.scan_unread = Mock(side_effect=NoticeCollectionError("safe", code="list_navigation_failed"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = NoticeCollectionService(root, browser=browser, poster=Mock())
            service._state["collected"]["1"] = datetime(2026, 10, 30, 10).isoformat()
            service._state["confirmed"]["1"] = {"subject": "原紀錄", "read_state": "pending"}
            before = json.loads(json.dumps(service._state))
            guard = service.login_guard
            for index in range(3):
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 31, 10, index * 3))
                self.assertEqual(browser.events.count("close"), int(index == 2))
                self.assertEqual(browser.scan_unread.call_count, index + 1)
                self.assertEqual(service._state, before)
                self.assertIs(service.login_guard, guard)
            service._poster.assert_not_called()
            diagnostic = json.loads((root / "runtime_outputs/browser/notice_collection_failure.json").read_text(encoding="utf-8"))
            self.assertEqual(len(diagnostic["failures"]), 3)
            self.assertEqual(service.last_result.error_code, "list_navigation_failed")

    def test_pre_submit_page_failures_recycle_only_on_schedule(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeLoginRequired
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            failures = [NoticeLoginRequired("safe", code=code) for code in
                        ("oa_login_form_timeout", "oa_captcha_not_ready", "oa_login_page_failed")]
            browser.scan_unread = Mock(side_effect=[*failures, []])
            service = NoticeCollectionService(Path(directory), browser=browser)
            for index in range(3):
                now = datetime(2026, 10, 31, 10, index * 3)
                with self.assertRaises(NoticeLoginRequired):
                    service.collect("synthetic-password", now)
                self.assertFalse(service.login_guard.status(now)["paused"])
                self.assertEqual(browser.events.count("close"), int(index == 2))
                self.assertEqual(browser.scan_unread.call_count, index + 1)
            self.assertEqual(service.collect("synthetic-password", datetime(2026, 10, 31, 10, 9)).status, "success")

    def test_complete_collection_breaks_scan_failure_streak(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        failure = NoticeCollectionError("safe", code="list_wait_timeout")
        browser = FakeBrowser()
        browser.scan_unread = Mock(side_effect=[failure, failure, [], failure, failure, failure])
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser)
            for index in range(6):
                at = datetime(2026, 10, 31, 10, index * 3)
                if index == 2:
                    self.assertEqual(service.collect("synthetic-password", at).status, "success")
                else:
                    with self.assertRaises(NoticeCollectionError):
                        service.collect("synthetic-password", at)
                self.assertEqual(browser.events.count("close"), int(index == 5))

    def test_recent_scan_failures_count_whole_rounds_instead_of_resetting_after_unread_scan(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        browser = FakeBrowser()
        browser.scan_recent = Mock(side_effect=NoticeCollectionError("safe", code="list_wait_timeout"))
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser)
            for index in range(3):
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 31, 10, index * 3))
                self.assertEqual(browser.events.count("close"), int(index == 2))
                self.assertEqual(browser.events.count("scan"), index + 1)
                self.assertEqual(browser.scan_recent.call_count, index + 1)

    def test_other_failures_interrupt_streak_and_never_restart_login(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService, NoticeLoginRequired
        for other in ("oa_credentials_rejected", "oa_captcha_rejected", "account_mismatch", "origin_mismatch"):
            with self.subTest(other=other), tempfile.TemporaryDirectory() as directory:
                failure = NoticeCollectionError("safe", code="list_wait_timeout")
                middle = (NoticeLoginRequired("safe", code=other) if other.startswith("oa_")
                          else NoticeCollectionError("safe", code=other))
                if other == "origin_mismatch":
                    middle.page_context = {"origin_class": "other", "url_class": "other"}
                browser = FakeBrowser()
                browser.scan_unread = Mock(side_effect=[failure, failure, middle, failure, failure, failure])
                service = NoticeCollectionService(Path(directory), browser=browser)
                for index in range(6):
                    with self.assertRaises(NoticeCollectionError):
                        service.collect("synthetic-password", datetime(2026, 10, 31, 10, index * 3))
                    self.assertEqual(browser.events.count("close"), int(index == 5))
                    self.assertEqual(browser.scan_unread.call_count, index + 1)

    def test_only_recoverable_origin_errors_can_reset_after_three_scans(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        for origin, url, expected in (("opaque", "blank", 1), ("opaque", "expected", 1),
                                      ("browser_error", "browser_error", 1), ("unknown", "blank", 1),
                                      ("other", "other", 0), ("opaque", "other", 0), ("other", "blank", 0),
                                      ([], "blank", 0), ("opaque", {}, 0)):
            with self.subTest(origin=origin, url=url), tempfile.TemporaryDirectory() as directory:
                failure = NoticeCollectionError("safe", code="origin_mismatch")
                failure.page_context = {"origin_class": origin, "url_class": url}
                browser = FakeBrowser()
                browser.scan_unread = Mock(side_effect=failure)
                service = NoticeCollectionService(Path(directory), browser=browser)
                for index in range(3):
                    with self.assertRaises(NoticeCollectionError):
                        service.collect("synthetic-password", datetime(2026, 10, 31, 10, index * 3))
                self.assertEqual(browser.events.count("close"), expected)
                self.assertEqual(browser.scan_unread.call_count, 3)

    def test_non_scan_failures_do_not_trigger_browser_reset(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            service = NoticeCollectionService(Path(directory), browser=browser)
            def fail_after_scan(*_args):
                service._collection_stage = "mark_read"
                raise NoticeCollectionError("safe", code="list_navigation_failed")
            service._collect = Mock(side_effect=fail_after_scan)
            for index in range(3):
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 31, 10, index * 3))
            self.assertNotIn("close", browser.events)

    def test_navigation_failure_diagnostic_accepts_only_safe_classification_fields(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = NoticeCollectionService(root)
            error = NoticeCollectionError("safe", code="list_navigation_failed")
            error.page_context = {"navigation_step": "refresh", "exception_type": "WebDriverException",
                "net_error_code": "ERR_NAME_NOT_RESOLVED", "page_load_timeout": False,
                "raw": "private-password https://private.invalid/?token=x"}
            service._save_failure_diagnostic("collect:scan", error, secrets=("private-password",))
            context = json.loads((root / "runtime_outputs/browser/notice_collection_failure.json").read_text(encoding="utf-8"))["failures"][0]["context"]
            self.assertEqual(context, {"navigation_step": "refresh", "exception_type": "WebDriverException",
                "net_error_code": "ERR_NAME_NOT_RESOLVED", "page_load_timeout": False})
            error.page_context.update(navigation_step="private-password", exception_type="PrivateSecret",
                                      net_error_code="ERR_PRIVATE_PASSWORD", page_load_timeout="secret")
            service._save_failure_diagnostic("collect:scan", error, secrets=("private-password",))
            body = (root / "runtime_outputs/browser/notice_collection_failure.json").read_text(encoding="utf-8")
            latest = json.loads(body)["failures"][-1].get("context", {})
            self.assertEqual(latest, {})
            for secret in ("private-password", "private.invalid", "PrivateSecret", "ERR_PRIVATE_PASSWORD"):
                self.assertNotIn(secret, body)

    def test_positive_recent_read_evidence_repairs_pending_without_recounting(self):
        from app_core.notice_collection_service import NoticeCollectionService, TAIPEI
        at = datetime(2026, 10, 29, 12, tzinfo=TAIPEI)
        browser = FakeBrowser()
        browser.recent_rows = [{**notice(1, "115-10-29"), "isUnread": False,
                                "publishedAt": at.replace(hour=10).isoformat()}]
        poster = Mock(side_effect=AssertionError("read reconciliation must not write records"))
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            received = at.replace(hour=11, minute=36).isoformat()
            metadata = {"subject": "原主旨", "read_state": "pending", "signing_state": "confirmed",
                        "signed_by": "測試員", "responsibility": {"original": "preserved"}}
            service._state["collected"]["1"] = received
            service._state["confirmed"]["1"] = dict(metadata)
            before_count = service.counts(at)
            result = service.collect("synthetic-password", at)
            self.assertEqual((result.status, result.pending_read_count, result.written_keys), ("success", 0, []))
            self.assertEqual(service._state["collected"]["1"], received)
            self.assertEqual(service._state["confirmed"]["1"], {
                **metadata, "read_state": "confirmed", "published_at": at.replace(hour=10).isoformat(), "publisher": "測試單位"})
            self.assertEqual(service.counts(at), before_count)
            poster.assert_not_called()
            self.assertFalse(any(event.startswith("mark:") for event in browser.events))
            restarted = NoticeCollectionService(Path(directory), browser=FakeBrowser())
            self.assertEqual(restarted._state["confirmed"]["1"]["read_state"], "confirmed")

    def test_empty_unread_list_preserves_current_pending_but_does_not_warn_for_old_receipts(self):
        from app_core.notice_collection_service import NoticeCollectionService, TAIPEI
        at = datetime(2026, 10, 29, 12, tzinfo=TAIPEI)
        for age, expected in ((0, 1), (7, 0)):
            with self.subTest(age=age), tempfile.TemporaryDirectory() as directory:
                service = NoticeCollectionService(Path(directory), browser=FakeBrowser(), poster=Mock())
                service._state["collected"]["1"] = (at - timedelta(days=age, minutes=10)).isoformat()
                service._state["confirmed"]["1"] = {"subject": "原主旨", "read_state": "pending"}
                result = service.collect("synthetic-password", at)
                self.assertEqual(result.pending_read_count, expected)
                self.assertEqual(result.status, "partial" if expected else "success")
                self.assertEqual(result.error_stage, "mark_read" if expected else "")
                self.assertEqual(service._state["confirmed"]["1"]["read_state"], "pending")
                report = service.report_parts("test-run", result.status, at, next_check=at, result=result)[0]
                self.assertEqual((report["state"], report["pending_read_count"]), (result.status, expected))
                service._poster.assert_not_called()

    def test_report_projects_cross_midnight_pending_without_upgrading_other_or_unknown_states(self):
        from app_core.notice_collection_service import NoticeCollectionResult, NoticeCollectionService, NoticeShift, TAIPEI
        at = datetime(2026, 10, 30, 0, 30, tzinfo=TAIPEI)
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=FakeBrowser())
            service._state["collected"] = {"1": (at - timedelta(minutes=40)).isoformat(),
                                            "2": (at - timedelta(days=7)).isoformat()}
            service._state["confirmed"] = {key: {"subject": "原主旨", "read_state": "pending"} for key in ("1", "2")}
            result = service.collect("synthetic-password", at)
            self.assertEqual((result.status, result.pending_read_count), ("success", 0))
            shift = NoticeShift("cross-midnight", "22-08", at.replace(day=29, hour=22, minute=0), at.replace(hour=8, minute=0))
            report = service.report_parts("test-run", "success", at, next_check=at, shift=shift, result=result)[0]
            self.assertEqual((report["state"], report["pending_read_count"], report["error_stage"]), ("partial", 1, "mark_read"))
            self.assertEqual(len(report["records"]), 1)
            for state in ("failed", "uncertain", "partial"):
                report = service.report_parts("test-run", state, at, next_check=at, shift=shift, result=result)[0]
                self.assertEqual(report["state"], state)
            unknown = NoticeCollectionResult(at, unread_count=None, pending_read_count=None)
            report = service.report_parts("test-run", "failed", at, next_check=at, shift=shift, result=unknown)[0]
            self.assertIsNone(report["pending_read_count"])
            self.assertIsNone(report["unread_count"])

    def test_existing_check_timeout_is_specific_and_never_writes_this_batch(self):
        from urllib.error import URLError
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        at = datetime(2026, 10, 29, 19, 6)
        for error in (TimeoutError("private timeout"), URLError(TimeoutError("private timeout"))):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory:
                poster = Mock(side_effect=error)
                service = NoticeCollectionService(Path(directory), browser=FakeBrowser([notice(1)]), poster=poster)
                with self.assertRaises(NoticeCollectionError) as caught:
                    service.collect("synthetic-password", at)
                self.assertEqual(caught.exception.code, "spreadsheet_check_timeout")
                self.assertIn("本批尚未送出新寫入", str(caught.exception))
                self.assertEqual(service.last_result.error_stage, "write")
                self.assertEqual(service.last_result.error_code, "spreadsheet_check_timeout")
                self.assertEqual([call.args[0]["action"] for call in poster.call_args_list], ["checkExisting"])
                self.assertEqual(service._browser.events, ["scan"])
                self.assertNotIn("private", str(caught.exception))
        for action, error in (("writeRecords", TimeoutError()), ("getWriteResult", URLError(TimeoutError())),
                              ("checkExisting", URLError("connection refused"))):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                service = NoticeCollectionService(Path(directory), poster=Mock(side_effect=error))
                with self.assertRaises(NoticeCollectionError) as caught:
                    service._post({"action": action})
                self.assertEqual(caught.exception.code, "")
                self.assertNotIn("本批", str(caught.exception))

    def test_mark_read_failures_record_sanitized_evidence_without_notice_content(self):
        from app_core.notice_collection_service import NoticeCollectionService
        for raised in (False, True):
            with self.subTest(raised=raised), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                browser = FakeBrowser([notice(1)])
                browser.mark_read = Mock(side_effect=RuntimeError("password=synthetic-password; token=private-token")) if raised else Mock(return_value=[])
                service = NoticeCollectionService(root, browser=browser, poster=lambda payload: (
                    {"status": "success", "existingKeys": []} if payload["action"] == "checkExisting"
                    else write_response(payload, ["1"])))
                result = service.collect("synthetic-password", datetime(2026, 10, 21, 9))
                self.assertEqual((result.status, result.error_stage, result.pending_read_count), ("partial", "mark_read", 1))
                body = (root / "runtime_outputs/browser/notice_collection_failure.json").read_text(encoding="utf-8")
                entries = json.loads(body)["failures"]
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["stage"], "collect:mark_read")
                for secret in ("synthetic-password", "private-token", "有效通報內文"):
                    self.assertNotIn(secret, body)

    def test_existing_check_timeout_keeps_receipts_from_an_earlier_successful_batch(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        rows = [notice(number, "115-10-29") for number in range(1, 202)]
        browser = FakeBrowser(rows)
        calls = []
        def poster(payload):
            calls.append(payload["action"])
            if payload["action"] == "checkExisting":
                if calls.count("checkExisting") == 2:
                    raise TimeoutError("fixture timeout")
                return {"status": "success", "existingKeys": []}
            return write_response(payload, [row["key"] for row in payload["records"]])
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with self.assertRaises(NoticeCollectionError) as caught:
                service.collect("synthetic-password", datetime(2026, 10, 29, 19, 6))
            self.assertEqual(caught.exception.code, "spreadsheet_check_timeout")
            self.assertIn("本批尚未送出新寫入", str(caught.exception))
            result = service.last_result
            self.assertEqual((result.status, result.pending_write_count, result.pending_read_count), ("partial", 0, 200))
            self.assertEqual(len(result.written_keys), 200)
            self.assertEqual(len(service._state["collected"]), 200)
            self.assertEqual(calls, ["checkExisting", "writeRecords", "checkExisting"])
            self.assertFalse(any(event.startswith("mark:") for event in browser.events))

    def test_browser_failure_context_is_bounded_allowlisted_and_sanitized(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = NoticeCollectionService(root)
            error = NoticeCollectionError("safe", code="list_wait_timeout")
            error.page_context = {"origin_class": "oa", "url_class": "oa_list", "expected_page": 1,
                "expected_filter": 0, "page": None, "row_count": 2, "loading": True, "ajax_active": True,
                "blocked_checks": ["page", "loading", "private-password", "https://private.invalid"],
                "account_confirmed": False, "url": "https://private.invalid/?token=private-token",
                "account": "private-account", "password": "private-password", "raw": "private-password"}
            service._save_failure_diagnostic("collect:scan", error, secrets=("private-password",))
            body = (root / "runtime_outputs/browser/notice_collection_failure.json").read_text(encoding="utf-8")
            context = json.loads(body)["failures"][0]["context"]
            self.assertEqual(context, {"origin_class": "oa", "url_class": "oa_list", "expected_page": 1,
                "expected_filter": 0, "page": None, "row_count": 2, "loading": True, "ajax_active": True,
                "blocked_checks": ["loading", "page"], "account_confirmed": False})
            for secret in ("private-password", "private-token", "private-account", "private.invalid"):
                self.assertNotIn(secret, body)

    def test_apps_script_failures_keep_redacted_diagnostics_without_changing_retry_response(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            response = {"status": "error", "message": "quota limit; token=private-cloud-token", "retryable": False}
            service = NoticeCollectionService(root, poster=lambda _payload: response)
            self.assertIs(service._post({"action": "writeRecords", "requestId": "safe-request"}), response)
            def offline(_payload):
                raise OSError("socket disconnected; password=private-password")
            service._poster = offline
            with self.assertRaises(NoticeCollectionError):
                service._post({"action": "getWriteResult", "requestId": "safe-request"})
            diagnostic = root / "runtime_outputs/browser/notice_collection_failure.json"
            body = diagnostic.read_text(encoding="utf-8")
            failures = json.loads(body)["failures"]
            self.assertEqual([row["stage"] for row in failures], ["apps_script:writeRecords", "apps_script:getWriteResult"])
            self.assertIn("quota limit", failures[0]["exception"]["message"])
            self.assertEqual(failures[1]["exception"]["type"], "OSError")
            self.assertNotIn("private-cloud-token", body)
            self.assertNotIn("private-password", body)

    def test_shift_records_keep_publisher_and_original_receipt_across_restart(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeShift
        at = datetime(2026, 10, 21, 9, 12, tzinfo=timezone(timedelta(hours=8)))
        browser = FakeBrowser([{**notice(1), "sender": "測試員", "publisher": "第三救災救護大隊/測試員"}])
        requests = []
        def post(payload):
            requests.append(payload)
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": []}
            return write_response(payload, ["1"])
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=post)
            service.collect("synthetic-password", at)
            restarted = NoticeCollectionService(Path(directory), browser=FakeBrowser())
            shift = NoticeShift("test", "08-10", at.replace(hour=8, minute=0), at.replace(hour=10, minute=0))
            rows = restarted.shift_records(shift)
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["time"], rows[0]["unit"], rows[0]["name"]), ("09:12", "第三救災救護大隊", "測試員"))
            written = next(item for item in requests if item["action"] == "writeRecords")["records"][0]
            self.assertEqual(written["sender"], "測試員")
            self.assertNotIn("publisher", written)

    def test_recent_scan_backfills_publisher_without_rewriting_or_recounting(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeShift
        at = datetime(2026, 10, 21, 9, tzinfo=timezone(timedelta(hours=8)))
        browser = FakeBrowser()
        browser.recent_rows = [{**notice(1), "publisher": "救災救護指揮中心 測試甲", "isUnread": False,
                                "publishedAt": at.replace(hour=8).isoformat()}]
        post = Mock()
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=post)
            service._state["collected"]["1"] = at.replace(minute=1).isoformat()
            service._state["confirmed"]["1"] = {"subject": "原主旨", "read_state": "confirmed"}
            service.collect("synthetic-password", at.replace(minute=10))
            shift = NoticeShift("test", "08-10", at.replace(hour=8), at.replace(hour=10))
            row = service.shift_records(shift)[0]
            self.assertEqual((row["unit"], row["name"], row["subject"], row["time"]),
                             ("救災救護指揮中心", "測試甲", "原主旨", "09:01"))
            self.assertEqual(service.counts(at, shift), (1, 1))
            post.assert_not_called()

    def test_monthly_sheet_url_requires_exact_month_and_official_document(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError
        at = datetime(2026, 10, 21, 9)
        identifier = "a" * 30
        valid = {"status": "success", "year": 2026, "month": 10, "spreadsheetId": identifier,
                 "spreadsheetUrl": f"https://docs.google.com/spreadsheets/d/{identifier}/edit"}
        with tempfile.TemporaryDirectory() as directory:
            post = Mock(return_value=valid)
            service = NoticeCollectionService(Path(directory), poster=post)
            self.assertEqual(service.monthly_spreadsheet_url(at), valid["spreadsheetUrl"])
            post.assert_called_once_with({"action": "getMonthlySpreadsheetLink", "year": 2026, "month": 10})
            for changed in ({"month": 9}, {"spreadsheetUrl": "https://private.invalid/"},
                            {"spreadsheetId": "b" * 30}, {"status": "error"}):
                with self.subTest(changed=changed):
                    post.return_value = {**valid, **changed}
                    with self.assertRaises(NoticeCollectionError):
                        service.monthly_spreadsheet_url(at)

    @staticmethod
    def _handoff_responsibility_fixture():
        actions = [
            {"kind": "entry_log", "source": "值班交接", "actor": "14", "target": target,
             "time": "08:00", "duplicate_key": f"entry:2026-10-27:8:{kind}:{target}",
             "fields": {"出或入": kind}}
            for kind, target in (("值退", "14"), ("值班", "25"))]
        actions.append({"kind": "work_log", "source": "值班交接", "actor": "14", "time": "08:00",
                        "duplicate_key": "work:2026-10-27:8:值班交接:14", "fields": {}})
        return {"target_date": "1151027", "actions": actions, "today": {"staff": {
            "14": {"name": "原班甲", "role": "隊員"}, "25": {"name": "接班乙", "role": "隊員"}}}}

    def test_delayed_handoff_requires_saved_completion_and_matching_official_pair(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        data = self._handoff_responsibility_fixture()
        now = datetime(2026, 10, 27, 9, 33)
        comparisons = {i: {"group": "near", "matched": [
            f"115/10/27 08:10 | 新坡分隊 | 值班(宿) | {name} | 隊員 | {kind} | 115/10/27 08:10 | {kind}"]}
            for i, (name, kind) in enumerate((("原班甲", "值退"), ("接班乙", "值班")))}
        actual = {data["actions"][2]["duplicate_key"]: "2026-10-27T08:10:00"}
        resolve = lambda rows, times: confirmed_notice_responsibility(
            data, rows, set(), now, live=True, actual_handoff_times=times)
        self.assertEqual(resolve(comparisons, actual)["actorNo"], "25")
        self.assertEqual(resolve(comparisons, actual)["handoffSlotAt"], "2026-10-27T08:10:00+08:00")
        self.assertEqual(resolve(comparisons, {})["status"], "unknown")
        for changed in ({0: {"group": "todo", "matched": []}},
                        {1: {"group": "near", "matched": []}},
                        {1: {"group": "near", "matched": ["115/10/27 08:10 | 他人 | 值班"]}},
                        {1: {**comparisons[1], "cancelled": True}},
                        {1: {**comparisons[1], "group": "review"}}):
            with self.subTest(changed=changed):
                self.assertEqual(resolve({**comparisons, **changed}, actual)["status"], "unknown")
        for stamp in ("bad", "2026-10-27T09:50:00", "2026-10-26T08:10:00", "2026-10-27T08:11:00"):
            with self.subTest(stamp=stamp):
                self.assertEqual(resolve(comparisons, {next(iter(actual)): stamp})["status"], "unknown")
        utc_actual = {next(iter(actual)): "2026-10-27T00:10:00+00:00"}
        self.assertEqual(resolve(comparisons, utc_actual)["actorNo"], "25")

    def test_recovery_recipient_changes_only_at_the_verified_actual_handoff(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        data = self._handoff_responsibility_fixture()
        data["actions"].extend([
            {"kind": "entry_log", "source": "值班交接", "actor": "3", "target": target,
             "time": "06:00", "duplicate_key": f"entry:6:{kind}:{target}", "fields": {"出或入": kind}}
            for kind, target in (("值退", "3"), ("值班", "14"))])
        paused = {0: {"group": "paused"}, 1: {"group": "paused"},
                  3: {"group": "done"}, 4: {"group": "done"}}
        resolve = lambda rows, now, **kwargs: confirmed_notice_responsibility(
            data, rows, set(), now, live=True, **kwargs)
        previous = resolve(paused, datetime(2026, 10, 27, 7, 59))
        self.assertEqual(resolve(paused, datetime(2026, 10, 27, 8))["actorNo"], "14")
        actual = {data["actions"][2]["duplicate_key"]: "2026-10-27T08:10:00+08:00"}
        verified = {**paused, **{i: {"group": "near", "matched": [
            f"115/10/27 08:10 | 新坡分隊 | 值班(宿) | {name} | 隊員 | {kind}"]}
            for i, (name, kind) in enumerate((("原班甲", "值退"), ("接班乙", "值班")))}}
        before = resolve(verified, datetime(2026, 10, 27, 8, 9, 59), previous=previous,
                         actual_handoff_times=actual)
        self.assertEqual(before["actorNo"], "14")
        self.assertEqual(before["evidenceKey"], previous["evidenceKey"])
        after = resolve(verified, datetime(2026, 10, 27, 8, 10), previous=previous,
                        actual_handoff_times=actual)
        normal = resolve({i: {"group": "done"} for i in (0, 1, 3, 4)}, datetime(2026, 10, 27, 8))
        self.assertEqual(normal["actorNo"], "25")
        self.assertEqual(normal["handoffSlotAt"], "2026-10-27T08:00:00+08:00")
        self.assertEqual((after["actorNo"], after["handoffSlotAt"]), ("25", "2026-10-27T08:10:00+08:00"))
        self.assertEqual(after["evidenceKey"], normal["evidenceKey"])
        restarted = resolve(verified, datetime(2026, 10, 27, 8, 15),
                            previous=json.loads(json.dumps(after)), actual_handoff_times=actual)
        self.assertEqual((restarted["actorNo"], restarted["handoffSlotAt"], restarted["evidenceKey"]),
                         (after["actorNo"], after["handoffSlotAt"], after["evidenceKey"]))
        for changed in ({1: {"group": "near", "matched": []}},
                        {0: {"group": "done"}, 1: {"group": "done"}}):
            with self.subTest(changed=changed):
                partial = resolve({**verified, **changed}, datetime(2026, 10, 27, 8, 15),
                                  previous=after, actual_handoff_times=actual)
                self.assertEqual(partial["status"], "unknown")

    def test_recovery_effective_time_collision_never_selects_one_group(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        data = self._handoff_responsibility_fixture()
        data["actions"].extend([
            {**action, "time": "08:10", "duplicate_key": action["duplicate_key"] + ":collision"}
            for action in data["actions"][:2]])
        comparisons = {i: {"group": "near", "matched": [
            f"115/10/27 08:10 | 新坡分隊 | 值班(宿) | {name} | 隊員 | {kind}"]}
            for i, (name, kind) in enumerate((("原班甲", "值退"), ("接班乙", "值班")))}
        comparisons.update({3: {"group": "done"}, 4: {"group": "done"}})
        actual = {data["actions"][2]["duplicate_key"]: "2026-10-27T08:10:00+08:00"}
        self.assertEqual(confirmed_notice_responsibility(data, comparisons, set(),
            datetime(2026, 10, 27, 8, 15), live=True, actual_handoff_times=actual)["status"], "unknown")

    def test_recovery_terminal_pair_requires_both_own_results_and_a_saved_actual_time(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        from app_core.duty_task_projection import action_completion_key
        data = self._handoff_responsibility_fixture()
        done = {0: {"group": "done", "matched": []}, 1: {"group": "done", "matched": []}}
        actual = {data["actions"][2]["duplicate_key"]: "2026-10-27T08:10:00+08:00"}
        now = datetime(2026, 10, 27, 8, 15)
        keys = {action_completion_key(action) for action in data["actions"][:2]}
        resolve = lambda rows, executed, times=actual, at=now, verified_keys=None: confirmed_notice_responsibility(
            data, rows, executed, at, live=True, actual_handoff_times=times,
            verified_handoff_keys=verified_keys)
        proof = resolve(done, {0, 1}, verified_keys=keys)
        self.assertEqual((proof["actorNo"], proof["handoffSlotAt"]), ("25", "2026-10-27T08:10:00+08:00"))
        normal = resolve(done, {0, 1}, {})
        self.assertEqual(normal["handoffSlotAt"], "2026-10-27T08:00:00+08:00")
        self.assertEqual(proof["evidenceKey"], normal["evidenceKey"])
        self.assertEqual(resolve(done, set(), verified_keys=keys)["handoffSlotAt"], proof["handoffSlotAt"])
        self.assertEqual(resolve(done, {0, 1}, verified_keys=frozenset(keys)), proof)
        first, second = (action_completion_key(action) for action in data["actions"][:2])
        # Durable queue/bridge indices do not establish current callback provenance.
        for verified_keys in (None, set(), {first}, {second},
                              {first, action_completion_key(data["actions"][2])}, list(keys), "invalid"):
            with self.subTest(verified_keys=verified_keys):
                self.assertEqual(resolve(done, {0, 1}, verified_keys=verified_keys)["status"], "unknown")
        self.assertEqual(resolve(done, {0, 1}, at=datetime(2026, 10, 27, 8, 9, 59),
                                 verified_keys=keys)["status"], "unknown")
        self.assertEqual(resolve(done, {0, 1}, {next(iter(actual)): "invalid"}, verified_keys=keys)["status"], "unknown")
        near = {index: {"group": "near", "matched": []} for index in (0, 1)}
        self.assertEqual(resolve(near, {0, 1}, {}, verified_keys=keys)["status"], "unknown")
        for change in ({"group": "done", "cancelled": True}, {"group": "review"},
                       {"group": "paused"}, {"group": "near"}):
            with self.subTest(change=change):
                self.assertEqual(resolve({**done, 1: change}, {0, 1}, verified_keys=keys)["status"], "unknown")

    def test_incomplete_or_conflicting_handoff_never_certifies_a_recipient(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        data = self._handoff_responsibility_fixture()
        now = datetime(2026, 10, 27, 9)
        for entries in ([data["actions"][1]], [data["actions"][0]],
                        [*data["actions"][:2], data["actions"][1]],
                        [data["actions"][0], {**data["actions"][1], "target": "14"}]):
            with self.subTest(entries=entries):
                altered = {**data, "actions": entries}
                self.assertEqual(confirmed_notice_responsibility(altered,
                    {i: {"group": "done"} for i in range(len(entries))}, set(), now, live=True)["status"], "unknown")

    def test_previous_proof_cannot_override_cancelled_or_changed_current_handoff(self):
        import copy
        from app_core.notice_collection_service import confirmed_notice_responsibility
        data = self._handoff_responsibility_fixture()
        now = datetime(2026, 10, 27, 9)
        done = {0: {"group": "done"}, 1: {"group": "done"}}
        previous = confirmed_notice_responsibility(data, done, set(), now, live=True)
        for change in ("cancelled", "review", "missing_entry", "changed_target", "changed_name", "tampered_proof", "future_proof"):
            altered, proof = copy.deepcopy(data), dict(previous)
            rows = {0: {"group": "near"}, 1: {"group": "near"}}
            if change == "cancelled": rows[1]["cancelled"] = True
            if change == "review": rows[1]["group"] = "review"
            if change == "missing_entry": rows[1]["group"] = "todo"
            if change == "changed_target": altered["actions"][1]["target"] = "14"
            if change == "changed_name": altered["today"]["staff"]["25"]["name"] = "同番異人"
            if change == "tampered_proof": proof["evidenceKey"] = "b" * 64
            if change == "future_proof": proof["capturedAt"] = "2026-10-27T10:00:00+08:00"
            with self.subTest(change=change):
                self.assertEqual(confirmed_notice_responsibility(altered, rows, set(), now,
                    live=True, previous=proof)["status"], "unknown")

    def test_delayed_handoff_can_be_verified_after_midnight_and_rejects_mixed_times(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        data = self._handoff_responsibility_fixture()
        for action in data["actions"]:
            action["time"] = "23:00"
        comparisons = {i: {"group": "near", "matched": [
            f"115/10/28 00:10 | 新坡分隊 | 值班(宿) | {name} | 隊員 | {kind}"]}
            for i, (name, kind) in enumerate((("原班甲", "值退"), ("接班乙", "值班")))}
        actual = {data["actions"][2]["duplicate_key"]: "2026-10-28T00:10:00+08:00"}
        now = datetime(2026, 10, 28, 0, 15)
        proof = confirmed_notice_responsibility(data, comparisons, set(), now,
            live=True, actual_handoff_times=actual)
        self.assertEqual(proof.get("actorNo"), "25")
        self.assertEqual(proof["handoffSlotAt"], "2026-10-28T00:10:00+08:00")
        comparisons[1]["matched"] = [comparisons[1]["matched"][0].replace("00:10", "00:11")]
        self.assertEqual(confirmed_notice_responsibility(data, comparisons, set(), now,
            live=True, actual_handoff_times=actual)["status"], "unknown")

    def test_previous_proof_requires_a_live_schedule_for_the_current_fire_day(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        data = self._handoff_responsibility_fixture()
        now = datetime(2026, 10, 27, 9)
        previous = confirmed_notice_responsibility(data, {0: {"group": "done"}, 1: {"group": "done"}},
                                                  set(), now, live=True)
        for context in ({**data, "actions": []}, {**data, "target_date": "1151028"},
                        {**data, "target_date": "1151025"}):
            with self.subTest(context=context):
                self.assertEqual(confirmed_notice_responsibility(context, {}, set(), now,
                    live=True, previous=previous)["status"], "unknown")

    def test_actual_shift_count_uses_confirmed_receipts_and_survives_restart(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService
        proof = {"schema_version": 1, "status": "confirmed", "actorNo": "1", "name": "持續值班甲",
                 "role": "隊員", "capturedAt": "2026-10-21T09:00:00+08:00",
                 "handoffSlotAt": "2026-10-21T08:00:00+08:00", "evidenceKey": "a" * 64}
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=FakeBrowser([notice(1)]),
                poster=lambda payload: ({"status": "success", "existingKeys": [], "retryKeys": []}
                    if payload["action"] == "checkExisting" else write_response(payload, ["1"])))
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9), responsibility=proof)[0], 0)
            service.collect("synthetic", datetime(2026, 10, 21, 9), responsibility=proof)
            restarted = NoticeCollectionService(Path(directory), browser=FakeBrowser())
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 9), responsibility=proof)[0], 1)
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 9), responsibility={**proof, "evidenceKey": "b" * 64})[0], 1)
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 9), responsibility={**proof, "actorNo": "2"})[0], 0)
            following = {**proof, "capturedAt": "2026-10-21T10:10:00+08:00",
                         "handoffSlotAt": "2026-10-21T10:05:00+08:00"}
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 10, 10), responsibility=following)[0], 0)
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 9), responsibility={"status": "unknown"}), (0, 1))
            restarted._state_error = True
            with self.assertRaises(NoticeCollectionError):
                restarted.counts(datetime(2026, 10, 21, 9), responsibility=proof)[0]

    def test_verified_handoff_can_count_an_unsigned_receipt_by_its_original_time(self):
        from app_core.notice_collection_service import NoticeCollectionService

        proof = {"schema_version": 1, "status": "confirmed", "actorNo": "1", "name": "接班人員",
                 "role": "隊員", "capturedAt": "2026-10-21T10:05:00+08:00",
                 "handoffSlotAt": "2026-10-21T10:00:00+08:00", "evidenceKey": "a" * 64}
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            service = NoticeCollectionService(Path(directory), browser=browser,
                poster=lambda payload: ({"status": "success", "existingKeys": [], "retryKeys": []}
                    if payload["action"] == "checkExisting" else write_response(
                        payload, [row["key"] for row in payload["records"]])))
            for key, minute, second in ((1, 0, 59), (2, 1, 20), (3, 2, 0)):
                browser.rows = [notice(key)]
                service.collect("synthetic", datetime(2026, 10, 21, 10, minute, second))
            browser.rows = [notice(4)]
            service.collect("synthetic", datetime(2026, 10, 21, 10, 3), responsibility={
                **proof, "actorNo": "2", "name": "前班人員",
                "handoffSlotAt": "2026-10-21T08:00:00+08:00",
                "capturedAt": "2026-10-21T10:03:00+08:00",
            })
            reopened = NoticeCollectionService(Path(directory), browser=FakeBrowser())
            now = datetime(2026, 10, 21, 10, 5)
            self.assertEqual(reopened.counts(now, responsibility=proof), (0, 4))
            self.assertEqual(reopened.counts(now, responsibility={
                **proof, "verifiedReceiptFrom": "2026-10-21T10:02:00+08:00",
            }), (1, 4))

    def test_read_publication_backfill_only_counts_toward_daily_total(self):
        from app_core.notice_collection_service import NoticeCollectionService
        proof = {"schema_version": 1, "status": "confirmed", "actorNo": "1", "name": "持續值班甲",
                 "role": "隊員", "capturedAt": "2026-10-21T09:00:00+08:00",
                 "handoffSlotAt": "2026-10-21T08:00:00+08:00", "evidenceKey": "a" * 64}
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            browser.recent_rows = [{**notice(1), "isUnread": False, "publishedAt": "2026-10-21T08:30:00+08:00"}]
            service = NoticeCollectionService(Path(directory), browser=browser,
                poster=lambda _payload: self.fail("manual observation must not write to Sheets"))
            service.collect("synthetic", datetime(2026, 10, 21, 9), responsibility=proof)
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9), responsibility=proof)[0], 0)
            following = {**proof, "capturedAt": "2026-10-21T10:00:00+08:00",
                         "handoffSlotAt": "2026-10-21T10:00:00+08:00", "evidenceKey": "b" * 64}
            service.collect("synthetic", datetime(2026, 10, 21, 10), responsibility=following)
            restarted = NoticeCollectionService(Path(directory), browser=browser)
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 9), responsibility=proof)[0], 0)
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 10)), (0, 1))
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 10, 10), responsibility=following)[0], 0)
            browser.recent_rows = [{**notice(2), "isUnread": False, "publishedAt": "2026-10-21T07:00:00+08:00"}]
            restarted.collect("synthetic", datetime(2026, 10, 21, 10), responsibility=following)
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 10, 10), responsibility=following)[0], 0)
            report = restarted.report_parts("reminder-fixture", "success", datetime(2026, 10, 21, 10),
                                            next_check=datetime(2026, 10, 21, 10, 3))[0]
            self.assertNotIn("observed_duty_key", str(report))

    def test_official_adjusted_handoff_can_confirm_recipient_without_guessing_schedule(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility, confirmed_notice_signing_backfill

        data = self._handoff_responsibility_fixture()
        data["today"]["staff"]["4"] = {"name": "臨時值班丙", "role": "小隊長"}
        rows, metadata = [], []
        for name, direction in (("臨時值班丙", "值退"), ("接班乙", "值班")):
            rows.append(["115/10/27 10:00", "新坡分隊", "值班(宿)", name, "隊員", direction,
                         "", "115/10/27 10:01", direction])
            metadata.append({"schema": "entry-log-v1", "primary_name": name, "direction": direction,
                             "category": "值班(宿)", "reason": direction, "record_time_valid": True,
                             "system_written_valid": True, "structure_valid": True, "detail_present": True,
                             "primary_index": 3, "direction_index": 5,
                             "record_at": "2026-10-27T10:00", "system_written_at": "2026-10-27T10:01"})
        official = {"1151027": {"visible_entry_rows": rows, "visible_entry_metadata": metadata}}
        resolve = lambda value, **kw: confirmed_notice_responsibility(data,
            {0: {"group": "todo"}, 1: {"group": "near"}}, set(), datetime(2026, 10, 27, 10, 5),
            live=True, official_comparison_data=value, **kw)
        proof = resolve(official)
        self.assertEqual((proof["status"], proof["actorNo"], proof["handoffSlotAt"]),
                         ("confirmed", "25", "2026-10-27T10:00:00+08:00"))
        login = datetime(2026, 10, 27, 10, 5)
        window = confirmed_notice_signing_backfill(data, official, login, "25", proof)
        self.assertEqual(window["backfillFrom"], "2026-10-27T10:02:00+08:00")
        self.assertEqual(proof["verifiedReceiptFrom"], window["backfillFrom"])
        self.assertEqual(window["capturedAt"], "2026-10-27T10:05:00+08:00")
        self.assertEqual(window["handoffSlotAt"], proof["handoffSlotAt"])
        self.assertIsNone(confirmed_notice_signing_backfill(data, official, login, "4", proof))
        self.assertIsNone(confirmed_notice_signing_backfill(data, official, login, "25", {"status": "unknown"}))
        self.assertIsNone(confirmed_notice_signing_backfill(
            data, official, login.replace(minute=1, second=45), "25", proof))
        self.assertEqual(resolve(official, previous=proof)["evidenceKey"], proof["evidenceKey"])
        self.assertEqual(resolve({"1151027": {"visible_entry_rows": rows[1:],
            "visible_entry_metadata": metadata[1:]}})["status"], "unknown")
        for bad_metadata in ([{**metadata[0], "structure_valid": False}, metadata[1]],
                             [metadata[0], {**metadata[1], "direction": "值退"}]):
            with self.subTest(metadata=bad_metadata):
                self.assertEqual(resolve({"1151027": {"visible_entry_rows": rows,
                    "visible_entry_metadata": bad_metadata}})["status"], "unknown")
        ambiguous = json.loads(json.dumps(official))
        ambiguous["1151027"]["visible_entry_rows"].append([
            "115/10/27 10:00", "新坡分隊", "值班(宿)", "原班甲", "隊員", "值班", "", "115/10/27 10:01", "值班"])
        ambiguous["1151027"]["visible_entry_metadata"].append({**metadata[1], "primary_name": "原班甲"})
        self.assertEqual(resolve(ambiguous)["status"], "unknown")
        self.assertIsNone(confirmed_notice_signing_backfill(data, ambiguous, login, "25", proof))
        malformed = {"1151027": {"visible_entry_rows": rows, "visible_entry_metadata": []}}
        self.assertEqual(confirmed_notice_responsibility(data, {0: {"group": "done"}, 1: {"group": "done"}},
            set(), datetime(2026, 10, 27, 10, 5), live=True, official_comparison_data=malformed)["status"], "unknown")

    def test_responsibility_follows_confirmed_handoff_instead_of_the_clock(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        actions = []
        for hour, outgoing, incoming in ((8, "3", "1"), (10, "1", "2")):
            for kind, target in (("值退", outgoing), ("值班", incoming)):
                actions.append({"kind": "entry_log", "source": "值班交接", "actor": outgoing,
                    "target": target, "time": f"{hour:02d}:00", "fields": {"出或入": kind},
                    "duplicate_key": f"{hour}:{kind}:{target}"})
        data = {"target_date": "1151021", "actions": actions,
                "today": {"staff": {"1": {"name": "持續值班甲", "role": "隊員"},
                                     "2": {"name": "接班乙", "role": "小隊長"}}}}
        now = datetime(2026, 10, 21, 10, 5)
        comparisons = {0: {"group": "done"}, 1: {"group": "done"},
                       2: {"group": "paused"}, 3: {"group": "paused"}}
        resolve = lambda rows, live=True: confirmed_notice_responsibility(data, rows, set(), now, live=live)
        self.assertEqual(resolve(comparisons)["actorNo"], "1")
        self.assertEqual(resolve(comparisons)["status"], "confirmed")
        self.assertEqual(resolve({**comparisons, 2: {"group": "done"}})["status"], "unknown")
        finished = {index: {"group": "done"} for index in range(4)}
        self.assertEqual(resolve(finished)["actorNo"], "2")
        self.assertEqual(resolve(finished)["role"], "小隊長")
        self.assertEqual(resolve(finished, live=False)["status"], "unknown")
        self.assertEqual(confirmed_notice_responsibility(data, finished, {0, 1, 2, 3}, now, live=False)["status"], "unknown")
        self.assertEqual(resolve({**comparisons, 2: {"group": "done", "cancelled": True}})["status"], "unknown")
        self.assertEqual(resolve({**comparisons, 3: {"group": "near"}})["status"], "unknown")

    def test_midnight_and_next_morning_do_not_transfer_responsibility_without_confirmation(self):
        from app_core.notice_collection_service import confirmed_notice_responsibility
        actions = []
        for time, offset, outgoing, incoming in (("22:00", 0, "3", "1"), ("08:00", 1, "1", "2")):
            for kind, target in (("值退", outgoing), ("值班", incoming)):
                actions.append({"kind": "entry_log", "source": "值班交接", "actor": outgoing,
                    "target": target, "time": time, "date_offset": offset, "fields": {"出或入": kind}})
        data = {"target_date": "1151021", "actions": actions, "today": {"staff": {
            "1": {"name": "跨夜續班甲"}, "2": {"name": "早班乙"}}}}
        rows = {0: {"group": "done"}, 1: {"group": "done"}, 2: {"group": "paused"}, 3: {"group": "paused"}}
        self.assertEqual(confirmed_notice_responsibility(data, rows, set(), datetime(2026, 10, 22, 8, 5), live=True)["actorNo"], "1")
        previous = confirmed_notice_responsibility(data, rows, set(), datetime(2026, 10, 22, 7, 59), live=True)
        refreshed = {**data, "target_date": "1151022", "actions": [
            {**action, "date_offset": 0} for action in actions[2:]]}
        paused = {0: {"group": "paused"}, 1: {"group": "paused"}}
        self.assertEqual(confirmed_notice_responsibility(refreshed, paused, set(),
            datetime(2026, 10, 22, 8, 5), live=True, previous=previous)["actorNo"], "1")
        self.assertEqual(confirmed_notice_responsibility(refreshed, paused, set(),
            datetime(2026, 10, 22, 8, 5), live=False, previous=previous)["status"], "unknown")

    def test_daily_total_counts_unique_manual_publications_as_well_as_automatic_receipts(self):
        from app_core.notice_collection_service import NoticeCollectionService
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=FakeBrowser())
            service._state["collected"] = {"same": "2026-10-21T08:00:00+08:00"}
            service._state["manual"] = {key: {"published_date": day} for key, day in
                (("same", "2026-10-21"), ("manual", "2026-10-21"), ("yesterday", "2026-10-20"))}
            self.assertEqual(service.counts(datetime(2026, 10, 21, 10)), (0, 2))

    def test_collection_freezes_recipient_in_the_durable_intent_and_write(self):
        from app_core.notice_collection_service import NoticeCollectionService
        captured = []
        proof = {"schema_version": 1, "status": "confirmed", "actorNo": "1", "name": "持續值班甲",
                 "role": "隊員", "capturedAt": "2026-10-21T10:05:00+08:00",
                 "handoffSlotAt": "2026-10-21T08:00:00+08:00", "evidenceKey": "a" * 64}
        with tempfile.TemporaryDirectory() as directory:
            service = None
            def poster(payload):
                if payload["action"] == "checkExisting":
                    return {"status": "success", "existingKeys": [], "retryKeys": []}
                captured.append(json.loads(service.state_path.read_text("utf-8"))["pending"][0])
                self.assertEqual(payload["records"][0]["responsibility"], proof)
                return write_response(payload, ["1"])
            service = NoticeCollectionService(Path(directory), browser=FakeBrowser([notice(1)]), poster=poster)
            result = service.collect("synthetic", datetime(2026, 10, 21, 10, 5), responsibility=proof)
            self.assertEqual(result.status, "success")
            self.assertEqual(captured[0]["records"][0]["responsibility"], proof)
            replay = service._rehydrate_pending(captured[0], [notice(1)], None)
            self.assertEqual(replay[0]["responsibility"], proof)
            self.assertEqual(replay[0]["receivedAt"], "2026.10.21.1005")

    def test_a_receipt_for_another_signer_cannot_be_settled_by_content_deduplication(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError
        proof = {"schema_version": 1, "status": "confirmed", "actorNo": "1", "name": "持續值班甲",
                 "role": "隊員", "capturedAt": "2026-10-21T10:05:00+08:00",
                 "handoffSlotAt": "2026-10-21T08:00:00+08:00", "evidenceKey": "a" * 64}
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser([notice(1)])
            def poster(payload):
                if payload["action"] == "checkExisting":
                    return {"status": "success", "existingKeys": [], "retryKeys": []}
                result = write_response(payload, ["1"])
                result["result"]["signingResults"][0]["recipient"] = "另一位乙"
                return result
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with self.assertRaises(NoticeCollectionError):
                service.collect("synthetic", datetime(2026, 10, 21, 10, 5), responsibility=proof)
            self.assertEqual(len(service._state["pending"]), 1)
            self.assertFalse(any(event.startswith("mark:") for event in browser.events))

    def test_malformed_signing_receipt_cannot_be_hidden_by_a_later_existing_content_match(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError
        checks = []
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser([notice(1)])
            def poster(payload):
                if payload["action"] == "checkExisting":
                    checks.append(1)
                    return {"status": "success", "existingKeys": [] if len(checks) == 1 else ["1"], "retryKeys": []}
                if payload["action"] == "getWriteResult":
                    return {"status": "success", "found": False, "requestId": payload["requestId"]}
                response = write_response(payload, ["1"])
                response["result"]["signingResults"] = "invalid receipt"
                return response
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with self.assertRaises(NoticeCollectionError):
                service.collect("synthetic", datetime(2026, 10, 21, 10, 5))
            self.assertEqual(len(service._state["pending"]), 1)
            self.assertFalse(any(event.startswith("mark:") for event in browser.events))

    def test_already_read_notice_is_reported_by_publication_day_without_an_automatic_write(self):
        from app_core.notice_collection_service import NoticeCollectionService

        now = datetime(2026, 10, 25, 8, 45)
        browser = FakeBrowser()
        browser.recent_rows = [{**notice("7427992", "115-10-24"), "isUnread": False,
            "publishedAt": "2026-10-24T22:30:00+08:00"}]
        poster = Mock(side_effect=AssertionError("Manual observations must not write or mark a notice"))
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            result = service.collect("synthetic", now)
            report = service.report_parts("manual-audit", "success", now,
                next_check=now + timedelta(minutes=3), result=result)[0]
            manual = report["manual_records"][0]
            self.assertEqual(manual["published_at"], "2026-10-24T22:30:00+08:00")
            self.assertEqual(manual["published_date"], "2026-10-24")
            self.assertEqual(manual["read_state"], "confirmed")
            self.assertEqual((report["unread_count"], report["new_count"]), (0, 0))
            self.assertEqual(report["records"], [])
            self.assertEqual(report["scan_scope"], "publication_window")
            self.assertEqual(service.counts(now), (0, 0))
            poster.assert_not_called()
            self.assertEqual(browser.events, ["scan"])
            restored = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            repeated = restored.collect("synthetic", now + timedelta(minutes=3))
            again = restored.report_parts("again", "success", now + timedelta(minutes=3),
                next_check=now + timedelta(minutes=6), result=repeated)[0]
            self.assertEqual(again["manual_records"], report["manual_records"])

    def test_failed_publication_scan_cannot_report_a_complete_success(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        browser = FakeBrowser()
        browser.scan_recent = Mock(side_effect=NoticeCollectionError("safe failure", code="list_wait_timeout"))
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser)
            with self.assertRaises(NoticeCollectionError):
                service.collect("synthetic", datetime(2026, 10, 25, 9))
            self.assertEqual(service.last_result.status, "failed")
            self.assertEqual(service.last_result.error_stage, "scan")

    def test_manual_history_spanning_multiple_parts_keeps_every_notice_without_automatic_counts(self):
        from app_core.notice_collection_service import NoticeCollectionService
        now = datetime(2026, 10, 25, 9)
        browser = FakeBrowser()
        browser.recent_rows = [{**notice(str(index), "115-10-24"), "isUnread": False,
            "publishedAt": "2026-10-24T22:30:00+08:00"} for index in range(201)]
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser)
            result = service.collect("synthetic", now)
            parts = service.report_parts("multipart", "success", now, next_check=now + timedelta(minutes=3), result=result)
            self.assertEqual([len(part["manual_records"]) for part in parts], [200, 1])
            self.assertEqual([part["part_count"] for part in parts], [2, 2])
            self.assertTrue(all(part["new_count"] == 0 and not part["records"] for part in parts))

    def test_failure_report_exports_only_allowlisted_error_code(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService

        now = datetime(2026, 10, 24, 12)
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            browser.scan_unread = Mock(side_effect=NoticeCollectionError(
                "private https://private.invalid/path synthetic-password", code="account_mismatch"))
            service = NoticeCollectionService(Path(directory), browser=browser)
            with self.assertRaises(NoticeCollectionError):
                service.collect("synthetic-password", now)
            self.assertEqual(service.last_result.error_code, "account_mismatch")
            report = service.report_parts("synthetic-run", "failed", now,
                next_check=now + timedelta(minutes=3), result=service.last_result)[0]
            self.assertEqual(report["error_code"], "account_mismatch")
            self.assertIsNone(report["unread_count"])
            self.assertNotIn("private", json.dumps(report))
            self.assertNotIn("synthetic-password", json.dumps(report))

    def test_unknown_or_malicious_error_code_never_reaches_result_or_report(self):
        from app_core.notice_collection_service import NoticeCollectionError, NoticeCollectionService

        now = datetime(2026, 10, 24, 12)
        for code in ("unknown", "account_mismatch https://private.invalid/?token=synthetic-password", None, [], {"secret": "value"}):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(NoticeCollectionError("private underlying exception", code=code).code, "")
                error = NoticeCollectionError("private underlying exception")
                error.code = code
                browser = FakeBrowser()
                browser.scan_unread = Mock(side_effect=error)
                service = NoticeCollectionService(Path(directory), browser=browser)
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", now)
                self.assertEqual(service.last_result.error_code, "")
                service.last_result.error_code = code  # The export boundary validates again.
                report = service.report_parts("synthetic-run", "failed", now,
                    next_check=now + timedelta(minutes=3), result=service.last_result)[0]
                self.assertNotIn("error_code", report)
                self.assertNotIn("private", json.dumps(report))
                self.assertNotIn("synthetic-password", json.dumps(report))

    def test_success_nonfailure_and_legacy_reports_keep_the_original_payload_shape(self):
        from app_core.notice_collection_service import NoticeCollectionResult, NoticeCollectionService

        now = datetime(2026, 10, 24, 12)
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=FakeBrowser())
            result = NoticeCollectionResult(now)
            expected_keys = {"schema_version", "run_id", "part_count", "state", "started_at", "completed_at",
                "reported_at", "next_check_at", "calendar_day", "shift_start", "shift_end", "unread_count",
                "new_count", "marked_read_count", "pending_write_count", "pending_read_count", "error_stage",
                "message", "part_index", "records", "new_keys"}
            for state in ("success", "running", "waiting", "missing_credentials", "failed", "partial", "uncertain"):
                with self.subTest(state=state):
                    for code in ("", "account_mismatch"):
                        result.error_code = code
                        report = service.report_parts("synthetic-run", state, now,
                            next_check=now + timedelta(minutes=3), result=result)[0]
                        added = {"error_code"} if code and state in {"failed", "partial", "uncertain"} else set()
                        self.assertEqual(set(report), expected_keys | added)

    def test_report_bootstraps_legacy_counts_without_inventing_subject_or_read_confirmation(self):
        from app_core.notice_collection_service import NoticeCollectionService
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "runtime_outputs/notice_collection/state.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"schema_version": 1, "collected": {
                "1": "2026-10-21T09:00:00+08:00"}, "pending": []}), encoding="utf-8")
            service = NoticeCollectionService(root, browser=FakeBrowser())
            now = datetime(2026, 10, 21, 10, tzinfo=timezone(timedelta(hours=8)))
            parts = service.report_parts("067f3bf8-c404-4431-8607-1f78d2187d80", "running", now,
                                         started_at=now, next_check=now + timedelta(minutes=3))
            self.assertEqual(parts[0]["records"], [{"key": hashlib.sha256(b"1").hexdigest(),
                "subject": "", "received_at": "2026-10-21T09:00:00+08:00", "read_state": "unknown"}])
            self.assertIsNone(parts[0]["unread_count"])
            self.assertEqual(parts[0]["calendar_day"], "2026-10-21")

    def test_report_retains_subject_and_separates_write_confirmation_from_failed_read_marker(self):
        from app_core.notice_collection_service import NoticeCollectionService
        browser = FakeBrowser([notice(1), notice(2)])
        browser.mark_read = lambda _rows, cancel=None: []
        def poster(payload):
            return ({"status": "success", "existingKeys": ["2"]} if payload["action"] == "checkExisting"
                    else write_response(payload, ["1"]))
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            started = datetime(2026, 10, 21, 23, 59)
            result = service.collect("fixture-private-password", started)
            parts = service.report_parts("067f3bf8-c404-4431-8607-1f78d2187d80", result.status,
                started, started_at=started, next_check=started + timedelta(minutes=1), result=result)
            self.assertEqual(parts[0]["state"], "partial")
            self.assertEqual((parts[0]["new_count"], parts[0]["marked_read_count"], parts[0]["pending_read_count"]), (1, 0, 2))
            self.assertEqual(parts[0]["records"][0]["subject"], "測試主旨")
            self.assertEqual(parts[0]["records"][0]["read_state"], "pending")
            self.assertEqual(parts[0]["error_stage"], "mark_read")
            saved = service.state_path.read_text(encoding="utf-8")
            self.assertNotIn("fixture-private-password", saved + str(parts))
            self.assertNotIn("有效通報內文", saved + str(parts))
            self.assertEqual(len(parts[0]["records"]), 1)  # Cloud duplicates are not this PC's new receipts.

    def test_reporting_chunks_all_records_and_preserves_confirmed_writes_after_later_failure(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError
        calls = [0]
        def poster(payload):
            if payload["action"] == "checkExisting":
                calls[0] += 1
                if calls[0] == 2:
                    raise TimeoutError("fixture should never be exported")
                return {"status": "success", "existingKeys": []}
            return write_response(payload, [row["key"] for row in payload["records"]])
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=FakeBrowser([notice(i) for i in range(201)]), poster=poster)
            now = datetime(2026, 10, 21, 23, 59)
            with self.assertRaises(NoticeCollectionError):
                service.collect("fixture-private-password", now)
            result = service.last_result
            self.assertEqual((result.status, len(result.written_keys)), ("partial", 200))
            report = service.report_parts("067f3bf8-c404-4431-8607-1f78d2187d80", result.status,
                now + timedelta(minutes=2), started_at=now, next_check=now + timedelta(minutes=31), result=result)[0]
            self.assertEqual((report["calendar_day"], report["new_count"]), ("2026-10-22", 200))
            self.assertEqual(len(report["records"]), 200)  # Previous-date receipts still appear in this result.
            self.assertTrue(all(row["received_at"].startswith("2026-10-21T23:59") for row in report["records"]))
            self.assertEqual(report["pending_read_count"], 200)
            self.assertNotIn("fixture should never be exported", str(report))
            self.assertEqual(service.counts(datetime(2026, 10, 22, 0, 1)), (0, 0))

    def test_bootstrap_splits_more_than_two_hundred_records_without_truncation(self):
        from app_core.notice_collection_service import NoticeCollectionService
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=FakeBrowser())
            service._state["collected"] = {str(i): "2026-10-21T09:00:00+08:00" for i in range(401)}
            now = datetime(2026, 10, 21, 10)
            parts = service.report_parts("067f3bf8-c404-4431-8607-1f78d2187d80", "running", now,
                started_at=now, next_check=now + timedelta(minutes=3))
            self.assertEqual([len(part["records"]) for part in parts], [200, 200, 1])
            self.assertEqual([part["part_index"] for part in parts], [0, 1, 2])
            self.assertTrue(all(part["part_count"] == 3 for part in parts))
            self.assertEqual(len({row["key"] for part in parts for row in part["records"]}), 401)

    def test_no_unread_finishes_without_content_or_apps_script(self):
        from app_core.notice_collection_service import NoticeCollectionService

        browser = FakeBrowser()
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser,
                                              poster=lambda payload: self.fail("不應呼叫 Apps Script"))
            result = service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertEqual(browser.events, ["scan"])
            self.assertEqual(result.unread_count, 0)
            self.assertEqual(result.written_keys, [])
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9)), (0, 0))

    def test_compare_precedes_content_and_only_confirmed_records_are_marked(self):
        from app_core.notice_collection_service import NoticeCollectionService

        browser = FakeBrowser([notice(1), notice(2), notice(3)])

        def poster(payload):
            browser.events.append("post:" + payload["action"])
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": ["2"], "retryKeys": []}
            return write_response(payload, ["1"], errors=1)

        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            result = service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertEqual(browser.events, ["scan", "post:checkExisting", "read:1", "read:3",
                                              "post:writeRecords", "mark:1,2"])
            self.assertEqual(result.written_keys, ["1"])
            self.assertEqual(result.marked_read_count, 2)
            self.assertGreaterEqual(result.error_count, 1)
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9)), (0, 1))
            saved = (Path(directory) / "runtime_outputs/notice_collection/state.json").read_text(encoding="utf-8")
            self.assertNotIn("synthetic-password", saved)
            self.assertNotIn("有效通報內文", saved)

    def test_midnight_resets_daily_count_while_the_same_shift_continues(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeShift, TAIPEI

        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser([notice(1)])
            service = NoticeCollectionService(Path(directory), browser=browser,
                poster=lambda p: {"status": "success", "existingKeys": [], "retryKeys": []}
                if p["action"] == "checkExisting" else write_response(p, [r["key"] for r in p["records"]]))
            shift = NoticeShift("night", "22-翌日02", datetime(2026, 10, 21, 22, tzinfo=TAIPEI),
                                datetime(2026, 10, 22, 2, tzinfo=TAIPEI))
            service.collect("synthetic-password", datetime(2026, 10, 21, 23, 59))
            browser.rows = [notice(2)]
            service.collect("synthetic-password", datetime(2026, 10, 22, 0, 1))
            self.assertEqual(service.counts(datetime(2026, 10, 22, 1), shift), (2, 1))
            restarted = NoticeCollectionService(Path(directory), browser=browser)
            self.assertEqual(restarted.counts(datetime(2026, 10, 22, 1), shift), (2, 1))

    def test_failed_read_marker_does_not_erase_or_duplicate_successful_counts(self):
        from app_core.notice_collection_service import NoticeCollectionService

        browser = FakeBrowser([notice(1)])
        calls = []

        def poster(payload):
            calls.append(payload["action"])
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": ["1"] if len(calls) > 2 else [], "retryKeys": []}
            return write_response(payload, ["1"])

        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with patch.object(browser, "mark_read", side_effect=RuntimeError("synthetic failure")):
                result = service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertEqual(result.error_count, 1)
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9)), (0, 1))
            service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
            self.assertEqual(calls.count("writeRecords"), 1)
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9, 3)), (0, 1))

    def test_cancelled_operation_never_begins_a_write_or_read_marker(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        browser = FakeBrowser([notice(1)])
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser,
                                              poster=lambda p: self.fail("取消後不得寫入"))
            with self.assertRaises(NoticeCollectionError):
                service.collect("synthetic-password", datetime(2026, 10, 21, 9), cancel=lambda: True)
            self.assertEqual(browser.events, [])

    def test_uncertain_write_is_resolved_by_receipt_after_restart_without_resend(self):
        from app_core.notice_collection_service import NoticeCollectionService

        requests = []
        request_id = ""

        def unavailable(payload):
            nonlocal request_id
            requests.append(payload)
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": [], "retryKeys": []}
            if payload["action"] == "writeRecords":
                request_id = payload["requestId"]
            if payload["action"] == "getWriteResult":
                return {"status": "success", "found": False, "requestId": payload["requestId"]}
            raise TimeoutError("synthetic timeout")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = NoticeCollectionService(root, browser=FakeBrowser([notice(1)]), poster=unavailable)
            first.collect("synthetic-password", datetime(2026, 10, 21, 23, 59))

            def recovered(payload):
                requests.append(payload)
                if payload["action"] == "getWriteResult":
                    self.assertEqual(payload["requestId"], request_id)
                    return {"status": "success", "found": True, "requestId": request_id,
                            "result": {"writtenKeys": ["1"], "handledKeys": ["1"]}}
                self.assertEqual(payload["action"], "checkExisting")
                return {"status": "success", "existingKeys": ["1"], "retryKeys": []}

            browser = FakeBrowser([notice(1)])
            second = NoticeCollectionService(root, browser=browser, poster=recovered)
            result = second.collect("synthetic-password", datetime(2026, 10, 22, 0, 1))
            self.assertEqual(second.counts(datetime(2026, 10, 21, 23, 59)), (0, 1))
            self.assertEqual(second.counts(datetime(2026, 10, 22, 0, 1)), (0, 0))
            self.assertEqual(result.marked_read_count, 1)
            self.assertNotIn("read:1", browser.events)

    def test_unreached_write_recovers_after_restart_with_original_request_and_time(self):
        from app_core.notice_collection_service import NoticeCollectionService

        original_writes = []

        def unavailable(payload):
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": [], "retryKeys": []}
            if payload["action"] == "getWriteResult":
                return {"status": "success", "found": False, "requestId": payload["requestId"]}
            original_writes.append(payload)
            raise TimeoutError("synthetic request never reached the server")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = NoticeCollectionService(root, browser=FakeBrowser([notice(1)]), poster=unavailable)
            first.collect("synthetic-password", datetime(2026, 10, 21, 23, 59))
            self.assertEqual(len(original_writes), 2)
            replayed = []

            def recovered(payload):
                if payload["action"] == "getWriteResult":
                    return {"status": "success", "found": False, "requestId": payload["requestId"]}
                if payload["action"] == "checkExisting":
                    return {"status": "success", "existingKeys": [], "retryKeys": []}
                replayed.append(payload)
                return write_response(payload, ["1"])

            browser = FakeBrowser([notice(1)])
            restarted = NoticeCollectionService(root, browser=browser, poster=recovered)
            result = restarted.collect("synthetic-password", datetime(2026, 10, 22, 0, 3))
            self.assertEqual(replayed, [original_writes[0]])
            self.assertEqual((result.status, result.written_keys, result.marked_read_count), ("partial", ["1"], 1))
            self.assertEqual(result.error_code, "recipient_unconfirmed")
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 23, 59)), (0, 1))
            self.assertEqual(restarted.counts(datetime(2026, 10, 22, 0, 3)), (0, 0))
            state = json.loads(restarted.state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["pending"], [])
            self.assertNotIn("有效通報內文", json.dumps(state, ensure_ascii=False))

    def test_unknown_receipt_is_not_resent_or_marked_after_restart(self):
        from app_core.notice_collection_service import NoticeCollectionService

        def initial(payload):
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": [], "retryKeys": []}
            if payload["action"] == "getWriteResult":
                return {"status": "success", "found": False, "requestId": payload["requestId"]}
            raise TimeoutError("synthetic timeout")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = NoticeCollectionService(root, browser=FakeBrowser([notice(1)]), poster=initial)
            service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            browser = FakeBrowser([notice(1)])

            def unresolved(payload):
                self.assertNotEqual(payload["action"], "writeRecords")
                if payload["action"] == "getWriteResult":
                    raise TimeoutError("synthetic receipt lookup unavailable")
                return initial(payload)

            restarted = NoticeCollectionService(root, browser=browser, poster=unresolved)
            result = restarted.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
            self.assertEqual(result.status, "uncertain")
            self.assertEqual(browser.events, ["scan"])
            self.assertEqual(restarted.counts(datetime(2026, 10, 21, 9, 3)), (0, 0))

    def test_mismatched_request_id_never_counts_or_marks_the_attempted_record(self):
        from app_core.notice_collection_service import NoticeCollectionService

        def poster(payload):
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": [], "retryKeys": []}
            response = write_response({"requestId": "wrong-request-id"}, ["1"])
            return response

        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser([notice(1)])
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            result = service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertNotEqual(result.status, "success")
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9)), (0, 0))
            self.assertFalse(any(e.startswith("mark:") for e in browser.events))

    def test_ledger_failure_before_post_prevents_official_write(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        calls = []
        def poster(payload):
            calls.append(payload["action"])
            return {"status": "success", "existingKeys": [], "retryKeys": []}

        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser([notice(1)])
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with patch.object(Path, "replace", side_effect=PermissionError("synthetic failure")):
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertEqual(calls, ["checkExisting"])
            self.assertFalse(any(e.startswith("mark:") for e in browser.events))

    def test_ledger_failure_after_official_write_keeps_intent_and_never_marks(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        browser = FakeBrowser([notice(1)])
        calls = []
        def poster(payload):
            calls.append(payload["action"])
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": [], "retryKeys": []}
            return write_response(payload, ["1"])
        original_replace = Path.replace
        replace_count = 0
        def replace(source, destination):
            nonlocal replace_count
            replace_count += 1
            if replace_count == 2:
                raise PermissionError("synthetic final ledger failure")
            return original_replace(source, destination)

        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with patch.object(Path, "replace", replace):
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertEqual(calls.count("writeRecords"), 1)
            self.assertFalse(any(e.startswith("mark:") for e in browser.events))
            state = json.loads(service.state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(state["pending"]), 1)
            self.assertEqual(state["collected"], {})

    def test_receipt_for_a_notice_already_read_does_not_report_a_marker_failure(self):
        from app_core.notice_collection_service import NoticeCollectionService

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "runtime_outputs/notice_collection/state.json"
            state_path.parent.mkdir(parents=True)
            state_path.write_text(json.dumps({"schema_version": 1, "collected": {}, "pending": [
                {"request_id": "notice-pending-1", "received_at": "2026-10-21T09:00:00+08:00", "records": [notice(1)]}
            ]}), encoding="utf-8")
            browser = FakeBrowser()
            service = NoticeCollectionService(root, browser=browser, poster=lambda payload: {
                "status": "success", "found": True, "requestId": "notice-pending-1",
                "result": {"writtenKeys": ["1"], "handledKeys": ["1"]}})
            result = service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
            self.assertEqual(result.status, "partial")
            self.assertEqual(result.error_code, "recipient_unconfirmed")
            self.assertEqual(result.error_count, 0)
            self.assertEqual(result.marked_read_count, 0)
            self.assertEqual(browser.events, ["scan"])
            parts = service.report_parts("067f3bf8-c404-4431-8607-1f78d2187d80", result.status,
                datetime(2026, 10, 21, 9, 3), next_check=datetime(2026, 10, 21, 9, 6), result=result)
            self.assertEqual(parts[0]["records"][0]["read_state"], "confirmed")
            self.assertEqual(parts[0]["pending_read_count"], 0)
            restarted = NoticeCollectionService(root, browser=FakeBrowser())
            self.assertEqual(restarted._state["confirmed"]["1"]["read_state"], "confirmed")

    def test_requests_are_chunked_to_existing_two_hundred_record_limit(self):
        from app_core.notice_collection_service import NoticeCollectionService

        sizes = []
        def poster(payload):
            sizes.append(len(payload["records"]))
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": [], "retryKeys": []}
            return write_response(payload, [r["key"] for r in payload["records"]])

        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=FakeBrowser([notice(i) for i in range(201)]),
                                              poster=poster)
            result = service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertEqual(sizes, [200, 200, 1, 1])
            self.assertEqual(len(result.written_keys), 201)
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9)), (0, 201))

    def test_unavailable_content_is_not_written_or_marked(self):
        from app_core.notice_collection_service import NoticeCollectionService

        browser = FakeBrowser([notice(1)])
        calls = []
        def poster(payload):
            calls.append(payload["action"])
            return {"status": "success", "existingKeys": [], "retryKeys": ["1"]}
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with patch.object(browser, "read_content", return_value="權限限制"):
                result = service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertEqual(calls, ["checkExisting"])
            self.assertEqual(result.error_count, 1)
            self.assertEqual(result.marked_read_count, 0)

    def test_image_only_payload_is_written_before_marking_and_not_saved_locally(self):
        from app_core.notice_collection_service import NoticeCollectionService
        browser = FakeBrowser([notice(1)])
        image = {"data": "synthetic-image-bytes", "mimeType": "image/png", "sha256": "a" * 64,
                 "width": 900, "height": 640}
        posted = []
        def poster(payload):
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": [], "retryKeys": [], "imageProtocol": 1}
            posted.append(payload)
            self.assertNotIn("mark:1", browser.events)
            return write_response(payload, ["1"])
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with patch.object(browser, "read_content", return_value={
                    "content": "【圖片內文：1 張】", "images": [image]}):
                result = service.collect("synthetic", datetime(2026, 11, 19, 15))
            self.assertEqual(result.marked_read_count, 1)
            self.assertEqual(posted[0]["records"][0]["images"], [image])
            for path in Path(directory).rglob("*.json"):
                self.assertNotIn(image["data"], path.read_text(encoding="utf-8"))

    def test_image_notice_waits_for_cloud_capability_without_writing_or_marking(self):
        from app_core.notice_collection_service import NoticeCollectionService
        browser = FakeBrowser([notice(1)])
        posted = []
        def poster(payload):
            posted.append(payload["action"])
            return {"status": "success", "existingKeys": [], "retryKeys": []}
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            with patch.object(browser, "read_content", return_value={
                    "content": "【圖片內文：1 張】", "images": [{"data": "fixture"}]}):
                result = service.collect("synthetic", datetime(2026, 11, 19, 15))
            self.assertEqual(posted, ["checkExisting"])
            self.assertEqual(result.marked_read_count, 0)
            self.assertEqual(result.error_count, 1)

    def test_daily_count_does_not_reset_at_fire_day_eight_am(self):
        from app_core.notice_collection_service import NoticeCollectionService

        browser = FakeBrowser([notice(1)])
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=lambda p:
                {"status": "success", "existingKeys": [], "retryKeys": []} if p["action"] == "checkExisting"
                else write_response(p, [r["key"] for r in p["records"]]))
            service.collect("synthetic-password", datetime(2026, 10, 21, 7, 59))
            browser.rows = [notice(2)]
            service.collect("synthetic-password", datetime(2026, 10, 21, 8))
            self.assertEqual(service.counts(datetime(2026, 10, 21, 8)), (0, 2))

    def test_corrupt_ledger_counts_report_unavailable_instead_of_zero(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        cases = ["{", json.dumps({"schema_version": 1, "collected": {"1": "invalid-time"}, "pending": []})]
        for content in cases:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state_path = root / "runtime_outputs/notice_collection/state.json"
                state_path.parent.mkdir(parents=True)
                state_path.write_text(content, encoding="utf-8")
                browser = FakeBrowser()
                service = NoticeCollectionService(root, browser=browser,
                                                  poster=lambda payload: self.fail("紀錄毀損不得送出"))
                with self.assertRaises(NoticeCollectionError):
                    service.counts(datetime(2026, 10, 21, 9))
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 21, 9))
                self.assertEqual(browser.events, [])
                self.assertEqual(state_path.read_text(encoding="utf-8"), content)

    def test_repaired_existing_notices_are_marked_but_only_new_notices_are_counted(self):
        from app_core.notice_collection_service import NoticeCollectionService

        browser = FakeBrowser([notice(1), notice(2), notice(3)])
        def poster(payload):
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": ["3"], "retryKeys": ["2"]}
            return write_response(payload, ["1", "2"])
        with tempfile.TemporaryDirectory() as directory:
            service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
            result = service.collect("synthetic-password", datetime(2026, 10, 21, 9))
            self.assertEqual(result.written_keys, ["1"])
            self.assertEqual(result.marked_read_count, 3)
            self.assertEqual(result.error_count, 0)
            self.assertEqual(browser.events, ["scan", "read:1", "read:2", "mark:1,2,3"])
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9)), (0, 1))

    def test_repaired_notice_classification_survives_uncertain_write_and_restart(self):
        from app_core.notice_collection_service import NoticeCollectionService

        request_id = ""
        def unavailable(payload):
            nonlocal request_id
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": [], "retryKeys": ["2"]}
            if payload["action"] == "getWriteResult":
                return {"status": "success", "found": False, "requestId": payload["requestId"]}
            request_id = payload["requestId"]
            raise TimeoutError("synthetic timeout")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = NoticeCollectionService(root, browser=FakeBrowser([notice(1), notice(2)]), poster=unavailable)
            first.collect("synthetic-password", datetime(2026, 10, 21, 9))
            persisted = json.loads(first.state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["pending"][0]["repair_keys"], ["2"])
            def recovered(payload):
                if payload["action"] == "getWriteResult":
                    return {"status": "success", "found": True, "requestId": request_id,
                            "result": {"writtenKeys": ["1", "2"], "handledKeys": ["1", "2"]}}
                self.assertEqual(payload["action"], "checkExisting")
                return {"status": "success", "existingKeys": ["1", "2"], "retryKeys": []}
            browser = FakeBrowser([notice(1), notice(2)])
            second = NoticeCollectionService(root, browser=browser, poster=recovered)
            result = second.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
            self.assertEqual(result.written_keys, ["1"])
            self.assertEqual(result.marked_read_count, 2)
            self.assertEqual(browser.events, ["scan", "mark:1,2"])
            self.assertEqual(second.counts(datetime(2026, 10, 21, 9, 3)), (0, 1))

    def test_invalid_retry_keys_stop_before_content_or_official_changes(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        cases = [([], "1"), ([], ["999"]), (["1"], ["1"])]
        for existing, retry in cases:
            with self.subTest(existing=existing, retry=retry), tempfile.TemporaryDirectory() as directory:
                browser = FakeBrowser([notice(1)])
                calls = []
                def poster(payload):
                    calls.append(payload["action"])
                    return {"status": "success", "existingKeys": existing, "retryKeys": retry}
                service = NoticeCollectionService(Path(directory), browser=browser, poster=poster)
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 21, 9))
                self.assertEqual(calls, ["checkExisting"])
                self.assertEqual(browser.events, ["scan"])
                self.assertFalse(service.state_path.exists())

    def test_invalid_pending_repair_keys_do_not_guess_new_counts(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        for repair_keys in ("1", ["999"], [1]):
            with self.subTest(repair_keys=repair_keys), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state_path = root / "runtime_outputs/notice_collection/state.json"
                state_path.parent.mkdir(parents=True)
                content = json.dumps({"schema_version": 1, "collected": {}, "pending": [
                    {"request_id": "notice-pending-1", "received_at": "2026-10-21T09:00:00+08:00",
                     "records": [notice(1)], "repair_keys": repair_keys}]})
                state_path.write_text(content, encoding="utf-8")
                browser = FakeBrowser()
                service = NoticeCollectionService(root, browser=browser,
                    poster=lambda payload: self.fail("分類毀損不得送出"))
                with self.assertRaises(NoticeCollectionError):
                    service.counts(datetime(2026, 10, 21, 9))
                with self.assertRaises(NoticeCollectionError):
                    service.collect("synthetic-password", datetime(2026, 10, 21, 9))
                self.assertEqual(browser.events, [])
                self.assertEqual(state_path.read_text(encoding="utf-8"), content)


class PendingNoticeRecoveryTests(unittest.TestCase):
    def test_restart_and_next_day_retry_keep_the_original_responsible_person(self):
        from app_core.notice_collection_service import NoticeCollectionService
        service, browser, requests, _intent = self.pending_service(written=["1"])
        original = {"schema_version": 1, "status": "confirmed", "actorNo": "1", "name": "原續班甲", "role": "隊員",
            "capturedAt": "2026-10-21T23:59:00+08:00", "handoffSlotAt": "2026-10-21T22:00:00+08:00", "evidenceKey": "a" * 64}
        service._state["pending"][0]["received_at"] = original["capturedAt"]
        service._state["pending"][0]["records"][0]["responsibility"] = original
        service._persist(service._state)
        restarted = NoticeCollectionService(service.package_root, browser=browser, poster=service._poster)
        replacement = {**original, "actorNo": "2", "name": "新接班乙", "capturedAt": "2026-10-22T00:03:00+08:00"}
        result = restarted.collect("synthetic", datetime(2026, 10, 22, 0, 3), responsibility=replacement)
        write = next(item for item in requests if item["action"] == "writeRecords")
        self.assertEqual(write["records"][0]["responsibility"], original)
        self.assertEqual(write["records"][0]["receivedAt"], "2026.10.21.2359")
        self.assertEqual(restarted._state["confirmed"]["1"]["signed_by"], "原續班甲")
        self.assertEqual(result.status, "success")

    def pending_service(self, *, records=None, rows=None, existing=(), repairs=(), receipt=None,
                        fail_action="", written=(), handled=None, repair_keys=()):
        from app_core.notice_collection_service import NoticeCollectionService

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        records = [notice(1)] if records is None else records
        browser = FakeBrowser(records if rows is None else rows)
        intent = {"request_id": "notice-recovery-fixture", "received_at": "2026-10-21T09:00:00+08:00",
                  "records": [NoticeCollectionService._metadata(row) for row in records],
                  "repair_keys": list(repair_keys)}
        state_path = root / "runtime_outputs" / "notice_collection" / "state.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(json.dumps({"schema_version": 1, "collected": {}, "pending": [intent]}),
                              encoding="utf-8")
        requests = []

        def poster(payload):
            requests.append(payload)
            if payload["action"] == fail_action:
                raise TimeoutError("synthetic service unavailable")
            if payload["action"] == "getWriteResult":
                return (receipt if receipt is not None else
                        {"status": "success", "found": False, "requestId": payload["requestId"]})
            if payload["action"] == "checkExisting":
                return {"status": "success", "existingKeys": list(existing), "retryKeys": list(repairs)}
            return write_response(payload, written, handled=handled)

        service = NoticeCollectionService(root, browser=browser, poster=poster)
        return service, browser, requests, intent

    def test_expired_receipt_with_complete_durable_rows_settles_without_guessing_counts(self):
        service, browser, requests, _intent = self.pending_service(existing=["1"])
        result = service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
        self.assertEqual((result.status, result.written_keys, result.marked_read_count), ("success", [], 1))
        self.assertEqual(service.counts(datetime(2026, 10, 21, 9, 3)), (0, 0))
        self.assertEqual(json.loads(service.state_path.read_text(encoding="utf-8"))["pending"], [])
        self.assertEqual([payload["action"] for payload in requests], ["getWriteResult", "checkExisting"])
        self.assertNotIn("read:1", browser.events)

    def test_unknown_or_mismatched_receipts_never_authorize_replay(self):
        for receipt in ({}, {"status": "success", "found": "false", "requestId": "notice-recovery-fixture"},
                        {"status": "success", "found": False, "requestId": "another-request"},
                        {"status": "success", "found": True, "requestId": "notice-recovery-fixture", "result": {}}):
            with self.subTest(receipt=receipt):
                service, browser, requests, _intent = self.pending_service(receipt=receipt)
                result = service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
                self.assertEqual(result.status, "uncertain")
                self.assertEqual(browser.events, ["scan"])
                self.assertNotIn("writeRecords", [payload["action"] for payload in requests])

    def test_unavailable_remote_checks_do_not_read_content_or_replay(self):
        for action in ("getWriteResult", "checkExisting"):
            with self.subTest(action=action):
                service, browser, requests, _intent = self.pending_service(fail_action=action)
                result = service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
                self.assertEqual(result.status, "uncertain")
                self.assertEqual(browser.events, ["scan"])
                self.assertNotIn("writeRecords", [payload["action"] for payload in requests])

    def test_missing_or_changed_original_notices_never_replay(self):
        cases = [[], [notice(1)], [notice(1), {**notice(2), "subject": "主旨已變更"}],
                 [notice(1), {**notice(2), "date": "115-10-22"}],
                 [notice(1), {**notice(2), "sender": "不同發布者"}],
                 [notice(1), {**notice(2), "noticeId": "3"}]]
        for rows in cases:
            with self.subTest(rows=rows):
                service, browser, requests, _intent = self.pending_service(records=[notice(1), notice(2)], rows=rows)
                result = service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
                self.assertEqual(result.status, "uncertain")
                self.assertEqual(browser.events, ["scan"])
                self.assertNotIn("writeRecords", [payload["action"] for payload in requests])

    def test_all_original_content_must_be_read_before_replay(self):
        service, browser, requests, _intent = self.pending_service(records=[notice(1), notice(2)])
        with patch.object(browser, "read_content", side_effect=["第一則有效內文", "權限限制"]):
            result = service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
        self.assertEqual((result.status, result.written_keys, result.marked_read_count), ("uncertain", [], 0))
        self.assertNotIn("writeRecords", [payload["action"] for payload in requests])

    def test_replay_counts_only_new_rows_and_retains_original_repair_classification(self):
        service, browser, requests, intent = self.pending_service(
            records=[notice(1), notice(2), notice(3)], existing=["2"], repairs=["3"],
            written=["1", "3"], handled=["1", "2", "3"], repair_keys=["3"])
        result = service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
        replayed = [payload for payload in requests if payload["action"] == "writeRecords"]
        self.assertEqual(len(replayed), 1)
        self.assertEqual(replayed[0]["requestId"], intent["request_id"])
        self.assertEqual([row["key"] for row in replayed[0]["records"]], ["1", "2", "3"])
        self.assertEqual((result.status, result.written_keys, result.marked_read_count), ("partial", ["1"], 3))
        self.assertEqual(result.error_code, "recipient_unconfirmed")
        self.assertEqual(service.counts(datetime(2026, 10, 21, 9, 3)), (0, 1))

    def test_local_settlement_failure_stops_before_marking_read(self):
        from app_core.notice_collection_service import NoticeCollectionError

        service, browser, requests, _intent = self.pending_service(existing=["1"])
        with patch.object(Path, "replace", side_effect=PermissionError("synthetic ledger failure")), \
                self.assertRaises(NoticeCollectionError):
            service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3))
        self.assertEqual(browser.events, ["scan"])
        self.assertNotIn("writeRecords", [payload["action"] for payload in requests])

    def test_cancel_after_refetch_stops_before_replay(self):
        from app_core.notice_collection_service import NoticeCollectionError

        service, browser, requests, _intent = self.pending_service()
        cancelled = False

        def content(_record, cancel=None):
            nonlocal cancelled
            cancelled = True
            return "有效內文"

        with patch.object(browser, "read_content", side_effect=content), self.assertRaises(NoticeCollectionError):
            service.collect("synthetic-password", datetime(2026, 10, 21, 9, 3), cancel=lambda: cancelled)
        self.assertNotIn("writeRecords", [payload["action"] for payload in requests])
        self.assertFalse(any(event.startswith("mark:") for event in browser.events))


class NoticeAuthorizationTests(unittest.TestCase):
    def network_service(self, **kwargs):
        from app_core.notice_collection_service import NoticeCollectionService

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"status":"success"}'
        return NoticeCollectionService(Path(directory.name), **kwargs), response

    def test_network_requests_derive_separate_notice_key_from_existing_token(self):
        token = "synthetic-nas-token"
        expected = hmac.new(token.encode("utf-8"), b"SinpoSmartNoticeCollection:v1", hashlib.sha256).hexdigest()
        payload = {"action": "checkExisting", "records": []}
        with patch.dict(os.environ, {"SINPOSMART_CREDENTIAL_SYNC_TOKEN": token}, clear=True):
            service, response = self.network_service()
            with patch("urllib.request.urlopen", return_value=response) as opened:
                self.assertEqual(service._post(payload), {"status": "success"})
        body = json.loads(opened.call_args.args[0].data)
        self.assertEqual(body["sync_key"], expected)
        self.assertNotIn(token, json.dumps(body))
        self.assertEqual(payload, {"action": "checkExisting", "records": []})
        self.assertFalse(service.state_path.exists())

    def test_explicit_notice_environment_key_takes_precedence_over_token(self):
        with patch.dict(os.environ, {"SINPOSMART_NOTICE_COLLECTION_SYNC_KEY": "synthetic-explicit-key",
                                     "SINPOSMART_CREDENTIAL_SYNC_TOKEN": "synthetic-nas-token"}, clear=True):
            service, response = self.network_service()
            with patch("urllib.request.urlopen", return_value=response) as opened:
                service._post({"action": "getWriteResult", "requestId": "notice-fixture"})
        self.assertEqual(json.loads(opened.call_args.args[0].data)["sync_key"], "synthetic-explicit-key")

    def test_callback_is_resolved_for_each_network_call(self):
        lookup = Mock(side_effect=["synthetic-first-key", "synthetic-rotated-key"])
        service, response = self.network_service(sync_key_lookup=lookup)
        with patch("urllib.request.urlopen", return_value=response) as opened:
            service._post({"action": "checkExisting", "records": []})
            service._post({"action": "getWriteResult", "requestId": "notice-fixture"})
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual([json.loads(call.args[0].data)["sync_key"] for call in opened.call_args_list],
                         ["synthetic-first-key", "synthetic-rotated-key"])

    def test_missing_authentication_stops_before_network_access(self):
        from app_core.notice_collection_service import NoticeCollectionError

        with patch.dict(os.environ, {}, clear=True):
            service, _response = self.network_service()
            with patch("urllib.request.urlopen") as opened, self.assertRaises(NoticeCollectionError):
                service._post({"action": "checkExisting", "records": []})
        opened.assert_not_called()

    def test_poster_seam_never_receives_or_loads_authentication_secrets(self):
        lookup = Mock(side_effect=RuntimeError("synthetic-secret-must-not-load"))
        poster = Mock(return_value={"status": "success"})
        service, _response = self.network_service(sync_key_lookup=lookup, poster=poster)
        payload = {"action": "checkExisting", "records": []}
        self.assertEqual(service._post(payload), {"status": "success"})
        poster.assert_called_once_with(payload)
        lookup.assert_not_called()

    def test_key_lookup_failure_never_exposes_secret_or_sends_request(self):
        from app_core.notice_collection_service import NoticeCollectionError

        lookup = Mock(side_effect=RuntimeError("synthetic-secret-value"))
        service, _response = self.network_service(sync_key_lookup=lookup)
        with patch("urllib.request.urlopen") as opened, self.assertRaises(NoticeCollectionError) as caught:
            service._post({"action": "checkExisting", "records": []})
        opened.assert_not_called()
        self.assertNotIn("synthetic-secret-value", str(caught.exception))


class NoticeLoginVerificationTests(unittest.TestCase):
    def test_fresh_login_verification_does_not_collect_or_modify_existing_ledger(self):
        from app_core.notice_collection_service import NoticeCollectionService

        browser = FakeBrowser([notice(1), notice(2)])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "runtime_outputs/notice_collection/state.json"
            state_path.parent.mkdir(parents=True)
            state_path.write_text(json.dumps({"schema_version": 1,
                "collected": {"9": "2026-10-21T08:30:00+08:00"}, "pending": []}), encoding="utf-8")
            original = state_path.read_bytes()
            service = NoticeCollectionService(root, browser=browser,
                poster=lambda payload: self.fail("登入驗證不得呼叫 Apps Script"),
                now_factory=lambda: datetime(2026, 10, 21, 9))
            result = service.verify_login("synthetic-login-secret")
            self.assertEqual(result.status, "login_verified")
            self.assertEqual(result.message, "通報帳號 tyfd01214 登入驗證成功。")
            self.assertEqual(result.unread_count, 2)
            self.assertEqual(result.written_keys, [])
            self.assertEqual(result.marked_read_count, 0)
            self.assertNotIn("synthetic-login-secret", repr(result))
            self.assertEqual(browser.events, ["begin_login_verification", "scan"])
            self.assertEqual(state_path.read_bytes(), original)
            self.assertEqual(service.counts(datetime(2026, 10, 21, 9)), (0, 1))
            service.verify_login("synthetic-login-secret")
            self.assertEqual(browser.events, ["begin_login_verification", "scan"] * 2)

    def test_success_with_no_unread_does_not_create_a_collection_ledger(self):
        from app_core.notice_collection_service import NoticeCollectionService

        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            service = NoticeCollectionService(Path(directory), browser=browser,
                poster=lambda payload: self.fail("登入驗證不得呼叫 Apps Script"))
            self.assertEqual(service.verify_login("synthetic-login-secret").status, "login_verified")
            self.assertFalse(service.state_path.exists())
            self.assertFalse(service.state_path.exists())
            self.assertEqual(list(service.login_guard.path.parent.iterdir()), [service.login_guard.path])

    def test_empty_password_or_pre_cancel_stops_before_browser_actions(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            service = NoticeCollectionService(Path(directory), browser=browser)
            for password in ("", None):
                with self.subTest(password=password), self.assertRaises(NoticeCollectionError):
                    service.verify_login(password)
            with self.assertRaises(NoticeCollectionError):
                service.verify_login("synthetic-login-secret", cancel=lambda: True)
            self.assertEqual(browser.events, [])
            self.assertFalse(service.state_path.exists())

    def test_cancel_after_profile_reset_does_not_begin_login(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError

        cancelled = False
        def begin(_password):
            nonlocal cancelled
            cancelled = True
        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            service = NoticeCollectionService(Path(directory), browser=browser)
            with patch.object(browser, "begin_login_verification", side_effect=begin):
                with self.assertRaises(NoticeCollectionError):
                    service.verify_login("synthetic-login-secret", cancel=lambda: cancelled)
            self.assertEqual(browser.events, [])

    def test_login_failure_and_invalid_source_never_report_verified_or_leak_secret(self):
        from app_core.notice_collection_service import NoticeCollectionService, NoticeCollectionError, NoticeLoginRequired

        with tempfile.TemporaryDirectory() as directory:
            browser = FakeBrowser()
            service = NoticeCollectionService(Path(directory), browser=browser,
                poster=lambda payload: self.fail("登入驗證不得呼叫 Apps Script"))
            with patch.object(browser, "scan_unread", side_effect=NoticeLoginRequired("通報登入未完成。")):
                with self.assertRaises(NoticeLoginRequired):
                    service.verify_login("synthetic-login-secret")
            for method in ("begin_login_verification", "scan_unread"):
                with self.subTest(method=method), patch.object(browser, method,
                        side_effect=RuntimeError("synthetic-login-secret")):
                    with self.assertRaises(NoticeCollectionError) as failed:
                        service.verify_login("synthetic-login-secret")
                    self.assertNotIn("synthetic-login-secret", str(failed.exception))
            with patch.object(browser, "scan_unread", return_value=None):
                with self.assertRaises(NoticeCollectionError):
                    service.verify_login("synthetic-login-secret")
            self.assertFalse(service.state_path.exists())


class NoticeScheduleTests(unittest.TestCase):
    def test_cadence_uses_wall_clock_and_changes_at_eight_and_twenty_two(self):
        from app_core.notice_collection_service import next_check_at

        cases = [
            (datetime(2026, 10, 21, 7, 59, 59), datetime(2026, 10, 21, 8)),
            (datetime(2026, 10, 21, 8), datetime(2026, 10, 21, 8, 3)),
            (datetime(2026, 10, 21, 9, 4, 15), datetime(2026, 10, 21, 9, 6)),
            (datetime(2026, 10, 21, 21, 59, 59), datetime(2026, 10, 21, 22)),
            (datetime(2026, 10, 21, 22), datetime(2026, 10, 21, 22, 30)),
            (datetime(2026, 10, 21, 23, 59), datetime(2026, 10, 22)),
        ]
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(next_check_at(now), expected)
        utc = timezone.utc
        self.assertEqual(next_check_at(datetime(2026, 10, 21, 0, tzinfo=utc)).hour, 8)

    def test_shift_merges_adjacent_same_staff_and_uses_business_day_only_for_roster(self):
        from app_core.notice_collection_service import current_shift

        schedule = {"today": {"roc_date": "1151021", "staff": {}, "rows": [
            {"slot": "8~9", "columns": {"值班": ["3"]}},
            {"slot": "9~10", "columns": {"值班": ["3"]}},
            {"slot": "10~12", "columns": {"值班": ["4"]}},
        ]}}
        shift = current_shift(schedule, datetime(2026, 10, 21, 9))
        self.assertEqual(shift.label, "08-10")
        self.assertEqual(shift.start.hour, 8)
        self.assertEqual(shift.end.hour, 10)
        self.assertEqual(current_shift(schedule, datetime(2026, 10, 21, 10)).label, "10-12")
        self.assertIsNone(current_shift(schedule, datetime(2026, 10, 22, 9)))

    def test_shift_spans_midnight_without_changing_its_key(self):
        from app_core.notice_collection_service import current_shift

        schedule = {"today": {"roc_date": "1151021", "staff": {}, "rows": [
            {"slot": "22~0", "columns": {"值班": ["3"]}},
            {"slot": "0~2", "columns": {"值班": ["3"]}},
            {"slot": "2~4", "columns": {"值班": ["4"]}},
        ]}}
        before = current_shift(schedule, datetime(2026, 10, 21, 23))
        after = current_shift(schedule, datetime(2026, 10, 22, 1))
        self.assertEqual(before.key, after.key)
        self.assertEqual(after.start.day, 21)
        self.assertEqual(after.end.day, 22)

    def test_ambiguous_or_empty_duty_period_does_not_guess(self):
        from app_core.notice_collection_service import current_shift

        day = {"roc_date": "1151021", "staff": {}, "rows": [
            {"slot": "8~10", "columns": {"值班": ["3"]}},
            {"slot": "9~11", "columns": {"值班": ["4"]}},
        ]}
        self.assertIsNone(current_shift({"today": day}, datetime(2026, 10, 21, 9)))


if __name__ == "__main__":
    unittest.main()
