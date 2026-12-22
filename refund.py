"""Refund eligibility checker for Chai Corner Café.

This single module implements the decision rules from the Customer Refunds
SOP. It can be used four ways:

* import it and call :func:`evaluate`
* run a one-off check with CLI flags
* run ``--session`` for an interactive terminal Q&A (case checks and SOP questions)
* use the local web form served by ``--session``

Decision order:
    1. Any of the three eligibility rules fails -> REJECT
    2. All pass, amount above ₹500              -> ASK_MANAGER
    3. Otherwise                                -> APPROVE
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

# --- SOP constants -------------------------------------------------------

REFUND_WINDOW_DAYS = 7
MANAGER_APPROVAL_THRESHOLD = Decimal("500")
SOP_SUMMARY = (
    "within 7 days of purchase; bill required; opened items are not refundable; "
    "above ₹500 needs manager approval; paid back via the original payment method"
)

# --- Notification constants ----------------------------------------------

RESEND_API_URL = "https://api.resend.com/emails"
ENV_FILE = Path(__file__).with_name(".env")
SENDER_ENV_KEY = "SENDER MAIL"
MANAGER_ENV_KEY = "MANAGER EMAIL"
API_KEY_ENV_KEY = "RESEND_API_KEY"

USER_MESSAGES: dict[str, str] = {
    "REJECT": "Your refund cannot be processed.",
    "APPROVE": "Your refund processed successfully.",
    "ASK_MANAGER": (
        "Your request needs a manager's approval. "
        "Your query has successfully reached the manager; we will reach you soon."
    ),
    "MANAGER_APPROVED": "Refund successful.",
    "MANAGER_REJECTED": "Refund unsuccessful.",
}

DECISION_ALIASES: dict[str, str] = {
    "reject": "REJECT",
    "rejected": "REJECT",
    "approve": "APPROVE",
    "approved": "APPROVE",
    "accept": "APPROVE",
    "ask_manager": "ASK_MANAGER",
    "manager": "ASK_MANAGER",
    "escalate": "ASK_MANAGER",
}


# --- Domain model --------------------------------------------------------


class Decision(str, Enum):
    """The three outcomes defined by the SOP."""

    APPROVE = "APPROVE"
    REJECT = "REJECT"
    ASK_MANAGER = "ASK_MANAGER"


@dataclass(frozen=True)
class RefundRequest:
    """A customer's claim, with the SOP's inputs as fields."""

    purchase_date: date
    amount: Decimal
    has_bill: bool
    is_opened: bool
    today: date = field(default_factory=date.today)
    customer_email: str = ""

    def __post_init__(self) -> None:
        if not self.amount.is_finite() or self.amount < 0:
            raise ValueError("amount must be a finite, non-negative number")
        if self.purchase_date > self.today:
            raise ValueError("purchase_date cannot be after today")

    @property
    def age_in_days(self) -> int:
        """Whole days between the purchase date and the evaluation date."""
        return (self.today - self.purchase_date).days


@dataclass(frozen=True)
class RefundResult:
    """A decision plus the reasons that produced it."""

    decision: Decision
    reasons: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.decision.value}: {'; '.join(self.reasons)}"


# --- Core logic ----------------------------------------------------------


def evaluate(request: RefundRequest) -> RefundResult:
    """Apply the SOP to *request* and return the decision with reasons.

    >>> today = date(2026, 12, 21)
    >>> recent = today - timedelta(days=2)
    >>> evaluate(RefundRequest(recent, Decimal("250"), True, False, today)).decision.value
    'APPROVE'
    >>> evaluate(RefundRequest(today - timedelta(days=8), Decimal("250"), True, False, today)).decision.value
    'REJECT'
    >>> evaluate(RefundRequest(recent, Decimal("750"), True, False, today)).decision.value
    'ASK_MANAGER'
    >>> evaluate(RefundRequest(recent, Decimal("750"), False, True, today)).decision.value
    'REJECT'
    >>> evaluate(RefundRequest(recent, Decimal("500"), True, False, today)).decision.value
    'APPROVE'
    """
    failures: list[str] = []

    if request.age_in_days > REFUND_WINDOW_DAYS:
        failures.append(
            f"purchased {request.age_in_days} days ago "
            f"(limit: {REFUND_WINDOW_DAYS})"
        )
    if not request.has_bill:
        failures.append("no bill shown")
    if request.is_opened:
        failures.append("item is opened")

    # Rules 1-3 are hard gates: any failure rejects, regardless of amount.
    if failures:
        return RefundResult(Decision.REJECT, tuple(failures))

    if request.amount > MANAGER_APPROVAL_THRESHOLD:
        return RefundResult(
            Decision.ASK_MANAGER,
            (f"₹{request.amount} is above the ₹{MANAGER_APPROVAL_THRESHOLD} limit",),
        )

    return RefundResult(Decision.APPROVE, ("all SOP checks passed",))


# --- SOP question answering ----------------------------------------------

# Each entry is (keywords, answer). First match wins, so order matters.
SOP_TOPICS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("7 day", "seven day", "within", "how long", "how many days", "too late", "old", "late", "time limit"),
        "A refund is allowed only within 7 days of purchase. Day 7 still counts; day 8 does not.",
    ),
    (
        ("bill", "receipt", "proof of purchase", "invoice"),
        "The customer must show the bill. Without a bill the refund is rejected.",
    ),
    (
        ("opened", "open", "unopen", "seal", "tasted", "used", "packaging"),
        "Opened food or drink gets no refund. The item must be sealed/unopened.",
    ),
    (
        ("500", "manager", "approval", "threshold", "limit", "escalat"),
        "Refunds above ₹500 (strictly more than ₹500) need manager approval. Exactly ₹500 is approved by staff.",
    ),
    (
        ("cash", "upi", "same way", "payment method", "paid back", "refund paid"),
        "Refunds are paid back the same way the customer paid — cash or UPI. This does not affect approval.",
    ),
    (
        ("decision", "order", "priority", "rule 1", "rule 2", "rule 3", "which rule", "what happens if"),
        "Decision order: if any of rules 1-3 fails, reject. If all pass and the amount is above ₹500, ask a manager. Otherwise approve.",
    ),
    (
        ("purpose", "what is this", "about the sop", "why do we"),
        "This SOP tells staff when a customer gets a refund at Chai Corner Café.",
    ),
)


def answer_sop_question(question: str) -> str:
    """Answer a question about the SOP using the built-in topic list.

    >>> answer_sop_question("Can I refund an opened item?").startswith("Opened")
    True
    >>> "7 days" in answer_sop_question("How long do I have?")
    True
    >>> "manager" in answer_sop_question("It was 900 rupees, does a manager need to approve?").casefold()
    True
    >>> "7-day window" in answer_sop_question("What is the weather today?")
    True
    """
    text = question.casefold()
    for keywords, answer in SOP_TOPICS:
        if any(keyword in text for keyword in keywords):
            return answer
    return (
        "I can only answer questions about the Chai Corner Café refund SOP, which says: "
        f"{SOP_SUMMARY}. Ask about the 7-day window, the bill, opened items, "
        "₹500, the payment method, or the decision order."
    )


# --- Decision JSON -> email notifications (Resend) -------------------------


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Read ``.env`` into a dict, including keys with spaces (e.g. ``SENDER MAIL``)."""
    settings: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return settings
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            settings[key] = value
    return settings


def _settings() -> dict[str, str]:
    """Merge ``.env`` with the process environment (process environment wins)."""
    return {**load_env(), **dict(os.environ)}


def _extract_json(payload: str | Mapping[str, Any]) -> Any:
    if isinstance(payload, Mapping):
        return dict(payload)
    text = payload.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    elif not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    return json.loads(text)


def normalize_decision_json(payload: str | Mapping[str, Any]) -> dict[str, Any]:
    """Validate the decision JSON passed by the AI and resolve the user message.

    Expected JSON shape::

        {
          "decision": "REJECT" | "APPROVE" | "ASK_MANAGER",
          "manager_decision": "approved" | "rejected",  # optional, ASK_MANAGER only
          "customer_email": "customer@example.com",
          "customer_name": "...", "amount": "750",
          "purchase_date": "2026-12-19", "reasons": ["..."]
        }

    >>> normalize_decision_json('{"decision": "REJECT"}')["message"]
    'Your refund cannot be processed.'
    >>> normalize_decision_json('{"decision": "APPROVE"}')["message"]
    'Your refund processed successfully.'
    >>> normalize_decision_json('{"decision": "ASK_MANAGER"}')["message"]
    "Your request needs a manager's approval. Your query has successfully reached the manager; we will reach you soon."
    >>> normalize_decision_json('{"decision": "ASK_MANAGER", "manager_decision": "approved"}')["message"]
    'Refund successful.'
    >>> normalize_decision_json('{"decision": "ASK_MANAGER", "manager_decision": "rejected"}')["message"]
    'Refund unsuccessful.'
    """
    data = _extract_json(payload)
    if not isinstance(data, dict):
        raise ValueError("decision JSON must be an object")

    raw_decision = str(data.get("decision", "")).strip().casefold().replace(" ", "_")
    decision = DECISION_ALIASES.get(raw_decision, raw_decision.upper())
    if decision not in {"REJECT", "APPROVE", "ASK_MANAGER"}:
        raise ValueError(f"unknown decision: {data.get('decision')!r}")

    raw_manager = str(data.get("manager_decision") or "").strip().casefold()
    manager_decision = DECISION_ALIASES.get(raw_manager, "") if raw_manager else ""
    if decision != "ASK_MANAGER":
        manager_decision = ""
    elif manager_decision and manager_decision not in {"APPROVE", "REJECT"}:
        raise ValueError(f"unknown manager_decision: {data.get('manager_decision')!r}")

    if manager_decision == "APPROVE":
        outcome = "MANAGER_APPROVED"
    elif manager_decision == "REJECT":
        outcome = "MANAGER_REJECTED"
    else:
        outcome = decision

    reasons = data.get("reasons") or []
    if isinstance(reasons, str):
        reasons = [reasons]

    return {
        "decision": decision,
        "outcome": outcome,
        "manager_decision": manager_decision,
        "message": USER_MESSAGES[outcome],
        "customer_email": str(data.get("customer_email") or data.get("email") or "").strip(),
        "customer_name": str(data.get("customer_name") or "").strip(),
        "amount": str(data.get("amount") or "").strip(),
        "purchase_date": str(data.get("purchase_date") or "").strip(),
        "reasons": [str(item) for item in reasons],
    }


def decision_json_for_result(result: RefundResult, request: RefundRequest) -> dict[str, Any]:
    """Convert an :func:`evaluate` result into the AI/code decision JSON shape."""
    return {
        "decision": result.decision.value,
        "customer_email": request.customer_email,
        "amount": str(request.amount),
        "purchase_date": request.purchase_date.isoformat(),
        "reasons": list(result.reasons),
    }


def build_decision_emails(
    normalized: dict[str, Any], settings: Mapping[str, str]
) -> list[dict[str, list[str] | str]]:
    """Build the plain-text Resend email payloads for a normalized decision."""
    details: list[str] = []
    if normalized["customer_name"]:
        details.append(f"Customer: {normalized['customer_name']}")
    if normalized["amount"]:
        details.append(f"Amount: ₹{normalized['amount']}")
    if normalized["purchase_date"]:
        details.append(f"Purchase date: {normalized['purchase_date']}")
    if normalized["reasons"]:
        details.append(f"Details: {'; '.join(normalized['reasons'])}")

    outcome = normalized["outcome"]
    subject = {
        "REJECT": "Refund cannot be processed — Chai Corner Café",
        "APPROVE": "Refund processed successfully — Chai Corner Café",
        "ASK_MANAGER": "Manager approval required — Chai Corner Café",
        "MANAGER_APPROVED": "Refund successful — Chai Corner Café",
        "MANAGER_REJECTED": "Refund unsuccessful — Chai Corner Café",
    }[outcome]
    body_lines = [normalized["message"]]
    if details:
        body_lines.append("")
        body_lines.extend(details)
    body_lines.extend(["", "Thank you,", "Chai Corner Café"])

    emails: list[dict[str, list[str] | str]] = []
    recipient = normalized["customer_email"]
    if recipient:
        emails.append(
            {"to": [recipient], "subject": subject, "text": "\n".join(body_lines)}
        )

    manager_email = settings.get(MANAGER_ENV_KEY, "").strip()
    if outcome == "ASK_MANAGER" and manager_email:
        manager_lines = [
            "A refund above ₹500 needs manager approval at Chai Corner Café.",
            "",
            *details,
            "",
            "Please approve or reject this refund through the refund assistant so the "
            "customer can be notified of the outcome.",
        ]
        emails.append(
            {
                "to": [manager_email],
                "subject": "Manager approval needed — Chai Corner Café refund",
                "text": "\n".join(manager_lines),
            }
        )
    return emails


def _send_resend_email(
    email: Mapping[str, Any], sender: str, api_key: str
) -> dict[str, Any]:
    payload = json.dumps(
        {"from": sender, "to": email["to"], "subject": email["subject"], "text": email["text"]}
    ).encode("utf-8")
    request = urllib.request.Request(
        RESEND_API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def handle_decision_json(
    payload: str | Mapping[str, Any], *, send: bool = True, settings: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Handle the AI's decision JSON: resolve the message and send the emails.

    Returns a JSON-serializable summary with the user-facing ``message``, the
    list of email recipients, ``emails_sent``, and any ``errors``.
    """
    normalized = normalize_decision_json(payload)
    settings = _settings() if settings is None else settings
    emails = build_decision_emails(normalized, settings)
    sent: list[dict[str, str]] = []
    errors: list[str] = []

    if not emails:
        errors.append("No customer email provided; email notification skipped.")
    elif send:
        api_key = settings.get(API_KEY_ENV_KEY, "").strip()
        sender = settings.get(SENDER_ENV_KEY, "").strip()
        if not api_key or not sender:
            errors.append(
                f"Resend is not configured (need {API_KEY_ENV_KEY} and {SENDER_ENV_KEY!r} in .env)."
            )
        else:
            for email in emails:
                recipients = ", ".join(email["to"])
                try:
                    response = _send_resend_email(email, sender, api_key)
                    sent.append(
                        {
                            "to": recipients,
                            "subject": str(email["subject"]),
                            "id": str(response.get("id", "")),
                        }
                    )
                except urllib.error.HTTPError as exc:
                    detail = exc.read().decode("utf-8", errors="replace")[:200]
                    errors.append(f"Resend rejected email to {recipients} ({exc.code}): {detail}")
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    errors.append(f"Could not send email to {recipients}: {exc}")

    return {
        "decision": normalized["decision"],
        "outcome": normalized["outcome"],
        "message": normalized["message"],
        "recipients": [", ".join(email["to"]) for email in emails],
        "emails_sent": sent,
        "errors": errors,
    }


# --- Interactive terminal session ----------------------------------------


def _prompt_date(prompt: str) -> date:
    while True:
        try:
            parsed = _parse_date(input(prompt).strip())
        except argparse.ArgumentTypeError as exc:
            print(f"  {exc}")
            continue
        if parsed > date.today():
            print("  purchase date cannot be in the future")
            continue
        return parsed


def _prompt_amount(prompt: str) -> Decimal:
    while True:
        try:
            return _parse_amount(input(prompt).strip())
        except argparse.ArgumentTypeError as exc:
            print(f"  {exc}")


def _prompt_yes_no(prompt: str) -> bool:
    while True:
        answer = input(prompt).strip().casefold()
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("  please answer y or n")


def _check_case_interactively() -> None:
    print("\nNew refund case")
    purchase_date = _prompt_date("  Purchase date (YYYY-MM-DD): ")
    amount = _prompt_amount("  Refund amount (₹): ")
    has_bill = _prompt_yes_no("  Bill shown? [y/n]: ")
    is_opened = _prompt_yes_no("  Item opened? [y/n]: ")
    request = RefundRequest(
        purchase_date=purchase_date,
        amount=amount,
        has_bill=has_bill,
        is_opened=is_opened,
    )
    print(f"  -> {evaluate(request)}")


def run_terminal_session() -> None:
    """Run the interactive terminal Q&A, one question at a time, until the user quits."""
    print("Chai Corner Café refund assistant")
    print("Ask one question at a time. Type 'check' to check a refund case, or 'quit' to exit.")
    while True:
        entry = input("\nYour question (or 'check'/'quit'): ").strip()
        if not entry:
            print("  Please type a question, 'check', or 'quit'.")
            continue
        command = entry.casefold()
        if command in {"3", "q", "quit", "exit"}:
            print("Goodbye.")
            return
        if command in {"1", "check", "case"}:
            _check_case_interactively()
            continue
        print(f"  -> {answer_sop_question(entry)}")


# --- Interactive web page -------------------------------------------------


def _first(params: dict[str, list[str]], key: str) -> str:
    return params.get(key, [""])[0]


def _request_from_params(params: dict[str, list[str]]) -> RefundRequest:
    today_raw = _first(params, "today") or date.today().isoformat()
    return RefundRequest(
        purchase_date=_parse_date(_first(params, "purchase_date")),
        amount=_parse_amount(_first(params, "amount")),
        has_bill="bill" in params,
        is_opened="opened" in params,
        today=_parse_date(today_raw),
        customer_email=_first(params, "customer_email").strip(),
    )


def _result_html(result: RefundResult) -> str:
    style = {
        Decision.APPROVE: "approve",
        Decision.REJECT: "reject",
        Decision.ASK_MANAGER: "manager",
    }[result.decision]
    return f'<p class="result {style}">{html.escape(str(result))}</p>'


def render_page(values: dict[str, str] | None = None, result_html: str = "") -> str:
    """Return the full HTML page, preserving the submitted values."""
    values = values or {}
    today = date.today().isoformat()

    def value(key: str, default: str = "") -> str:
        return html.escape(values.get(key, default), quote=True)

    bill_checked = " checked" if "bill" in values else ""
    opened_checked = " checked" if "opened" in values else ""

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chai Corner Café — Refund checker</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 0; background: #f6f4f0; color: #292524; }}
  main {{ max-width: 34rem; margin: 2.5rem auto; padding: 1.5rem; background: white; border-radius: 12px; box-shadow: 0 2px 12px #0001; }}
  h1 {{ margin-top: 0; font-size: 1.5rem; }}
  label {{ display: block; margin: 0.9rem 0; font-weight: 600; }}
  input[type="date"], input[type="number"] {{ display: block; width: 100%; box-sizing: border-box; margin-top: 0.3rem; padding: 0.55rem; border: 1px solid #d6d3d1; border-radius: 6px; font: inherit; }}
  input[type="checkbox"] {{ margin-right: 0.4rem; }}
  button {{ margin-top: 0.6rem; padding: 0.6rem 1.1rem; border: 0; border-radius: 6px; background: #9a3412; color: white; font: inherit; cursor: pointer; }}
  .result {{ margin-top: 1.2rem; padding: 0.8rem; border-radius: 6px; }}
  .approve {{ background: #dcfce7; color: #166534; }}
  .reject {{ background: #fee2e2; color: #991b1b; }}
  .manager {{ background: #fef3c7; color: #92400e; }}
  .error {{ background: #fee2e2; color: #991b1b; }}
  .note {{ margin-top: 0.6rem; color: #44403c; }}
  small {{ color: #78716c; }}
</style>
</head>
<body>
<main>
  <h1>Refund checker</h1>
  <p>Check a claim against the Chai Corner Café Customer Refunds SOP.</p>
  <form method="get" action="/">
    <label>Purchase date
      <input type="date" name="purchase_date" value='{value('purchase_date', today)}' required>
    </label>
    <label>Refund amount (₹)
      <input type="number" name="amount" min="0" step="0.01" value='{value('amount')}' required>
    </label>
    <label><input type="checkbox" name="bill"{bill_checked}> Bill shown</label>
    <label><input type="checkbox" name="opened"{opened_checked}> Item opened</label>
    <label>Customer email (optional, for notification)
      <input type="email" name="customer_email" value='{value('customer_email')}'>
    </label>
    <label>Evaluation date
      <input type="date" name="today" value='{value('today', today)}' required>
    </label>
    <button type="submit">Check refund</button>
  </form>
  {result_html}
  <p><small>Rules: {html.escape(SOP_SUMMARY)}.</small></p>
</main>
</body>
</html>
"""


class RefundHandler(BaseHTTPRequestHandler):
    """Serves the form and evaluates cases submitted through it."""

    send_email: bool = True

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path not in {"/", "/index.html"}:
            self.send_error(404, "Not found")
            return

        params = parse_qs(parsed.query)
        values = {key: items[0] for key, items in params.items()}
        result_html = ""
        if "purchase_date" in params and "amount" in params:
            try:
                request = _request_from_params(params)
                result = evaluate(request)
                result_html = _result_html(result)
                if request.customer_email:
                    summary = handle_decision_json(
                        decision_json_for_result(result, request), send=self.send_email
                    )
                    note = summary["message"]
                    if summary["emails_sent"]:
                        note += f" Email sent to {', '.join(summary['recipients'])}."
                    if summary["errors"]:
                        note += " " + " ".join(summary["errors"])
                    result_html += f'<p class="note">{html.escape(note)}</p>'
            except (argparse.ArgumentTypeError, ValueError) as exc:
                result_html = f'<p class="result error">Invalid input: {html.escape(str(exc))}</p>'

        body = render_page(values, result_html).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the terminal Q&A free of request noise."""


def serve_page(port: int, *, send_email: bool = True) -> ThreadingHTTPServer:
    """Start the local page server in a daemon thread and return it."""
    RefundHandler.send_email = send_email
    server = ThreadingHTTPServer(("127.0.0.1", port), RefundHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --- CLI -----------------------------------------------------------------


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a date in YYYY-MM-DD format"
        ) from exc


def _parse_amount(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a valid amount") from exc
    if not amount.is_finite() or amount < 0:
        raise argparse.ArgumentTypeError("amount must be finite and non-negative")
    return amount


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser (kept separate so it is testable)."""
    parser = argparse.ArgumentParser(
        description="Check a refund request against the Chai Corner Café SOP.",
    )
    parser.add_argument("--purchase-date", type=_parse_date, metavar="YYYY-MM-DD")
    parser.add_argument("--amount", type=_parse_amount, metavar="RUPEES")
    parser.add_argument(
        "--today",
        type=_parse_date,
        metavar="YYYY-MM-DD",
        help="evaluation date (default: today)",
    )
    parser.add_argument(
        "--session",
        action="store_true",
        help="start the terminal Q&A and the interactive web page together",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="port for the web page (default: 8000)",
    )
    parser.add_argument(
        "--decision-json",
        metavar="JSON_OR_-",
        help="handle the AI's decision JSON (use '-' to read it from stdin)",
    )
    parser.add_argument(
        "--email",
        dest="customer_email",
        default="",
        metavar="ADDRESS",
        help="customer email for the refund notification",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="prepare notifications without sending them through Resend",
    )

    bill = parser.add_mutually_exclusive_group()
    bill.add_argument(
        "--bill",
        dest="has_bill",
        action="store_true",
        default=None,
        help="customer showed the bill",
    )
    bill.add_argument(
        "--no-bill",
        dest="has_bill",
        action="store_false",
        help="customer has no bill",
    )

    item = parser.add_mutually_exclusive_group()
    item.add_argument(
        "--sealed",
        dest="is_opened",
        action="store_false",
        default=None,
        help="item is unopened",
    )
    item.add_argument(
        "--opened", dest="is_opened", action="store_true", help="item has been opened"
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.decision_json is not None:
        raw = sys.stdin.read() if args.decision_json == "-" else args.decision_json
        try:
            summary = handle_decision_json(raw, send=not args.no_email)
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"Invalid decision JSON: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    case_args = (args.purchase_date, args.amount, args.has_bill, args.is_opened)
    any_case_arg = any(value is not None for value in case_args)

    if args.session:
        try:
            server = serve_page(args.port, send_email=not args.no_email)
        except OSError as exc:
            print(f"Could not start the page on port {args.port}: {exc}")
            return 1
        url = f"http://127.0.0.1:{args.port}/"
        print(f"Interactive page: {url}")
        try:
            run_terminal_session()
        finally:
            server.shutdown()
            server.server_close()
        return 0

    # Default: no case arguments means interactive terminal Q&A (no browser).
    if not any_case_arg:
        run_terminal_session()
        return 0

    missing = [
        flag
        for flag, supplied in (
            ("--purchase-date", args.purchase_date is not None),
            ("--amount", args.amount is not None),
            ("--bill/--no-bill", args.has_bill is not None),
            ("--sealed/--opened", args.is_opened is not None),
        )
        if not supplied
    ]
    if missing:
        parser.error("required for a single check: " + ", ".join(missing))

    request = RefundRequest(
        purchase_date=args.purchase_date,
        amount=args.amount,
        has_bill=args.has_bill,
        is_opened=args.is_opened,
        today=args.today or date.today(),
        customer_email=args.customer_email,
    )
    result = evaluate(request)
    print(result)
    if args.customer_email or args.no_email:
        summary = handle_decision_json(
            decision_json_for_result(result, request), send=not args.no_email
        )
        print(f"Message: {summary['message']}")
        if summary["recipients"]:
            print(f"Recipients: {', '.join(summary['recipients'])}")
        for item in summary["emails_sent"]:
            print(f"Email sent to {item['to']} ({item['subject']})")
        for error in summary["errors"]:
            print(f"Email note: {error}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
