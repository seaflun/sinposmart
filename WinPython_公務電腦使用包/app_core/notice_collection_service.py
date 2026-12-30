# -*- coding: utf-8 -*-
"""Notice collection protocol and durable counts, independent of the Qt session."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import copy
import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.request
from uuid import uuid4

from app_core.diagnostics_service import diagnostic_exception, sanitize_diagnostic_value
from app_core.login_verifier import OA_ACCESS_MESSAGES, oa_access_paused
from app_core.operational_sync_service import normalize_duty_board_day


FIXED_NOTICE_ACCOUNT = "tyfd01214"
TAIPEI = timezone(timedelta(hours=8))
APPS_SCRIPT_URL = "https://script.google.com/macros/s/AKfycbw5yM8234CMi67hkox091wgoubwNIuWC8yxtNsQ024SpbpXhAGWVC5hB-HU4UQQavPO1A/exec"
MAX_RECORDS = 200
PENDING_READ_MESSAGE = "部分已入表通報的已讀狀態尚未確認，保留待確認狀態。"
NOTICE_RESPONSIBILITY_FIELDS = ("schema_version", "status", "actorNo", "name", "role",
                                "capturedAt", "handoffSlotAt", "evidenceKey")
NOTICE_BROWSER_STARTUP_CODES = {
    "queue_wait": "browser_startup_waiting", "driver_resolution": "browser_driver_resolution_timeout",
    "driver_service_start": "browser_driver_service_timeout", "session_create": "browser_session_create_timeout",
    "startup_unknown": "browser_startup_timeout",
}
NOTICE_NAVIGATION_EXCEPTION_TYPES = frozenset({
    "TimeoutException", "WebDriverException", "TimeoutError", "ConnectionError", "OSError", "other",
})
NOTICE_NAVIGATION_NET_ERROR_CODES = frozenset({
    "ERR_TIMED_OUT", "ERR_CONNECTION_TIMED_OUT", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_ABORTED", "ERR_NAME_NOT_RESOLVED", "ERR_INTERNET_DISCONNECTED",
    "ERR_NETWORK_CHANGED", "ERR_NETWORK_ACCESS_DENIED", "ERR_ADDRESS_UNREACHABLE", "ERR_PROXY_CONNECTION_FAILED",
    "ERR_TUNNEL_CONNECTION_FAILED", "ERR_SSL_PROTOCOL_ERROR", "ERR_CERT_AUTHORITY_INVALID", "ERR_CERT_DATE_INVALID",
    "ERR_CERT_COMMON_NAME_INVALID", "ERR_EMPTY_RESPONSE", "ERR_HTTP_RESPONSE_CODE_FAILURE", "ERR_ABORTED",
})
NOTICE_ERROR_CODES = frozenset({
    *OA_ACCESS_MESSAGES,
    *NOTICE_BROWSER_STARTUP_CODES.values(),
    "browser_start_failed", "browser_window_closed", "snapshot_failed", "snapshot_invalid",
    "origin_mismatch", "account_mismatch", "login_target_mismatch", "login_page_failed",
    "list_navigation_failed", "list_wait_timeout", "page_limit", "list_changed", "duplicate_notice_id",
    "next_page_ambiguous", "count_mismatch", "notice_url_invalid", "scan_unexpected",
    "session_expired", "login_failed", "credentials_missing", "cancelled", "publication_invalid",
    "oa_ocr_unavailable", "oa_captcha_not_ready", "oa_captcha_unrecognized", "oa_captcha_ocr_failed",
    "oa_captcha_rejected", "oa_credentials_rejected", "oa_login_page_failed", "oa_login_form_timeout",
    "oa_login_verification_timeout",
    "oa_password_warning_blocked", "oa_password_change_required", "oa_account_locked",
    "oa_login_unconfirmed", "oa_password_expired", "oa_login_guard_unavailable",
    "recipient_unconfirmed", "spreadsheet_check_timeout",
})


def _safe_notice_error_code(value: object) -> str:
    return value if isinstance(value, str) and value in NOTICE_ERROR_CODES else ""


class NoticeCollectionError(RuntimeError):
    """Collection stopped without assuming an unconfirmed write succeeded."""

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = _safe_notice_error_code(code)


class NoticeLoginRequired(NoticeCollectionError):
    """The dedicated notice browser could not confirm automatic login."""


class NoticeLoginGuard:
    """A credential-free, durable gate for the fixed notice account."""

    REASONS = {"", "oa_login_unconfirmed", "oa_credentials_rejected", "oa_account_locked",
               "oa_password_change_required", "oa_password_expired", "mfa_required", "mfa_unconfirmed"}

    def __init__(self, package_root: Path):
        self.path = Path(package_root) / "runtime_outputs" / "notice_collection" / "login_guard.json"
        self._unavailable = False
        self._record_required = False

    def _load(self) -> dict:
        try:
            if self._unavailable:
                raise ValueError("guard unavailable")
            try:
                size = self.path.stat().st_size
            except FileNotFoundError:
                if self._record_required:
                    raise
                return {"schema_version": 1, "account": FIXED_NOTICE_ACCOUNT,
                        "expiry_date": "", "pending_expiry": "", "pause_reason": ""}
            self._record_required = True
            if size > 16_384:
                raise ValueError("invalid guard size")
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if (not isinstance(value, dict) or set(value) != {"schema_version", "account", "expiry_date", "pending_expiry", "pause_reason"}
                    or value.get("schema_version") != 1
                    or value.get("account") != FIXED_NOTICE_ACCOUNT
                    or value.get("pause_reason") not in self.REASONS):
                raise ValueError("invalid guard")
            for field in ("expiry_date", "pending_expiry"):
                if not isinstance(value.get(field), str):
                    raise ValueError("invalid expiry")
                if value[field]:
                    date.fromisoformat(value[field])
            return value
        except OSError:
            # Retry only the local read. A missing file cannot clear a previous pause.
            self._record_required = True
            raise NoticeLoginRequired("通報登入保護紀錄無法確認，已停止自動登入。", code="oa_login_guard_unavailable") from None
        except (ValueError, TypeError, KeyError):
            self._unavailable = True
            raise NoticeLoginRequired("通報登入保護紀錄無法確認，已停止自動登入。", code="oa_login_guard_unavailable") from None

    def _save(self, state: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name("login-guard-" + uuid4().hex + ".tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
            self._record_required = True
        except OSError:
            self._unavailable = True
            raise NoticeLoginRequired("通報登入保護紀錄無法儲存，未送出登入。", code="oa_login_guard_unavailable") from None

    def status(self, now: datetime) -> dict:
        try:
            state = self._load()
        except NoticeLoginRequired as exc:
            return {"paused": True, "expired": False, "expiry_date": "", "code": exc.code, "message": str(exc)}
        expiry = state["pending_expiry"] or state["expiry_date"]
        stop = datetime.combine(date.fromisoformat(expiry), datetime.min.time(), TAIPEI) - timedelta(minutes=1) if expiry else None
        expired = state["pause_reason"] == "oa_password_expired" or (stop is not None and _local_time(now) >= stop)
        code = "oa_password_expired" if expired else state["pause_reason"]
        message = (f"密碼 {expiry.replace('-', '/')} 到期，{stop:%m/%d %H:%M} 停止自動收取。" if stop else "到期日尚未取得。")
        if code:
            message = ((message + " 請儲存新密碼以自動驗證。") if expired else
                       "入口網二階段認證未完成，通報自動登入已暫停，請先人工收取通報。" if code.startswith("mfa_") else
                       "通報帳號已鎖定或停用，請人工處理後儲存密碼重新驗證。" if code == "oa_account_locked" else
                       "通報自動登入已暫停，請確認密碼並儲存以自動驗證。")
        return {"paused": bool(code), "expired": expired, "expiry_date": expiry, "code": code, "message": message}

    def require_allowed(self, now: datetime, *, verification=False) -> None:
        status = self.status(now)
        if status["paused"] and (not verification or status["code"] == "oa_login_guard_unavailable"):
            if status["expired"]:
                self.latch_expiry(now)
            raise NoticeLoginRequired(status["message"], code=status["code"])

    def latch_expiry(self, now: datetime) -> None:
        status = self.status(now)
        if status["expired"]:
            state = self._load()
            if state["pause_reason"] != "oa_password_expired":
                state["pause_reason"] = "oa_password_expired"
                self._save(state)

    def begin_attempt(self, now: datetime, *, verification=False) -> None:
        self.require_allowed(now, verification=verification)
        state = self._load()
        state.update(pause_reason="oa_login_unconfirmed", pending_expiry="")
        self._save(state)  # Persist before the only permitted login submission.

    def record_expiry(self, value: str, *, pending=False) -> None:
        try:
            value = date.fromisoformat(value).isoformat()
        except (ValueError, TypeError):
            return
        state = self._load()
        field = "pending_expiry" if pending else "expiry_date"
        if state[field] != value:
            state[field] = value
            self._save(state)

    def finish_attempt(self, now: datetime, *, verification=False) -> None:
        state = self._load()
        if verification or state["pending_expiry"]:
            state["expiry_date"] = state["pending_expiry"]
        state.update(pause_reason="", pending_expiry="")
        self._save(state)
        self.require_allowed(now)

    def pause(self, code="oa_login_unconfirmed") -> None:
        if code == "oa_access_paused":
            return  # Remote policy never replaces a saved account lock.
        state = self._load()
        state["pause_reason"] = code if code in self.REASONS and code else "oa_login_unconfirmed"
        self._save(state)


class _NoticeStateError(NoticeCollectionError):
    """A durable checkpoint could not be saved; do not continue official actions."""


class _NoticeSigningError(NoticeCollectionError):
    """A receipt contradicts frozen responsibility; retain the intent without marking read."""


@dataclass(frozen=True)
class NoticeShift:
    key: str
    label: str
    start: datetime
    end: datetime
    duty_nos: tuple[str, ...] = ()


@dataclass
class NoticeCollectionResult:
    checked_at: datetime
    written_keys: list[str] = field(default_factory=list)
    unread_count: int | None = 0
    marked_read_count: int | None = 0
    error_count: int = 0
    status: str = "success"
    message: str = "本次沒有未讀通報。"
    pending_write_count: int | None = None
    pending_read_count: int | None = None
    error_stage: str = ""
    error_code: str = ""
    scan_scope: str = "unread"
    scan_from: str = ""
    scan_to: str = ""
    scan_verified_at: str = ""
    signing_pending_count: int = 0
    backfilled_signing_keys: list[str] = field(default_factory=list)


def _signing_recipient_matches(proof: dict, recipient: str) -> bool:
    name, role = proof.get("name", ""), proof.get("role", "")
    if proof.get("status") != "confirmed" or not recipient or not isinstance(name, str):
        return False
    if role in {"小隊長", "分隊長"}:
        return recipient == name[:1] + role[0]
    return recipient in {name, name[1:]}


def _local_time(value: datetime) -> datetime:
    return value.replace(tzinfo=TAIPEI) if value.tzinfo is None else value.astimezone(TAIPEI)


def confirmed_notice_responsibility(data: dict, comparisons: dict, executed: set, now: datetime, *,
                                    live=False, previous=None, actual_handoff_times=None,
                                    verified_handoff_keys=None, official_comparison_data=None) -> dict:
    """Prefer the latest complete official pair, including verified temporary handoffs."""
    planned = _planned_notice_responsibility(data, comparisons, executed, now, live=live, previous=previous,
        actual_handoff_times=actual_handoff_times, verified_handoff_keys=verified_handoff_keys)
    if not live or not isinstance(official_comparison_data, dict) or not isinstance(data, dict) or not data:
        return planned
    official, at, written_at = _official_notice_responsibility(data, official_comparison_data, now)
    planned_at = datetime.fromisoformat(planned["handoffSlotAt"]) if planned.get("status") == "confirmed" else None
    if at is None or planned_at is not None and planned_at > at:
        return planned
    from app_core.duty_task_projection import action_datetime
    for index, action in enumerate(data.get("actions", [])):
        comparison = comparisons.get(index, {})
        if action.get("source") == "值班交接" and (comparison.get("cancelled") or comparison.get("group") == "review"):
            try:
                if _local_time(action_datetime(action, data["target_date"])) >= at:
                    return {"schema_version": 1, "status": "unknown", "capturedAt": _local_time(now).isoformat()}
            except (ValueError, TypeError, KeyError):
                return planned
    if official.get("status") != "confirmed":
        return official
    proof = planned if planned_at == at and official.get("actorNo") == planned.get("actorNo") else official
    return {**proof, "verifiedReceiptFrom": _verified_handoff_receipt_start(at, written_at).isoformat()}


def _official_notice_responsibility(data: dict, official_data: dict, now: datetime) -> tuple[dict, datetime | None, datetime | None]:
    from app_core.duty_task_projection import action_staff
    from compare_rehearsal_records import entry_row_fields, flatten_rows

    now = _local_time(now)
    unknown = {"schema_version": 1, "status": "unknown", "capturedAt": now.isoformat()}
    staff = action_staff(data, {})
    names = {}
    for number, member in staff.items():
        if isinstance(member.get("name"), str):
            names.setdefault(member["name"], []).append(number)
    groups = {}
    for day, payload in official_data.items():
        if not re.fullmatch(r"\d{7}", str(day)) or not isinstance(payload, dict):
            continue
        if "visible_entry_metadata" not in payload:
            continue  # Legacy exact-pair verification remains available; it cannot certify an adjusted handoff.
        rows, metadata = payload.get("visible_entry_rows"), payload.get("visible_entry_metadata")
        if not isinstance(rows, list) or not isinstance(metadata, list) or len(rows) != len(metadata):
            return unknown, now, None
        for row, evidence in zip(rows, metadata):
            if not isinstance(evidence, dict) or evidence.get("schema") != "entry-log-v1":
                return unknown, now, None
            if evidence.get("direction") not in {"值班", "值退"}:
                continue
            try:
                at = _local_time(datetime.fromisoformat(evidence["record_at"]))
            except (ValueError, TypeError, KeyError):
                return unknown, now, None
            if not now - timedelta(hours=24) <= at <= now:
                continue
            entries = groups.setdefault(at, [])
            flattened = flatten_rows([row], day, entry_metadata=[evidence])
            parsed = entry_row_fields(flattened[0]) if len(flattened) == 1 else {}
            numbers = names.get(parsed.get("primary_name"), [])
            try:
                written = _local_time(datetime.fromisoformat(evidence["system_written_at"]))
            except (ValueError, TypeError, KeyError):
                written = None
            if (evidence.get("schema") != "entry-log-v1" or parsed.get("evidence_conflict", True)
                    or any(evidence.get(key) is not True for key in
                           ("record_time_valid", "system_written_valid", "structure_valid", "detail_present"))
                    or parsed.get("reason") != evidence["direction"] or len(numbers) != 1
                    or written is None or written > now):
                entries.append(None)
            else:
                entries.append((evidence["direction"], numbers[0], written))
    if not groups:
        return unknown, None, None
    at = max(groups)
    entries = groups[at]
    distinct = {item[:2] if item is not None else None for item in entries}
    incoming = {item[1] for item in distinct if item is not None and item[0] == "值班"}
    outgoing = {item[1] for item in distinct if item is not None and item[0] == "值退"}
    if None in distinct or len(incoming) != 1 or len(outgoing) != 1 or incoming == outgoing:
        return unknown, at, None
    actor = next(iter(outgoing))
    actions = [{"kind": "entry_log", "source": "值班交接", "actor": actor, "target": number,
                "time": at.strftime("%H:%M"), "fields": {"出或入": direction},
                "duplicate_key": f"official:{at.isoformat()}:{direction}:{number}"}
               for direction, number in sorted(distinct)]
    official = {"target_date": f"{at.year - 1911:03d}{at:%m%d}", "actions": actions, "today": {"staff": staff}}
    proof = _planned_notice_responsibility(official, {i: {"group": "done"} for i in range(2)}, set(), now, live=True)
    return proof, at, max(entry[2] for entry in entries)


def _verified_handoff_receipt_start(handoff_at: datetime, written_at: datetime) -> datetime:
    # Entries report write times to the minute, so event order within that minute is unknown.
    return max(handoff_at, written_at.replace(second=0, microsecond=0) + timedelta(minutes=1))


def confirmed_notice_signing_backfill(data: dict, official_data: dict, logged_at: datetime, actor_no: str,
                                      current_proof: dict) -> dict | None:
    """Use the actual write time of a verified handoff pair as the lower bound."""
    logged_at = _local_time(logged_at)
    proof, handoff_at, written_at = _official_notice_responsibility(data, official_data, logged_at)
    if (handoff_at is None or written_at is None
            or proof.get("status") != "confirmed" or current_proof.get("status") != "confirmed"
            or proof.get("actorNo") != actor_no or current_proof.get("actorNo") != actor_no
            or proof.get("handoffSlotAt") != current_proof.get("handoffSlotAt")):
        return None
    verified_from = _verified_handoff_receipt_start(handoff_at, written_at)
    return {**proof, "backfillFrom": verified_from.isoformat()} if verified_from < logged_at else None


def _planned_notice_responsibility(data: dict, comparisons: dict, executed: set, now: datetime, *,
                                    live=False, previous=None, actual_handoff_times=None,
                                    verified_handoff_keys=None) -> dict:
    """Use completed official handoffs; a scheduled boundary never transfers ownership."""
    from app_core.duty_task_projection import action_datetime, action_completion_key, action_staff, action_time_value, parse_roc_date
    from compare_rehearsal_records import find_entry_matches

    now = _local_time(now)
    unknown = {"schema_version": 1, "status": "unknown", "capturedAt": now.isoformat()}
    if not live:
        return unknown
    if not isinstance(data, dict) or not re.fullmatch(r"\d{7}", str(data.get("target_date", ""))):
        return unknown
    try:
        target = parse_roc_date(data["target_date"])
    except ValueError:
        return unknown
    if (not now.date() - timedelta(days=1) <= target <= now.date()
            or not isinstance(data.get("actions"), list) or not isinstance(comparisons, dict)
            or not any(isinstance(action, dict) and action.get("kind") == "entry_log"
                       and action.get("source") == "值班交接" for action in data["actions"])):
        return unknown
    groups, work_keys, action_comparisons = {}, {}, {}
    verified_handoff_keys = (set(verified_handoff_keys)
                             if isinstance(verified_handoff_keys, (set, frozenset)) else set())
    actual_handoff_times = actual_handoff_times if isinstance(actual_handoff_times, dict) else {}
    for index, action in enumerate(data.get("actions", [])):
        if (not isinstance(action, dict) or action.get("kind") not in {"entry_log", "work_log"}
                or action.get("source") != "值班交接"
                or not isinstance(action.get("fields"), dict)
                or action.get("kind") == "entry_log" and action["fields"].get("出或入") not in {"值班", "值退"}):
            continue
        try:
            if not re.fullmatch(r"(?:[0-2]?\d|3[0-2]):[0-5]\d", action_time_value(action)):
                return unknown
            at = _local_time(action_datetime(action, data["target_date"]))
        except (ValueError, TypeError, OverflowError):
            return unknown
        if not now - timedelta(hours=24) <= at <= now:
            continue
        group_key = (at, str(action.get("actor", "")))
        if action["kind"] == "work_log":
            work_keys.setdefault(group_key, []).append(action_completion_key(action))
            continue
        comparison = comparisons.get(index, {})
        action_comparisons[id(action)] = comparison
        cancelled = bool(comparison.get("cancelled")) or comparison.get("group") in {"near", "review"}
        done = not cancelled and (index in executed or live and comparison.get("group") == "done")
        groups.setdefault(group_key, []).append((action, done, cancelled))

    def incoming_pair(actor, entries):
        incoming = [action for action, _done, _cancelled in entries if action["fields"]["出或入"] == "值班"]
        outgoing = [action for action, _done, _cancelled in entries if action["fields"]["出或入"] == "值退"]
        if (len(entries) == 2 and len(incoming) == len(outgoing) == 1
                and outgoing[0].get("target") == actor and incoming[0].get("target") != actor
                and len({action_completion_key(action) for action, _done, _cancelled in entries}) == 2):
            return incoming[0]
        return None

    def evidence_key(entries):
        evidence = sorted(action_completion_key(action) for action, _done, _cancelled in entries)
        return hashlib.sha256(json.dumps(evidence).encode()).hexdigest()

    # A resolved recovery group already records its actual time durably. Require
    # both live official rows at that exact time; an arbitrary near match is insufficient.
    effective_groups = {}
    for group_key, entries in groups.items():
        at, actor = group_key
        keys = work_keys.get(group_key, [])
        effective_key = group_key
        if len(keys) == 1 and incoming_pair(actor, entries) is not None and keys[0] in actual_handoff_times:
            try:
                actual = _local_time(datetime.fromisoformat(actual_handoff_times[keys[0]]))
            except (TypeError, ValueError):
                return unknown
            if actual < at:
                return unknown
            if actual > now:
                entries = [(action, False, bool(action_comparisons[id(action)].get("cancelled"))
                            or action_comparisons[id(action)].get("group") == "review")
                           for action, _done, _cancelled in entries]
            else:
                verified = []
                # Only explicitly tracked current-session callbacks authorize this terminal shortcut.
                if all(action_completion_key(action) in verified_handoff_keys and done and not cancelled
                       and action_comparisons[id(action)].get("group") == "done"
                       for action, done, cancelled in entries):
                    verified = [(action, True, False) for action, _done, _cancelled in entries]
                else:
                    for action, done, cancelled in entries:
                        comparison = action_comparisons[id(action)]
                        if comparison.get("cancelled") or comparison.get("group") not in {"near", "done"}:
                            break
                        adjusted = {**action, "fields": {**action["fields"], "系統寫入時間": actual.strftime("%H:%M")}}
                        matched = comparison.get("matched", [])
                        if (not isinstance(matched, list) or any(not isinstance(row, str) for row in matched)
                                or not find_entry_matches(matched, f"{actual.year - 1911:03d}{actual:%m%d}",
                                                          action_staff(data, action), adjusted)):
                            break
                        verified.append((action, True, False))
                if len(verified) == len(entries):
                    effective_key, entries = (actual, actor), verified
                else:
                    entries = [(action, False, done or cancelled) for action, done, cancelled in entries]
        if effective_key in effective_groups:
            return unknown
        effective_groups[effective_key] = entries
    groups = effective_groups
    completed = []
    for (at, actor), entries in groups.items():
        incoming = incoming_pair(actor, entries)
        if incoming is not None and all(done for _action, done, _cancelled in entries):
            completed.append((at, incoming, entries))
    prior = None
    if live and isinstance(previous, dict):
        try:
            prior = _frozen_responsibility(previous, datetime.fromisoformat(previous["capturedAt"]))
            prior_at = _local_time(datetime.fromisoformat(prior["handoffSlotAt"]))
            if (prior.get("status") != "confirmed" or datetime.fromisoformat(prior["capturedAt"]) > now
                    or not now - timedelta(hours=24) <= prior_at <= now):
                prior = None
        except (ValueError, TypeError, KeyError):
            prior = None
    if prior:
        matching = [(actor, entries) for (at, actor), entries in groups.items() if at == prior_at]
        if matching:
            actor, entries = matching[0]
            incoming = incoming_pair(actor, entries)
            member = action_staff(data, incoming or {}).get(prior["actorNo"], {})
            if (len(matching) != 1 or incoming is None or incoming.get("target") != prior["actorNo"]
                    or any(not done or cancelled for _action, done, cancelled in entries)
                    or evidence_key(entries) != prior["evidenceKey"] or member.get("name") != prior["name"]
                    or str(member.get("role", "")) != prior["role"]
                    or any(action_comparisons[id(action)].get("cancelled")
                           or action_comparisons[id(action)].get("group") == "review"
                           for action, _done, _cancelled in entries)):
                prior = None
        else:
            member = action_staff(data, {}).get(prior["actorNo"], {})
            if (groups and prior_at >= min(at for at, _actor in groups)
                    or member.get("name") != prior["name"] or str(member.get("role", "")) != prior["role"]):
                prior = None
    if prior and (not completed or prior_at > max(at for at, _action, _entries in completed)):
        if any(at > prior_at and any(done or cancelled for _action, done, cancelled in entries)
               for (at, _actor), entries in groups.items()):
            return unknown
        return {**prior, "capturedAt": now.isoformat()}
    if not completed:
        return unknown
    latest = max(at for at, _action, _entries in completed)
    latest_entries = [entry for entry in completed if entry[0] == latest]
    if len(latest_entries) != 1 or sum(at == latest for at, _actor in groups) != 1:
        return unknown
    # Partial submission, cancellation, or competing handoffs cannot certify who owns the desk.
    if any(at > latest and any(done or cancelled for _action, done, cancelled in entries)
           for (at, _actor), entries in groups.items()):
        return unknown
    at, incoming, entries = latest_entries[0]
    actor = str(incoming.get("target", ""))
    member = action_staff(data, incoming).get(actor, {})
    name, role = member.get("name", ""), member.get("role", "")
    if (not isinstance(name, str) or not isinstance(role, str)
            or not re.fullmatch(r"[1-9]\d{0,2}", actor) or not 2 <= len(name.strip()) <= 40
            or len(role.strip()) > 20 or any(ord(char) < 32 for char in name + role)):
        return unknown
    return {"schema_version": 1, "status": "confirmed", "actorNo": actor, "name": name.strip(),
            "role": role.strip(), "capturedAt": now.isoformat(),
            "handoffSlotAt": at.isoformat(), "evidenceKey": evidence_key(entries)}


def _frozen_responsibility(value, received_at: datetime) -> dict:
    now = _local_time(received_at)
    unknown = {"schema_version": 1, "status": "unknown", "capturedAt": now.isoformat()}
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
            or value.get("schema_version") != 1 or value.get("status") != "confirmed"):
        return unknown
    try:
        captured, effective = (datetime.fromisoformat(value[key]) for key in ("capturedAt", "handoffSlotAt"))
        if captured.utcoffset() is None or effective.utcoffset() is None:
            return unknown
        if captured != now or not captured - timedelta(hours=24) <= effective <= captured:
            return unknown
        if (not re.fullmatch(r"[1-9]\d{0,2}", value.get("actorNo", ""))
                or not re.fullmatch(r"[0-9a-f]{64}", value.get("evidenceKey", ""))
                or not isinstance(value.get("name"), str) or not 2 <= len(value["name"]) <= 40
                or not isinstance(value.get("role"), str) or len(value["role"]) > 20
                or any(ord(char) < 32 for char in value["name"] + value["role"])):
            return unknown
    except (ValueError, TypeError, KeyError):
        return unknown
    return {key: value[key] for key in NOTICE_RESPONSIBILITY_FIELDS}


def notice_responsibility_key(value, *, include_evidence: bool = True) -> str:
    """Validate frozen responsibility and identify the handoff or its exact proof."""
    try:
        proof = _frozen_responsibility(value, datetime.fromisoformat(value["capturedAt"]))
    except (KeyError, TypeError, ValueError):
        return ""
    if proof["status"] != "confirmed":
        return ""
    handoff_at = _local_time(datetime.fromisoformat(proof["handoffSlotAt"])).isoformat()
    fields = (proof["actorNo"], handoff_at)
    return "|".join((*fields, proof["evidenceKey"]) if include_evidence else fields)


def next_check_at(now: datetime) -> datetime:
    """Use clock-aligned periods; never schedule beyond the 08/22 boundary."""
    local = _local_time(now)
    minutes = 3 if 8 <= local.hour < 22 else 30
    floor = local.replace(second=0, microsecond=0, minute=local.minute // minutes * minutes)
    result = floor + timedelta(minutes=minutes)
    return result.replace(tzinfo=None) if now.tzinfo is None else result


def current_shift(schedule_data: dict, now: datetime) -> NoticeShift | None:
    """Find the station's present duty period, independently of the signed-in actor."""
    local = _local_time(now)
    fire_day = local.date() - timedelta(days=int(local.hour < 8))
    roc_date = f"{fire_day.year - 1911:03d}{fire_day:%m%d}"
    periods = set()
    for name in ("today", "tomorrow"):
        raw_day = schedule_data.get(name)
        if not isinstance(raw_day, dict):
            continue
        day = normalize_duty_board_day(raw_day)
        if day is None or day["roc_date"] != roc_date:
            continue
        for slot in day["slots"]:
            start_hour, end_hour = slot["start_hour"], slot["end_hour"]
            actors = tuple(sorted(set(slot["duty_nos"])))
            if not actors or not 0 <= start_hour < 24 or not 0 <= end_hour <= 24:
                continue
            start = datetime.combine(fire_day, datetime.min.time(), TAIPEI) + timedelta(
                hours=start_hour, days=int(start_hour < 8))
            end = datetime.combine(fire_day, datetime.min.time(), TAIPEI) + timedelta(
                hours=end_hour, days=int(end_hour < 8))
            if end <= start:
                end += timedelta(days=1)
            if end - start > timedelta(hours=24):
                continue
            periods.add((start, end, actors))
    merged = []
    for start, end, actors in sorted(periods):
        if merged and merged[-1][1] == start and merged[-1][2] == actors:
            merged[-1] = (merged[-1][0], end, actors)
        else:
            merged.append((start, end, actors))
    candidates = [p for p in merged if p[0] <= local < p[1]]
    if len(candidates) != 1:
        return None
    start, end, actors = candidates[0]
    label = f"{start:%H}-{end:%H}" if start.date() == end.date() else f"{start:%H}-翌日{end:%H}"
    return NoticeShift(f"{start.isoformat()}/{end.isoformat()}", label, start, end, actors)


class NoticeCollectionService:
    def __init__(self, package_root: Path, *, browser=None, poster=None, now_factory=None, sync_key_lookup=None):
        self.package_root = Path(package_root)
        self._browser = browser
        self._poster = poster
        self._sync_key_lookup = sync_key_lookup if sync_key_lookup is not None else self._default_sync_key
        self._now = now_factory or (lambda: datetime.now(TAIPEI))
        self.login_guard = NoticeLoginGuard(self.package_root)
        self.state_path = self.package_root / "runtime_outputs" / "notice_collection" / "state.json"
        self._state_error = False
        self.last_result: NoticeCollectionResult | None = None
        self._collection_stage = "scan"
        self._consecutive_scan_browser_failures = 0
        self._confirmed_for_read: set[str] = set()
        self._marked_for_read: set[str] = set()
        self._pending_read_for_attempt: set[str] = set()
        self._state = {"schema_version": 1, "collected": {}, "pending": [], "confirmed": {}, "manual": {}}
        if self.state_path.exists():
            try:
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
                if (state.get("schema_version") != 1 or not isinstance(state["collected"], dict)
                        or not isinstance(state["pending"], list)):
                    raise ValueError("invalid ledger")
                for key, timestamp in state["collected"].items():
                    if not isinstance(key, str) or not isinstance(timestamp, str):
                        raise ValueError("invalid ledger entry")
                    _local_time(datetime.fromisoformat(timestamp))
                for intent in state["pending"]:
                    if (not isinstance(intent, dict) or not isinstance(intent.get("records"), list)
                            or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", intent.get("request_id", ""))):
                        raise ValueError("invalid pending request")
                    _local_time(datetime.fromisoformat(intent["received_at"]))
                    for row in intent["records"]:
                        self._record_key(row)
                    publishers = intent.get("publishers", {})
                    if (not isinstance(publishers, dict)
                            or any(not isinstance(key, str) or not isinstance(value, str) or len(value) > 240
                                   for key, value in publishers.items())):
                        raise ValueError("invalid publisher metadata")
                    repair_keys = intent.get("repair_keys", [])
                    if (not isinstance(repair_keys, list)
                            or not all(isinstance(key, str) for key in repair_keys)
                            or not set(repair_keys) <= {row["key"] for row in intent["records"]}):
                        raise ValueError("invalid pending repair classification")
                metadata = state.setdefault("confirmed", {})
                if not isinstance(metadata, dict):
                    raise ValueError("invalid confirmed metadata")
                for key, record in metadata.items():
                    if (key not in state["collected"] or not isinstance(record, dict)
                            or not isinstance(record.get("subject", ""), str)
                            or record.get("read_state", "unknown") not in {"confirmed", "pending", "unknown"}):
                        raise ValueError("invalid confirmed record")
                    if "signing_state" in record:
                        signing, signed_by = record["signing_state"], record.get("signed_by")
                        if (signing not in {"confirmed", "unknown"} or not isinstance(signed_by, str)
                                or len(signed_by) > 40 or any(ord(char) < 32 for char in signed_by)
                                or (signing == "confirmed") != bool(signed_by)):
                            raise ValueError("invalid signing receipt")
                manual = state.setdefault("manual", {})
                if not isinstance(manual, dict):
                    raise ValueError("invalid manual observations")
                for key, record in manual.items():
                    if (not isinstance(key, str) or not isinstance(record, dict)
                            or not isinstance(record.get("subject"), str)
                            or record.get("read_state") != "confirmed"):
                        raise ValueError("invalid manual observation")
                    for field in ("published_at", "observed_at"):
                        _local_time(datetime.fromisoformat(record[field]))
                    if record.get("published_date") != _local_time(datetime.fromisoformat(record["published_at"])).date().isoformat():
                        raise ValueError("invalid manual publication date")
                self._state = state
            except (OSError, ValueError, KeyError, TypeError, AttributeError, NoticeCollectionError):
                self._state_error = True

    def verify_login(self, password: str, cancel=None) -> NoticeCollectionResult:
        """Verify a fresh fixed-account login without collecting or changing counts."""
        self._require_oa_access()
        self._check_cancel(cancel, verification=True)
        if not isinstance(password, str) or not password:
            raise NoticeLoginRequired("請先設定通報帳號 tyfd01214 的密碼。")
        try:
            if self._browser is None:
                from app_core.notice_collection_browser import NoticeBrowser
                self._browser = NoticeBrowser(self.package_root, login_guard=self.login_guard, now_factory=self._now)
            self._check_cancel(cancel, verification=True)
            self._browser.begin_login_verification(password)
            self._check_cancel(cancel, verification=True)
            rows = self._browser.scan_unread(password, cancel=cancel)
            self._check_cancel(cancel, verification=True)
            if not isinstance(rows, list):
                raise NoticeCollectionError("通報登入驗證未取得完整的未讀列表。")
            keys = {self._record_key(row) for row in rows}
            self.login_guard.finish_attempt(self._now(), verification=True)
        except NoticeCollectionError as exc:
            self._save_failure_diagnostic("login_verification", exc, secrets=(password,))
            try:
                self.login_guard.pause(exc.code)
            except NoticeCollectionError:
                pass
            raise
        except Exception as exc:
            self._save_failure_diagnostic("login_verification", exc, secrets=(password,))
            self.login_guard.pause()
            raise NoticeCollectionError("通報登入驗證未完成，請確認帳密、網站與網路狀態。") from None
        finally:
            end = getattr(self._browser, "end_login_verification", None)
            if callable(end):
                end()
        return NoticeCollectionResult(
            _local_time(self._now()), unread_count=len(keys), status="login_verified",
            message="通報帳號 tyfd01214 登入驗證成功。",
        )

    def collect(self, password: str, received_at: datetime, cancel=None, *, responsibility=None,
                signing_backfill=None) -> NoticeCollectionResult:
        try:
            self._require_oa_access()
            self.login_guard.require_allowed(self._now())
        except Exception:
            self._consecutive_scan_browser_failures = 0
            raise
        received_at = _local_time(received_at)
        self._responsibility = _frozen_responsibility(responsibility, received_at)
        before = set(self._state["collected"])
        self.last_result = NoticeCollectionResult(received_at, unread_count=None, marked_read_count=None)
        self._confirmed_for_read, self._marked_for_read = set(), set()
        self._pending_read_for_attempt = set()
        self._collection_stage = "scan"
        try:
            result = self._collect(password, received_at, cancel)
            self._collection_stage = "scan"
            self._reconcile_recent(password, received_at, cancel, signing_backfill=signing_backfill)
            self._pending_read_for_attempt = {key for key in self._pending_read_for_attempt
                if self._state["confirmed"].get(key, {}).get("read_state") != "confirmed"}
            result.pending_read_count = len(self._pending_read_for_attempt | self._pending_read_keys(received_at))
            if result.pending_read_count and result.status == "success":
                result.status, result.error_stage, result.message = "partial", "mark_read", PENDING_READ_MESSAGE
            result.signing_pending_count = sum(self._state["confirmed"].get(key, {}).get("signing_state") != "confirmed"
                                               for key in result.written_keys)
            if result.signing_pending_count and result.status == "success":
                result.status, result.error_stage, result.error_code = "partial", "write", "recipient_unconfirmed"
                result.message = f"已入表；{result.signing_pending_count} 則簽收人員待人工確認。"
            if result.backfilled_signing_keys:
                result.message += f" 已補簽 {len(result.backfilled_signing_keys)} 則通報。"
            self._consecutive_scan_browser_failures = 0
            return result
        except Exception as exc:
            self._save_failure_diagnostic("collect:" + self._collection_stage, exc, secrets=(password,))
            self._finish_failed_browser_scan(exc)
            result = self.last_result
            result.written_keys = sorted(set(result.written_keys) | (set(self._state["collected"]) - before))
            result.status = ("uncertain" if self._state["pending"] else
                             "partial" if result.written_keys else "failed")
            result.error_stage = ("state" if isinstance(exc, _NoticeStateError) or self._state_error
                                  else "login" if isinstance(exc, NoticeLoginRequired)
                                  else self._collection_stage if isinstance(exc, NoticeCollectionError) else "unknown")
            result.error_code = _safe_notice_error_code(getattr(exc, "code", ""))
            if result.unread_count is not None:
                result.pending_write_count = self._pending_write_count()
                self._pending_read_for_attempt = {key for key in
                    (self._confirmed_for_read | set(result.written_keys)) - self._marked_for_read
                    if self._state["confirmed"].get(key, {}).get("read_state") != "confirmed"}
                result.pending_read_count = len(self._pending_read_for_attempt | self._pending_read_keys(received_at))
            raise

    def _finish_failed_browser_scan(self, error: BaseException) -> None:
        """Recycle only after three failed rounds; retry on the existing schedule."""
        code = _safe_notice_error_code(getattr(error, "code", ""))
        recoverable = (self._collection_stage == "scan" and isinstance(error, NoticeCollectionError)
                       and code in {"list_navigation_failed", "list_wait_timeout"})
        if (self._collection_stage == "scan" and isinstance(error, NoticeCollectionError)
                and code in {"login_page_failed", "oa_login_page_failed", "oa_login_form_timeout", "oa_captcha_not_ready"}):
            recoverable = not self.login_guard.status(self._now())["paused"]
        if self._collection_stage == "scan" and code == "origin_mismatch":
            context = getattr(error, "page_context", {})
            origin = context.get("origin_class") if isinstance(context, dict) else None
            url = context.get("url_class") if isinstance(context, dict) else None
            recoverable = (isinstance(origin, str) and isinstance(url, str)
                           and ((origin in {"browser_error", "opaque"} and url in {"expected", "browser_error", "blank"})
                                or origin == "unknown" and url in {"browser_error", "blank"}))
        self._consecutive_scan_browser_failures = self._consecutive_scan_browser_failures + 1 if recoverable else 0
        if self._consecutive_scan_browser_failures < 3:
            return
        self._consecutive_scan_browser_failures = 0
        try:
            self.close()
        except Exception:
            pass  # Browser cleanup cannot replace the failure or change stored receipts.

    def _reconcile_recent(self, password: str, now: datetime, cancel, *, signing_backfill=None) -> None:
        """Keep already-read publications separate from automatic write receipts."""
        start, end = (now - timedelta(days=2)).date(), now.date()
        recent = self._browser.scan_recent(password, start, end, cancel=cancel)
        state = copy.deepcopy(self._state)
        manual = state.setdefault("manual", {})
        for row in recent:
            self._check_cancel(cancel)
            key = self._record_key(row)
            if row.get("isUnread") is not False:
                continue
            try:
                published = datetime.fromisoformat(row["publishedAt"])
                year, month, day = map(int, row["date"].split("-"))
                valid = (published.tzinfo is not None and start <= published.astimezone(TAIPEI).date() <= end
                    and published.astimezone(TAIPEI).strftime("%Y-%m-%d") == f"{year + 1911:04d}-{month:02d}-{day:02d}"
                    and published <= now + timedelta(minutes=5))
            except (KeyError, ValueError, TypeError, AttributeError):
                valid = False
            if not valid:
                raise NoticeCollectionError("通報公布日期時間無法確認，已停止本輪補查。", code="publication_invalid")
            published_at = published.astimezone(TAIPEI).isoformat(timespec="seconds")
            if key in state["collected"]:
                metadata = state.setdefault("confirmed", {}).setdefault(key, {})
                metadata.update(published_at=published_at)
                if metadata.get("read_state") == "pending":
                    metadata["read_state"] = "confirmed"
                publisher = self._publisher_text(row.get("publisher") or (
                    row.get("sender") if not metadata.get("publisher") else ""))
                if publisher:
                    metadata["publisher"] = publisher
                manual.pop(key, None)
                continue
            if any(key in {str(item.get("key")) for item in intent["records"]} for intent in state["pending"]):
                continue
            old = manual.get(key, {})
            manual[key] = {"subject": str(row.get("subject", ""))[:240], "published_at": published_at,
                "published_date": published.astimezone(TAIPEI).date().isoformat(),
                "observed_at": old.get("observed_at") or now.isoformat(timespec="seconds"), "read_state": "confirmed"}
        if state != self._state:
            self._persist(state)
        if signing_backfill:
            try:
                self._supplement_signatures(recent, signing_backfill, now, cancel)
            except NoticeCollectionError as exc:
                self._save_failure_diagnostic("collect:supplement_signatures", exc, secrets=(password,))
        result = self.last_result
        result.scan_scope, result.scan_from, result.scan_to = "publication_window", start.isoformat(), end.isoformat()
        result.scan_verified_at = _local_time(self._now()).isoformat(timespec="seconds")

    def _collect(self, password: str, received_at: datetime, cancel=None) -> NoticeCollectionResult:
        self._check_cancel(cancel)
        if self._state_error:
            raise NoticeCollectionError("通報收取紀錄無法讀取，請先確認本機紀錄；未送出通報。")
        if self._browser is None:
            from app_core.notice_collection_browser import NoticeBrowser
            self._browser = NoticeBrowser(self.package_root, login_guard=self.login_guard, now_factory=self._now)
        scanned = self._browser.scan_unread(password, cancel=cancel)
        rows = list({self._record_key(row): dict(row) for row in scanned}.values())
        received_at = _local_time(received_at)
        result = self.last_result
        result.unread_count, result.marked_read_count = len(rows), 0
        result.pending_write_count, result.pending_read_count = 0, 0
        if not rows and not self._state["pending"]:
            return result
        self._collection_stage = "write"
        confirmed, recovered = self._recover_pending(cancel, rows)
        self._confirmed_for_read = confirmed
        result.written_keys.extend(recovered)
        blocked = {row["key"] for intent in self._state["pending"] for row in intent["records"]}
        for offset in range(0, len(rows), MAX_RECORDS):
            batch = [row for row in rows[offset:offset + MAX_RECORDS]
                     if row["key"] not in blocked and row["key"] not in confirmed]
            if not batch:
                continue
            self._check_cancel(cancel)
            self._collection_stage = "write"
            existing, repairs = self._check_existing(batch)
            confirmed.update(existing)
            records = []
            for row in batch:
                if row["key"] in existing:
                    continue
                self._check_cancel(cancel)
                self._collection_stage = "scan"
                try:
                    body = self._browser.read_content(row, cancel=cancel)
                    content = str(body.get("content", "") if isinstance(body, dict) else body).strip()
                    if isinstance(body, dict) and body.get("images") and not getattr(self, "_image_protocol_ready", False):
                        raise NoticeCollectionError("試算表圖片收取尚未就緒，已保留未讀狀態。")
                except NoticeLoginRequired:
                    raise
                except Exception:
                    result.error_count += 1
                    result.error_stage = "scan"
                    continue
                if content in ("", "內文抓取失敗", "讀取失敗", "權限限制"):
                    result.error_count += 1
                    result.error_stage = "scan"
                    continue
                records.append({**self._metadata(row), "content": content,
                                **({"images": body["images"]} if isinstance(body, dict) and body.get("images") else {}),
                                "receivedAt": received_at.strftime("%Y.%m.%d.%H%M"),
                                "responsibility": copy.deepcopy(self._responsibility)})
            if records:
                self._check_cancel(cancel)
                self._collection_stage = "state"
                intent = {"request_id": "notice-" + uuid4().hex,
                          "received_at": received_at.isoformat(),
                          "publishers": {row["key"]: self._publisher_text(row.get("publisher") or row.get("sender"))
                                         for row in batch},
                          "records": [{**self._metadata(row), "responsibility": copy.deepcopy(row["responsibility"])}
                                      for row in records],
                          "repair_keys": sorted(repairs & {row["key"] for row in records})}
                state = copy.deepcopy(self._state)
                state["pending"].append(intent)
                self._persist(state)
                self._collection_stage = "write"
                payload = {"action": "writeRecords", "requestId": intent["request_id"], "records": records}
                try:
                    handled, written = self._write_with_recovery(intent, payload, cancel)
                except (_NoticeStateError, _NoticeSigningError):
                    raise
                except NoticeCollectionError:
                    handled, written = set(), []
                confirmed.update(handled)
                result.written_keys.extend(written)
                result.error_count += len(records) - len(handled)
        to_mark = [row for row in rows if row["key"] in confirmed]
        if to_mark:
            self._check_cancel(cancel)
            self._collection_stage = "mark_read"
            self._pending_read_for_attempt = {row["key"] for row in to_mark}
            try:
                marked = set(self._browser.mark_read(to_mark, cancel=cancel))
                expected = {row["key"] for row in to_mark}
                result.marked_read_count = len(marked & expected)
                result.error_count += len(expected - marked)
                self._marked_for_read = marked & expected
                if expected - marked:
                    self._save_failure_diagnostic("collect:mark_read", NoticeCollectionError(
                        "通報已讀回報不完整，未確認的通報保留待確認狀態。"), secrets=(password,))
            except Exception as exc:
                self._save_failure_diagnostic("collect:mark_read", exc, secrets=(password,))
                result.error_count += len(to_mark)
            self._pending_read_for_attempt.difference_update(self._marked_for_read)
            result.pending_read_count = len({row["key"] for row in to_mark} - self._marked_for_read)
            if result.pending_read_count:
                result.error_stage = "mark_read"
        # A complete unread scan also confirms recovered receipts already absent
        # from that list, without claiming we marked them during this attempt.
        confirmed_read = self._marked_for_read | (confirmed - {row["key"] for row in rows})
        state = copy.deepcopy(self._state)
        changed = False
        for key in confirmed_read:
            if key in state["collected"]:
                record = state.setdefault("confirmed", {}).setdefault(key, {})
                if record.get("read_state") != "confirmed":
                    record["read_state"] = "confirmed"
                    changed = True
        if changed:
            self._collection_stage = "state"
            self._persist(state)
        pending_keys = {row["key"] for intent in self._state["pending"] for row in intent["records"]}
        result.error_count += len({row["key"] for row in rows} & (blocked - confirmed))
        result.pending_write_count = len(pending_keys)
        if pending_keys:
            result.error_stage = "write"
        result.status = "uncertain" if pending_keys else "partial" if result.error_count else "success"
        result.message = (f"已確認收取 {len(result.written_keys)} 則通報。" if not result.error_count
                          else "部分通報尚未完成收取或已讀確認，將保留未完成狀態。")
        if pending_keys:
            result.message = "通報寫入收據仍待確認；未確認的通報保留未讀，待下輪安全重試。"
        return result

    def _receipt(self, intent: dict) -> dict | None:
        try:
            response = self._post({"action": "getWriteResult", "requestId": intent["request_id"]})
            if (response.get("status") == "success" and isinstance(response.get("found"), bool)
                    and response.get("requestId") == intent["request_id"]):
                return {"status": "success", "requestId": intent["request_id"],
                        "found": response["found"], "result": response.get("result")}
        except NoticeCollectionError:
            pass
        return None

    def _recover_pending(self, cancel, rows: list[dict]) -> tuple[set[str], list[str]]:
        confirmed, written = set(), []
        for intent in list(self._state["pending"]):
            self._check_cancel(cancel)
            receipt = self._receipt(intent)
            if receipt is not None and receipt["found"]:
                try:
                    handled, recovered = self._finish_write(intent, receipt)
                    confirmed.update(handled)
                    written.extend(recovered)
                    continue
                except (_NoticeStateError, _NoticeSigningError):
                    raise
                except NoticeCollectionError:
                    pass
            try:
                existing, _repairs = self._check_existing(intent["records"])
                confirmed.update(existing)
            except NoticeCollectionError:
                continue
            # Receipts expire after ten minutes. Complete durable rows settle an
            # old intent without guessing who wrote them or adding new counts.
            if existing == {row["key"] for row in intent["records"]}:
                state = copy.deepcopy(self._state)
                state["pending"] = [p for p in state["pending"] if p["request_id"] != intent["request_id"]]
                self._persist(state)
                continue
            if receipt is None or receipt["found"] is not False:
                continue
            records = self._rehydrate_pending(intent, rows, cancel)
            if records is None:
                continue
            self._check_cancel(cancel)
            self._collection_stage = "write"
            payload = {"action": "writeRecords", "requestId": intent["request_id"], "records": records}
            try:
                handled, recovered = self._write_with_recovery(intent, payload, cancel)
                confirmed.update(handled)
                written.extend(recovered)
            except (_NoticeStateError, _NoticeSigningError):
                raise
            except NoticeCollectionError:
                pass
        return confirmed, written

    def _rehydrate_pending(self, intent: dict, rows: list[dict], cancel) -> list[dict] | None:
        """Re-read the same live notices; never persist their full content locally."""
        originals = intent["records"]
        current = {row["key"]: row for row in rows}
        if (not 0 < len(originals) <= MAX_RECORDS
                or len({row["key"] for row in originals}) != len(originals)):
            return None
        for row in originals:
            notice_id = str(row.get("noticeId", ""))
            if (not re.fullmatch(r"\d+", notice_id) or row["key"] != notice_id
                    or row["key"] not in current
                    or self._metadata(current[row["key"]]) != self._metadata(row)):
                return None
        received_at = _local_time(datetime.fromisoformat(intent["received_at"]))
        records = []
        for row in originals:
            self._check_cancel(cancel)
            self._collection_stage = "scan"
            try:
                body = self._browser.read_content(current[row["key"]], cancel=cancel)
                content = str(body.get("content", "") if isinstance(body, dict) else body).strip()
                if isinstance(body, dict) and body.get("images") and not getattr(self, "_image_protocol_ready", False):
                    return None
            except NoticeLoginRequired:
                raise
            except Exception:
                return None
            if content in ("", "內文抓取失敗", "讀取失敗", "權限限制"):
                return None
            records.append({**self._metadata(row), "content": content,
                            **({"images": body["images"]} if isinstance(body, dict) and body.get("images") else {}),
                            "receivedAt": received_at.strftime("%Y.%m.%d.%H%M"),
                            "responsibility": _frozen_responsibility(row.get("responsibility"), received_at)})
        return records

    def _write_with_recovery(self, intent: dict, payload: dict, cancel) -> tuple[set[str], list[str]]:
        for attempt in range(2):
            self._check_cancel(cancel)
            response = None
            try:
                response = self._post(payload)
                return self._finish_write(intent, response)
            except (_NoticeStateError, _NoticeSigningError):
                raise
            except NoticeCollectionError:
                if not any(p["request_id"] == intent["request_id"] for p in self._state["pending"]):
                    return set(), []
            self._check_cancel(cancel)
            receipt = self._receipt(intent)
            if receipt is not None and receipt["found"]:
                try:
                    return self._finish_write(intent, receipt)
                except (_NoticeStateError, _NoticeSigningError):
                    raise
                except NoticeCollectionError:
                    pass
            try:
                existing, _repairs = self._check_existing(intent["records"])
            except NoticeCollectionError:
                existing = set()
            if existing == {row["key"] for row in intent["records"]}:
                return existing, []
            # A malformed/mismatched response is not a reason to issue a new write.
            # Transport/explicitly retryable failures get one receipt-checked retry,
            # using exactly the original request ID and records.
            if response is not None and not response.get("uncertain") and not response.get("retryable"):
                return existing, []
            if attempt == 1:
                return existing, []
        return set(), []

    def _check_existing(self, rows: list[dict]) -> tuple[set[str], set[str]]:
        response = self._post({"action": "checkExisting", "records": [self._metadata(row) for row in rows]})
        self._image_protocol_ready = type(response.get("imageProtocol")) is int and response["imageProtocol"] == 1
        values = response.get("existingKeys")
        retry_values = response.get("retryKeys", [])
        if (response.get("status") != "success" or not isinstance(values, list)
                or not isinstance(retry_values, list)):
            raise NoticeCollectionError("試算表比對未完成，未擷取內文或標記已讀。")
        keys = {self._record_key(row) for row in rows}
        existing = {str(key) for key in values}
        repairs = {str(key) for key in retry_values}
        if not (existing | repairs) <= keys or existing & repairs:
            raise NoticeCollectionError("試算表比對的通報識別碼不符，已停止收取。")
        return existing, repairs

    def _supplement_signatures(self, recent: list[dict], window: dict, now: datetime, cancel) -> None:
        try:
            logged_at = datetime.fromisoformat(window["capturedAt"])
            start = datetime.fromisoformat(window["backfillFrom"])
            proof = _frozen_responsibility(window, logged_at)
            if (proof["status"] != "confirmed" or start.utcoffset() is None
                    or not datetime.fromisoformat(proof["handoffSlotAt"]) <= start < logged_at <= now):
                return
        except (KeyError, TypeError, ValueError):
            return
        observed_dates: dict[str, set[str]] = {}
        for row in recent:
            key = self._record_key(row)
            if key == row.get("noticeId"):
                observed_dates.setdefault(key, set()).add(row["date"])
        candidates = []
        for key, received in self._state["collected"].items():
            meta = self._state["confirmed"].get(key, {})
            original_proof = meta.get("responsibility", {})
            if (meta.get("signing_state") != "unknown" or meta.get("signed_by")
                    or (isinstance(original_proof, dict) and original_proof.get("status") == "confirmed"
                        and original_proof.get("actorNo") != proof["actorNo"])):
                continue
            at = _local_time(datetime.fromisoformat(received))
            if not start <= at < logged_at:
                continue
            dates = observed_dates.get(key, set())
            original_date = meta.get("notice_date")
            if isinstance(original_date, str) and re.fullmatch(r"\d{3}-\d{2}-\d{2}", original_date):
                dates = dates | {original_date}
            if len(dates) == 1:
                candidates.append({"key": key, "noticeId": key, "date": next(iter(dates)),
                                   "receivedAt": at.strftime("%Y.%m.%d.%H%M"),
                                   "responsibility": {**proof, "capturedAt": at.isoformat()}})
        for offset in range(0, len(candidates), MAX_RECORDS):
            self._check_cancel(cancel)
            batch = candidates[offset:offset + MAX_RECORDS]
            response = self._post({"action": "supplementSignatures", "fromAt": start.isoformat(),
                                   "loginAt": logged_at.isoformat(), "records": batch})
            results = response.get("signingResults")
            expected = {row["key"]: row for row in batch}
            if response.get("status") != "success" or not isinstance(results, list):
                raise NoticeCollectionError("補簽回報不完整。")
            seen = set()
            state = copy.deepcopy(self._state)
            for item in results:
                key = item.get("key") if isinstance(item, dict) else None
                if not isinstance(key, str) or key not in expected or key in seen:
                    raise NoticeCollectionError("補簽回報與原始通報不符。")
                recipient = item.get("recipient")
                entry_proof = expected[key]["responsibility"]
                if (item.get("status") != "confirmed" or not isinstance(recipient, str)
                        or not _signing_recipient_matches(entry_proof, recipient)):
                    raise NoticeCollectionError("補簽回報與正式交班人員不符。")
                seen.add(key)
                state["confirmed"][key].update(signing_state="confirmed", signed_by=recipient,
                                               responsibility=entry_proof)
            if seen:
                self._persist(state)
                self.last_result.backfilled_signing_keys.extend(sorted(seen))

    def _finish_write(self, intent: dict, response: dict) -> tuple[set[str], list[str]]:
        if response.get("requestId") != intent["request_id"]:
            raise NoticeCollectionError("試算表寫入收據識別碼不符，保留待確認紀錄。")
        if response.get("status") != "success":
            if not response.get("uncertain") and not response.get("retryable"):
                state = copy.deepcopy(self._state)
                state["pending"] = [p for p in state["pending"] if p["request_id"] != intent["request_id"]]
                self._persist(state)
            raise NoticeCollectionError("試算表未確認寫入成功。")
        outcome = response.get("result")
        if (not isinstance(outcome, dict) or not isinstance(outcome.get("handledKeys"), list)
                or not isinstance(outcome.get("writtenKeys"), list)):
            raise NoticeCollectionError("試算表寫入收據不完整，保留待確認紀錄。")
        keys = {row["key"] for row in intent["records"]}
        handled = {str(key) for key in outcome["handledKeys"]}
        written = {str(key) for key in outcome["writtenKeys"]}
        if not written <= handled <= keys:
            raise NoticeCollectionError("試算表寫入收據通報識別碼不符，保留待確認紀錄。")
        state = copy.deepcopy(self._state)
        newly_written = sorted(written - set(intent.get("repair_keys", [])) - state["collected"].keys())
        signatures = response.get("result", {}).get("signingResults", [])
        if (not isinstance(signatures, list) or any(not isinstance(item, dict) or item.get("key") not in written
                or item.get("status") not in {"confirmed", "unknown"} or not isinstance(item.get("recipient"), str)
                or len(item["recipient"]) > 40 or any(ord(char) < 32 for char in item["recipient"])
                or (item["status"] == "confirmed") != bool(item["recipient"]) for item in signatures)
                or len({item["key"] for item in signatures}) != len(signatures)):
            raise _NoticeSigningError("試算表簽收回報無法確認，保留待確認紀錄。", code="recipient_unconfirmed")
        signed = {item["key"]: item for item in signatures}
        for key in newly_written:
            state["collected"][key] = intent["received_at"]
            row = next(row for row in intent["records"] if row["key"] == key)
            proof = row.get("responsibility", {})
            signature = signed.get(key, {})
            if signature.get("status") == "confirmed" and not _signing_recipient_matches(proof, signature["recipient"]):
                raise _NoticeSigningError("簽收回報與收取時責任人不符，保留待確認。", code="recipient_unconfirmed")
            state.setdefault("confirmed", {})[key] = {
                "subject": str(row.get("subject", ""))[:240], "read_state": "pending",
                **({"notice_date": row["date"]} if row.get("noticeId") == key else {}),
                "publisher": self._publisher_text(intent.get("publishers", {}).get(key) or row.get("sender")),
                "responsibility": copy.deepcopy(row.get("responsibility", {})),
                "signing_state": signed.get(key, {}).get("status", "unknown"),
                "signed_by": signed.get(key, {}).get("recipient", ""),
            }
        state["pending"] = [p for p in state["pending"] if p["request_id"] != intent["request_id"]]
        self._persist(state)
        return handled, newly_written

    def _pending_write_count(self) -> int:
        return len({row["key"] for intent in self._state["pending"] for row in intent["records"]})

    def _pending_read_keys(self, now: datetime, shift: NoticeShift | None = None, extra_keys=()) -> set[str]:
        local = _local_time(now)
        pending = set()
        for key, timestamp in self._state["collected"].items():
            received = _local_time(datetime.fromisoformat(timestamp))
            if (self._state["confirmed"].get(key, {}).get("read_state") == "pending"
                    and (received.date() == local.date() or key in extra_keys
                         or shift is not None and _local_time(shift.start) <= received < _local_time(shift.end))):
                pending.add(key)
        return pending

    def report_parts(self, run_id: str, state: str, reported_at: datetime, *, started_at=None,
                     next_check: datetime, shift: NoticeShift | None = None,
                     result: NoticeCollectionResult | None = None, error_stage: str = "") -> list[dict]:
        """Export only confirmed metadata, keeping original receipt times and typed unknowns."""
        now = _local_time(reported_at)
        terminal = state not in {"running", "waiting", "missing_credentials"}
        if self._state_error:
            error_stage, result = "state", None
        raw_new = set(result.written_keys) if result is not None else set()
        backfilled = set(result.backfilled_signing_keys) if result is not None else set()
        records = []
        for key, received in self._state["collected"].items() if not self._state_error else ():
            received_at = _local_time(datetime.fromisoformat(received))
            if (received_at.date() != now.date() and key not in raw_new and key not in backfilled
                    and not (shift is not None and _local_time(shift.start) <= received_at < _local_time(shift.end))):
                continue
            metadata = self._state.get("confirmed", {}).get(key, {})
            records.append({"key": hashlib.sha256(key.encode("utf-8")).hexdigest(),
                "subject": str(metadata.get("subject", ""))[:240], "received_at": received_at.isoformat(),
                "read_state": metadata.get("read_state", "unknown"),
                **({"signing_state": metadata["signing_state"], "signed_by": metadata.get("signed_by", "")}
                   if "signing_state" in metadata else {}),
                **({"published_at": metadata["published_at"]} if metadata.get("published_at") else {})})
        records.sort(key=lambda row: (row["received_at"], row["key"]))
        new_keys = {hashlib.sha256(key.encode("utf-8")).hexdigest() for key in raw_new}
        messages = {
            "running": "正在檢查未讀通報。", "waiting": "等待公務作業完成後檢查通報。",
            "missing_credentials": "通報專用帳號尚未完成密碼設定。",
            "success": "本輪通報檢查已完成。", "partial": "部分通報尚未完成入表或已讀確認。",
            "uncertain": "通報寫入收據仍待確認，未確認的通報保留未讀。",
            "failed": "通報檢查未完成，請確認網站、登入或本機紀錄狀態。",
        }
        oldest_manual_day = (result.scan_from if result is not None and result.scan_scope == "publication_window"
                             else (now.date() - timedelta(days=2)).isoformat())
        manual_records = [{"key": hashlib.sha256(key.encode("utf-8")).hexdigest(),
                           **{field: value for field, value in record.items() if field != "observed_duty_key"}}
            for key, record in sorted(self._state.get("manual", {}).items())
            if not self._state_error and key not in self._state["collected"]
            and oldest_manual_day <= record["published_date"] <= now.date().isoformat()]
        count = max(1, (max(len(records), len(manual_records)) + MAX_RECORDS - 1) // MAX_RECORDS)
        report = {"schema_version": 1, "run_id": run_id, "part_count": count, "state": state,
            "started_at": _local_time(started_at).isoformat() if started_at is not None else "",
            "completed_at": now.isoformat() if terminal else "", "reported_at": now.isoformat(),
            "next_check_at": _local_time(next_check).isoformat(), "calendar_day": now.date().isoformat(),
            "shift_start": _local_time(shift.start).isoformat() if shift is not None else "",
            "shift_end": _local_time(shift.end).isoformat() if shift is not None else "",
            "unread_count": result.unread_count if result is not None else None,
            "new_count": len(raw_new) if result is not None else None,
            "marked_read_count": result.marked_read_count if result is not None else None,
            "pending_write_count": result.pending_write_count if result is not None else None,
            "pending_read_count": result.pending_read_count if result is not None else None,
            "error_stage": error_stage or (result.error_stage if result is not None else ""),
            "message": messages[state]}
        if not self._state_error and result is not None and result.pending_read_count is not None:
            pending = self._pending_read_keys(now, shift, raw_new)
            if result is self.last_result:
                pending.update(self._pending_read_for_attempt)
            report["pending_read_count"] = max(result.pending_read_count, len(pending))
            if report["pending_read_count"] and state == "success":
                report.update(state="partial", error_stage="mark_read", message=PENDING_READ_MESSAGE)
        if result is not None and result.scan_scope == "publication_window":
            report.update(scan_scope=result.scan_scope, scan_from=result.scan_from, scan_to=result.scan_to,
                          scan_verified_at=now.isoformat(timespec="seconds"))
        error_code = _safe_notice_error_code(getattr(result, "error_code", ""))
        if state in {"failed", "partial", "uncertain"} and error_code:
            report["error_code"] = error_code
        return [{**report, "part_index": index,
                 "records": records[index * MAX_RECORDS:(index + 1) * MAX_RECORDS],
                  **({"manual_records": manual_records[index * MAX_RECORDS:(index + 1) * MAX_RECORDS]}
                     if manual_records or result is not None and result.scan_scope == "publication_window" else {}),
                 "new_keys": sorted(new_keys & {row["key"] for row in records[index * MAX_RECORDS:(index + 1) * MAX_RECORDS]})}
                for index in range(count)]

    def _persist(self, state: dict) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_name("state-" + uuid4().hex + ".tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            temporary.replace(self.state_path)
        except OSError:
            raise _NoticeStateError("通報收取紀錄無法安全儲存，已停止寫入及已讀操作。") from None
        self._state = state

    @staticmethod
    def _default_sync_key() -> str:
        explicit = os.environ.get("SINPOSMART_NOTICE_COLLECTION_SYNC_KEY", "").strip()
        if explicit:
            return explicit
        token = os.environ.get("SINPOSMART_CREDENTIAL_SYNC_TOKEN", "").strip()
        return (hmac.new(token.encode("utf-8"), b"SinpoSmartNoticeCollection:v1", hashlib.sha256).hexdigest()
                if token else "")

    def _save_failure_diagnostic(self, stage: str, error: BaseException, *, secrets: tuple[str, ...] = ()) -> None:
        """Record bounded technical evidence without notice bodies or authentication payloads."""
        path = self.package_root / "runtime_outputs" / "browser" / "notice_collection_failure.json"
        try:
            previous = json.loads(path.read_text(encoding="utf-8")) if path.is_file() and path.stat().st_size <= 65536 else {}
            failures = previous.get("failures", []) if isinstance(previous, dict) else []
            failures = failures if isinstance(failures, list) else []
            entry = {"occurred_at": _local_time(self._now()).isoformat(timespec="seconds"),
                     "stage": stage, "exception": diagnostic_exception(error, secrets)}
            raw_context = getattr(error, "page_context", {})
            context = sanitize_diagnostic_value(raw_context, secrets)
            if isinstance(context, dict):
                if isinstance(raw_context, dict) and type(raw_context.get("account_confirmed")) is bool:
                    context["account_confirmed"] = raw_context["account_confirmed"]
                safe_context = {}
                for key in ("origin_class", "url_class"):
                    value = context.get(key)
                    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", value):
                        safe_context[key] = value
                for key, allowed in (("navigation_step", {"get", "refresh"}),
                                     ("exception_type", NOTICE_NAVIGATION_EXCEPTION_TYPES),
                                     ("net_error_code", NOTICE_NAVIGATION_NET_ERROR_CODES | {""})):
                    value = context.get(key)
                    if isinstance(value, str) and value in allowed:
                        safe_context[key] = value
                for key in ("expected_page", "expected_filter", "page", "pages", "total", "row_count",
                            "date_rows", "read_filter"):
                    if key in context and (context[key] is None or type(context[key]) is int and 0 <= context[key] <= 10_000_000):
                        safe_context[key] = context[key]
                for key in ("loading", "filtered", "ajax_active", "account_confirmed", "date_range_confirmed", "page_load_timeout",
                            "keys_complete", "keys_unique", "page_changed"):
                    if key in context and (context[key] is None or type(context[key]) is bool):
                        safe_context[key] = context[key]
                blocked = context.get("blocked_checks")
                if isinstance(blocked, list):
                    allowed = {"filtered", "loading", "read_filter", "date_range_confirmed", "ajax_active",
                        "page", "pages", "total", "date_rows", "keys_unique", "keys_complete", "page_changed",
                        "row_presence", "origin_class", "account_confirmed", "navigation"}
                    safe_context["blocked_checks"] = sorted({key for key in blocked if isinstance(key, str) and key in allowed})
                if safe_context:
                    entry["context"] = safe_context
            failures = failures[-9:] + [entry]
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name("notice-diagnostic-" + uuid4().hex + ".tmp")
            temporary.write_text(json.dumps({"failures": failures}, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(path)
        except Exception:
            pass  # Evidence must not change retry, receipt or official-read behavior.

    def _post(self, payload: dict) -> dict:
        sync_key = ""
        stage = "apps_script:" + str(payload.get("action") or "unknown")[:40]
        try:
            if self._poster is not None:
                response = self._poster(payload)
            else:
                sync_key = self._sync_key_lookup()
                if not isinstance(sync_key, str) or not sync_key.strip():
                    raise ValueError("notice authorization is not configured")
                body = {**payload, "sync_key": sync_key.strip()}
                request = urllib.request.Request(
                    APPS_SCRIPT_URL, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    {"Content-Type": "text/plain;charset=utf-8"}, method="POST")
                with urllib.request.urlopen(request, timeout=45) as opened:
                    response = json.loads(opened.read(5 * 1024 * 1024))
            if not isinstance(response, dict):
                raise ValueError("invalid response")
            if response.get("status") == "error":
                detail = response.get("message") or response.get("error")
                self._save_failure_diagnostic(stage, ValueError(detail if isinstance(detail, str) else "Apps Script 回覆未成功。"), secrets=(sync_key,))
            return response
        except Exception as exc:
            self._save_failure_diagnostic(stage, exc, secrets=(sync_key,))
            if payload.get("action") == "checkExisting" and (isinstance(exc, TimeoutError)
                    or isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)):
                raise NoticeCollectionError("既有通報比對逾時，本批尚未送出新寫入，將於下輪重新比對。",
                                            code="spreadsheet_check_timeout") from None
            raise NoticeCollectionError("通報試算表連線或回覆未確認，請稍後再檢查。") from None

    @staticmethod
    def _record_key(row: dict) -> str:
        if not isinstance(row, dict):
            raise NoticeCollectionError("通報識別資料不完整，已停止收取。")
        key = str(row.get("key") or row.get("noticeId") or "").strip()
        if not key or not re.fullmatch(r"\d{3}-\d{2}-\d{2}", str(row.get("date", ""))):
            raise NoticeCollectionError("通報識別資料不完整，已停止收取。")
        row["key"] = key
        return key

    @staticmethod
    def _metadata(row: dict) -> dict:
        return {name: str(row.get(name, "") or "") for name in ("key", "date", "noticeId", "subject", "sender")}

    def _check_cancel(self, cancel, *, verification=False) -> None:
        self.login_guard.require_allowed(self._now(), verification=verification)
        if cancel is not None and cancel():
            raise NoticeCollectionError("通報收取已停止，未開始新的寫入或已讀操作。", code="cancelled")

    def _require_oa_access(self) -> None:
        if oa_access_paused(self.package_root):
            raise NoticeLoginRequired(OA_ACCESS_MESSAGES["oa_access_paused"], code="oa_access_paused")

    def login_protection(self, now: datetime) -> dict:
        status = self.login_guard.status(now)
        if oa_access_paused(self.package_root):
            status.update(paused=True, code="oa_access_paused",
                          message=OA_ACCESS_MESSAGES["oa_access_paused"] + " 請人工收取通報。")
        return status

    def pause_expired_login(self, now: datetime) -> None:
        self.login_guard.latch_expiry(now)

    def counts(self, now: datetime, shift: NoticeShift | None = None, *,
               responsibility: dict | None = None) -> tuple[int, int]:
        """Count verified receipts for an actual handoff, or receipts in a scheduled period."""
        if self._state_error:
            raise NoticeCollectionError("通報收取紀錄無法讀取，統計暫時無法確認。")
        local = _local_time(now)
        state = self._state
        collected = state["collected"]
        timestamps = {key: _local_time(datetime.fromisoformat(value)) for key, value in collected.items()}
        today = sum(value.date() == local.date() for value in timestamps.values())
        today += sum(record["published_date"] == local.date().isoformat()
                     for key, record in state.get("manual", {}).items() if key not in collected)
        duty_key = notice_responsibility_key(responsibility, include_evidence=False)
        if duty_key:
            handoff_at = _local_time(datetime.fromisoformat(responsibility["handoffSlotAt"]))
            try:
                receipt_from = datetime.fromisoformat(responsibility.get("verifiedReceiptFrom", ""))
                if receipt_from.utcoffset() is None or receipt_from < handoff_at:
                    receipt_from = None
            except (TypeError, ValueError):
                receipt_from = None
            confirmed = state.get("confirmed", {})
            shift_count = 0
            for key, received_at in timestamps.items():
                if not handoff_at <= received_at <= local:
                    continue
                # Evidence may be refreshed for the same person and handoff.
                receipt_duty = notice_responsibility_key(
                    confirmed.get(key, {}).get("responsibility"), include_evidence=False,
                )
                if receipt_duty == duty_key or (not receipt_duty and receipt_from is not None
                                                and received_at >= receipt_from):
                    shift_count += 1
        else:
            shift_count = (sum(_local_time(shift.start) <= value < _local_time(shift.end)
                               for value in timestamps.values()) if shift is not None else 0)
        return shift_count, today

    @staticmethod
    def _publisher_text(value) -> str:
        return " ".join(value.split())[:240] if isinstance(value, str) else ""

    def shift_records(self, shift: NoticeShift) -> list[dict]:
        """Read confirmed receipts without changing their time, identity or signing."""
        if self._state_error:
            raise NoticeCollectionError("通報收取紀錄無法讀取，提醒暫時無法確認。")
        rows = []
        for key, timestamp in self._state["collected"].items():
            received = _local_time(datetime.fromisoformat(timestamp))
            if not _local_time(shift.start) <= received < _local_time(shift.end):
                continue
            metadata = self._state.get("confirmed", {}).get(key, {})
            raw = self._publisher_text(metadata.get("publisher"))
            parts = [part.strip() for part in raw.split("/") if part.strip()]
            leaf = parts[-1] if parts else ""
            match = re.fullmatch(r"(.+(?:科|室|隊|組|局|中心|所))\s*(.+)", leaf)
            if match:
                unit, name = match[1].strip(), match[2].strip()
            elif len(parts) > 1:
                unit, name = "/".join(parts[:-1]), leaf
            elif len(leaf.split()) > 1:
                unit, name = leaf.rsplit(None, 1)
            elif re.search(r"(?:科|室|隊|組|局|中心|所)$", leaf):
                unit, name = leaf, ""
            else:
                unit, name = "", leaf
            rows.append((received, key, {"time": received.strftime(
                "%H:%M" if received.date() == _local_time(shift.start).date() else "%m/%d %H:%M"),
                "unit": unit or "單位未提供", "name": name or "發布人未提供",
                "subject": str(metadata.get("subject") or "主旨未提供")[:240]}))
        return [row for _at, _key, row in sorted(rows, key=lambda item: (item[0], item[1]))]

    def monthly_spreadsheet_url(self, now: datetime) -> str:
        local = _local_time(now)
        response = self._post({"action": "getMonthlySpreadsheetLink", "year": local.year, "month": local.month})
        identifier = response.get("spreadsheetId")
        url = f"https://docs.google.com/spreadsheets/d/{identifier}/edit"
        if (response.get("status") != "success" or response.get("year") != local.year
                or response.get("month") != local.month or not isinstance(identifier, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", identifier)
                or response.get("spreadsheetUrl") != url):
            raise NoticeCollectionError("當月通報試算表連結尚未確認，請稍後重試。")
        return url

    @property
    def has_browser_session(self) -> bool:
        return self._browser is not None

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
