from __future__ import annotations

import sys
import os
import json
import hashlib
from contextlib import ExitStack
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

PACKAGE = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包"
sys.path.insert(0, str(PACKAGE))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app_core.civilpower_service import AttendanceRequest, CivilpowerService, CivilpowerError


MEMBER = {"member_id": "m1", "name": "測試義消", "title": "隊員", "unit": "大園救護分隊"}


class OALoginTests(unittest.TestCase):
    def test_notice_otp_requires_operator_and_matching_first_page(self):
        from app_core.login_verifier import (
            OAAccessStopped, notice_otp_confirmation, run_oa_login,
        )
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        for scenario in ("normal", "declined", "missing", "other", "paused", "changed", "unconfirmed",
                         "switched", "changed_after_approval", "no_context", "unguarded"):
            with self.subTest(scenario=scenario):
                driver, fields, wait = self.make_login()
                fields["ga_2fa_pincode"] = Mock()
                account = "different-user" if scenario == "other" else FIXED_NOTICE_ACCOUNT
                attempted = Mock()
                approve = Mock(return_value=scenario != "declined")
                recognizer = Mock()
                recognizer.classification.return_value = "abcd"
                driver.execute_script.side_effect = lambda script, *_: (
                    ("clear" if fields["loginBtn"].click.called else "oa_totp") if "sinposmart-mfa" in script
                    else not (scenario == "changed" or (scenario == "changed_after_approval" and approve.called))
                    if "sinposmart-notice-form" in script else True)
                if scenario == "unconfirmed":
                    fields["loginBtn"].click.side_effect = RuntimeError("synthetic")
                from contextlib import nullcontext
                authorization = notice_otp_confirmation(approve, lambda: scenario != "switched" or not approve.called)
                with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                        patch("app_core.login_verifier._notice_otp_key",
                              return_value=None if scenario == "missing" else b"12345678901234567890") as key, \
                        patch("app_core.login_verifier.oa_access_paused",
                              side_effect=lambda: scenario == "paused" and approve.called), \
                        patch("app_core.login_verifier.time.time", return_value=1111111100), \
                        (nullcontext() if scenario == "no_context" else authorization):
                    def login():
                        run_oa_login(driver, account, "synthetic-password", recognizer,
                                     submit_limit=None if scenario == "unguarded" else 1, before_submit=attempted)
                    if scenario == "normal":
                        login()
                    else:
                        with self.assertRaises(OAAccessStopped):
                            login()
                sent = scenario in ("normal", "unconfirmed")
                self.assertEqual(driver.get.call_count, 1)
                self.assertEqual(fields["loginBtn"].click.call_count, int(sent))
                self.assertEqual(attempted.call_count, int(sent))
                if sent:
                    fields["ga_2fa_pincode"].send_keys.assert_called_once_with("081804")
                    fields["verify_code"].send_keys.assert_called_once_with("abcd")
                else:
                    fields["ga_2fa_pincode"].send_keys.assert_not_called()
                if scenario in ("other", "no_context", "unguarded"):
                    key.assert_not_called()
                if scenario in ("other", "no_context", "unguarded", "changed", "missing"):
                    approve.assert_not_called()

    def test_station_next_poll_clears_stale_code_and_waits_for_new_period(self):
        from app_core.login_verifier import notice_otp_confirmation, run_oa_login
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        for instant, expected, wait_for_rollover in ((1111111100, "081804", False), (1111111109, "050471", True)):
            with self.subTest(instant=instant), ExitStack() as context:
                driver, fields, wait = self.make_login()
                otp = fields["ga_2fa_pincode"] = Mock()
                driver.execute_script.side_effect = lambda js, *_: (
                    ("clear" if fields["loginBtn"].click.called else "oa_totp") if "sinposmart-mfa" in js else True)
                clock = context.enter_context(patch("app_core.login_verifier.time"))
                clock.time.return_value = instant
                clock.sleep.side_effect = lambda seconds: setattr(clock.time, "return_value", instant + seconds)
                context.enter_context(patch("selenium.webdriver.support.ui.WebDriverWait", wait))
                context.enter_context(patch("app_core.login_verifier.oa_access_paused", return_value=False))
                context.enter_context(patch("app_core.login_verifier._notice_otp_key", return_value=b"12345678901234567890"))
                context.enter_context(notice_otp_confirmation(lambda: True, lambda: True))
                guard = Mock()
                run_oa_login(driver, FIXED_NOTICE_ACCOUNT, "synthetic", Mock(classification=lambda _: "abcd"),
                             submit_limit=1, before_submit=guard)
                self.assertEqual(clock.sleep.call_count, int(wait_for_rollover))
                self.assertEqual([call[0] for call in otp.method_calls], ["clear", "send_keys"])
                otp.send_keys.assert_called_once_with(expected)
                guard.assert_called_once()
                fields["loginBtn"].click.assert_called_once()

    def test_station_browser_failure_before_and_after_submit(self):
        from selenium.common.exceptions import TimeoutException, StaleElementReferenceException
        from app_core.login_verifier import LoginVerificationError, notice_otp_confirmation, run_oa_login
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        for stage, reason in (("form", "oa_login_form_timeout"), ("image", "oa_captcha_not_ready"),
                              ("click", "mfa_unconfirmed")):
            with self.subTest(stage=stage), ExitStack() as context:
                driver, fields, wait = self.make_login()
                fields["ga_2fa_pincode"] = Mock()
                driver.execute_script.side_effect = lambda js, *_: "oa_totp" if "sinposmart-mfa" in js else True
                if stage == "form":
                    fields["login_name"].clear.side_effect = StaleElementReferenceException()
                elif stage == "image":
                    fields["checkcodeImg"].get_attribute.side_effect = TimeoutException()
                else:
                    fields["loginBtn"].click.side_effect = TimeoutException()
                context.enter_context(patch("selenium.webdriver.support.ui.WebDriverWait", wait))
                context.enter_context(patch("app_core.login_verifier.oa_access_paused", return_value=False))
                context.enter_context(patch("app_core.login_verifier._notice_otp_key", return_value=b"fixture"))
                context.enter_context(patch("app_core.login_verifier.time.time", return_value=1111111100))
                context.enter_context(notice_otp_confirmation(lambda: True, lambda: True))
                guard = Mock()
                with self.assertRaises(LoginVerificationError) as failure:
                    run_oa_login(driver, FIXED_NOTICE_ACCOUNT, "synthetic", Mock(classification=lambda _: "abcd"),
                                 submit_limit=1, before_submit=guard)
                self.assertEqual(failure.exception.reason_code, reason)
                self.assertEqual(driver.get.call_count, 1)
                self.assertEqual(guard.call_count, int(stage == "click"))
                self.assertEqual(fields["loginBtn"].click.call_count, int(stage == "click"))

    def test_personal_portal_requires_exact_authorized_scope_and_matching_session(self):
        from app_core.login_verifier import personal_oa_authorization, run_oa_login, LoginVerificationError
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        for scenario in ("civilpower", "overtime", "declined", "other", "station", "revoked", "paused", "inactive"):
            with self.subTest(scenario=scenario):
                account = "tyfd99998"
                driver, fields, wait = self.make_login()
                fields["ga_2fa_pincode"] = Mock()
                fields["loginBtn"].click.side_effect = lambda: setattr(
                    driver, "current_url", "https://oa.tyfd.gov.tw/company/tyfd_dashboard/tyfd_dashboard.php")
                driver.find_elements.side_effect = lambda *_: []
                recognizer = Mock()
                recognizer.classification.return_value = "abcd"
                def execute(script, *_):
                    if "sinposmart-mfa" in script:
                        return "clear" if fields["loginBtn"].click.called else "oa_totp"
                    return True
                driver.execute_script.side_effect = execute
                user = FIXED_NOTICE_ACCOUNT if scenario == "station" else account
                key = ("declined", None) if scenario == "declined" else ("saved", b"test-only-secret")
                def active():
                    return not (scenario == "inactive" or scenario == "revoked" and recognizer.classification.called)
                with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                        patch("app_core.login_verifier.oa_access_paused", return_value=scenario == "paused"), \
                        patch("app_core.login_verifier._notice_otp_key") as station, \
                        patch("app_core.credential_repository.personal_totp_record", return_value=key), \
                        patch("app_core.login_verifier.time.time", return_value=1111111100), \
                        personal_oa_authorization("overtime" if scenario == "overtime" else "civilpower", account, active):
                    def submit():
                        run_oa_login(driver, "tyfd99997" if scenario == "other" else user, "test-only",
                                     recognizer, submit_limit=1, before_submit=Mock())
                    if scenario in ("civilpower", "overtime"):
                        submit()
                        fields["loginBtn"].click.assert_called_once()
                        fields["ga_2fa_pincode"].send_keys.assert_called_once()
                    else:
                        with self.assertRaises(LoginVerificationError):
                            submit()
                        fields["loginBtn"].click.assert_not_called()
                    station.assert_not_called()

    def test_notice_login_recognizes_new_portal_only_with_authenticated_navigation(self):
        from app_core.login_verifier import LoginVerificationError, notice_otp_confirmation, run_oa_login
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        for scenario in ("portal", "unverified", "foreign", "login_form", "wrong_page", "unknown", "paused"):
            with self.subTest(scenario=scenario):
                driver, fields, wait = self.make_login()
                fields["ga_2fa_pincode"] = Mock()
                host = "foreign.invalid" if scenario == "foreign" else "oa.tyfd.gov.tw"
                path = {"wrong_page": "/login.php", "unknown": "/unrecognized.php"}.get(
                    scenario, "/company/tyfd_dashboard/tyfd_dashboard.php")
                fields["loginBtn"].click.side_effect = lambda: setattr(driver, "current_url", f"https://{host}{path}")
                driver.find_elements.side_effect = lambda *_: [fields["login_name"]] if scenario == "login_form" else []
                recognizer, attempted = Mock(), Mock()
                recognizer.classification.return_value = "abcd"

                def execute(script, *_):
                    if "sinposmart-mfa" in script:
                        return "clear" if fields["loginBtn"].click.called else "oa_totp"
                    if "sinposmart-notice-home" in script:
                        return scenario != "unverified"
                    return True

                driver.execute_script.side_effect = execute
                active = lambda: scenario != "paused" or not fields["loginBtn"].click.called
                with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                        patch("app_core.login_verifier._notice_otp_key", return_value=b"synthetic-key"), \
                        patch("app_core.login_verifier.time.time", return_value=1111111100), \
                        notice_otp_confirmation(lambda: True, active):
                    def submit():
                        run_oa_login(driver, FIXED_NOTICE_ACCOUNT, "synthetic-password", recognizer,
                                     submit_limit=1, before_submit=attempted)

                    if scenario == "portal":
                        submit()
                    else:
                        with self.assertRaises(LoginVerificationError):
                            submit()
                attempted.assert_called_once()
                fields["loginBtn"].click.assert_called_once()

    def test_notice_otp_form_validates_origin_account_and_target_without_reading_otp(self):
        import shutil
        import subprocess
        from app_core.login_verifier import _NOTICE_FORM_SCRIPT
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js not installed")
        script = """
        const probe = new Function(process.argv[1]);
        global.window = global; global.top = global;
        global.location = new URL("https://oa.tyfd.gov.tw/login.php");
        global.getComputedStyle = el => ({visibility: "visible"});
        const form = {action: "/login.php"};
        const fields = {};
        for (const id of ["login_name","password","ga_2fa_pincode","verify_code","loginBtn"]) {
            fields[id] = {form, getClientRects: () => [1], tagName:"INPUT", type:"text",
                get value() { if (id !== "login_name") throw Error("private"); return "unit"; }};
        }
        fields.password.type = "password";
        global.document = {getElementById:id => fields[id], querySelectorAll:() => [1]};
        const results = [probe("unit"), probe("other")];
        fields.ga_2fa_pincode.disabled = true; results.push(probe("unit"));
        fields.ga_2fa_pincode.disabled = false; form.action = "https://invalid.test/";
        results.push(probe("unit")); form.action = "/login.php";
        fields.loginBtn.formAction = "https://invalid.test/"; results.push(probe("unit"));
        fields.loginBtn.formAction = ""; global.top = {}; results.push(probe("unit"));
        global.top = global; location.pathname = "/other.php"; results.push(probe("unit"));
        console.log(JSON.stringify(results));
        """
        result = subprocess.run([node, "-e", script, _NOTICE_FORM_SCRIPT],
                                text=True, capture_output=True, timeout=10, check=True)
        self.assertEqual(json.loads(result.stdout), [True] + [False] * 6)

    def test_totp_matches_rfc6238_and_keeps_leading_zeroes(self):
        from app_core.login_verifier import _notice_totp

        key = b"12345678901234567890"
        for instant, expected in ((59, "287082"), (1111111109, "081804"), (1111111111, "050471"),
                                  (1234567890, "005924"), (2000000000, "279037")):
            self.assertEqual(_notice_totp(key, instant), expected)

    def test_second_factor_page_signals_do_not_read_or_return_codes(self):
        import shutil
        import subprocess
        from app_core.login_verifier import _MFA_STATE_SCRIPT
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js not installed")
        script = """
        const probe = new Function(process.argv[1]);
        global.getComputedStyle = e => ({visibility: e.hidden ? 'hidden' : 'visible'});
        const states = JSON.parse(process.argv[2]).map(([text, fields, captcha]) => {
            global.document = {
                body: {innerText: text}, readyState: 'complete',
                getElementById: id => id === 'checkcodeImg' && captcha,
                querySelectorAll: () => fields.map(f => ({
                    getClientRects: () => [1], get value() { throw new Error('unexpected read'); }, ...f
                }))
            };
            return probe();
        });
        console.log(JSON.stringify(states));
        """
        cases = [
            ("一般登入 帳號 密碼 動態碼 驗證碼 記憶帳號 登入", [
                {"id": "login_name"}, {"id": "password", "type": "password"},
                {"id": "ga_2fa_pincode"}, {"id": "verify_code"}], True, "oa_totp"),
            ("動態碼", [{"id": "ga_2fa_pincode"}], False, "challenge"),
            ("一般登入 帳號 密碼 驗證碼", [
                {"type": "password"}, {"id": "ga_2fa_pincode", "hidden": True},
                {"id": "verify_code"}], True, "login"),
            ("請輸入圖形驗證碼", [{"id": "verify_code", "autocomplete": "one-time-code"},
                            {"type": "password"}], True, "login"),
            ("明日啟用二階段認證，請確認公告。", [], False, "clear"),
            ("登入成功", [{"id": "otp", "hidden": True}], False, "clear"),
            ("", [], False, "loading"),
            ("", [{"autocomplete": "one-time-code"}], False, "challenge"),
            ("", [{"name": "txtOTP_Code"}], False, "challenge"),
            ("雙因素驗證，請在手機上核准登入", [], False, "challenge"),
            ("請輸入一次性密碼", [{"type": "password"}], False, "challenge"),
            ("請輸入驗證碼", [{"name": "captcha"}], False, "clear"),
            ("OTP 驗證碼已過期", [{"name": "totp"}], False, "rejected"),
            ("二階段驗證失敗", [], False, "rejected"),
            ("動態密碼綁定 行動裝置下載 APP 綁定裝置 綁定完成 繼續", [], False, "challenge"),
            ("新增 TOTP 動態密碼 掃描完畢請輸入動態碼", [{}], False, "challenge"),
            ("動態密碼綁定 綁定完成，即將導向主頁...", [], False, "loading"),
            ("請輸入 Google Authenticator 的 6 位數動態碼", [{}], False, "challenge"),
            ("請輸入動態碼", [{"type": "password"}], False, "challenge"),
            ("動態碼錯誤", [], False, "rejected"),
            ("首頁 進階認證設定 Google Authenticator 目前有效裝置", [], False, "clear"),
        ]
        result = subprocess.run([node, "-e", script, _MFA_STATE_SCRIPT, json.dumps(cases)],
                                text=True, capture_output=True, timeout=10, check=True)
        self.assertEqual(json.loads(result.stdout), [case[-1] for case in cases])

    def test_oa_access_checked_before_opening_and_again_before_submit(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        for paused in (True, False):
            driver, elements, wait = self.make_login()
            recognizer, gate = Mock(), Mock()
            recognizer.classification.return_value = "abcd"
            with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                    patch("app_core.login_verifier.oa_access_paused", side_effect=lambda: (
                        paused or elements["verify_code"].send_keys.called)), \
                    self.assertRaises(LoginVerificationError) as caught:
                run_oa_login(driver, "test", "synthetic-password", recognizer, before_submit=gate)
            self.assertEqual(caught.exception.reason_code, "oa_access_paused")
            self.assertIsInstance(caught.exception, InterruptedError)  # Stop older overtime batches.
            if paused:
                driver.get.assert_not_called()
            gate.assert_not_called()
            elements["loginBtn"].click.assert_not_called()

    def test_oa_mfa_on_entry_or_after_submit_never_retries_or_reads_diagnostics(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        for first, state in ((True, "challenge"), (False, "challenge"), (False, "rejected")):
            driver, elements, wait = self.make_login()
            recognizer = Mock()
            recognizer.classification.return_value = "abcd"
            driver.execute_script.side_effect = lambda script, *_: (
                (state if first or elements["loginBtn"].click.called else "login")
                if "sinposmart-mfa" in script else True)
            with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                    patch("app_core.login_verifier._login_page_probe") as probe, \
                    self.assertRaises(LoginVerificationError) as caught:
                run_oa_login(driver, "test", "synthetic-password", recognizer, attempts=3)
            self.assertEqual(caught.exception.reason_code, "mfa_required")
            self.assertIsInstance(caught.exception, InterruptedError)
            self.assertEqual(driver.get.call_count, 1)
            self.assertEqual(elements["loginBtn"].click.call_count, int(not first))
            self.assertNotIn("synthetic-password", str(caught.exception))
            probe.assert_not_called()

    def test_password_expiry_parser_accepts_only_explicit_valid_unambiguous_dates(self):
        from app_core.login_verifier import oa_password_expiry_date
        cases = {
            "此帳號的密碼即將在2026-11-01到期": "2026-11-01",
            "密碼到期日：115/11/01": "2026-11-01",
            "上次變更密碼2026/08/01，密碼有效期限2026年11月01日": "2026-11-01",
            "密碼到期日2026-11-01；密碼到期日2026-12-01": "",
            "密碼即將在2026-02-30到期": "",
            "更新日期2026/11/01": "",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(oa_password_expiry_date(text), expected)

    def test_notice_can_retry_ocr_before_submitting_and_gate_can_stop_the_submit(self):
        from app_core.login_verifier import run_oa_login, LoginVerificationError
        driver, elements, wait = self.make_login()
        recognizer = Mock()
        recognizer.classification.side_effect = ["", "", "abcd"]
        gate = Mock()
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait):
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer,
                         attempts=3, submit_limit=1, before_submit=gate)
        self.assertEqual(recognizer.classification.call_count, 3)
        elements["loginBtn"].click.assert_called_once()
        driver, elements, wait = self.make_login()
        recognizer.classification.side_effect = None
        recognizer.classification.return_value = "abcd"
        gate.side_effect = LoginVerificationError("已到停用時間", reason_code="oa_password_expired")
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), self.assertRaises(LoginVerificationError):
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer,
                         attempts=3, submit_limit=1, before_submit=gate)
        elements["loginBtn"].click.assert_not_called()

    def test_guarded_notice_login_captures_expiry_and_calls_gate_before_only_submission(self):
        from app_core.login_verifier import run_oa_login
        driver, elements, wait = self.make_password_warning_login()
        gate, expiry = Mock(), Mock()
        recognizer = Mock()
        recognizer.classification.return_value = "abcd"
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait):
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer,
                         attempts=3, submit_limit=1, before_submit=gate, password_expiry_callback=expiry)
        gate.assert_called_once()
        self.assertIn(unittest.mock.call("2026-11-01"), expiry.call_args_list)
        elements["loginBtn"].click.assert_called_once()

    def test_guarded_login_never_resubmits_after_captcha_rejection_or_unknown_result(self):
        from app_core.login_verifier import run_oa_login, LoginVerificationError
        for captcha_rejected in (True, False):
            driver, elements, wait = self.make_login()
            driver.execute_script.side_effect = lambda script, *args: (
                "oa_captcha_rejected" if "const text = Array.from" in script and captcha_rejected
                else {"page_text": "", "password_fields": 0} if "login-diagnostic-probe" in script else True)
            elements["loginBtn"].click.side_effect = None
            recognizer = Mock()
            recognizer.classification.return_value = "abcd"
            with self.subTest(captcha_rejected=captcha_rejected), patch("selenium.webdriver.support.ui.WebDriverWait", wait):
                with self.assertRaises(LoginVerificationError):
                    run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer,
                                 attempts=3, submit_limit=1, before_submit=Mock())
                elements["loginBtn"].click.assert_called_once()

    def test_oa_unknown_result_after_possible_submit_stops_on_first_attempt(self):
        from selenium.common.exceptions import TimeoutException
        from app_core.login_verifier import LoginVerificationError, run_oa_login

        for outcome in ("click_timeout", "still_on_login", "unknown_redirect", "loading"):
            with self.subTest(outcome=outcome):
                driver, elements, wait = self.make_login()
                if outcome == "click_timeout":
                    elements["loginBtn"].click.side_effect = TimeoutException("synthetic-password")
                elif outcome == "still_on_login":
                    elements["loginBtn"].click.side_effect = None
                elif outcome == "unknown_redirect":
                    driver.find_elements.return_value = []
                    driver.find_elements.side_effect = None
                    elements["loginBtn"].click.side_effect = lambda: setattr(
                        driver, "current_url", "https://oa.tyfd.gov.tw/verification.php")
                else:
                    driver.execute_script.side_effect = lambda script, *_: (
                        "loading" if "sinposmart-mfa" in script and elements["loginBtn"].click.called else True)
                gate = Mock()
                with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                        self.assertRaises(LoginVerificationError) as caught:
                    run_oa_login(driver, "test", "synthetic-password", Mock(), attempts=3, before_submit=gate)
                self.assertEqual(caught.exception.reason_code, "mfa_unconfirmed")
                self.assertIsInstance(caught.exception, InterruptedError)
                self.assertNotIn("synthetic-password", str(caught.exception))
                elements["loginBtn"].click.assert_called_once()
                gate.assert_called_once()
                driver.get.assert_called_once()

    def test_explicit_oa_captcha_rejection_can_still_retry_within_submit_limit(self):
        from app_core.login_verifier import run_oa_login
        driver, elements, wait = self.make_login()
        driver.execute_script.side_effect = lambda script, *_: (
            "oa_captcha_rejected" if "const text = Array.from" in script
            and elements["loginBtn"].click.call_count == 1 else True)
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait):
            run_oa_login(driver, "test", "synthetic-password", Mock(), attempts=3, submit_limit=2)
        self.assertEqual(elements["loginBtn"].click.call_count, 2)

    def make_password_warning_login(self, *, state="oa_password_expiring", dismisses=True, visible=True):
        driver, elements, wait = self.make_login()
        original_find = driver.find_elements.side_effect
        warning = {"active": False}
        skip = Mock()
        skip.is_displayed.return_value = visible
        skip.is_enabled.return_value = True
        elements["skip_password_change"] = skip

        def submit():
            warning["active"] = True
            driver.current_url = "https://oa.tyfd.gov.tw/password_expiry.php"

        def dismiss():
            if dismisses:
                warning["active"] = False
                driver.current_url = "https://oa.tyfd.gov.tw/index.php"

        elements["loginBtn"].click.side_effect = submit
        skip.click.side_effect = dismiss
        driver.execute_script.side_effect = lambda script, *args: (
            {"page_text": ("此帳號的密碼即將在 2026-11-01 到期，是否前往變更密碼？暫不變更 前往變更"
                           if state == "oa_password_expiring" else "密碼已到期，必須變更密碼"),
             "password_fields": 0} if warning["active"] else {"page_text": "入口網首頁", "password_fields": 0}
        ) if "login-diagnostic-probe" in script else True
        driver.find_elements.side_effect = lambda by, selector: (
            [skip] if "暫不變更" in selector else [] if warning["active"] else original_find(by, selector)
        )

        class PollingWait(wait):
            def until(self, predicate):
                from selenium.common.exceptions import TimeoutException
                for _ in range(4):
                    result = predicate(self.driver)
                    if result:
                        return result
                raise TimeoutException("synthetic warning did not close")

        return driver, elements, PollingWait

    def test_shared_oa_login_defers_optional_password_warning_before_success(self):
        from app_core.login_verifier import run_oa_login
        driver, elements, wait = self.make_password_warning_login()
        recognizer = Mock()
        recognizer.classification.return_value = "abcd"
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait):
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer, attempts=1)
        elements["skip_password_change"].click.assert_called_once()
        elements["loginBtn"].click.assert_called_once()
        self.assertEqual(driver.current_url, "https://oa.tyfd.gov.tw/index.php")

    def test_optional_warning_must_close_and_never_clicks_hidden_skip(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        for visible in (True, False):
            driver, elements, wait = self.make_password_warning_login(dismisses=False, visible=visible)
            recognizer = Mock()
            recognizer.classification.return_value = "abcd"
            with self.subTest(visible=visible):
                with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                        self.assertRaises(LoginVerificationError) as caught:
                    run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer, attempts=1)
                self.assertEqual(caught.exception.reason_code, "oa_password_warning_blocked")
                self.assertEqual(elements["skip_password_change"].click.call_count, int(visible))

    def test_shared_oa_login_never_skips_mandatory_password_change(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        driver, elements, wait = self.make_password_warning_login(state="oa_password_change_required")
        recognizer = Mock()
        recognizer.classification.return_value = "abcd"
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                self.assertRaises(LoginVerificationError) as caught:
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer, attempts=1)
        self.assertEqual(caught.exception.reason_code, "oa_password_change_required")
        elements["skip_password_change"].click.assert_not_called()

    def test_civilpower_waits_for_password_warning_before_opening_module(self):
        from app_core.civilpower_automation import login_attendance
        driver, elements, wait = self.make_password_warning_login()
        recognizer = Mock()
        recognizer.classification.return_value = "abcd"

        def verify_navigation(*_args):
            elements["skip_password_change"].click.assert_called_once()
            self.assertEqual(driver.current_url, "https://oa.tyfd.gov.tw/index.php")

        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                patch("app_core.civilpower_automation.open_civilpower_from_oa_dashboard", side_effect=verify_navigation) as opened:
            login_attendance(driver, Mock(user_id="tyfd01214", password="synthetic-password"), recognizer, Mock())
        opened.assert_called_once()

    def test_civilpower_preserves_required_password_change_message_without_retry(self):
        from app_core.civilpower_automation import login_attendance
        driver, elements, wait = self.make_password_warning_login(state="oa_password_change_required")
        recognizer = Mock()
        recognizer.classification.return_value = "abcd"
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), self.assertRaisesRegex(CivilpowerError, "手動變更密碼"):
            login_attendance(driver, Mock(user_id="tyfd01214", password="synthetic-password"), recognizer, lambda _: None)
        elements["loginBtn"].click.assert_called_once()

    def test_oa_login_waits_for_captcha_pixels_before_ocr_and_preserves_failure_stage(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        driver, elements, wait = self.make_login()
        driver.execute_script.return_value = False
        recognizer = Mock()
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), self.assertRaises(LoginVerificationError) as caught:
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer, attempts=1)
        self.assertEqual(caught.exception.reason_code, "oa_captcha_not_ready")
        recognizer.classification.assert_not_called()
        elements["loginBtn"].click.assert_not_called()

    def test_oa_empty_ocr_is_reported_as_captcha_failure_instead_of_unknown_login(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        driver, _elements, wait = self.make_login()
        recognizer = Mock()
        recognizer.classification.return_value = ""
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), self.assertRaises(LoginVerificationError) as caught:
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer, attempts=1)
        self.assertEqual(caught.exception.reason_code, "oa_captcha_unrecognized")

    def make_login(self):
        from selenium.common.exceptions import TimeoutException

        driver = Mock(current_url="https://oa.tyfd.gov.tw/login.php")
        driver.execute_script.return_value = True
        elements = {key: Mock() for key in
                    ("login_name", "password", "checkcodeImg", "verify_code", "loginBtn")}
        for element in elements.values():
            element.is_displayed.return_value = True
            element.is_enabled.return_value = True
        elements["checkcodeImg"].size = {"width": 100}
        elements["checkcodeImg"].get_attribute.return_value = "captcha.php"
        elements["checkcodeImg"].screenshot_as_png = b"synthetic-captcha"
        driver.find_element.side_effect = lambda by, selector: elements[selector.lstrip("#")]
        driver.find_elements.side_effect = lambda *args: (
            [] if driver.current_url.endswith("/index.php") else [elements["login_name"]])
        driver.get.side_effect = lambda url: setattr(driver, "current_url", url)
        elements["loginBtn"].click.side_effect = lambda: setattr(
            driver, "current_url", "https://oa.tyfd.gov.tw/index.php")

        class ImmediateWait:
            def __init__(self, current, timeout):
                self.driver = current

            def until(self, predicate):
                result = predicate(self.driver)
                if not result:
                    raise TimeoutException("synthetic wait")
                return result

        return driver, elements, ImmediateWait

    def test_shared_oa_login_uses_ocr_and_replaces_saved_fields(self):
        from app_core.login_verifier import run_oa_login
        driver, elements, wait = self.make_login()
        recognizer = Mock()
        recognizer.classification.return_value = "a 2-B3"
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait):
            run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer)
        elements["password"].clear.assert_called_once()
        elements["password"].send_keys.assert_called_once_with("synthetic-password")
        elements["verify_code"].send_keys.assert_called_once_with("a2B3")
        recognizer.classification.assert_called_once_with(b"synthetic-captcha")
        elements["loginBtn"].click.assert_called_once()

    def test_shared_oa_login_retries_ocr_boundedly_and_hides_raw_error(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        driver, elements, wait = self.make_login()
        recognizer = Mock()
        recognizer.classification.side_effect = RuntimeError("synthetic-password")
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait):
            with self.assertRaises(LoginVerificationError) as caught:
                run_oa_login(driver, "tyfd01214", "synthetic-password", recognizer, attempts=99)
        self.assertEqual(driver.get.call_count, 3)
        self.assertNotIn("synthetic-password", str(caught.exception))
        elements["loginBtn"].click.assert_not_called()

    def test_shared_oa_login_never_fills_redirected_foreign_or_wrong_path(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        for destination in ("https://example.invalid/login.php",
                            "http://oa.tyfd.gov.tw/login.php",
                            "https://oa.tyfd.gov.tw/not-login.php"):
            driver, elements, wait = self.make_login()
            driver.get.side_effect = lambda url: setattr(driver, "current_url", destination)
            with self.subTest(destination=destination), \
                    patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                    self.assertRaises(LoginVerificationError):
                run_oa_login(driver, "tyfd01214", "synthetic-password", Mock(), attempts=1)
            elements["login_name"].send_keys.assert_not_called()
            elements["password"].send_keys.assert_not_called()

    def test_shared_oa_login_rechecks_origin_before_each_field(self):
        from app_core.login_verifier import LoginVerificationError, run_oa_login
        driver, elements, wait = self.make_login()
        elements["login_name"].send_keys.side_effect = lambda value: setattr(
            driver, "current_url", "https://example.invalid/login.php")
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                self.assertRaises(LoginVerificationError):
            run_oa_login(driver, "tyfd01214", "synthetic-password", Mock(), attempts=1)
        elements["password"].send_keys.assert_not_called()

    def test_civilpower_uses_same_oa_login_without_multiplying_retries(self):
        from app_core import civilpower_automation as automation
        driver, recognizer = Mock(), Mock()
        request = Mock(user_id="duty1", password="synthetic-password")
        with patch("app_core.login_verifier.run_oa_login") as login, \
                patch.object(automation, "open_civilpower_from_oa_dashboard") as open_module:
            automation._login_once(driver, request, recognizer)
        login.assert_called_once_with(driver, "duty1", "synthetic-password", recognizer,
                                      attempts=3, submit_limit=1, before_submit=None)
        open_module.assert_not_called()

    def test_civilpower_preserves_rejections_and_never_resubmits(self):
        from app_core import civilpower_automation as automation
        from app_core.login_verifier import LoginVerificationError
        for code in ("oa_credentials_rejected", "oa_account_locked", "oa_captcha_rejected",
                     "oa_login_verification_timeout", "oa_password_change_required"):
            with self.subTest(code=code), patch.object(
                automation, "_login_once", side_effect=LoginVerificationError("password=secret", reason_code=code)
            ) as login, patch.object(automation, "open_civilpower_from_oa_dashboard") as open_module:
                with self.assertRaises(CivilpowerError) as caught:
                    automation.login_attendance(Mock(), Mock(user_id="duty1", password="synthetic-password"), Mock(), Mock())
                login.assert_called_once()
                open_module.assert_not_called()
                self.assertEqual(caught.exception.error_code, code)
                self.assertEqual(caught.exception.failure_stage, "login")
                self.assertNotIn("secret", str(caught.exception))
                self.assertNotIn("通報", str(caught.exception))

    def test_civilpower_retries_only_ocr_before_its_single_submission(self):
        from app_core import civilpower_automation as automation
        driver, elements, wait = self.make_login()
        recognizer = Mock()
        recognizer.classification.side_effect = ["", "", "abcd"]
        state = {}
        with patch("selenium.webdriver.support.ui.WebDriverWait", wait), \
                patch.object(automation, "open_civilpower_from_oa_dashboard") as open_module:
            automation.login_attendance(driver, Mock(user_id="duty1", password="synthetic-password"),
                                        recognizer, Mock(), diagnostic_state=state)
        self.assertEqual(recognizer.classification.call_count, 3)
        elements["loginBtn"].click.assert_called_once()
        open_module.assert_called_once()
        self.assertEqual(state, {"login_submit_attempts": 1, "oa_authenticated": True})


class AttendanceTests(unittest.TestCase):
    def test_oa_access_pause_blocks_attendance_before_starting_runner(self):
        from app_core.login_verifier import apply_oa_access
        with TemporaryDirectory() as directory:
            root = Path(directory)
            runner = Mock()
            service = CivilpowerService(root, runner=runner)
            apply_oa_access(root, {"revision": "c3adb406-e14c-4098-9155-174b68e2c720", "paused": True})
            with self.assertRaises(CivilpowerError) as caught:
                service.execute(self.request())
            self.assertEqual(caught.exception.error_code, "oa_access_paused")
            runner.assert_not_called()

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication(["civilpower-tests"])

    def tearDown(self):
        from PySide6.QtCore import QCoreApplication, QEvent
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QCoreApplication.processEvents()

    def request(self, action="到勤", **changes):
        values = dict(user_id="duty1", password="not-a-real-password", actor_no="1",
                      actor_name="測試值班員", member=MEMBER, date_text="2026-09-23",
                      time_text="09:05", action=action)
        values.update(changes)
        return AttendanceRequest(**values)

    def test_arrival_departure_and_calendar_dates(self):
        service = CivilpowerService(PACKAGE)
        for action, status in (("到勤", "服勤"), ("退勤", "退勤")):
            plan = service.validate(self.request(action))
            self.assertEqual((plan.home_unit, plan.status, plan.reason, plan.date_text, plan.time_text),
                             ("大園救護分隊", status, action, "2026/09/23", "0905"))
        self.assertEqual(service.validate(self.request("退勤", date_text="2026-09-24")).date_text,
                         "2026/09/24")

    def test_rejects_invalid_inputs_before_browser(self):
        service = CivilpowerService(PACKAGE)
        for changes in ({"date_text": "2026-02-30"}, {"time_text": "24:00"},
                        {"action": "救護出勤"}, {"user_id": ""},
                        {"member": {**MEMBER, "unit": "其他單位"}}):
            with self.subTest(changes=changes), self.assertRaises(CivilpowerError):
                service.validate(self.request(**changes))
        self.assertNotIn("not-a-real-password", repr(self.request()))

    def test_roster_groups_and_offline_cache(self):
        with TemporaryDirectory() as root:
            fetch = Mock(return_value={"ok": True, "members": [MEMBER,
                {**MEMBER, "member_id": "m2", "name": "另一位"}],
                "frequent_member_ids": ["m1"], "last_success_at": "2026-09-23T08:00:00"})
            service = CivilpowerService(Path(root), roster_fetcher=fetch)
            roster = service.load_roster()
            self.assertEqual(roster["members"][0]["member_id"], "m1")
            self.assertTrue(roster["members"][0]["frequent"])
            fetch.side_effect = OSError("unreachable")
            cached = service.load_roster()
            self.assertTrue(cached["cached"])
            self.assertEqual(cached["last_success_at"], "2026-09-23T08:00:00")

    def test_no_roster_never_invents_members(self):
        with TemporaryDirectory() as root:
            service = CivilpowerService(Path(root), roster_fetcher=Mock(side_effect=OSError()))
            with self.assertRaises(CivilpowerError):
                service.load_roster()

    def test_login_never_retries_unknown_failure_or_switches_actor(self):
        from app_core import civilpower_automation as automation
        request = self.request()
        with patch.object(automation, "_login_once", side_effect=[RuntimeError(), None]) as login:
            with self.assertRaises(CivilpowerError):
                automation.login_attendance(Mock(), request, Mock(), Mock())
        self.assertEqual(login.call_count, 1)
        self.assertTrue(all(call.args[1] is request for call in login.call_args_list))

    def test_failed_login_masks_raw_errors_and_does_not_fallback(self):
        from app_core import civilpower_automation as automation
        with patch.object(automation, "_login_once", side_effect=RuntimeError("password=secret")) as login:
            with self.assertRaises(CivilpowerError) as result:
                automation.login_attendance(Mock(), self.request(), Mock(), Mock())
        self.assertEqual(login.call_count, 1)
        self.assertEqual(result.exception.error_code, "oa_login_failed")
        self.assertNotIn("secret", str(result.exception))

    def test_person_lookup_waits_for_replaced_dialog(self):
        from selenium.common.exceptions import StaleElementReferenceException
        from selenium.webdriver.support.ui import WebDriverWait
        from app_core import civilpower_automation as automation

        driver, old_dialog, dialog, row = Mock(), Mock(), Mock(), Mock()
        driver.find_elements.side_effect = [[old_dialog], [dialog]]
        old_dialog.is_displayed.side_effect = StaleElementReferenceException("replaced")
        dialog.is_displayed.return_value = True
        with patch.object(automation, "_find_paginated_table_rows", return_value=[row]):
            result = automation._wait_for_io_person_dialog_row(
                driver, WebDriverWait(driver, 0.1, poll_frequency=0.001), ["測試義消"])
        self.assertEqual(result, (dialog, row))
        self.assertEqual(driver.find_elements.call_count, 2)

    def test_person_lookup_never_restarts_partial_page_scan(self):
        from selenium.common.exceptions import StaleElementReferenceException
        from selenium.webdriver.support.ui import WebDriverWait
        from app_core import civilpower_automation as automation

        driver, dialog = Mock(), Mock()
        driver.find_elements.return_value = [dialog]
        with patch.object(automation, "_find_paginated_table_rows",
                          side_effect=StaleElementReferenceException("page replaced")) as query:
            with self.assertRaises(StaleElementReferenceException):
                automation._wait_for_io_person_dialog_row(
                    driver, WebDriverWait(driver, 0.1, poll_frequency=0.001), ["測試義消"])
        query.assert_called_once()

    def test_unit_readback_waits_for_replaced_field(self):
        from selenium.common.exceptions import StaleElementReferenceException
        from selenium.webdriver.support.ui import WebDriverWait
        from app_core import civilpower_automation as automation

        driver, element = Mock(), Mock()
        driver.find_element.return_value = element
        driver.execute_script.return_value = True
        element.get_attribute.side_effect = [StaleElementReferenceException("replaced"), "新坡分隊"]
        with patch.object(automation, "_wait_for_jqx_combobox_option"):
            automation._select_jqx_combobox(
                driver, WebDriverWait(driver, 0.1, poll_frequency=0.001), "#txt_AddServeUnit", "新坡分隊")
        self.assertEqual(element.get_attribute.call_count, 2)

    def test_slow_unit_options_can_become_ready_after_twenty_seconds(self):
        from selenium.webdriver.support.ui import WebDriverWait
        from app_core import civilpower_automation as automation

        elapsed = [0.0]
        clock = Mock()
        clock.monotonic.side_effect = lambda: elapsed[0]
        clock.sleep.side_effect = lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
        driver, element = Mock(), Mock()
        driver.find_element.return_value = element
        element.is_displayed.return_value = element.is_enabled.return_value = True
        driver.execute_script.side_effect = lambda *_args: elapsed[0] >= 20
        plan = CivilpowerService(PACKAGE).validate(self.request())
        with patch("selenium.webdriver.support.wait.time", clock):
            automation._wait_for_io_form_dependencies(
                driver, WebDriverWait(driver, automation.DEFAULT_WAIT_SECONDS), plan)
        self.assertEqual(elapsed[0], 20)

    def test_persistently_replaced_person_dialog_never_saves(self):
        from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
        from selenium.webdriver.support.ui import WebDriverWait
        from app_core import civilpower_automation as automation

        driver, dialog, before_save = Mock(), Mock(), Mock()
        driver.find_elements.return_value = [dialog]
        dialog.is_displayed.side_effect = StaleElementReferenceException("replaced")
        plan = CivilpowerService(PACKAGE).validate(self.request())
        with ExitStack() as stack:
            for name in ("_wait_visible", "_select_jqx_combobox", "_wait_for_io_form_dependencies"):
                stack.enter_context(patch.object(automation, name))
            click = stack.enter_context(patch.object(automation, "_click"))
            stack.enter_context(patch.object(automation, "_find_io_record", return_value=False))
            stack.enter_context(patch.object(automation, "WebDriverWait", side_effect=lambda d, _t:
                                            WebDriverWait(d, 0.01, poll_frequency=0.001)))
            with self.assertRaises(TimeoutException):
                automation._ensure_io_record(driver, plan, plan.status, {}, cancel_check=None,
                                             require_lookup_confirmation=True, before_save=before_save)
        before_save.assert_not_called()
        self.assertNotIn("#btn_IOWorkLogAdd", [call.args[1] for call in click.call_args_list])

    def test_failure_preserves_stage_without_raw_browser_details(self):
        from selenium.common.exceptions import TimeoutException, StaleElementReferenceException
        from app_core import civilpower_automation as automation

        for exception_type in (TimeoutException, StaleElementReferenceException, RuntimeError):
            with self.subTest(exception_type=exception_type), TemporaryDirectory() as root, ExitStack() as stack:
                driver = Mock()
                stack.enter_context(patch("app_core.login_verifier.create_login_webdriver", return_value=driver))
                stack.enter_context(patch("app_core.login_verifier.configure_login_webdriver_timeouts"))
                stack.enter_context(patch.dict(sys.modules, {"ddddocr": Mock()}))
                stack.enter_context(patch.object(automation, "login_attendance"))
                def fail(_driver, _plan, _status, _checkpoint, **kwargs):
                    kwargs["progress"](automation.CIVILPOWER_STAGE_LABELS["io_person"])
                    raise exception_type("password=secret token=private")
                stack.enter_context(patch.object(automation, "_ensure_io_record", side_effect=fail))
                request = self.request()
                plan = CivilpowerService(PACKAGE).validate(request)
                with self.assertRaises(CivilpowerError) as result:
                    automation.run_attendance(Path(root), request, plan, Mock())
                self.assertEqual(result.exception.failure_stage, "io_person")
                self.assertIn("選擇義消", str(result.exception))
                self.assertNotIn("secret", str(result.exception))
                self.assertNotIn("private", str(result.exception))
                self.assertNotIn(request.password, str(result.exception))
                self.assertFalse((Path(root) / "runtime_outputs" / "civilpower").exists())
                driver.quit.assert_called_once()

    def test_existing_record_never_saves(self):
        from app_core import civilpower_automation as automation
        plan = CivilpowerService(PACKAGE).validate(self.request())
        with patch.object(automation, "_find_io_record", return_value=True), \
                patch.object(automation, "_click") as click:
            created = automation._ensure_io_record(Mock(), plan, plan.status, {}, cancel_check=None,
                                                    require_lookup_confirmation=True)
        self.assertFalse(created)
        click.assert_not_called()

    def test_ambiguous_query_never_saves(self):
        from app_core import civilpower_automation as automation
        plan = CivilpowerService(PACKAGE).validate(self.request())
        with patch.object(automation, "_find_io_record", side_effect=RuntimeError("query incomplete")), \
                patch.object(automation, "_click") as click:
            with self.assertRaises(RuntimeError):
                automation._ensure_io_record(Mock(), plan, plan.status, {}, cancel_check=None,
                                              require_lookup_confirmation=True)
        click.assert_not_called()

    def test_new_record_writes_correct_fields_and_requires_readback(self):
        from app_core import civilpower_automation as automation
        for action, status in (("到勤", "服勤"), ("退勤", "退勤")):
            plan = CivilpowerService(PACKAGE).validate(self.request(action))
            checkpoint = {}
            with self.subTest(action=action), ExitStack() as stack:
                mocked = {name: stack.enter_context(patch.object(automation, name)) for name in (
                    "WebDriverWait", "_click", "_wait_visible", "_select_jqx_combobox",
                    "_wait_for_io_form_dependencies", "_select_io_person", "_set_input",
                    "_select_option_containing", "_wait_for_io_record_form_values", "_wait_after_save")}
                query = stack.enter_context(patch.object(automation, "_find_io_record", side_effect=[False, True]))
                before = Mock()
                self.assertTrue(automation._ensure_io_record(Mock(), plan, status, checkpoint,
                    cancel_check=None, require_lookup_confirmation=True, before_save=before))
                inputs = {call.args[1]: call.args[2] for call in mocked["_set_input"].call_args_list}
                self.assertEqual(inputs, {"#txt_AddLogDate": "2026/09/23", "#txt_AddLogHour": "09",
                                          "#txt_AddLogMin": "05", "#txt_AddReason": action})
                self.assertEqual(mocked["_select_option_containing"].call_args.args[2], status)
                self.assertTrue(query.call_args.kwargs["raise_on_timeout"])
                self.assertTrue(query.call_args.kwargs.get("reload_page", True))
                before.assert_called_once()

    def test_native_save_success_is_acknowledged_before_reading_the_form(self):
        from selenium.common.exceptions import UnexpectedAlertPresentException
        from app_core import civilpower_automation as automation

        driver, wait = Mock(), Mock()
        alert = driver.switch_to.alert
        alert.text = "新增成功"
        wait.until.side_effect = lambda predicate: predicate(driver)

        def find_elements(*_args):
            if not alert.accept.called:
                raise UnexpectedAlertPresentException("fixture success")
            return []

        driver.find_elements.side_effect = find_elements
        with patch.object(automation, "_dismiss_save_success_dialog"):
            automation._wait_after_save(driver, wait, "#jqxAddWindow")
        alert.accept.assert_called_once()
        alert.accept.reset_mock()
        alert.text = "未新增成功"
        with self.assertRaisesRegex(RuntimeError, "儲存提示需人工確認"):
            automation._wait_after_save(driver, wait, "#jqxAddWindow")
        alert.accept.assert_not_called()

    def test_io_lookup_checks_event_columns_and_formal_record_identity(self):
        from app_core import civilpower_automation as automation
        plan = CivilpowerService(PACKAGE).validate(self.request())
        driver = Mock()
        header = ["", "時間", "服勤單位", "所屬單位", "姓名", "職稱", "狀態", "事由", "最後修改時間"]
        matching = ["", "115/09/23 上午 09:05:20", plan.serve_unit, plan.home_unit,
                    plan.member_name, plan.member_title, plan.status, plan.reason, "115/09/23 09:14"]
        wrong_time = matching.copy()
        wrong_time[1] = "115/09/23 09:00"
        wrong_time[-1] = "115/09/23 09:05"
        driver.execute_script.return_value = [
            {"cells": header, "ids": []},
            {"cells": wrong_time, "ids": ["80"]},
            {"cells": matching, "ids": ["91"]},
        ]
        with ExitStack() as stack:
            for name in ("_open_io_work_log", "_set_input", "_select_option_containing", "_click",
                         "_io_result_grid_signature", "_io_result_grid_sentinel"):
                stack.enter_context(patch.object(automation, name))
            expected_controls = {"#txt_Name": plan.member_name, "#txt_Date_S": plan.date_text, "#txt_Date_E": "2026/09/24"}
            stack.enter_context(patch.object(automation, "_control_value", side_effect=lambda _, selector: expected_controls[selector]))
            stack.enter_context(patch.object(automation, "_wait_for_io_query_result_grid", return_value=True))
            stack.enter_context(patch.object(automation, "_pagination_links", return_value=[]))
            self.assertEqual(automation._find_io_record(driver, plan, plan.status), "91")
            driver.execute_script.return_value[-1]["ids"] = []
            with self.assertRaises(automation._IncompleteQueryError):
                automation._find_io_record(driver, plan, plan.status)

    def test_save_readback_queries_again_if_the_first_fresh_page_has_no_match(self):
        from app_core import civilpower_automation as automation
        driver, wait = Mock(), Mock()
        plan = CivilpowerService(PACKAGE).validate(self.request())
        wait.until.side_effect = lambda check: check(driver) or check(driver)
        with patch.object(automation, "WebDriverWait", return_value=wait), \
                patch.object(automation, "_find_io_record_row", side_effect=[None, "91"]) as query:
            self.assertEqual(automation._find_io_record(driver, plan, plan.status, wait_for_match=True), "91")
        self.assertEqual(query.call_count, 2)
        self.assertTrue(all(call.kwargs["reload_page"] for call in query.call_args_list))

    def test_failed_readback_remains_pending(self):
        from app_core import civilpower_automation as automation
        plan = CivilpowerService(PACKAGE).validate(self.request())
        checkpoint = {}
        with ExitStack() as stack:
            for name in ("WebDriverWait", "_click", "_wait_visible", "_select_jqx_combobox",
                         "_wait_for_io_form_dependencies", "_select_io_person", "_set_input",
                         "_select_option_containing", "_wait_for_io_record_form_values", "_wait_after_save"):
                stack.enter_context(patch.object(automation, name))
            stack.enter_context(patch.object(automation, "_find_io_record", side_effect=[False, False]))
            with self.assertRaises(RuntimeError):
                automation._ensure_io_record(Mock(), plan, plan.status, checkpoint, cancel_check=None,
                                             require_lookup_confirmation=True)
        self.assertEqual(checkpoint["in_save_state"], "pending_verification")

    def test_pending_record_rejects_different_actor_before_browser(self):
        from app_core import civilpower_automation as automation
        with TemporaryDirectory() as root:
            request = self.request()
            plan = CivilpowerService(PACKAGE).validate(request)
            identity = json.dumps([plan.member_id, plan.date_text, plan.time_text, plan.status, plan.reason], ensure_ascii=False)
            ledger = Path(root) / "runtime_outputs" / "civilpower" / (hashlib.sha256(identity.encode()).hexdigest() + ".json")
            ledger.parent.mkdir(parents=True)
            ledger.write_text(json.dumps({"state": "pending_verification", "user_id": "other-duty"}))
            with patch("app_core.login_verifier.create_login_webdriver") as browser:
                with self.assertRaisesRegex(CivilpowerError, "原登打帳號"):
                    automation.run_attendance(Path(root), request, plan, Mock())
                browser.assert_not_called()

    def test_pending_attendance_only_reads_back_the_original_record(self):
        from app_core import civilpower_automation as automation
        for record_id in ("91", None):
            with self.subTest(record_id=record_id), TemporaryDirectory() as directory, ExitStack() as stack:
                root = Path(directory)
                request = self.request()
                plan = CivilpowerService(PACKAGE).validate(request)
                identity = json.dumps([plan.member_id, plan.date_text, plan.time_text, plan.status, plan.reason], ensure_ascii=False)
                ledger = root / "runtime_outputs" / "civilpower" / (hashlib.sha256(identity.encode()).hexdigest() + ".json")
                ledger.parent.mkdir(parents=True)
                ledger.write_text(json.dumps({"state": "pending_verification", "user_id": request.user_id}))
                stack.enter_context(patch("app_core.login_verifier.create_login_webdriver", return_value=Mock()))
                stack.enter_context(patch("app_core.login_verifier.configure_login_webdriver_timeouts"))
                stack.enter_context(patch.dict(sys.modules, {"ddddocr": Mock()}))
                stack.enter_context(patch.object(automation, "login_attendance"))
                stack.enter_context(patch.object(automation, "retain_browser_for_seconds"))
                lookup = stack.enter_context(patch.object(automation, "_find_io_record", return_value=record_id))
                add_or_save = stack.enter_context(patch.object(automation, "_click", side_effect=AssertionError("write attempted")))
                if record_id:
                    result = automation.run_attendance(root, request, plan, Mock())
                    self.assertIn("#91", result)
                    saved = json.loads(ledger.read_text(encoding="utf-8"))
                    self.assertEqual((saved["state"], saved["record_id"]), ("verified", record_id))
                else:
                    with self.assertRaises(CivilpowerError) as caught:
                        automation.run_attendance(root, request, plan, Mock())
                    self.assertEqual(caught.exception.error_code, "io_pending_verification")
                    self.assertEqual(caught.exception.failure_stage, "io_readback")
                    self.assertEqual(json.loads(ledger.read_text(encoding="utf-8"))["state"], "pending_verification")
                add_or_save.assert_not_called()
                lookup.assert_called_once()

    def test_sso_failure_keeps_oa_success_and_safe_failure_diagnostic(self):
        from selenium.common.exceptions import TimeoutException
        from app_core import civilpower_automation as automation
        with TemporaryDirectory() as root, ExitStack() as stack:
            driver = Mock()
            stack.enter_context(patch("app_core.login_verifier.create_login_webdriver", return_value=driver))
            stack.enter_context(patch("app_core.login_verifier.configure_login_webdriver_timeouts"))
            stack.enter_context(patch.dict(sys.modules, {"ddddocr": Mock()}))
            def authenticated(*_args, **kwargs):
                kwargs["before_submit"]()
            login = stack.enter_context(patch("app_core.login_verifier.run_oa_login", side_effect=authenticated))
            opened = stack.enter_context(patch.object(automation, "open_civilpower_from_oa_dashboard",
                side_effect=TimeoutException("password=secret token=private https://example.invalid/?session=secret")))
            save = stack.enter_context(patch.object(automation, "_ensure_io_record"))
            request = self.request()
            with self.assertRaises(CivilpowerError) as caught:
                automation.run_attendance(Path(root), request, CivilpowerService(PACKAGE).validate(request), Mock())
            self.assertEqual(caught.exception.failure_stage, "civilpower_open")
            self.assertEqual(caught.exception.error_code, "civilpower_sso_timeout")
            login.assert_called_once()
            opened.assert_called_once()
            save.assert_not_called()
            driver.quit.assert_called_once()
            diagnostic = json.loads((Path(root) / "runtime_outputs/browser/civilpower_failure.json").read_text(encoding="utf-8"))
            self.assertEqual(diagnostic["failure_stage"], "civilpower_open")
            self.assertEqual(diagnostic["error_code"], "civilpower_sso_timeout")
            self.assertEqual(diagnostic["login_submit_attempts"], 1)
            self.assertTrue(diagnostic["oa_authenticated"])
            self.assertEqual(diagnostic["exception_type"], "TimeoutException")
            serialized = json.dumps(diagnostic, ensure_ascii=False)
            for sensitive in ("secret", "private", "https://", request.password, request.user_id, MEMBER["name"]):
                self.assertNotIn(sensitive, serialized)

    def test_ocr_unavailable_has_safe_diagnostic_before_browser_or_submission(self):
        from app_core import civilpower_automation as automation
        with TemporaryDirectory() as root, patch.dict(sys.modules, {"ddddocr": None}), \
                patch("app_core.login_verifier.create_login_webdriver") as browser:
            request = self.request()
            with self.assertRaises(CivilpowerError) as caught:
                automation.run_attendance(Path(root), request, CivilpowerService(PACKAGE).validate(request), Mock())
            self.assertEqual(caught.exception.error_code, "oa_ocr_unavailable")
            browser.assert_not_called()
            diagnostic = json.loads((Path(root) / "runtime_outputs/browser/civilpower_failure.json").read_text(encoding="utf-8"))
            self.assertEqual(diagnostic["login_submit_attempts"], 0)
            self.assertFalse(diagnostic["oa_authenticated"])
            self.assertEqual(diagnostic["error_code"], "oa_ocr_unavailable")

    def test_standalone_execution_logs_in_verifies_keeps_browser_and_remembers_success(self):
        from app_core import civilpower_automation as automation
        with TemporaryDirectory() as root, ExitStack() as stack:
            automation.RETAINED_DRIVERS.clear()
            driver = Mock()
            browser = stack.enter_context(patch("app_core.login_verifier.create_login_webdriver", return_value=driver))
            stack.enter_context(patch("app_core.login_verifier.configure_login_webdriver_timeouts"))
            stack.enter_context(patch.dict(sys.modules, {"ddddocr": Mock()}))
            login = stack.enter_context(patch.object(automation, "login_attendance"))
            def verify(_driver, _plan, _status, checkpoint, **kwargs):
                kwargs["before_save"]()
                checkpoint["in_save_state"] = "verified"
                return True
            save = stack.enter_context(patch.object(automation, "_ensure_io_record", side_effect=verify))
            request = self.request()
            plan = CivilpowerService(PACKAGE).validate(request)
            message = automation.run_attendance(Path(root), request, plan, Mock())
            self.assertIn("已儲存並回查確認", message)
            self.assertIs(login.call_args.args[1], request)
            driver.quit.assert_not_called()
            self.assertIn(driver, automation.RETAINED_DRIVERS)
            ledger = next((Path(root) / "runtime_outputs" / "civilpower").glob("*.json"))
            self.assertEqual(json.loads(ledger.read_text())["state"], "verified")
            self.assertNotIn(request.password, ledger.read_text())
            self.assertIn("未重複新增", automation.run_attendance(Path(root), request, plan, Mock()))
            browser.assert_called_once()
            save.assert_called_once()
            automation.RETAINED_DRIVERS.remove(driver)

    def test_failed_civilpower_readback_closes_browser(self):
        from app_core import civilpower_automation as automation
        with TemporaryDirectory() as root, ExitStack() as stack:
            automation.RETAINED_DRIVERS.clear()
            driver = Mock()
            stack.enter_context(patch("app_core.login_verifier.create_login_webdriver", return_value=driver))
            stack.enter_context(patch("app_core.login_verifier.configure_login_webdriver_timeouts"))
            stack.enter_context(patch.dict(sys.modules, {"ddddocr": Mock()}))
            stack.enter_context(patch.object(automation, "login_attendance"))
            stack.enter_context(patch.object(automation, "_ensure_io_record", side_effect=RuntimeError("查詢未確認")))
            request = self.request()
            plan = CivilpowerService(PACKAGE).validate(request)
            with self.assertRaises(CivilpowerError):
                automation.run_attendance(Path(root), request, plan, Mock())
            driver.quit.assert_called_once()
            self.assertNotIn(driver, automation.RETAINED_DRIVERS)

    def test_incomplete_and_ambiguous_lookup_fail_closed(self):
        from app_core import civilpower_automation as automation
        plan = CivilpowerService(PACKAGE).validate(self.request())
        for ready, rows in ((False, []), (True, [Mock(), Mock()])):
            with self.subTest(ready=ready), ExitStack() as stack:
                for name in ("_open_io_work_log", "_set_input", "_select_option_containing",
                             "_io_result_grid_signature", "_io_result_grid_sentinel", "_click"):
                    stack.enter_context(patch.object(automation, name))
                stack.enter_context(patch.object(automation, "_same_value", return_value=True))
                stack.enter_context(patch.object(automation, "_wait_for_io_query_result_grid", return_value=ready))
                stack.enter_context(patch.object(automation, "_find_paginated_table_rows", return_value=rows))
                with self.assertRaises(RuntimeError):
                    automation._find_io_record_row(Mock(), plan, "服勤", require_query_confirmation=True)

    def test_localized_times_are_exact_to_minute(self):
        from app_core.civilpower_automation import _token_matches
        self.assertTrue(_token_matches("2026/09/23 上午 12:05:10", "2026/09/23 00:05"))
        self.assertTrue(_token_matches("2026/09/23 下午 12:05:10", "2026/09/23 12:05"))
        self.assertFalse(_token_matches("2026/09/23 下午 01:05:10", "2026/09/23 01:05"))
        self.assertTrue(_token_matches("測試義消 服勤 到勤", "服勤"))
        self.assertTrue(_token_matches("測試義消 退勤 退勤", "退勤"))
        self.assertFalse(_token_matches("測試義消 服勤 到勤", "退勤"))

    @patch("app_core.login_verifier.personal_oa_ready", new=lambda _uid: True)
    def test_controller_runs_in_background_and_rejects_double_submit(self):
        from PySide6.QtWidgets import QApplication
        from PySide6.QtTest import QTest
        from app_core.session import LoginSession, SessionState
        from qt_app.controllers.civilpower_controller import CivilpowerController
        app = QApplication.instance() or QApplication([])
        state = SessionState()
        state.session = LoginSession("1", "duty1", "fake", verified=True, login_method="manual", operator_confirmed=True, actor_name="測試")
        runner = Mock(return_value="已儲存並回查確認。")
        controller = CivilpowerController(state, CivilpowerService(PACKAGE, runner=runner))
        controller._members = [MEMBER]
        controller.prepareRun("2026-09-23", "09:05", "m1", "到勤")
        controller.confirmRun()
        controller.confirmRun()
        for _ in range(100):
            QTest.qWait(10)
            if not controller.isRunning:
                break
        self.assertFalse(controller.isRunning)
        runner.assert_called_once()
        self.assertIn("已儲存", controller.statusText)
        controller.shutdown()

    @patch("app_core.login_verifier.personal_oa_ready", new=lambda _uid: True)
    def test_controller_freezes_actor_and_rejects_changed_confirmation(self):
        from PySide6.QtWidgets import QApplication
        from app_core.session import LoginSession, SessionState
        from qt_app.controllers.civilpower_controller import CivilpowerController
        app = QApplication.instance() or QApplication([])
        state = SessionState()
        state.session = LoginSession("1", "duty1", "secret1", verified=True, login_method="manual", operator_confirmed=True, actor_name="甲")
        controller = CivilpowerController(state, CivilpowerService(PACKAGE))
        controller._members = [MEMBER]
        controller.prepareRun("2026-09-23", "09:05", "m1", "到勤")
        self.assertIn("甲", controller.confirmationSummary)
        state.session = LoginSession("2", "duty2", "secret2", verified=True, login_method="manual", operator_confirmed=True, actor_name="乙")
        with patch.object(controller, "_start_job") as start:
            controller.confirmRun()
            start.assert_not_called()
        self.assertIn("已變更", controller.statusText)
        controller.prepareRun("2026-09-23", "09:05", "m1", "退勤")
        with patch.object(controller, "_start_job") as start:
            controller.confirmRun()
            request = start.call_args.args[0]
        state.clear_session()
        self.assertEqual(request.user_id, "duty2")
        self.assertEqual(request.action, "退勤")

    @patch("app_core.login_verifier.personal_oa_ready", new=lambda _uid: True)
    def test_controller_keeps_safe_failure_code_and_frozen_run_context(self):
        from PySide6.QtTest import QTest
        from app_core.session import LoginSession, SessionState
        from qt_app.controllers.civilpower_controller import CivilpowerController
        state = SessionState()
        state.session = LoginSession("1", "duty1", "fake", verified=True, login_method="manual", operator_confirmed=True, actor_name="測試")
        runner = Mock(side_effect=CivilpowerError("入口網帳密已遭拒絕。", failure_stage="login",
                                                error_code="oa_credentials_rejected"))
        controller = CivilpowerController(state, CivilpowerService(PACKAGE, runner=runner))
        controller._members = [MEMBER]
        try:
            controller.prepareRun("2026-11-01", "09:05", "m1", "到勤")
            controller.confirmRun()
            for _ in range(100):
                QTest.qWait(10)
                if not controller.isRunning:
                    break
            self.assertFalse(controller.isRunning)
            self.assertEqual(controller.failureCode, "oa_credentials_rejected")
            self.assertEqual(controller.failureStage, "login")
            self.assertEqual(controller.run_context, {"target_date": "2026-11-01", "time_text": "09:05",
                                                      "action": "到勤", "member_name": "測試義消"})
            controller.prepareRun("2026-11-02", "10:10", "m1", "退勤")
            self.assertEqual(controller.run_context["target_date"], "2026-11-01")
            runner.side_effect = None
            runner.return_value = "已確認。"
            controller.confirmRun()
            self.assertEqual(controller.failureCode, "unknown")
            for _ in range(100):
                QTest.qWait(10)
                if not controller.isRunning:
                    break
            self.assertEqual(controller.run_context, {"target_date": "2026-11-02", "time_text": "10:10",
                                                      "action": "退勤", "member_name": "測試義消"})
        finally:
            controller.shutdown()

    def test_personal_consent_follows_verified_handoff_without_submitting(self):
        from app_core.session import LoginSession, SessionState
        from qt_app.controllers.civilpower_controller import CivilpowerController
        state = SessionState()
        controller = CivilpowerController(state, Mock())
        with patch("app_core.login_verifier.personal_oa_ready") as ready, patch.object(controller, "_start_job") as start:
            for method in ("manual", "automatic"):
                state.session = LoginSession("1", "duty1", "fake", verified=True, login_method=method)
                ready.return_value = True
                self.assertFalse(controller.isPaused)
                ready.assert_called_with("duty1")
                self.assertFalse(state.session.operator_confirmed)
                controller.confirmRun()
                start.assert_not_called()
                ready.return_value = False
                self.assertTrue(controller.isPaused)
                controller.prepareRun("2026-09-23", "09:05", "m1", "到勤")
                controller.confirmRun()
                start.assert_not_called()
            state.session = LoginSession("2", "duty2", "fake", verified=True, login_method="automatic")
            self.assertTrue(controller.isPaused)
            ready.assert_called_with("duty2")

    def test_handoff_rechecks_authorization_and_generation_during_request(self):
        from types import SimpleNamespace
        from app_core.session import LoginSession, SessionState
        from qt_app.controllers.civilpower_controller import CivilpowerController

        state = SessionState()
        state.session = LoginSession("1", "duty1", "fake", verified=True, login_method="automatic")
        controller = CivilpowerController(state, Mock())
        controller._generation = state.generation
        request = SimpleNamespace(user_id="duty1", actor_no="1")
        with patch("app_core.login_verifier.personal_oa_ready", return_value=True) as ready:
            self.assertTrue(controller.current_request(request))
            ready.return_value = False
            self.assertFalse(controller.current_request(request))
            ready.return_value = True
            state.session = LoginSession("2", "duty2", "fake", verified=True, login_method="automatic")
            self.assertFalse(controller.current_request(request))
            state.session = LoginSession("1", "duty1", "fake", verified=True, login_method="automatic")
            self.assertFalse(controller.current_request(request))

    def test_read_only_controller_never_starts_network_or_browser(self):
        from PySide6.QtWidgets import QApplication
        from app_core.session import SessionState
        from qt_app.controllers.civilpower_controller import CivilpowerController
        app = QApplication.instance() or QApplication([])
        controller = CivilpowerController(SessionState(), Mock(), read_only_acceptance=True)
        with patch.object(controller, "_start_job") as start:
            controller.loadDefaults()
            controller.refreshRoster()
            controller.prepareRun("2026-09-23", "09:05", "m1", "到勤")
            controller.confirmRun()
            start.assert_not_called()

    def test_logout_requires_confirmation_and_cancel_preserves_session(self):
        from PySide6.QtCore import QObject, QPointF, Qt, QMetaObject
        from PySide6.QtTest import QTest
        from app_core.session import LoginSession
        from app_core.credential_repository import CredentialRepository
        from app_core.schedule_repository import ScheduleRepository
        from qt_app.controllers.app_controller import AppController
        from qt_app.main import create_engine

        with TemporaryDirectory() as root_dir:
            controller = AppController(
                repository=CredentialRepository(Path(root_dir) / "accounts.json", "test", None),
                schedule_repository=ScheduleRepository(Path(root_dir)),
                read_only_acceptance=True)
            controller._session_state.session = LoginSession("1", "fixture", "fake", verified=True)
            engine = create_engine(controller)
            root = engine.rootObjects()[0]
            root.show()
            try:
                QTest.qWait(100)
                button = root.findChild(QObject, "logoutButton")
                dialog = root.findChild(QObject, "logoutConfirmation")
                self.assertIsNotNone(dialog)
                point = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()
                with patch.object(controller, "_begin_session_logout") as logout:
                    QTest.mouseClick(root, Qt.LeftButton, Qt.NoModifier, point)
                    QTest.qWait(100)
                    self.assertTrue(dialog.property("visible"))
                    logout.assert_not_called()
                    QMetaObject.invokeMethod(dialog, "reject")
                    QTest.qWait(100)
                    self.assertTrue(controller.sessionController.isLoggedIn)
                    logout.assert_not_called()
                    QTest.mouseClick(root, Qt.LeftButton, Qt.NoModifier, point)
                    QTest.qWait(100)
                    QMetaObject.invokeMethod(dialog, "accept")
                    logout.assert_called_once()
                    self.assertEqual(logout.call_args.args, ("",))
            finally:
                root.hide()
                controller.shutdown()
                engine.deleteLater()

    @patch("qt_app.controllers.civilpower_controller.CivilpowerController._operator_ready", new=lambda _: True)
    def test_native_cards_and_attendance_panel_render_at_existing_width(self):
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtTest import QTest
        from app_core.session import LoginSession
        from app_core.credential_repository import CredentialRepository
        from app_core.schedule_repository import ScheduleRepository
        from qt_app.controllers.app_controller import AppController
        from qt_app.main import create_engine
        app = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as root_dir:
            controller = AppController(
                repository=CredentialRepository(Path(root_dir) / "accounts.json", "test", None),
                schedule_repository=ScheduleRepository(Path(root_dir)),
                read_only_acceptance=True)
            controller._session_state.session = LoginSession("1", "fixture", "fake", verified=True, actor_name="測試值班員")
            engine = create_engine(controller)
            self.assertTrue(engine.rootObjects())
            root = engine.rootObjects()[0]
            root.show()
            QTest.qWait(150)
            def find(name):
                stack = [root.contentItem()]
                while stack:
                    item = stack.pop()
                    if item.objectName() == name:
                        return item
                    stack.extend(item.childItems())
                self.fail("Missing visual: " + name)
            left, right = find("dailyMonthlyOperationCard"), find("otherToolsCard")
            self.assertEqual(root.width(), 550)
            self.assertAlmostEqual(left.height(), right.height(), delta=1)
            self.assertGreater(right.x(), left.x() + left.width())
            self.assertLessEqual(right.x() + right.width(), left.parentItem().width() + 1)
            for name in ("quickDutySheetToolButton", "quickDailyVehicleToolButton", "quickRestTimeToolButton",
                         "quickMonthlyBaseToolButton", "quickRescueVideoToolButton", "quickCivilpowerToolButton"):
                button = find(name)
                self.assertGreater(button.width(), 75)
                self.assertTrue(button.isVisible())
            panel = find("civilpowerDialog")
            button = find("quickCivilpowerToolButton")
            # Enable only the fixture's entry button; the controller remains read-only.
            button.setProperty("enabled", True)
            point = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()
            QTest.mouseClick(root, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
            button.setProperty("enabled", False)
            QTest.qWait(250)
            self.assertTrue(panel.property("opened"))
            self.assertGreater(root.width(), 550)
            self.assertFalse(find("civilpowerSubmitButton").isEnabled())
            self.assertEqual(find("civilpowerHomeUnitField").property("text"), "大園救護分隊")
            self.assertTrue(find("civilpowerDateCalendarButton").isVisible())
            self.assertTrue(find("civilpowerTimeClockButton").isVisible())
            controller.civilpowerController._roster_loaded({"members": [{**MEMBER, "label": "★ 測試義消"}],
                                                           "cached": False, "last_success_at": "2026-09-23T09:00:00"})
            QTest.qWait(20)
            self.assertEqual(find("civilpowerMemberCombo").property("currentIndex"), -1)
            preview = os.environ.get("CIVILPOWER_PREVIEW_PATH")
            if preview:
                target = Path(preview)
                target.parent.mkdir(parents=True, exist_ok=True)
                self.assertTrue(root.grabWindow().save(str(target)))
            root.hide()
            controller.shutdown()
            engine.deleteLater()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
