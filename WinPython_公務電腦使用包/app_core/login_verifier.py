# -*- coding: utf-8 -*-
"""UI-independent duty-system login verification and driver ownership."""

from __future__ import annotations

from app_core import site_observation as _site
import base64
import hmac
import json
import os
import re
import struct
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, quote_plus, urlsplit, urlunsplit
from uuid import uuid4


DEFAULT_PAGE_LOAD_TIMEOUT_SECONDS = 45
DEFAULT_SCRIPT_TIMEOUT_SECONDS = 30


LOGIN_PAGE_LOAD_MESSAGES = {
    'website_dns_failed': '勤務網站暫時無法開啟：找不到伺服器 IP 位址（DNS 解析失敗）。請確認網路連線，稍後重新登入。',
    'website_offline': '勤務網站暫時無法開啟：目前網路未連線。請恢復網路後重新登入。',
    'website_timeout': '勤務網站讀取逾時，請確認網路與網站狀態，稍後重新登入。',
    'website_certificate_failed': '勤務網站無法開啟：安全憑證驗證失敗。請確認電腦日期時間或通知管理人員。',
    'website_connection_failed': '勤務網站暫時無法開啟：網站連線失敗或已中斷。請確認網路與網站狀態，稍後重新登入。',
}


CAPTURE_ERROR_MESSAGES = {
    'driver_unavailable': '瀏覽器尚未建立或已無法使用，無法擷取截圖。',
    'frame_context_failed': '無法切回主頁面，未執行截圖。',
    'redaction_rejected': '欄位或文字遮蔽檢查未通過，未執行截圖。',
    'redaction_failed': '遮蔽頁面時發生錯誤，未執行截圖。',
    'screenshot_failed': '瀏覽器擷取截圖時發生錯誤。',
    'invalid_image': '瀏覽器未回傳有效的 PNG 圖片。',
    'image_oversize': '圖片尺寸或容量超過保存限制。',
    'server_image_rejected': '後台圖片安全或格式驗證未通過，未保存截圖。',
}
CAPTURE_ERROR_TYPES = frozenset({
    'Error', 'TypeError', 'ValueError', 'RuntimeError', 'TimeoutError', 'AttributeError',
    'SecurityError', 'InvalidStateError', 'WebDriverException', 'TimeoutException',
    'JavascriptException', 'UnexpectedAlertPresentException', 'NoSuchWindowException',
    'InvalidSessionIdException', 'NoSuchFrameException', 'StaleElementReferenceException',
    'InvalidArgumentException',
})


def _capture_failed(diagnostic: dict, code: str, error_type: object = '') -> dict:
    diagnostic.update(
        capture_error_code=code, capture_error=CAPTURE_ERROR_MESSAGES[code],
        capture_error_type=error_type if isinstance(error_type, str) and error_type in CAPTURE_ERROR_TYPES else '',
    )
    return diagnostic


class LoginVerificationError(RuntimeError):
    """Safe login error that may be shown to the operator."""

    def __init__(self, message: str, *, login_diagnostic: dict | None = None, reason_code: str = 'login_failed') -> None:
        super().__init__(message)
        self.login_diagnostic = dict(login_diagnostic or {})
        self.reason_code = reason_code


LOGIN_DIAGNOSTIC_PROBE_SCRIPT = r"""
// login-diagnostic-probe: never read form values or raw HTML.
const texts = [];
let passwordFields = 0;
function read(doc) {
  const view = doc.defaultView;
  const visible = el => {
    const style = view.getComputedStyle(el);
    return el.getClientRects().length > 0 && style.display !== 'none' && style.visibility !== 'hidden';
  };
  passwordFields += Array.from(doc.querySelectorAll('input[type="password"]')).filter(visible).length;
  const walker = doc.createTreeWalker(doc.body || doc.documentElement, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const node = walker.currentNode;
    const el = node.parentElement;
    if (!el || el.closest('input,textarea,select,[contenteditable],script,style') || !visible(el)) continue;
    texts.push(node.nodeValue || '');
  }
  for (const frame of doc.querySelectorAll('frame,iframe')) {
    try { if (frame.contentDocument) read(frame.contentDocument); } catch (_) {}
  }
}
read(document);
return {page_text: texts.join('\n').slice(0, 12000), password_fields: passwordFields};
"""


LOGIN_DIAGNOSTIC_REDACT_SCRIPT = r"""
// login-diagnostic-redact: a strict true is required before taking a screenshot.
const rejected = {ok:false, error_code:'redaction_rejected', error_type:''};
if (window.top !== window) return rejected;
const secrets = arguments[0].filter(Boolean).sort((a, b) => b.length - a.length);
function redact(value) {
  let text = String(value || '');
  for (const secret of secrets) {
    const escaped = secret.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    text = text.replace(new RegExp(escaped, 'gi'), '[已遮蔽]');
  }
  text = text.replace(/https?:\/\/[^\s<>"']+/gi, value => {
    try { const url = new URL(value); return url.origin + url.pathname; } catch (_) { return '[已遮蔽網址]'; }
  });
  return text.replace(/((?:password|passwd|pwd|token|secret|cookie|authorization|session[_-]?id|api[_-]?key|密碼|帳號)["']?\s*[:=：]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n,;]+)/gi, '$1[已遮蔽]');
}
try {
  const style = document.createElement('style');
  style.textContent = '*::before,*::after { content:none!important; }';
  document.documentElement.appendChild(style);
  const clearedControls = new Set();
  for (const el of document.querySelectorAll('*')) {
    const generatedContent = ['::before', '::after'].some(pseudo => {
      const content = window.getComputedStyle(el, pseudo).content;
      return content && !['none', 'normal', '""', "''"].includes(content);
    });
    if (el.matches('input,textarea,select,[contenteditable],frame,iframe,object,embed,canvas,video') ||
        el.shadowRoot || el.localName.includes('-') || generatedContent) {
      el.style.setProperty('display', 'none', 'important');
      if ('value' in el) el.value = '';
      if (el.matches('input,textarea,select')) clearedControls.add(el);
    }
    for (const name of ['title', 'alt', 'placeholder', 'aria-label', 'value']) {
      if (el.hasAttribute(name)) el.setAttribute(name, redact(el.getAttribute(name)));
    }
  }
  const visibleTextNodes = [];
  const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const node = walker.currentNode;
    const el = node.parentElement;
    if (!el || el.closest('script,style')) continue;
    node.nodeValue = redact(node.nodeValue);
    if (el.getClientRects().length && window.getComputedStyle(el).visibility !== 'hidden') visibleTextNodes.push(node);
  }
  const emptyFieldLabels = new Set();
  const isFieldLabel = value => /^(?:(?:帳\s*號|密\s*碼|account|username|password)\s*[:：]\s*)+$/i.test(String(value || '').trim());
  for (const control of clearedControls) {
    const row = control.closest('tr,label') || control.parentElement;
    if (!row || row === document.body || !isFieldLabel(row.innerText)) continue;
    const controls = Array.from(row.querySelectorAll('input,textarea,select'));
    if (!controls.length || !controls.every(el => clearedControls.has(el))) continue;
    for (const node of visibleTextNodes) {
      if (row.contains(node.parentElement) && isFieldLabel(node.nodeValue)) emptyFieldLabels.add(node);
    }
  }
  // Only proven empty form labels are excluded. Unassociated labels/values still
  // undergo both adjacent-node and cross-line checks, including unknown tokens.
  const verificationTexts = visibleTextNodes.filter(node => !emptyFieldLabels.has(node)).map(node => node.nodeValue);
  for (const separator of ['', '\n']) {
    const rendered = verificationTexts.join(separator);
    if (redact(rendered) !== rendered) return rejected;
  }
  return {ok:true};
} catch (error) { return {ok:false, error_code:'redaction_failed', error_type:error.name}; }
"""


def _safe_login_url(value: str) -> str:
    try:
        parts = urlsplit(str(value or ''))
        if parts.scheme not in {'http', 'https'} or not parts.hostname:
            return ''
        host = parts.hostname
        if ':' in host:
            host = f'[{host}]'
        if parts.port is not None:
            host += f':{parts.port}'
        return urlunsplit((parts.scheme, host, parts.path, '', ''))[:320]
    except (TypeError, ValueError):
        return ''


def _safe_login_text(value: object, secrets: tuple[str, ...], limit: int) -> str:
    text = str(value or '')
    text = re.sub(r'https?://[^\s<>"\']+', lambda match: _safe_login_url(match.group()), text, flags=re.I)
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = re.sub(re.escape(secret), '[已遮蔽]', text, flags=re.I)
    text = re.sub(r'''((?:password|passwd|pwd|token|secret|cookie|authorization|session[_-]?id|api[_-]?key|密碼|帳號)["']?\s*[:=：]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n,;]+)''',
                  r'\1[已遮蔽]', text, flags=re.I)
    return text[:limit]


def _password_change_required(text: str, password_fields: int = 0) -> bool:
    compact = re.sub(r'\s+', '', text).lower()
    expired_pattern = r'密碼(?:有效期限?|使用期限)?(?:已經|已)?(?:到期|過期|逾期)|password.{0,20}expired'
    explicit = re.search(
        r'密碼(?:有效期限?|使用期限)?(?:已經|已)?(?:到期|過期|逾期)|'
        r'密碼(?:必須|須|需)(?:更換|變更|修改|更新|重設)|'
        r'(?:必須|請先|須先|需先|強制|請立即|請您|請).{0,12}(?:更換|變更|修改|更新|重設|重新設定)密碼|'
        r'password.{0,20}expired|passwordmustbechanged|(?:must|please|requiredto).{0,20}(?:change|reset|update).{0,10}password',
        compact,
    )
    form = password_fields >= 2 and re.search(r'(?:修改|更換|變更|更新|設定|重設).{0,8}(?:新)?密碼|新密碼|changepassword|newpassword', compact)
    mandatory = re.search(
        r'密碼(?:必須|須|需)(?:更換|變更|修改|更新|重設)|'
        r'(?:必須|請先|須先|需先|強制|請立即).{0,12}(?:更換|變更|修改|更新|重設|重新設定)密碼|'
        r'passwordmustbechanged|(?:must|requiredto).{0,20}(?:change|reset|update).{0,10}password', compact,
    )
    if re.search(r'定期|將於|將在|日後|天後|尚未到期|notexpired|expiresin', compact):
        explicit = re.search(expired_pattern, compact)
        if 'notexpired' in compact:
            explicit = None
    return bool(explicit or mandatory or form)


def _login_page_probe(driver: Any) -> dict:
    try:
        _site.probe(driver, "login_verifier._login_page_probe.1")
        result = driver.execute_script(LOGIN_DIAGNOSTIC_PROBE_SCRIPT)
        return result if isinstance(result, dict) else {}
    except Exception:
        return {}


def _login_failure_code(error: Exception, *, page_text: str = '') -> str:
    from duty_rehearsal import is_duty_session_expired

    text = str(error or '')
    if getattr(error, 'error_code', '') == 'session_expired' or is_duty_session_expired(text + '\n' + page_text):
        return 'session_expired'
    network_error = re.search(r'\bnet::(ERR_[A-Z0-9_]+)\b', text, re.I)
    if not network_error and re.search(
        r'無法連上這個網站|無法存取這個網站|(?:你|您)的連線不是私人連線|'
        r'this site can.t be reached|your connection is not private', page_text, re.I,
    ):
        network_error = re.search(r'\b(ERR_[A-Z0-9_]+)\b', page_text, re.I)
    if network_error:
        code = network_error.group(1).upper()
        if code == 'ERR_NAME_NOT_RESOLVED' or code.startswith('ERR_DNS_'):
            return 'website_dns_failed'
        if code == 'ERR_INTERNET_DISCONNECTED':
            return 'website_offline'
        if code in {'ERR_TIMED_OUT', 'ERR_CONNECTION_TIMED_OUT'}:
            return 'website_timeout'
        if code.startswith(('ERR_CERT_', 'ERR_SSL_')):
            return 'website_certificate_failed'
        return 'website_connection_failed'
    if isinstance(error, LoginVerificationError) and error.reason_code != 'login_failed':
        return error.reason_code
    if _password_change_required(text):
        return 'password_change_required'
    if getattr(error, 'diagnostic_category', ''):
        return 'browser_start_failed'
    if isinstance(error, TimeoutError) or 'timeout' in type(error).__name__.lower():
        return 'login_timeout'
    if re.search(r'帳號.{0,8}密碼.{0,8}(?:有誤|錯誤|不正確)|invalid.{0,12}(?:credential|password)|incorrect.{0,12}password', text, re.I):
        return 'invalid_credentials'
    return 'login_failed'


def capture_login_diagnostic(
    driver: Any, reason: str, *, user_id: str = '', password: str = '',
    stage: str = 'login', reason_code: str = 'login_failed', capture_screenshot: bool = True,
) -> dict:
    """Best-effort, bounded failure evidence; never expose raw HTML or input values."""
    secrets = tuple({variant for secret in (user_id, password) if secret
                     for variant in (secret, quote(secret, safe=''), quote_plus(secret, safe=''))})
    diagnostic = {
        'reason_code': reason_code, 'stage': stage,
        'reason': _safe_login_text(reason, secrets, 600),
        'page_url': '', 'page_title': '', 'page_text': '',
        'captured_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'capture_status': 'unavailable', 'image_redacted': False,
        'capture_error_code': '', 'capture_error': '', 'capture_error_type': '',
    }
    if driver is None:
        return _capture_failed(diagnostic, 'driver_unavailable')
    top_level = False
    try:
        driver.switch_to.default_content()
        top_level = True
    except Exception as exc:
        _capture_failed(diagnostic, 'frame_context_failed', type(exc).__name__)
    probe = _login_page_probe(driver)
    diagnostic['page_text'] = _safe_login_text(probe.get('page_text'), secrets, 4000)
    for key, attribute, limit in (('page_url', 'current_url', 320), ('page_title', 'title', 160)):
        try:
            value = getattr(driver, attribute, '')
            if key == 'page_url':
                value = _safe_login_url(value)
            diagnostic[key] = _safe_login_text(value, secrets, limit)
        except Exception:
            pass
    if not top_level or not capture_screenshot:
        return diagnostic
    try:
        redaction = driver.execute_script(LOGIN_DIAGNOSTIC_REDACT_SCRIPT, list(secrets))
    except Exception as exc:
        return _capture_failed(diagnostic, 'redaction_failed', type(exc).__name__)
    if redaction is not True:
        if not (isinstance(redaction, dict) and redaction.get('ok') is True
                and isinstance(redaction.get('error_code', ''), str) and redaction.get('error_code', '') == ''):
            code, error_type = 'redaction_rejected', ''
            if isinstance(redaction, dict):
                if redaction.get('error_code') == 'redaction_failed':
                    code = 'redaction_failed'
                error_type = redaction.get('error_type', '')
            return _capture_failed(diagnostic, code, error_type)
    try:
        png = driver.get_screenshot_as_png()
    except Exception as exc:
        return _capture_failed(diagnostic, 'screenshot_failed', type(exc).__name__)
    if not isinstance(png, bytes):
        return _capture_failed(diagnostic, 'invalid_image')
    if len(png) > 512 * 1024:
        diagnostic['capture_status'] = 'oversize'
        return _capture_failed(diagnostic, 'image_oversize')
    if len(png) < 33 or png[:8] != b'\x89PNG\r\n\x1a\n' or png[12:16] != b'IHDR':
        return _capture_failed(diagnostic, 'invalid_image')
    width, height = struct.unpack('>II', png[16:24])
    if not (0 < width <= 4096 and 0 < height <= 4096 and width * height <= 4194304):
        diagnostic['capture_status'] = 'oversize'
        return _capture_failed(diagnostic, 'image_oversize')
    diagnostic.update(capture_status='captured', image_redacted=True,
                      image_png=base64.b64encode(png).decode('ascii'),
                      capture_error_code='', capture_error='', capture_error_type='')
    return diagnostic


_MFA_STATE_SCRIPT = r"""
// sinposmart-mfa: return a state only, never field contents, URLs or page text.
if (!document.body || document.readyState === 'loading') return 'loading';
const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
const inputs = Array.from(document.querySelectorAll('input:not([type=hidden])')).filter(visible);
const otp = /^(?:txt)?(?:otp|totp|mfa|2fa|onetimepassword)(?:code|token|input|[0-9])?$/i;
const codeField = inputs.some(el => {
    if (el.id === 'ga_2fa_pincode' || el.name === 'ga_2fa_pincode') return true;
    if (/captcha/i.test(el.id + ' ' + el.name) ||
        (el.id === 'verify_code' && document.getElementById('checkcodeImg'))) return false;
    return /(?:^|\s)one-time-code(?:\s|$)/i.test(el.autocomplete) ||
        [el.name, el.id].some(key => otp.test((key || '').replace(/[-_]/g, '')));
});
const text = document.body.innerText.slice(0, 12000);
const prompt = /(?:二|兩|2|雙|多)(?:階段|步驟|因子|因素|重)(?:身分|身份)?(?:驗證|認證)|動態(?:密碼|驗證碼|碼)|一次性(?:密碼|驗證碼)|\b(?:OTP|TOTP|MFA|2FA)\b|two[- ](?:factor|step) (?:authentication|verification)/i;
const request = /請.{0,20}(?:輸入|驗證|核准|批准|確認登入|開啟驗證器)|驗證器.{0,12}(?:代碼|驗證碼)|(?:enter|approve|check).{0,32}(?:code|request|phone|app)/i;
const login = inputs.some(el => el.type === 'password' || el.id === '_txtUsername' || el.id === 'login_name');
// The setup wizard shows all three step names, including 綁定完成, on every step.
const compact = text.replace(/\s+/g, '');
if (/綁定完成[，,。]?即將導向/.test(compact)) return 'loading';
const setup = /動態密碼綁定.*(?:行動裝置下載APP|綁定裝置)|新增TOTP動態密碼|掃描完畢請輸入動態碼/i.test(compact);
const explicit = /請輸入.{0,20}(?:一次性密碼|動態密碼|動態碼|OTP|TOTP)|enter (?:your )?one[- ]time (?:password|code)/i.test(text);
const challenge = codeField || setup || explicit || (!login && prompt.test(text) && request.test(text));
if ((challenge || (!login && prompt.test(text))) &&
    /(?:驗證碼?|認證碼?|動態密碼|動態碼|OTP).{0,8}(?:有誤|錯誤|失敗|過期|無效)|(?:invalid|incorrect|expired) (?:otp|code)/i.test(text)) return 'rejected';
if (!setup && ['login_name', 'password', 'ga_2fa_pincode', 'verify_code'].every(
        id => inputs.filter(el => el.id === id).length === 1)) return 'oa_totp';
if (challenge) return 'challenge';
if (login) return 'login';
return text.trim() ? 'clear' : 'loading';
"""


OA_ACCESS_MESSAGES = {
    "oa_access_paused": "入口網自動作業已暫停，請等候管理人員恢復。",
    "mfa_required": "入口網要求二階段認證，已停止自動登入，請由授權人員處理。",
    "mfa_unconfirmed": "入口網驗證畫面無法確認，已停止自動登入。",
}


def valid_oa_access(value: Any) -> bool:
    return (isinstance(value, dict) and set(value) == {"revision", "paused"}
            and type(value["paused"]) is bool and isinstance(value["revision"], str)
            and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                             value["revision"]) is not None)


def _oa_access_path(package_root: Path | None) -> Path:
    root = Path(package_root) if package_root is not None else Path(__file__).resolve().parents[1]
    return root / "runtime_outputs" / "oa_access.json"


def load_oa_access(package_root: Path | None = None) -> dict | None:
    """No setting on legacy installations. An unreadable setting must not enable OA."""
    try:
        with _oa_access_path(package_root).open("rb") as source:
            raw = source.read(513)
    except FileNotFoundError:
        return None
    value = json.loads(raw.decode("utf-8")) if len(raw) <= 512 else None
    if not valid_oa_access(value):
        raise ValueError("入口網控制狀態無法確認。")
    return value


def oa_access_paused(package_root: Path | None = None) -> bool:
    try:
        state = load_oa_access(package_root)
    except (ValueError, OSError):
        return True
    return state is not None and state["paused"]


class OAAccessStopped(LoginVerificationError, InterruptedError):
    """The separately installed overtime client propagates only InterruptedError across a batch."""


def _check_oa_access() -> None:
    if oa_access_paused():
        raise OAAccessStopped(OA_ACCESS_MESSAGES["oa_access_paused"], reason_code="oa_access_paused")


_notice_otp_gate: ContextVar[tuple[Callable[[], bool], Callable[[], bool]] | None] = ContextVar(
    "notice_otp_gate", default=None)


@contextmanager
def notice_otp_confirmation(confirm: Callable[[], bool], active: Callable[[], bool]):
    """Only a notice job on this thread can ask to use the station's factor."""
    binding = _notice_otp_gate.set((confirm, active))
    try:
        yield
    finally:
        _notice_otp_gate.reset(binding)


def notice_login_in_scope() -> bool:
    """Check ownership without consuming the notice job's single submission."""
    return _notice_otp_gate.get() is not None


_personal_oa_scope = ContextVar("personal_oa_scope", default=None)


def personal_oa_ready(user_id: str) -> bool:
    from app_core.credential_repository import personal_totp_record
    from qt_app.controllers.alarm_controller import is_active_windows_console

    return (not oa_access_paused() and is_active_windows_console()
            and personal_totp_record(user_id)[0] == "saved")


@contextmanager
def personal_oa_authorization(service: str, user_id: str, active: Callable[[], bool]):
    """Confine authorization to one employee and one request on the calling thread."""
    from app_core.credential_repository import personal_account_id

    account = personal_account_id(user_id)
    if (service not in ("civilpower", "overtime") or not callable(active)
            or _notice_otp_gate.get() is not None or _personal_oa_scope.get() is not None):
        raise OAAccessStopped(OA_ACCESS_MESSAGES["mfa_required"], reason_code="mfa_required")
    binding = _personal_oa_scope.set((account, active))
    try:
        yield
    finally:
        _personal_oa_scope.reset(binding)


def _notice_totp(key: bytes, now: float) -> str:
    # RFC 6238, 30-second SHA-1 profile with six decimal digits.
    digest = hmac.digest(key, struct.pack(">Q", int(now) // 30), "sha1")
    value = struct.unpack_from(">I", digest, digest[-1] & 15)[0] & 0x7fffffff
    return f"{value % 1_000_000:06d}"


def _notice_otp_key(user_id: str) -> bytes | None:
    from app_core.credential_repository import load_oa_totp_secret

    return load_oa_totp_secret(user_id)


_NOTICE_FORM_SCRIPT = """
// sinposmart-notice-form: check the current account and form, return only a boolean.
if (window.top !== window || location.origin !== 'https://oa.tyfd.gov.tw' ||
    location.pathname !== '/login.php') return false;
const ids = ['login_name', 'password', 'ga_2fa_pincode', 'verify_code', 'loginBtn'];
const fields = ids.map(id => document.getElementById(id));
if (fields.some((el, i) => !el || document.querySelectorAll('#' + ids[i]).length !== 1 ||
    !el.getClientRects().length || el.disabled || el.readOnly ||
    getComputedStyle(el).visibility === 'hidden' || el.form !== fields[0].form)) return false;
const form = fields[0].form;
if (form && new URL(form.action, location.href).origin !== location.origin) return false;
if (fields[4].formAction && new URL(fields[4].formAction, location.href).origin !== location.origin)
    return false;
return fields[0].value === arguments[0] && fields[1].type === 'password' &&
    fields[2].tagName === 'INPUT' && fields[2].type !== 'hidden';
"""


def _require_notice_otp(ok: bool) -> None:
    _check_oa_access()
    if not ok:
        raise OAAccessStopped(OA_ACCESS_MESSAGES["mfa_required"], reason_code="mfa_required")


def _oa_second_factor_state(driver: Any) -> str:
    try:
        state = driver.execute_script(_MFA_STATE_SCRIPT)
    except Exception:
        raise OAAccessStopped(OA_ACCESS_MESSAGES["mfa_unconfirmed"], reason_code="mfa_unconfirmed") from None
    if state in ("challenge", "rejected"):
        raise OAAccessStopped(OA_ACCESS_MESSAGES["mfa_required"], reason_code="mfa_required")
    return state


def _oa_second_factor_pending(driver: Any) -> bool:
    state = _oa_second_factor_state(driver)
    if state == "oa_totp":
        raise OAAccessStopped(OA_ACCESS_MESSAGES["mfa_required"], reason_code="mfa_required")
    return state == "loading"


def apply_oa_access(package_root: Path, value: Any) -> None:
    if not valid_oa_access(value):
        return
    path = _oa_access_path(package_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("oa-access-" + uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


OA_LOGIN_FAILURE_MESSAGES = {
    **OA_ACCESS_MESSAGES,
    "oa_ocr_unavailable": "通報驗證碼辨識元件未就緒，請確認公務電腦執行環境。",
    "oa_captcha_not_ready": "通報驗證碼圖片尚未完整載入，未送出登入。",
    "oa_captcha_unrecognized": "通報驗證碼未能辨識，未送出登入。",
    "oa_captcha_ocr_failed": "通報驗證碼辨識元件執行失敗，未送出登入。",
    "oa_captcha_rejected": "通報網站判定驗證碼不正確，請稍後重試。",
    "oa_credentials_rejected": "通報網站拒絕帳號密碼，請確認已儲存的通報帳密。",
    "oa_login_page_failed": "通報登入頁載入失敗，請確認網站與連線。",
    "oa_login_form_timeout": "通報登入表單載入逾時，未完成登入。",
    "oa_login_verification_timeout": "通報登入送出後驗證逾時，尚未確認登入成功。",
    "oa_password_warning_blocked": "入口網密碼到期提醒未能關閉，尚未確認登入成功，請稍後重試。",
    "oa_password_change_required": "入口網密碼須更新，請手動變更密碼後重新登入。",
    "oa_account_locked": "入口網帳號已鎖定或停用，請人工確認後再更新通報密碼。",
    "oa_login_unconfirmed": "通報自動登入已暫停，請確認密碼並儲存以自動驗證。",
    "oa_password_expired": "已達通報密碼停用時間，請儲存新密碼以自動驗證。",
    "oa_login_guard_unavailable": "通報登入保護紀錄無法確認，未送出登入。",
}


class OASessionExpiredError(LoginVerificationError):
    """The OA portal returned its session-timeout page after a login attempt."""


@dataclass(frozen=True)
class LoginResult:
    actor_no: str
    user_id: str
    actor_name: str = ""
    warning: str = ""
    login_evidence: dict | None = None


def _bounded_timeout(name: str, default: int) -> int:
    try:
        return max(10, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def build_background_chrome_options() -> Any:
    from selenium.webdriver.chrome.options import Options

    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--window-size=1280,900")
    options.add_argument("--window-position=-32000,-32000")
    return options


def build_foreground_chrome_options() -> Any:
    from selenium.webdriver.chrome.options import Options

    options = Options()
    options.add_argument("--window-size=1280,900")
    options.add_argument("--window-position=80,80")
    return options


def configure_login_webdriver_timeouts(driver: Any) -> None:
    try:
        driver.set_page_load_timeout(
            _bounded_timeout("SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS", DEFAULT_PAGE_LOAD_TIMEOUT_SECONDS)
        )
    except Exception:
        pass
    try:
        driver.set_script_timeout(
            _bounded_timeout("SELENIUM_SCRIPT_TIMEOUT_SECONDS", DEFAULT_SCRIPT_TIMEOUT_SECONDS)
        )
    except Exception:
        pass


def create_login_webdriver(
    options: Any,
    *,
    profile_root: Path | None = None,
    prune_profiles: bool = True,
    write_diagnostics: bool = True,
) -> Any:
    from duty_rehearsal import build_driver

    arguments = tuple(str(argument) for argument in getattr(options, "arguments", ()) or ())
    headless = any(argument.startswith("--headless") for argument in arguments)
    passthrough_arguments = tuple(
        argument
        for argument in arguments
        if not argument.startswith("--headless") and not argument.startswith("--window-size")
    )
    browser_options: dict[str, Any] = {}
    if profile_root is not None:
        browser_options["profile_root"] = profile_root
    if not prune_profiles:
        browser_options["prune_profiles"] = False
    if not write_diagnostics:
        browser_options["write_diagnostics"] = False
    return build_driver(
        headless=headless,
        option_arguments=passthrough_arguments,
        **browser_options,
    )


@_site.observed("login_verifier.run_duty_login", completed=True)
def run_duty_login(driver: Any, user_id: str, password: str) -> dict:
    from duty_rehearsal import login

    return login(driver, user_id, password)


def oa_password_expiry_date(page_text: str) -> str:
    """Read only an explicit, unambiguous password-expiry label or warning."""
    text = re.sub(r"\s+", "", str(page_text or ""))
    pattern = (r"密碼(?:即將(?:在|於)?|將(?:在|於)|到期(?:日期|日)?[:：]?|"
               r"有效(?:期限|日期)(?:為|至)?[:：]?)[^\d]{0,6}"
               r"(\d{3,4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?!\d)(?:日)?")
    values = set()
    for year, month, day in re.findall(pattern, text):
        try:
            year = int(year) + (1911 if len(year) == 3 else 0)
            if not 2011 <= year <= 2910:
                return ""
            values.add(datetime(year, int(month), int(day)).date().isoformat())
        except ValueError:
            return ""
    return values.pop() if len(values) == 1 else ""


@_site.observed("login_verifier.run_oa_login", completed=True)
def run_oa_login(driver: Any, user_id: str, password: str, recognizer: Any = None,
                 *, attempts: int = 3, submit_limit: int | None = None,
                 before_submit=None, password_expiry_callback=None) -> None:
    """Log into the OA portal with the existing in-memory CAPTCHA recognizer."""
    from selenium.common.exceptions import (
        InvalidSessionIdException, NoSuchWindowException, StaleElementReferenceException, TimeoutException,
    )
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    _check_oa_access()
    personal = _personal_oa_scope.get()
    if personal is not None:
        account, still_active = personal
        _require_notice_otp(bool(account) and account == user_id.strip().lower() and _notice_otp_gate.get() is None
                            and submit_limit == 1 and callable(before_submit) and still_active()
                            and personal_oa_ready(account))
    if not user_id or not password:
        raise LoginVerificationError("請先設定入口網帳號密碼。")
    if recognizer is None:
        try:
            import ddddocr

            recognizer = ddddocr.DdddOcr(show_ad=False)
        except Exception:
            raise LoginVerificationError(OA_LOGIN_FAILURE_MESSAGES["oa_ocr_unavailable"], reason_code="oa_ocr_unavailable") from None

    def assert_login_target() -> None:
        target = urlsplit(str(driver.current_url or ""))
        if (target.scheme != "https" or target.netloc != "oa.tyfd.gov.tw"
                or target.path not in {"/login.php", "/login_main.php"}):
            raise LoginVerificationError("入口網登入頁來源或路徑不符，已停止填入帳密。")

    def set_input(wait, selector: str, value: str) -> None:
        assert_login_target()
        _site.probe(wait, "login_verifier.set_input.1")
        field = wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, selector)))
        assert_login_target()
        field.clear()
        assert_login_target()
        field.send_keys(value)

    def logged_in(current) -> bool:
        nonlocal last_code, warning_dismissed
        target = urlsplit(str(current.current_url or ""))
        if target.scheme != "https" or target.netloc != "oa.tyfd.gov.tw":
            raise LoginVerificationError("入口網登入後來源不符，已停止操作。")
        if target.path == "/sess_exceed.php":
            raise OASessionExpiredError("入口網作業逾時，請重新登入。")
        state = _oa_second_factor_state(current)
        if state == "oa_totp" and not use_totp:
            _require_notice_otp(False)
        if state in ("loading", "oa_totp"):
            return False
        _site.probe(current, "login_verifier.logged_in.1")
        rejection = current.execute_script("""
            const text = Array.from(document.querySelectorAll('.swal2-popup,.sweet-alert,.alert,[role="alert"]'))
              .map(node => node.innerText || '').join(' ');
            if (/帳號/.test(text) && /鎖定|停用|停權/.test(text)) return 'oa_account_locked';
            if (/驗證碼/.test(text) && /錯誤|不正確|失敗/.test(text)) {
                if (/OTP|MFA|2FA|動態|一次性|二階段|雙因素/i.test(text)) return 'mfa_required';
                return document.getElementById('checkcodeImg') && document.getElementById('verify_code')
                    ? 'oa_captcha_rejected' : 'mfa_unconfirmed';
            }
            if (/帳號|密碼/.test(text) && /錯誤|不正確|失敗/.test(text)) return 'oa_credentials_rejected';
            return '';
        """)
        if isinstance(rejection, str) and rejection in OA_LOGIN_FAILURE_MESSAGES:
            if rejection in OA_ACCESS_MESSAGES:
                raise OAAccessStopped(OA_ACCESS_MESSAGES[rejection], reason_code=rejection)
            raise LoginVerificationError(OA_LOGIN_FAILURE_MESSAGES[rejection], reason_code=rejection)
        probe = _login_page_probe(current)
        page_text = str(probe.get("page_text") or "")
        expiry = oa_password_expiry_date(page_text)
        if expiry and callable(password_expiry_callback):
            password_expiry_callback(expiry)
        if warning_dismissed and not page_text:
            return False
        if _password_change_required(page_text, probe.get("password_fields", 0)):
            code = "oa_password_change_required"
            raise LoginVerificationError(OA_LOGIN_FAILURE_MESSAGES[code], reason_code=code)
        if re.search(r"密碼.*即將.*(?:到期|過期)", re.sub(r"\s+", "", page_text)):
            last_code = "oa_password_warning_blocked"
            if not warning_dismissed:
                _site.probe(current, "login_verifier.logged_in.2")
                buttons = current.find_elements(By.XPATH,
                    "//button[normalize-space(.)='暫不變更'] | "
                    "//input[(@type='button' or @type='submit') and normalize-space(@value)='暫不變更'] | "
                    "//a[normalize-space(.)='暫不變更']")
                visible = [button for button in buttons if button.is_displayed() and button.is_enabled()]
                if len(visible) == 1:
                    target = urlsplit(str(current.current_url or ""))
                    if target.scheme != "https" or target.netloc != "oa.tyfd.gov.tw":
                        raise LoginVerificationError("入口網登入後來源不符，已停止操作。")
                    warning_dismissed = True
                    visible[0].click()
            return False
        _site.probe(current, "login_verifier.logged_in.3", ('loginBtn', 'login_name', 'verify_code'))
        if current.find_elements(By.CSS_SELECTOR, "#login_name, #verify_code, #loginBtn"):
            return False
        if target.path in {"/", "/index.php"}:
            return True
        # Both downstream workflows separately check the mailbox or the employee identity.
        if (not use_totp or state != "clear"
                or target.path != "/company/tyfd_dashboard/tyfd_dashboard.php"):
            return False
        _require_notice_otp(active())
        return current.execute_script(r"""
            // sinposmart-notice-home
            if (location.origin !== 'https://oa.tyfd.gov.tw' || document.readyState !== 'complete'
                || !document.querySelector('nav,.navbar,.user-menu,aside')
                || !/入口網|首頁/.test(document.title)
                || document.querySelector('#loginBtn,#login_name,#verify_code,#ga_2fa_pincode,input[type="password"],'
                    + '.modal.show,.swal2-popup,.sweet-alert.showSweetAlert,[role="dialog"][aria-modal="true"]'))
                return false;
            const text = document.body.innerText.replace(/\s+/g, '');
            const required = arguments[0] ? ['登出', '新坡分隊'] : ['登出', '新坡分隊', '公務信箱', '通報'];
            return required.every(label => text.includes(label));
        """, personal is not None) is True

    last_code = "oa_login_page_failed"
    submissions = 0
    maximum_submissions = max(1, min(int(submit_limit or attempts), 3))
    for _attempt in range(max(1, min(int(attempts), 3))):
        warning_dismissed = False
        click_started = False
        use_totp = False
        try:
            last_code = "oa_login_page_failed"
            _check_oa_access()
            driver.get("https://oa.tyfd.gov.tw/login.php")
            target = urlsplit(str(driver.current_url or ""))
            if target.scheme == "https" and target.netloc == "oa.tyfd.gov.tw":
                use_totp = _oa_second_factor_state(driver) == "oa_totp"
                if use_totp:
                    from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

                    _require_notice_otp(target.path == "/login.php" and submit_limit == 1 and callable(before_submit))
                    if personal is not None:
                        from app_core.credential_repository import personal_totp_record

                        def active():
                            return still_active() and personal_oa_ready(account)

                        def key_for_login():
                            return personal_totp_record(account)[1]

                        confirm = active
                    else:
                        gate = _notice_otp_gate.get()
                        _require_notice_otp(user_id == FIXED_NOTICE_ACCOUNT and gate is not None)
                        confirm, active = gate

                        def key_for_login():
                            return _notice_otp_key(user_id)

                    _require_notice_otp(active() and bool(key_for_login()))
            if personal is not None:
                _require_notice_otp(use_totp)
            _site.probe(driver, "login_verifier.run_oa_login.open.1")
            assert_login_target()
            wait = WebDriverWait(driver, 15)
            last_code = "oa_login_form_timeout"
            set_input(wait, "#login_name", user_id)
            if use_totp:
                _require_notice_otp(driver.execute_script(_NOTICE_FORM_SCRIPT, user_id) is True)
                _require_notice_otp(confirm() is True and active())
                assert_login_target()
                _require_notice_otp(driver.execute_script(_NOTICE_FORM_SCRIPT, user_id) is True)
            set_input(wait, "#password", password)
            last_code = "oa_captcha_not_ready"
            _site.probe(wait, "login_verifier.run_oa_login.1")
            captcha = wait.until(EC.visibility_of_element_located((By.ID, "checkcodeImg")))
            _site.probe(wait, "login_verifier.run_oa_login.2")
            wait.until(lambda current: captcha.get_attribute("src") and captcha.size.get("width", 0) > 0)
            _site.probe(wait, "login_verifier.run_oa_login.3")
            wait.until(lambda current: current.execute_script(
                "return arguments[0].complete === true && arguments[0].naturalWidth > 0 && arguments[0].naturalHeight > 0;",
                captcha) is True)
            assert_login_target()
            # CAPTCHA pixels stay in memory; never persist a login screenshot.
            last_code = "oa_captcha_ocr_failed"
            text = "".join(c for c in str(recognizer.classification(captcha.screenshot_as_png)) if c.isalnum())
            if not text:
                last_code = "oa_captcha_unrecognized"
                if use_totp:
                    raise LoginVerificationError(OA_LOGIN_FAILURE_MESSAGES[last_code], reason_code=last_code)
                continue
            last_code = "oa_login_form_timeout"
            set_input(wait, "#verify_code", text)
            _site.probe(wait, "login_verifier.run_oa_login.4", ('loginBtn',), target="loginBtn")
            button = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#loginBtn")))
            assert_login_target()
            last_code = "oa_login_verification_timeout"
            _check_oa_access()
            if use_totp:
                remaining = 30 - time.time() % 30
                if remaining < 5:
                    time.sleep(remaining + 0.1)
                assert_login_target()
                _require_notice_otp(active() and _oa_second_factor_state(driver) == "oa_totp"
                                    and driver.execute_script(_NOTICE_FORM_SCRIPT, user_id) is True)
                field = driver.find_element(By.ID, "ga_2fa_pincode")
                field.clear()
                key = key_for_login()
                _require_notice_otp(bool(key) and active())
                assert_login_target()
                field.send_keys(_notice_totp(key, time.time()))
                del key
                _require_notice_otp(active() and driver.execute_script(_NOTICE_FORM_SCRIPT, user_id) is True)
            elif _oa_second_factor_pending(driver):
                _require_notice_otp(False)
            if callable(before_submit):
                before_submit()
            if use_totp:
                _require_notice_otp(active() and driver.execute_script(_NOTICE_FORM_SCRIPT, user_id) is True)
                assert_login_target()
            submissions += 1
            # The browser may have dispatched this click even when WebDriver times out.
            click_started = True
            button.click()
            _site.probe(wait, "login_verifier.run_oa_login.5")
            wait.until(logged_in)
            return
        except LoginVerificationError as exc:
            if exc.reason_code == "oa_captcha_rejected":
                last_code = exc.reason_code
                if submissions >= maximum_submissions:
                    raise
                continue
            raise
        except Exception as exc:
            # A station form that never became ready has not consumed a sign-in attempt.
            # End this poll instead of reusing the job's one-shot authorization.
            if (not click_started and not submissions and personal is None and _notice_otp_gate.get() is not None
                    and submit_limit == 1 and callable(before_submit)
                    and last_code in {"oa_login_page_failed", "oa_login_form_timeout", "oa_captcha_not_ready"}
                    and isinstance(exc, (TimeoutException, StaleElementReferenceException,
                                         InvalidSessionIdException, NoSuchWindowException))):
                raise LoginVerificationError(OA_LOGIN_FAILURE_MESSAGES[last_code], reason_code=last_code) from None
            if click_started or use_totp:
                code = "oa_password_warning_blocked" if last_code == "oa_password_warning_blocked" else "mfa_unconfirmed"
                raise OAAccessStopped(OA_LOGIN_FAILURE_MESSAGES[code], reason_code=code) from None
            continue
    raise LoginVerificationError(OA_LOGIN_FAILURE_MESSAGES[last_code], reason_code=last_code) from None


AUTHENTICATED_DUTY_PAGE_SCRIPT = """
// duty-authenticated-page: read protected controls only; never submit or read credentials.
return Boolean(
    document.getElementById('_txtTaskDate') &&
    (document.getElementById('_btnQuery') || document.getElementById('_btnSearch')) &&
    !document.querySelector('input[type="password"]')
);
"""


@_site.observed("login_verifier.verify_duty_authentication", completed=True)
def verify_duty_authentication(driver: Any) -> None:
    """Require a server-protected page before trusting saved identity or lookup warnings."""
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.support.ui import WebDriverWait
    from duty_rehearsal import DUTY_TABLE_AP, DutySessionExpiredError, is_duty_session_expired, open_ap

    open_ap(driver, DUTY_TABLE_AP)

    def authenticated(current: Any) -> bool:
        _site.probe(current, "login_verifier.authenticated.1")
        if current.execute_script(AUTHENTICATED_DUTY_PAGE_SCRIPT) is True:
            return True
        if is_duty_session_expired(_login_page_probe(current).get('page_text', '')):
            raise DutySessionExpiredError()
        return False

    try:
        _site.probe(driver, "login_verifier.verify_duty_authentication.1")
        WebDriverWait(driver, 15, poll_frequency=0.25).until(
            authenticated
        )
    except TimeoutException:
        raise LoginVerificationError(
            '登入未通過勤務網站驗證，請確認帳號密碼後重新登入。',
            reason_code='authentication_unverified',
        ) from None


def query_current_duty_actor_no(driver: Any, actor_name: str) -> str:
    from app_core.schedule_repository import business_roc_date
    from duty_rehearsal import query_duty_sheet

    normalized_name = re.sub(r"\s+", "", str(actor_name or ""))
    if not normalized_name:
        return ""
    duty_sheet = query_duty_sheet(driver, business_roc_date())
    matches = [
        str(actor_no).strip()
        for actor_no, info in duty_sheet.staff.items()
        if re.sub(r"\s+", "", str(info.get("name", "") or "")) == normalized_name
    ]
    return matches[0] if len(matches) == 1 else ""


def close_login_webdriver(driver: Any) -> None:
    try:
        from duty_rehearsal import quit_driver

        quit_driver(driver)
    except Exception:
        pass


def page_identity_text(driver: Any) -> str:
    _site.probe(driver, "login_verifier.page_identity_text.1")
    return driver.execute_script(
        """
        const body = document.body ? document.body.innerText : '';
        const values = Array.from(document.querySelectorAll('input,select,textarea'))
          .map(el => el.value || el.options?.[el.selectedIndex]?.text || '')
          .filter(Boolean)
          .join('\\n');
        return [document.title || '', body, values].join('\\n');
        """
    ) or ""


def page_identity_hint_text(driver: Any) -> str:
    """Read non-table identity hints without cookies, secrets or page logging."""

    _site.probe(driver, "login_verifier.page_identity_hint_text.1")
    return driver.execute_script(
        """
        const hints = [];
        const push = value => {
          const text = String(value || '').trim();
          if (text && text.length <= 80 && !hints.includes(text)) hints.push(text);
        };
        for (const element of document.querySelectorAll('body *')) {
          if (element.closest('table') || element.children.length) continue;
          const style = window.getComputedStyle(element);
          if (style.display === 'none' || style.visibility === 'hidden') continue;
          push(element.innerText || element.textContent);
        }
        for (const element of document.querySelectorAll('input,select,textarea')) {
          const identity = `${element.id || ''} ${element.name || ''}`.toLowerCase();
          if (element.type === 'password' || /(pass|pwd|token|secret)/.test(identity)) continue;
          push(element.tagName === 'SELECT'
            ? element.options?.[element.selectedIndex]?.text || element.value
            : element.value);
        }
        for (const key of Object.keys(window)) {
          if (!/(user|name|login|employee|staff|actor)/i.test(key) ||
              /(pass|pwd|token|secret)/i.test(key)) continue;
          try {
            if (typeof window[key] === 'string') push(window[key]);
          } catch (_) {}
        }
        return hints.join('\\n');
        """
    ) or ""


def identify_logged_in_actor(
    driver: Any,
    actor_no_from_name: Callable[[str], str],
    staff: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    texts = [page_identity_text(driver)]
    hint_texts = [page_identity_hint_text(driver)]
    _site.probe(driver, "login_verifier.identify_logged_in_actor.1")
    frames = driver.find_elements("tag name", "frame") + driver.find_elements("tag name", "iframe")
    for frame in frames:
        try:
            driver.switch_to.default_content()
            driver.switch_to.frame(frame)
            texts.append(page_identity_text(driver))
            hint_texts.append(page_identity_hint_text(driver))
        except Exception:
            continue
    driver.switch_to.default_content()
    page_text = "\n".join(texts)
    greeting_match = re.search(r"([^\s,，]+)\s*[,，]\s*您好", page_text)
    if greeting_match:
        actor_name = greeting_match.group(1).strip()
        actor_no = str(actor_no_from_name(actor_name) or "").strip()
        if actor_no or not staff:
            return actor_no, actor_name

    compact_page_text = re.sub(r"\s+", "", page_text)
    greeting_candidates = []
    for no, info in staff.items():
        name = str(info.get("name", "") or "").strip()
        compact_name = re.sub(r"\s+", "", name)
        if compact_name and any(
            marker in compact_page_text
            for marker in (
                f"{compact_name},您好",
                f"{compact_name}，您好",
                f"{compact_name}您好",
            )
        ):
            greeting_candidates.append((str(no), name))
    if len(greeting_candidates) == 1:
        return greeting_candidates[0]

    compact_hint_text = re.sub(r"\s+", "", "\n".join(hint_texts))
    hint_candidates = []
    for no, info in staff.items():
        name = str(info.get("name", "") or "").strip()
        compact_name = re.sub(r"\s+", "", name)
        if compact_name and compact_name in compact_hint_text:
            hint_candidates.append((str(no), name))
    if len(hint_candidates) == 1:
        return hint_candidates[0]

    candidates = []
    for no, info in staff.items():
        name = str(info.get("name", "") or "")
        if name and name in page_text:
            candidates.append((str(no), name))
    if len(candidates) == 1:
        return candidates[0]
    return "", ""


def resolve_verified_actor_no(
    typed_actor_no: str,
    user_id: str,
    detected_actor_no: str,
    actor_no_from_user_id: Callable[[str], str],
) -> str:
    typed_actor_no = str(typed_actor_no or "").strip()
    detected_actor_no = str(detected_actor_no or "").strip()
    account_actor_no = str(actor_no_from_user_id(user_id) or "").strip()
    resolved_actor_no = detected_actor_no or account_actor_no or typed_actor_no
    if typed_actor_no and resolved_actor_no and typed_actor_no != resolved_actor_no:
        raise LoginVerificationError(
            f"登入帳號辨識為 {resolved_actor_no} 番，與輸入的 {typed_actor_no} 番不一致。請選擇正確番號或帳號。"
        )
    if not resolved_actor_no:
        raise LoginVerificationError("登入後頁面沒有顯示可辨識的姓名。")
    return resolved_actor_no


class LoginVerifier:
    """Create, use and release one WebDriver entirely inside the caller worker."""

    def __init__(
        self,
        *,
        options_factory: Callable[[], Any] = build_background_chrome_options,
        driver_factory: Callable[[Any], Any] = create_login_webdriver,
        configure_driver: Callable[[Any], None] = configure_login_webdriver_timeouts,
        login_function: Callable[[Any, str, str], dict | None] = run_duty_login,
        actor_no_query: Callable[[Any, str], str] | None = None,
        allow_post_login_lookup_warning: bool = False,
        defer_actor_resolution: bool = False,
        driver_cleanup: Callable[[Any], None] = close_login_webdriver,
        session_open_diagnostics: bool = True,
    ) -> None:
        self.options_factory = options_factory
        self.driver_factory = driver_factory
        self.configure_driver = configure_driver
        self.login_function = login_function
        self.actor_no_query = actor_no_query
        self.allow_post_login_lookup_warning = bool(allow_post_login_lookup_warning)
        self.defer_actor_resolution = bool(defer_actor_resolution)
        self.driver_cleanup = driver_cleanup
        self.session_open_diagnostics = bool(session_open_diagnostics)

    @_site.observed("login_verifier.verify", completed=True)
    def verify(
        self,
        *,
        typed_actor_no: str,
        user_id: str,
        password: str,
        actor_no_from_user_id: Callable[[str], str],
        actor_no_from_name: Callable[[str], str],
        staff: dict[str, dict[str, Any]],
    ) -> LoginResult:
        driver = None
        failure_diagnostic = None
        login_response = None
        login_evidence = None
        detected_actor_no, actor_name = "", ""
        identity_error = None
        try:
            from duty_rehearsal import retry_duty_browser_session_open

            def create_browser() -> Any:
                nonlocal failure_diagnostic, login_response
                failure_diagnostic = None
                login_response = None
                return self.driver_factory(self.options_factory())

            def initialize_browser(candidate: Any) -> None:
                nonlocal failure_diagnostic, login_response, detected_actor_no, actor_name, identity_error
                nonlocal login_evidence
                login_evidence = None
                detected_actor_no, actor_name, identity_error = "", "", None
                failure_stage = 'login'
                configuring = True
                try:
                    self.configure_driver(candidate)
                    configuring = False
                    result = self.login_function(candidate, user_id, password)
                    if self.login_function is run_duty_login and isinstance(result, dict):
                        login_evidence = result
                    failure_stage = 'post_login'
                    response = capture_login_diagnostic(
                        candidate, '', user_id=user_id, password=password,
                        stage=failure_stage, capture_screenshot=False,
                    )
                    login_response = {key: response[key] for key in ('page_url', 'page_title', 'page_text', 'captured_at')}
                    probe = _login_page_probe(candidate)
                    fields = probe.get('password_fields', 0)
                    fields = fields if isinstance(fields, int) else 0
                    if _password_change_required(str(probe.get('page_text', '')), fields):
                        raise LoginVerificationError(
                            '密碼須更新：請至勤務網站手動完成密碼變更後，再重新登入。',
                            reason_code='password_change_required',
                        )
                    try:
                        detected_actor_no, actor_name = identify_logged_in_actor(candidate, actor_no_from_name, staff)
                    except Exception as exc:
                        identity_error = exc
                    # The protected-page probe navigates away from the login greeting.
                    # Preserve its identity first, but authorize no result before the probe passes.
                    verify_duty_authentication(candidate)
                except Exception as exc:
                    failure_diagnostic = capture_login_diagnostic(
                        candidate, str(exc).splitlines()[0] if str(exc) else '登入失敗。',
                        user_id=user_id, password=password, stage=failure_stage,
                        reason_code='browser_start_failed' if configuring else _login_failure_code(exc),
                    )
                    if not configuring:
                        failure_diagnostic['reason_code'] = _login_failure_code(
                            exc, page_text=failure_diagnostic.get('page_text', ''),
                        )
                    raise

            driver = retry_duty_browser_session_open(
                create_browser,
                initialize_browser,
                cleanup=self.driver_cleanup,
                write_diagnostics=self.session_open_diagnostics,
            )
            if identity_error is not None:
                if not self.allow_post_login_lookup_warning:
                    raise identity_error
                return LoginResult(
                    login_evidence=login_evidence,
                    actor_no="",
                    user_id=user_id,
                    warning="登入成功，但無法辨識登入人員；勤務番號尚未取得。",
                )
            if self.defer_actor_resolution:
                return LoginResult(
                    login_evidence=login_evidence,
                    actor_no="",
                    user_id=user_id,
                    actor_name=actor_name,
                    warning="登入成功，正在查詢勤務資料…",
                )
            if self.actor_no_query is not None:
                try:
                    actor_no = str(self.actor_no_query(driver, actor_name) or "").strip()
                except Exception as exc:
                    if not self.allow_post_login_lookup_warning:
                        raise LoginVerificationError("登入成功，但勤務番號查詢失敗。") from exc
                    return LoginResult(
                        login_evidence=login_evidence,
                        actor_no="",
                        user_id=user_id,
                        actor_name=actor_name,
                        warning="登入成功，但勤務番號查詢失敗；請稍後重新整理勤務資料。",
                    )
                if not actor_no:
                    if not self.allow_post_login_lookup_warning:
                        raise LoginVerificationError("登入成功，但在當日勤務表查不到登入人員的番號。")
                    return LoginResult(
                        login_evidence=login_evidence,
                        actor_no="",
                        user_id=user_id,
                        actor_name=actor_name,
                        warning="登入成功，但在當日勤務表查不到登入人員的番號。",
                    )
            else:
                actor_no = resolve_verified_actor_no(
                    typed_actor_no,
                    user_id,
                    detected_actor_no,
                    actor_no_from_user_id,
                )
            return LoginResult(actor_no=actor_no, user_id=user_id, actor_name=actor_name,
                               login_evidence=login_evidence)
        except Exception as exc:
            if failure_diagnostic is None:
                reason_code = _login_failure_code(exc)
                if driver is None and reason_code == 'login_failed':
                    reason_code = 'browser_start_failed'
                failure_diagnostic = capture_login_diagnostic(
                    driver, str(exc).splitlines()[0] if str(exc) else '登入失敗。',
                    user_id=user_id, password=password, stage='post_login' if driver is not None else 'login',
                    reason_code=reason_code,
                )
            if (getattr(exc, 'diagnostic_category', '')
                    and failure_diagnostic['reason_code'] not in LOGIN_PAGE_LOAD_MESSAGES):
                failure_diagnostic['reason_code'] = 'browser_start_failed'
                exc.login_diagnostic = failure_diagnostic
                raise
            if login_response is not None:
                failure_diagnostic['login_response'] = login_response
            if failure_diagnostic['reason_code'] == 'session_expired':
                failure_diagnostic['reason'] = '勤務網站登入狀態已失效，請重新登入網站。'
            raise LoginVerificationError(
                failure_diagnostic['reason'], login_diagnostic=failure_diagnostic,
                reason_code=failure_diagnostic['reason_code'],
            ) from None
        finally:
            if driver is not None:
                self.driver_cleanup(driver)
