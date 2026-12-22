# AGENTS.md

Instructions for AI agents working in this repository. Read this before changing code.

## Project at a glance

A deliberately small, single-file Python project that decides whether a café refund should be approved, rejected, or escalated to a manager. The rules come from the Chai Corner Café "Customer Refunds" SOP.

- `refund.py` — the entire implementation (model, rules, SOP Q&A, terminal session, local web server, decision JSON → email notifications). No third-party packages.
- `chatbot.mjs` - React Ink / Gemini terminal chatbot (SOP-only Q&A).
- `docs/cafe-refund-sop.pdf` — copy of the source SOP, kept for provenance.
- `.env` — `RESEND_API_KEY`, `SENDER MAIL`, `MANAGER EMAIL` (plus `GEMINI_API_KEY` for the chatbot).

### Interfaces

Running `py refund.py` with no arguments starts the **terminal Q&A** session: one question at a time. Type an SOP question to get an answer, `check` (or `case`) to walk through a refund case (prompts for the four SOP inputs one at a time and prints the decision), or `quit`/`exit` to leave. No browser is opened.

`py refund.py --session` additionally serves the **interactive web page** alongside the terminal session on `127.0.0.1` (default port 8000, override with `--port`); it prints the URL but does not open a browser automatically.

A one-off CLI check is available with `--purchase-date`, `--amount`, `--bill/--no-bill`, `--sealed/--opened`, and optional `--today` and `--email`.

### React Ink / Gemini SOP chatbot

`npm start` (or `npm run chat`) runs `chatbot.mjs`:

- Reads `GEMINI_API_KEY` from `.env`; model `gemini-3.8-flash` at `temperature = 0.2` (optional `GEMINI_MODEL` override if the model is temporarily unavailable).
- Loads `docs/cafe-refund-sop.pdf` into the system prompt and answers **only** from that SOP.
- Starts with `How can i help you ?`, keeps the input at the bottom, asks one question at a time; `bye` / `exit` / `quit` or Ctrl+C quits.
- Same-language replies for English, Hindi, and Telugu with grammar correction and clean formatting.
- Gemini SSE streaming (`generateContentStream`); shows `THINKING.....` until the first token. Non-TTY stdin uses a line-based fallback.

`.env` and `node_modules/` are gitignored; never commit secrets.

### Decision notifications (Resend)

When a decision is made, the user sees an outcome message and an email is sent through the Resend API using `SENDER MAIL` from `.env`:

- `REJECT` → "Your refund cannot be processed."
- `APPROVE` → "Your refund processed successfully."
- `ASK_MANAGER` → "Your request needs a manager's approval. Your query has successfully reached the manager; we will reach you soon." (also emails `MANAGER EMAIL` from `.env`)
- `ASK_MANAGER` + `manager_decision: "approved"` → "Refund successful."
- `ASK_MANAGER` + `manager_decision: "rejected"` → "Refund unsuccessful."

The AI passes decision JSON to `refund.py --decision-json '<json>'` (or `-` for stdin); `handle_decision_json()` validates it, resolves the message, and sends the emails. `RefundRequest.customer_email` is optional; without it the message is shown but no email is sent. Use `--no-email` to prepare notifications without calling Resend.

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
- Doctests in `evaluate()`, `answer_sop_question()`, and `normalize_decision_json()` are the specification examples. Update them whenever rules change.
- Email sending lives only in `_send_resend_email()`; `normalize_decision_json()` and `build_decision_emails()` stay pure so they can be tested with `--no-email`.

## Commands

```powershell
py refund.py                         # interactive Q&A (default; no browser)
py refund.py --session               # terminal Q&A + local web page (prints URL only)
py refund.py --session --port 8765
py refund.py --purchase-date 2026-12-19 --amount 250 --bill --sealed
py refund.py --purchase-date 2026-12-10 --amount 250 --bill --sealed
py refund.py --purchase-date 2026-12-19 --amount 750 --bill --sealed --today 2026-12-21
py refund.py --decision-json '{"decision": "ASK_MANAGER", "customer_email": "c@example.com", "amount": "750"}' --no-email
py -m doctest refund.py -v
```

Expected decisions for the single-check examples above: `APPROVE`, `REJECT` (older than 7 days), `ASK_MANAGER`.

## When changing behaviour

1. Confirm the new rule against the SOP. If the SOP itself changed, replace `docs/cafe-refund-sop.pdf` and update the quoted rules above.
2. Update the constants or `evaluate()` / `SOP_TOPICS`, then the doctests, then this file.
3. Run `py -m doctest refund.py`, the single-check examples, and a `--session` smoke test before finishing.
