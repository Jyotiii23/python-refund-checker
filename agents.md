# AGENTS.md

Instructions for AI agents working in this repository. Read this before changing code.

## Project at a glance

A deliberately small, single-file Python project that decides whether a café refund should be approved, rejected, or escalated to a manager. The rules come from the Chai Corner Café "Customer Refunds" SOP.

- `refund.py` — the entire implementation (model, rules, SOP Q&A, terminal session, local web server). No third-party packages.
- `docs/cafe-refund-sop.pdf` — copy of the source SOP, kept for provenance.

### Interfaces

Running `py refund.py` with no arguments starts the **terminal Q&A** session: one question at a time. Type an SOP question to get an answer, `check` (or `case`) to walk through a refund case (prompts for the four SOP inputs one at a time and prints the decision), or `quit`/`exit` to leave. No browser is opened.

`py refund.py --session` additionally serves the **interactive web page** alongside the terminal session on `127.0.0.1` (default port 8000, override with `--port`); it prints the URL but does not open a browser automatically.

A one-off CLI check is available with `--purchase-date`, `--amount`, `--bill/--no-bill`, `--sealed/--opened`, and optional `--today`.

## Source of truth (SOP)

> Chai Corner Café — Standard Operating Procedure: Customer Refunds
>
> Purpose: tells staff when a customer gets a refund.
>
> Refund rules:
> 1. A refund is allowed only within 7 days of purchase.
> 2. The customer must show the bill.
> 3. Food or drink that has been opened gets no refund.
> 4. Refunds above ₹500 need manager approval.
>
> Decision:
> - If any of rules 1 to 3 fails: Reject.
> - If rules 1 to 3 pass and the amount is above ₹500: Ask manager.
> - Otherwise: Approve.
>
> Refunds are paid back the same way the customer paid (cash or UPI).

The payment-method note is informational: it does not affect the decision, so it is intentionally not used by `evaluate()`.

### Non-negotiable decision order

1. Evaluate the three hard gates (window, bill, unopened). Any failure → `REJECT`, whatever the amount.
2. If all gates pass and `amount > 500` → `ASK_MANAGER`.
3. Otherwise → `APPROVE`.

"Above ₹500" means strictly greater than 500 — exactly ₹500 is approved. "Within 7 days" means `0 <= age_in_days <= 7`.

## Code conventions

- Python 3.10+, standard library only. On this Windows machine use `py`, not `python`.
- Keep all logic in `refund.py`; do not split it into packages or add dependencies.
- `evaluate()` is a pure function: no printing, no I/O. Keep CLI, terminal, and web concerns in their own sections.
- Use `Decimal` for money, never `float`.
- Keep SOP thresholds in module constants (`REFUND_WINDOW_DAYS`, `MANAGER_APPROVAL_THRESHOLD`), not as literals in the logic.
- `RefundRequest` is frozen; add new inputs as fields rather than out-of-band parameters.
- Every decision must come with reasons in `RefundResult.reasons`.
- SOP Q&A is offline and deterministic: `SOP_TOPICS` is an ordered list of `(keywords, answer)` pairs, first match wins; `answer_sop_question()` has a generic fallback.
- Escape all user-supplied values before putting them in HTML (`html.escape`).
- Session mode must not require the one-off check flags; `main()` validates them only for the single-check path.
- Doctests in `evaluate()` and `answer_sop_question()` are the specification examples. Update them whenever rules change.

## Commands

```powershell
py refund.py                         # interactive Q&A (default; no browser)
py refund.py --session               # terminal Q&A + local web page (prints URL only)
py refund.py --session --port 8765
py refund.py --purchase-date 2026-12-19 --amount 250 --bill --sealed
py refund.py --purchase-date 2026-12-10 --amount 250 --bill --sealed
py refund.py --purchase-date 2026-12-19 --amount 750 --bill --sealed --today 2026-12-21
py -m doctest refund.py -v
```

Expected decisions for the single-check examples above: `APPROVE`, `REJECT` (older than 7 days), `ASK_MANAGER`.

## When changing behaviour

1. Confirm the new rule against the SOP. If the SOP itself changed, replace `docs/cafe-refund-sop.pdf` and update the quoted rules above.
2. Update the constants or `evaluate()` / `SOP_TOPICS`, then the doctests, then this file.
3. Run `py -m doctest refund.py`, the single-check examples, and a `--session` smoke test before finishing.
