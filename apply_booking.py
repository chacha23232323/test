"""Search availability and request email verification for an application."""

import time

SCRIPT_START = time.perf_counter()
START_UTC = time.time()

import argparse
import json
import os
import re
import signal
import sys
from pathlib import Path
from contextlib import contextmanager
from datetime import date, datetime, timezone
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from booking_ledger import (
    BookingLedger, BookingAccessPaused, BookingAccessDenied, BOOKING_FAILED, BOOKING_RETRY,
    BOOKING_PAUSED, BOOKING_DEFERRED, BOOKING_NO_AVAILABILITY, check_booking_access, check_site_status,
    deferred_ledger_enabled, booking_operation_lock, local_attempt_path, mark_local_attempt,
    clear_local_attempt, recover_local_attempt, snapshot_path, snapshot_status, remember_snapshot_record,
)
from finish_booking import booking_origin, config_from_env, final_submission, gmail_headers

TIMEOUT = (10, 30)
_metric_lines = []
_failure_stage = None
_last_http = None
_requires_review = False
_active_stage = None
_last_http_stage = None
_failure_http = None
_failure_network = None


def remember_network_failure(error):
    global _failure_http, _failure_network
    if isinstance(error, requests.HTTPError) and error.response is not None:
        _failure_http = error.response.status_code
        _failure_network = "HTTPエラー"
    elif isinstance(error, requests.Timeout):
        _failure_network = "通信タイムアウト"
    elif isinstance(error, requests.ConnectionError):
        _failure_network = "接続エラー"
    elif isinstance(error, requests.RequestException):
        _failure_network = "通信エラー"


def queue_metric(message):
    _metric_lines.append(message)


def flush_metrics():
    if _metric_lines:
        print("\n".join(_metric_lines), flush=True)
        _metric_lines.clear()


def handle_termination(signum, frame):
    try:
        flush_metrics()
    finally:
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)


@contextmanager
def timed_step(label):
    global _active_stage, _failure_stage
    previous = _active_stage
    _active_stage = label
    start = time.perf_counter()
    outcome = "完了"
    try:
        yield
    except BaseException as error:
        outcome = "中断"
        if _failure_stage is None:
            _failure_stage = label
            remember_network_failure(error)
        raise
    finally:
        _active_stage = previous
        end = time.perf_counter()
        key = os.environ.get("BOOKING_TIMING_KEY", "")
        queue_metric(
            f"[申込計測] {key} {label} | {outcome} | 所要 {(end - start) * 1000:.1f} ms"
            f" | スクリプト開始から {(start - SCRIPT_START) * 1000:.1f}"
            f" → {(end - SCRIPT_START) * 1000:.1f} ms"
        )
        if outcome == "中断":
            flush_metrics()


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--facility-id", required=True, help="Facility id from targets.json")
    parser.add_argument("--date", required=True, help="Stay start date (YYYY-MM-DD)")
    parser.add_argument("--nights", type=int, choices=(1, 2), default=1)
    parser.add_argument("--persons", type=int, required=True)
    parser.add_argument("--rooms", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--room-persons", required=True, help="Comma-separated guests per room")
    parser.add_argument("--room-number", type=int, help="Preferred room number; otherwise first room that fits")
    parser.add_argument("--email", default=os.environ.get("BOOKING_EMAIL", ""))
    parser.add_argument("--finish-from-gmail", action="store_true")
    return parser.parse_args()


class BookingFlowError(RuntimeError):
    """A fixed diagnostic that is safe to print in Actions."""


class RetryableBookingError(BookingFlowError):
    pass


class NoAvailabilityError(BookingFlowError):
    pass


# Only fixed messages are included in the result passed to the parent process.
_SAFE_REASONS = (
    "空室消失: 空き部屋なしの画面を確認しました",
    "部屋選択前の一時的な通信エラー",
    "部屋選択前の一時的なサーバーエラー",
    "CSRF tokenが取得できません",
    "申込フォームが見つかりません。ログイン画面・エラー画面・画面変更の可能性があります",
    "指定日は現在申込可能な日付一覧にありません",
    "空き検索用のページ情報を特定できません",
    "空室一覧を含むJavaScriptレスポンスが見つかりません",
    "検索結果のHTML形式が正しくありません",
    "空室検索結果にチェックボックスがありません",
    "空室検索結果にチェックボックスがありません。画面構造を確認してください",
    "希望人数に合う空室が見つかりません",
    "検索結果の一時セッション情報が見つかりません",
    "施設側で申込エラーになりました。部屋は選択されていない可能性があります",
    "個人情報の取扱い同意ボタンが見つかりません",
    "同意操作の送信方法を特定できません",
    "メールアドレス入力フォームが見つかりません",
    "同意後のメール入力画面を確認できませんでした",
    "メール送信後、サイトがセッションのタイムアウトを表示しました",
    "本人確認画面が表示されました。手動で確認してください",
    "BOOKING_EMAILに有効なメールアドレスを設定してください",
    "設定と異なる申込先が指定されました",
)


def operation_result(error):
    stage = _failure_stage or "処理結果確認"
    text = str(error)
    http = _failure_http
    if isinstance(error, requests.HTTPError) and error.response is not None:
        http = error.response.status_code
    elif http is None and (_last_http_stage == stage or (stage, _last_http_stage) in {
        ("フォーム解析・検索条件準備", "申込フォーム GET"),
        ("検索結果解析・選択欄確認", "部屋検索 POST"),
        ("部屋選択・送信準備", "部屋検索 POST"),
    }):
        http = _last_http
    # Errors wrapped after a request can contain a fixed HTTP status; never transfer their full text.
    if http is None and _requires_review:
        match = re.search(r"(?:詳細: |\(HTTP |: HTTP )(?:HTTP )?([1-5]\d{2})(?!\d)", text)
        if match and stage not in ("Gmail認証準備", "受付メール照合・最終申込", "受付済み記録"):
            http = int(match.group(1))
    if isinstance(error, NoAvailabilityError):
        reason = "空室消失: 空き部屋なしの画面を確認しました"
    elif isinstance(error, BookingAccessDenied):
        reason = "本人確認画面が表示されました。手動で確認してください" if text in _SAFE_REASONS else "アクセス制限により中断"
    elif isinstance(error, BookingAccessPaused):
        reason = "アクセス休止により中断"
    elif isinstance(error, requests.Timeout):
        reason = "通信タイムアウト"
    elif isinstance(error, requests.ConnectionError):
        reason = "接続エラー"
    elif isinstance(error, requests.HTTPError):
        reason = "HTTPエラー"
    elif isinstance(error, requests.RequestException):
        reason = "通信エラー"
    elif text in _SAFE_REASONS:
        reason = text
    elif text.startswith("検索結果のHTMLを取り出せません:"):
        reason = "検索結果のHTMLを取り出せません"
    elif text.startswith("メールフォームの送信項目が不足しています:"):
        reason = "メールフォームの送信項目が不足しています"
    elif text.startswith("確認メール送信後の完了画面を確認できませんでした"):
        reason = "確認メール送信後の完了画面を確認できませんでした"
    elif text.startswith("部屋選択以降の結果を確定できません。"):
        reason = "部屋選択以降の結果を確定できません"
        # Extract only an exact, pre-approved fragment from the wrapper.
        for fixed in _SAFE_REASONS:
            if f"詳細: {fixed}。" in text or f": {fixed}。" in text:
                reason = fixed
                break
        if "詳細: Timeout。" in text or "詳細: ReadTimeout。" in text or "詳細: ConnectTimeout。" in text:
            reason = "通信タイムアウト・結果未確定"
        elif "確認メール送信後の完了画面を確認できませんでした" in text:
            reason = "確認メール送信後の完了画面を確認できませんでした"
    elif stage == "Gmail認証準備":
        reason = "Gmail認証または代表者設定を確認できません"
    elif stage == "受付メール照合・最終申込":
        reason = "受付メール照合または最終申込を確認できません"
    elif stage == "受付済み記録":
        reason = "申込受付後の履歴記録を確認できません"
    elif stage == "申込履歴確認":
        reason = "申込履歴の確認に失敗しました"
    elif isinstance(error, RetryableBookingError):
        reason = "部屋選択前の一時的なエラー"
    elif stage == "施設設定読込":
        reason = "施設設定の確認に失敗しました"
    else:
        reason = "処理を完了できませんでした"
    if _failure_network and _failure_network not in reason:
        reason = f"{reason}（{_failure_network}）"
    return {"reason": reason, "stage": stage, "http": http, "review": _requires_review}


def write_operation_result(error):
    path = os.environ.get("OPERATION_RESULT_PATH")
    if not path:
        return
    try:
        Path(path).write_text(json.dumps(operation_result(error), ensure_ascii=False), encoding="utf-8")
    except Exception as report_error:
        print(f"::warning::結果情報の記録失敗 ({type(report_error).__name__})", flush=True)


# Never print raw HTML, full URLs or form values.
_DIAGNOSTIC_ROUTES = frozenset({
    "/", "/apply/empty_new", "/apply/empty_calendar", "/apply/create",
    "/apply/rule", "/apply/email_input", "/login", "/logout",
    "/users/sign_in", "/sign_in", "/error", "/maintenance",
})
_DIAGNOSTIC_MARKERS = (
    ("アクセス制限", ("アクセス制限", "アクセスが集中", "access denied", "too many requests", "rate limit", "forbidden")),
    ("本人確認", ("人間であることを確認", "captcha", "verify you are human", "just a moment")),
    ("ログイン", ("ログイン", "サインイン", "sign in", "log in", "login")),
    ("セッション期限切れ", ("セッションがタイムアウト", "セッションの有効期限", "session expired", "session timeout")),
    ("メンテナンス", ("メンテナンス", "maintenance")),
    ("サーバーエラー", ("サーバーエラー", "internal server error", "bad gateway", "service unavailable", "gateway timeout")),
    ("エラー", ("エラーが発生", "申込データにエラー", "エラー画面", "error", "not found")),
    ("空室なし・満室", ("満室", "空室がありません", "空きがありません", "空室はありません", "空きはありません", "空室なし", "空きなし", "空き部屋がございません")),
    ("申込不可", ("申込できません", "申し込みできません", "申込可能な日付がありません", "受付を終了", "受付終了", "受付期間外")),
    ("申込関連", ("申込", "申し込み", "予約", "空き検索")),
)


_DIAGNOSTIC_ERROR_SELECTORS = (
    "#flash_error_messages, #error_explanation, .alert-danger, .alert-error, "
    ".error-message, .error_messages, .notice, [role='alert']"
)


def diagnostic_route(url):
    parsed = urlsplit(url or "")
    expected = urlsplit(booking_origin())
    if (parsed.scheme, parsed.netloc) != (expected.scheme, expected.netloc):
        return "設定外の接続先"
    path = parsed.path.rstrip("/") or "/"
    return path if path in _DIAGNOSTIC_ROUTES else "未登録のパス（非表示）"


def diagnostic_markers(value):
    normalized = re.sub(r"\s+", " ", value or "").casefold()
    return [label for label, words in _DIAGNOSTIC_MARKERS
            if any(word.casefold() in normalized for word in words)]


def diagnostic_text_enabled():
    return os.environ.get("BOOKING_DIAGNOSTIC_TEXT", "").strip().lower() in ("1", "true", "yes", "on")


def sanitize_diagnostic_text(value, limit=500):
    """Best-effort redaction for optional diagnostic text."""
    value = re.sub(r"\s+", " ", str(value or "")).strip()
    sensitive_values = set()
    for key, secret in os.environ.items():
        if not secret:
            continue
        if any(word in key.upper() for word in (
            "TOKEN", "SECRET", "PASSWORD", "EMAIL", "OAUTH", "APPLICANT",
            "WEBHOOK", "URL", "SENDER", "KEY",
        )):
            sensitive_values.add(secret)
            try:
                decoded = json.loads(secret)
            except (ValueError, TypeError):
                continue
            pending = [decoded]
            while pending:
                item = pending.pop()
                if isinstance(item, dict):
                    pending.extend(item.values())
                elif isinstance(item, list):
                    pending.extend(item)
                elif isinstance(item, str):
                    sensitive_values.add(item)
    for secret in sorted(sensitive_values, key=len, reverse=True):
        if len(secret) >= 2:
            value = value.replace(secret, "[非表示]")
    value = re.sub(r"https?://[^\s<>\"']+", "[URL非表示]", value, flags=re.IGNORECASE)
    value = re.sub(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[メール非表示]", value)
    value = re.sub(r"[A-Za-z0-9_+/=%-]{24,}", "[識別子非表示]", value)
    value = re.sub(r"(?<!\d)\+?\d[\d ()-]{8,}\d(?!\d)", "[番号非表示]", value)
    value = re.sub(r"(?<!\d)\d{3}[-－]\d{4}(?!\d)", "[郵便番号非表示]", value)
    value = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value).replace("::", "：：")
    if len(value) > limit:
        value = value[:limit] + "…"
    return value


def log_response_diagnostic(response, stage, page=None, requested_url=None):
    """Best-effort, failure-only diagnostics without recording secrets or making requests."""
    try:
        if response is None:
            print(f"[応答診断] {stage} | HTTP応答なし", flush=True)
            return
        history = response.history or []
        if requested_url is None:
            first = history[0] if history else response
            requested_url = first.request.url if first.request is not None else first.url
        print(
            f"[応答診断] {stage} | HTTP={response.status_code}"
            f" | 応答サイズ={len(response.content)} bytes"
            f" | 開始パス={diagnostic_route(requested_url)}"
            f" | 最終パス={diagnostic_route(response.url)}"
            f" | リダイレクト={len(history)}回",
            flush=True,
        )
        if history:
            transitions = [
                f"HTTP {item.status_code} {diagnostic_route(item.url)}"
                for item in history
            ]
            transitions.append(f"HTTP {response.status_code} {diagnostic_route(response.url)}")
            print(f"[応答診断] 遷移履歴: {' -> '.join(transitions)}", flush=True)
        if page is None:
            page = BeautifulSoup(response.text, "lxml")
        title = page.title.get_text(" ", strip=True) if page.title else ""
        title_markers = diagnostic_markers(title)
        body = (page.body or page).get_text(" ", strip=True)
        body_markers = diagnostic_markers(body)
        csrf_meta = page.select_one('meta[name="csrf-token"]')
        csrf_present = bool(csrf_meta and csrf_meta.get("content"))
        print(
            f"[応答診断] タイトル有無={'あり' if title else 'なし'}"
            f" | タイトル分類={','.join(title_markers) or '該当なし'}"
            f" | 本文の定型文言分類={','.join(body_markers) or '該当なし'}",
            flush=True,
        )
        print(
            f"[応答診断] 全フォーム数={len(page.select('form'))}"
            f" | 対象フォーム数={len(page.select('form#new_apply'))}"
            f" | 日付選択欄数={len(page.select('select[name=\"apply[join_time]\"]'))}"
            f" | CSRF={'あり' if csrf_present else 'なし'}",
            flush=True,
        )
        error_elements = page.select(_DIAGNOSTIC_ERROR_SELECTORS)
        error_markers = diagnostic_markers(" ".join(element.get_text(" ", strip=True) for element in error_elements))
        print(
            f"[応答診断] エラー表示要素数={len(error_elements)}"
            f" | エラー文言分類={','.join(error_markers) or '該当なし'}"
            f" | 本文文字数={len(body)}"
            f" | 見出し数={len(page.select('h1, h2, h3'))}",
            flush=True,
        )
        if not diagnostic_text_enabled():
            print("[応答診断] 詳細文言出力=無効", flush=True)
            return
        safe_title = sanitize_diagnostic_text(title, limit=150)
        print(f"[応答診断] ページタイトル: {safe_title or 'なし'}", flush=True)
        messages = []
        for element in error_elements:
            message = sanitize_diagnostic_text(element.get_text(" ", strip=True), limit=300)
            if message and message not in messages:
                messages.append(message)
            if len(messages) >= 5:
                break
        print(f"[応答診断] エラーメッセージ: {' / '.join(messages) or '検出なし'}", flush=True)
        diagnostic_page = BeautifulSoup(response.text, "lxml")
        for element in diagnostic_page.select(
            "script, style, noscript, template, svg, form, input, select, textarea, "
            "[hidden], [aria-hidden='true']"
        ):
            if element.parent is not None:
                element.decompose()
        content = diagnostic_page.select_one("main") or diagnostic_page.select_one("#content") or diagnostic_page.body or diagnostic_page
        excerpt = sanitize_diagnostic_text(content.get_text(" ", strip=True), limit=500)
        print(f"[応答診断] 本文抜粋: {excerpt or 'なし'}", flush=True)
    except Exception as error:
        # Diagnostic failures must not change the original exception or exit code.
        try:
            print(f"[応答診断] 詳細取得失敗 ({type(error).__name__})", flush=True)
        except Exception:
            pass


class BookingSession(requests.Session):
    def request(self, *args, **kwargs):
        global _last_http, _last_http_stage
        response = None
        _last_http = None
        _last_http_stage = _active_stage
        try:
            check_booking_access()
            response = super().request(*args, **kwargs)
            _last_http = response.status_code
            check_site_status(response.status_code, response.headers.get("Retry-After"))
        except (BookingAccessDenied, BookingAccessPaused) as error:
            if response is not None:
                log_response_diagnostic(response, "アクセス状態判定")
            print(f"{type(error).__name__}: {error}", file=sys.stderr, flush=True)
            flush_metrics()
            raise
        return response


def check_challenge(page):
    if page.select_one(
        'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], '
        'iframe[src*="challenges.cloudflare.com"], .g-recaptcha, .h-captcha, .cf-turnstile'
    ) or "人間であることを確認" in page.get_text(" ", strip=True):
        raise BookingAccessDenied("本人確認画面が表示されました。手動で確認してください")


@contextmanager
def retryable_search_request():
    try:
        yield
    except (requests.Timeout, requests.ConnectionError) as error:
        remember_network_failure(error)
        raise RetryableBookingError("部屋選択前の一時的な通信エラー") from None
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code in (502, 504):
            remember_network_failure(error)
            raise RetryableBookingError("部屋選択前の一時的なサーバーエラー") from None
        raise


def fail(message):
    raise BookingFlowError(message)


def get_apply_target(facility_id):
    with open("targets.json", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    for target in data.get("targets", []):
        if str(target.get("id")) == str(facility_id):
            apply_url = target.get("access_url", "").strip()
            if not apply_url:
                fail(f"{facility_id} に access_url がありません")
            parsed = urlsplit(apply_url)
            if (
                parsed.scheme, parsed.netloc, parsed.path, bool(parsed.query)
            ) != ("https", urlsplit(booking_origin()).netloc, "/apply/empty_new", True):
                fail(f"{facility_id} の access_url が申込ページ形式ではありません")
            return target, apply_url
    fail(f"targets.json に施設ID {facility_id} がありません")


def form_values(form):
    values = {}

    for field in form.select("input[name], select[name], textarea[name]"):
        name = field.get("name")
        if not name or field.has_attr("disabled"):
            continue

        tag = field.name
        field_type = field.get("type", "").lower()

        if tag == "input":
            if field_type in ("submit", "button", "reset", "file"):
                continue

            if field_type in ("checkbox", "radio"):
                if not field.has_attr("checked"):
                    continue

            values[name] = field.get("value", "")

        elif tag == "select":
            selected = field.select_one("option[selected]")
            if selected is None:
                selected = field.select_one("option")

            if selected:
                values[name] = selected.get("value", selected.get_text(strip=True))

        elif tag == "textarea":
            values[name] = field.get_text()

    return values


def booking_url(current_url, destination):
    url = urljoin(current_url, destination)
    parsed = urlsplit(url)
    if (parsed.scheme, parsed.netloc) != ("https", urlsplit(booking_origin()).netloc):
        fail("設定と異なる申込先が指定されました")
    return url


def submit_consent(session, page, current_url):
    control = next((element for element in page.select("input,button")
                    if (element.get("value") or element.get_text(" ", strip=True)) == "同意する"), None)
    if not control:
        fail("個人情報の取扱い同意ボタンが見つかりません")
    form = control.find_parent("form")
    if form:
        action = booking_url(current_url, form.get("action", current_url))
        method = form.get("method", "post").lower()
        values = form_values(form)
        if control.get("name"):
            values[control["name"]] = control.get("value", "")
        response = session.request(method, action, data=values, timeout=TIMEOUT, allow_redirects=True)
        response.raise_for_status()
        return response

    href = control.get("href")
    onclick = control.get("onclick", "")
    match = re.search(r"(?:location(?:\.href)?\s*=|window\.location\s*=|window\.open\()\s*['\"]([^'\"]+)", onclick)
    destination = href or (match.group(1) if match else None)
    if destination:
        response = session.get(booking_url(current_url, destination), timeout=TIMEOUT, allow_redirects=True)
        response.raise_for_status()
        return response
    fail("同意操作の送信方法を特定できません")


def submit_email(session, page, current_url, email):
    if not email or "@" not in email:
        fail("BOOKING_EMAILに有効なメールアドレスを設定してください")
    field = page.select_one("input[name='email']")
    form = field.find_parent("form") if field else None
    if not form or not field:
        fail("メールアドレス入力フォームが見つかりません")
    action = booking_url(current_url, form.get("action", current_url))
    values = form_values(form)
    values[field["name"]] = email
    submit = form.select_one(
        "input[type='submit'][name]:not([disabled]), "
        "button[type='submit'][name]:not([disabled]), "
        "button:not([type])[name]:not([disabled])"
    )
    if submit:
        values[submit["name"]] = submit.get("value", submit.get_text(" ", strip=True))
    missing = [key for key in ("authenticity_token", "__token__", "commit") if not values.get(key)]
    if missing:
        fail(f"メールフォームの送信項目が不足しています: {', '.join(missing)}")
    response = session.post(action, data=values, timeout=TIMEOUT, allow_redirects=True)
    response.raise_for_status()
    return response


def main():
    with timed_step('引数・日付確認'):
        args = parse_args()
        if date.fromisoformat(args.date).isoformat() != args.date:
            fail("宿泊日は YYYY-MM-DD で指定してください")
        args.email = args.email.strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+", args.email):
            fail("BOOKING_EMAILに有効なメールアドレスを設定してください")

    if deferred_ledger_enabled():
        with booking_operation_lock(args.facility_id, args.date):
            return run_booking(args)
    return run_booking(args)


def run_booking(args):
    global _requires_review, _failure_stage
    fast = deferred_ledger_enabled()
    ledger = None
    if os.environ.get("GITHUB_ACTIONS") == "true":
        with timed_step('申込履歴確認'):
            ledger = BookingLedger(args.facility_id, args.date)
            if fast and local_attempt_path(args.facility_id, args.date).exists():
                recover_local_attempt(args.facility_id, args.date, ledger)
                return
            if fast and snapshot_path() is not None:
                status = snapshot_status(args.facility_id, args.date)
            else:
                status = ledger.existing_status()
        if status == "recorded":
            print(f"{args.facility_id} {args.date}: 既存の処理記録があるためスキップします。")
            return
        if status == "pending":
            print(f"::warning::{args.facility_id} {args.date}: 前回の結果が未確定です。確認メールと申込状況を確認してください。")
            return
        if status == "finalizing":
            print("::warning::最終送信の結果が未確定です。受付メールを確認してください。")
            return
        if status == "accepted":
            print(f"{args.facility_id} {args.date}: 申込受付済みです。")
            return
        if status == "email_sent":
            print(f"{args.facility_id} {args.date}: 確認メール送信済みです。")
            return

    room_persons = [int(value) for value in args.room_persons.split(",")]
    if len(room_persons) != args.rooms or any(value < 1 for value in room_persons):
        fail("--room-persons must give one positive guest count for every requested room")
    if sum(room_persons) != args.persons:
        fail("The room guest counts must add up to --persons")

    with timed_step('施設設定読込'):
        target, apply_url = get_apply_target(args.facility_id)
    finish_enabled = args.finish_from_gmail
    if finish_enabled and ledger is None:
        fail("Gmailによる自動確定は GitHub Actions から実行してください")
    booking_name = (target.get("booking_name") or target.get("name") or "").strip()
    if finish_enabled:
        if not booking_name:
            fail("対象施設の name または booking_name が設定されていません")
        if (args.nights, args.persons, args.rooms, room_persons) != (1, 2, 1, [2]):
            fail("Gmailによる自動確定は1泊・2名・1室のみ対応します")

    session = BookingSession()
    session.headers.update({"User-Agent": "Mozilla/5.0", "Accept-Language": "ja,en-US;q=0.8,en;q=0.7"})
    with timed_step('申込フォーム GET'), retryable_search_request():
        try:
            response = session.get(apply_url, timeout=TIMEOUT)
            response.raise_for_status()
        except requests.RequestException as error:
            log_response_diagnostic(error.response, "初期GET失敗", requested_url=apply_url)
            raise
    with timed_step('フォーム解析・検索条件準備'):
        page = None
        try:
            page = BeautifulSoup(response.text, "lxml")
            check_challenge(page)
            form = page.select_one("form#new_apply")
            if form is None and diagnostic_route(response.url) == "/apply/empty_new":
                body_text = re.sub(r"\s+", "", (page.body or page).get_text())
                if "空き部屋がございません" in body_text:
                    raise NoAvailabilityError("空室消失: 空き部屋なしの画面を確認しました")
            csrf_meta = page.select_one('meta[name="csrf-token"]')
            csrf_token = csrf_meta.get("content") if csrf_meta else ""

            if not csrf_token:
                raise RuntimeError("CSRF tokenが取得できません")
            if not form:
                fail("申込フォームが見つかりません。ログイン画面・エラー画面・画面変更の可能性があります")

            form_data = form_values(form)
            dates = {option.get("value") for option in form.select("select[name='apply[join_time]'] option")}
            if args.date not in dates:
                fail("指定日は現在申込可能な日付一覧にありません")
            form_data.update({
                "apply[join_time]": args.date,
                "apply[night_count]": str(args.nights),
                "apply[stay_persons]": str(args.persons),
                "apply[hope_rooms]": str(args.rooms),
            })
            for index, count in enumerate(room_persons, start=1):
                form_data[f"apply[hope_room{index}]"] = str(count)
            search_button = page.select_one("input[value='空き検索'][onclick]")
            token_match = re.search(r"coma_search\(['\"]([^'\"]+)", search_button.get("onclick", "")) if search_button else None
            if not token_match:
                fail("空き検索用のページ情報を特定できません")
            search_url = booking_url(response.url, "empty_new?s=" + token_match.group(1))
        except NoAvailabilityError:
            log_response_diagnostic(response, "空室消失", page, apply_url)
            raise
        except Exception:
            log_response_diagnostic(response, "初期フォーム解析失敗", page, apply_url)
            raise
    with timed_step('部屋検索 POST'), retryable_search_request():
        search_response = session.post(
            search_url,
            data=form_data,
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": csrf_token,
                "Referer": response.url,
                "Origin": booking_origin(),
                "Accept": "*/*",
            },
            timeout=TIMEOUT,
        )
        search_response.raise_for_status()
    with timed_step('検索結果解析・選択欄確認'):
        html_match = re.search(
            r"""\$\('#coma'\)\.html\(""",
            search_response.text
        )

        if not html_match:
            check_challenge(BeautifulSoup(search_response.text, "lxml"))
            fail("空室一覧を含むJavaScriptレスポンスが見つかりません")

        js_literal = search_response.text[html_match.end():].lstrip()
        js_literal = js_literal.replace(r"\$", "$")
        js_literal = js_literal.replace(r"\'", "'")

        try:
            html_fragment, _ = json.JSONDecoder().raw_decode(js_literal)
        except json.JSONDecodeError as error:
            fail(f"検索結果のHTMLを取り出せません: {error}")

        if not isinstance(html_fragment, str):
            fail("検索結果のHTML形式が正しくありません")
        results = BeautifulSoup(html_fragment, "lxml")
        check_challenge(results)

        checkboxes = results.select(
            "#coma_search_result input[type='checkbox'][name^='apply[coma[']"
        )

        if not checkboxes:
            print(f"検索結果診断: 一覧={bool(results.select_one('#coma_search_result'))} "
                  f"全チェックボックス数={len(results.select('input[type=checkbox]'))}", flush=True)
            if not results.select("input[type=checkbox]"):
                raise RetryableBookingError("空室検索結果にチェックボックスがありません")
            fail("空室検索結果にチェックボックスがありません。画面構造を確認してください")

    with timed_step('部屋選択・送信準備'):
        rows = []
        for checkbox in checkboxes:
            row = checkbox.find_parent("tr")
            cells = [cell.get_text(" ", strip=True) for cell in row.select("td")] if row else []
            if len(cells) < 6:
                continue
            room_no = int(cells[1]) if cells[1].isdigit() else None
            capacity = re.search(r"(\d+)\s*[～〜~]\s*(\d+)", cells[4])
            if cells[5] != "空き" or not capacity or not room_no:
                continue
            low, high = map(int, capacity.groups())
            wanted = room_persons[0]
            if len(room_persons) == 1 and low <= wanted <= high:
                rows.append((room_no, checkbox.get("name"), checkbox.get("value"), cells))

        if args.room_number is not None:
            rows = [item for item in rows if item[0] == args.room_number]

        if not rows:
            fail("希望人数に合う空室が見つかりません")

        chosen = sorted(
            rows,
            key=lambda item: (
                -int(re.search(r"\d+\s*[～〜~]\s*(\d+)", item[3][4]).group(1)),
                item[0]
            )
        )[0]

        queue_metric(f"選択: 部屋番号 {chosen[0]} / {chosen[3][3]} / 定員 {chosen[3][4]} / {chosen[3][5]}")
        # Only 1 room is advanced automatically until multi-room result semantics are confirmed.
        if args.rooms != 1:
            fail("現在の実装は1室の選択までです。複数室では部屋割りと連泊の対応を追加してください")
        for key in list(form_data):
            if key.startswith("apply[coma["):
                del form_data[key]
        form_data[chosen[1]] = chosen[2]
        session_guid = results.select_one("input[name='apply_session_guid']")
        if not session_guid:
            fail("検索結果の一時セッション情報が見つかりません")
        form_data[session_guid["name"]] = session_guid.get("value", "")

        create_url = booking_url(response.url, form.get("action", ""))
    check_booking_access()
    sha = None
    if fast:
        with timed_step('申込前のローカル安全記録'):
            mark_local_attempt(args.facility_id, args.date, "pending")
    else:
        with timed_step('申込前の履歴記録'):
            sha = ledger.write("pending") if ledger else None
    _requires_review = True
    try:
        since_ms = request_confirmation_email(session, create_url, form_data, args.email)
        flush_metrics()
        print(f"部屋番号 {chosen[0]} の確認メール送信完了画面を確認しました。", flush=True)
        if ledger:
            with timed_step('メール送信済み記録'):
                if fast:
                    mark_local_attempt(args.facility_id, args.date, "email_sent")
                    sha = ledger.write("email_sent")
                    remember_snapshot_record(args.facility_id, args.date)
                    clear_local_attempt(args.facility_id, args.date)
                else:
                    sha = booking_step("メール送信完了記録", ledger.write, "email_sent", sha)
    except Exception as error:
        if _failure_stage is None:
            _failure_stage = _last_http_stage or "部屋選択以降"
        flush_metrics()
        if fast:
            try:
                with timed_step('異常時の申込履歴復旧'):
                    recover_local_attempt(args.facility_id, args.date, ledger)
            except Exception as recovery_error:
                print(f"::warning::{args.facility_id} {args.date}: GitHub履歴復旧失敗 ({type(recovery_error).__name__})。再申込せずメールと申込状況を確認してください。", flush=True)
        raise RuntimeError(
            f"部屋選択以降の結果を確定できません。詳細: {booking_failure_detail(error)}。"
            "再実行する前に確認メールと申込状況を確認してください。"
        ) from None
    if not finish_enabled:
        print("確認メール内のURLを開いて申込を完了してください。")
        return

    try:
        with timed_step('Gmail認証準備'):
            oauth, profile = config_from_env()
            headers = gmail_headers(oauth, args.email)
    except Exception as error:
        raise RuntimeError(
            f"案内メールの送信完了画面は確認済みです。"
            f"Gmail認証または代表者設定を確認できません ({type(error).__name__})。"
            "届いた案内メールから手動で進めてください。"
        ) from None

    def mark_finalizing():
        nonlocal sha
        sha = ledger.write("finalizing", sha)

    try:
        with timed_step('受付メール照合・最終申込'):
            final_submission(
                headers, profile, since_ms, args.date, booking_name, mark_finalizing
            )
        with timed_step('受付済み記録'):
            ledger.write("accepted", sha)
    except Exception as error:
        # HTTP exceptions can include the booking URL. Keep it out of Action logs.
        detail = str(error) if type(error) is RuntimeError else type(error).__name__
        raise RuntimeError(f"自動確定を確認できません: {detail}。Gmailと申込記録を確認してください。") from None
    _requires_review = False
    print("申込完了画面と受付番号を確認しました。宿泊者の詳細登録は受付メールから行ってください。")
    publish_confirmed_reservation(args.facility_id, booking_name, args.date, args.nights)


def publish_confirmed_reservation(facility_id, facility, stay_date, nights):
    secret = os.environ.get("RESERVATION_SYNC_SECRET", "").strip()
    endpoint = os.environ.get("RESERVATION_SYNC_URL", "").strip()
    if not secret or not endpoint:
        print("::warning::予約一覧との連携には RESERVATION_SYNC_SECRET と RESERVATION_SYNC_URL の設定が必要です。")
        return

    try:
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Invalid endpoint")
        response = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {secret}"},
            json={"facility_id": facility_id, "facility": facility, "date": stay_date, "nights": nights},
            timeout=(5, 25), allow_redirects=False,
        )
        if response.status_code != 200:
            status = f"HTTP {response.status_code}"
            if response.status_code == 502:
                status = "予約一覧に登録済み、Discord送信を確認できません"
            print(f"::warning::申込は受付済みですが、予約管理の連携を確認できません ({status})")
            return
        if response.json().get("success") is True and response.json().get("notified") is True:
            print("予約管理一覧への登録とDiscord通知を確認しました。")
        else:
            print("::warning::申込は受付済みですが、予約管理システムの応答を確認できません")
    except (requests.RequestException, ValueError, AttributeError):
        print("::warning::申込は受付済みですが、予約管理システムの応答を確認できません")


def booking_failure_detail(error):
    if isinstance(error, BookingFlowError):
        return str(error)
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


def booking_step(label, operation, *args):
    try:
        return operation(*args)
    except Exception as error:
        remember_network_failure(error)
        raise BookingFlowError(f"{label}: {booking_failure_detail(error)}") from None


def request_confirmation_email(session, create_url, form_data, email):
    print("部屋選択リクエストを送信します", flush=True)
    with timed_step('部屋選択 POST'):
        final = session.post(create_url, data=form_data, timeout=TIMEOUT, allow_redirects=True)
        final.raise_for_status()
    final_page = BeautifulSoup(final.text, "lxml")
    if "申込データにエラー" in final_page.get_text(" ", strip=True):
        fail("施設側で申込エラーになりました。部屋は選択されていない可能性があります")
    rule_confirmed = "/apply/rule" in final.url or "個人情報の取り扱い" in final_page.get_text(" ", strip=True)
    if rule_confirmed:
        flush_metrics()
        print("同意画面を確認しました", flush=True)
        with timed_step('同意送信'):
            final = booking_step("同意操作", submit_consent, session, final_page, final.url)
        final_page = BeautifulSoup(final.text, "lxml")

    # The email page can contain nested form tags. Use browser HTML parsing
    # so the hidden tokens and email field belong to the same form.
    final_page = BeautifulSoup(final.text, "html5lib")
    if "/apply/email_input" not in final.url and not final_page.select_one("input[name='email']"):
        fail("同意後のメール入力画面を確認できませんでした")

    if not rule_confirmed:
        flush_metrics()
    since_ms = time.time_ns() // 1_000_000
    print("メール入力画面を確認しました", flush=True)
    with timed_step('確認メール送信'):
        sent = booking_step("メール送信", submit_email, session, final_page, final.url, email)
    sent_path = urlsplit(booking_url(sent.url, "")).path.rstrip("/")
    response_page = BeautifulSoup(sent.text, "lxml")
    result = response_page.select_one("section.request-box")
    result_text = re.sub(r"\s+", "", result.get_text()) if result else ""
    if "メール送信を完了しました。" not in result_text:
        if any("セッションがタイムアウトしました" in notice.get_text(" ", strip=True)
               for notice in response_page.select("#flash_error_messages .notice")):
            fail("メール送信後、サイトがセッションのタイムアウトを表示しました")
        # Only log simple route names, excluding query strings and opaque path segments.
        route = sent_path if re.fullmatch(r"/apply/[a-z_]{1,32}", sent_path) else "想定外のパス"
        fail(f"確認メール送信後の完了画面を確認できませんでした (HTTP {sent.status_code}, 遷移先: {route})")
    return since_ms


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, handle_termination)
    loaded = time.perf_counter()
    origin = datetime.fromtimestamp(START_UTC, timezone.utc).isoformat(timespec="milliseconds")
    queue_metric(f"[計測] スクリプト開始 {origin} | 初期読込 {(loaded - SCRIPT_START) * 1000:.1f} ms")
    for variable, label in (("BOOKING_DETECTED_AT", "検知からスクリプト開始"),
                            ("BOOKING_LAUNCHED_AT", "子プロセス起動からスクリプト開始")):
        try:
            elapsed = SCRIPT_START - float(os.environ[variable])
        except (ValueError, KeyError):
            continue
        queue_metric(f"[申込計測] {label} {elapsed * 1000:.1f} ms")
    try:
        main()
    except NoAvailabilityError as error:
        write_operation_result(error)
        print(str(error), flush=True)
        sys.exit(BOOKING_NO_AVAILABILITY)
    except RetryableBookingError as error:
        write_operation_result(error)
        print(f"ERROR: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        sys.exit(BOOKING_RETRY)
    except BookingAccessDenied as error:
        write_operation_result(error)
        print(f"ERROR: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        sys.exit(BOOKING_PAUSED)
    except BookingAccessPaused as error:
        # Only pre-ledger failures can reach this handler; later errors stay terminal.
        write_operation_result(error)
        print(f"ERROR: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        sys.exit(BOOKING_DEFERRED)
    except Exception as error:
        write_operation_result(error)
        detail = "通信またはHTTPエラー" if isinstance(error, requests.RequestException) else str(error)
        print(f"ERROR: {type(error).__name__}: {detail}", file=sys.stderr, flush=True)
        sys.exit(BOOKING_FAILED)
    finally:
        queue_metric(f"[計測] 申込スクリプト合計 {(time.perf_counter() - SCRIPT_START) * 1000:.1f} ms")
        flush_metrics()