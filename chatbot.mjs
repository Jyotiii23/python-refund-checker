import { spawnSync } from "node:child_process";
import path from "node:path";
import process from "node:process";
import readline from "node:readline";
import { fileURLToPath } from "node:url";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { Box, Text, render, useApp, useInput } from "ink";
import TextInput from "ink-text-input";
import { GoogleGenAI } from "@google/genai";

// Requested latest Gemini 3.8 Flash model; low temperature for strict SOP adherence.
// Override with GEMINI_MODEL in .env only if this model is temporarily unavailable.
const MODEL = process.env.GEMINI_MODEL || "gemini-3.8-flash";
const TEMPERATURE = 0.2;
const GREETING = "How can i help you ?";
const SOP_PDF = path.resolve(process.cwd(), "docs/cafe-refund-sop.pdf");

// Fallback SOP text (from docs/cafe-refund-sop.pdf) if PDF extraction is unavailable.
const SOP_TEXT = `Chai Corner Café
Standard Operating Procedure: Customer Refunds

Purpose
This SOP tells staff when a customer gets a refund.

Refund rules
1. A refund is allowed only within 7 days of purchase.
2. The customer must show the bill.
3. Food or drink that has been opened gets no refund.
4. Refunds above ₹500 need manager approval.

Decision
If any of rules 1 to 3 fails: Reject.
If rules 1 to 3 pass and the amount is above ₹500: Ask manager.
Otherwise: Approve.

Refunds are paid back the same way the customer paid (cash or UPI).`;

function loadSopText() {
  // Read the SOP file present in refund-checker (docs/cafe-refund-sop.pdf).
  const script = [
    "from pypdf import PdfReader",
    "import sys",
    `r = PdfReader(sys.argv[1])`,
    "print('\\n'.join((p.extract_text() or '') for p in r.pages))",
  ].join("\n");
  const result = spawnSync("py", ["-c", script, SOP_PDF], {
    encoding: "utf8",
    env: { ...process.env, PYTHONIOENCODING: "utf-8" },
  });
  const extracted = result.status === 0 ? (result.stdout || "").trim() : "";
  // Only trust the extraction if it contains the essential rules.
  if (extracted.includes("7 days") && extracted.includes("500")) return extracted;
  return SOP_TEXT;
}

const SOP = loadSopText();

function buildSystemInstruction() {
  return `You are the Chai Corner Café refund assistant — a terminal chatbot.
Answer ONLY according to the SOP file present in the refund-checker project. Do not use outside knowledge or invent policy.
If a question is not covered by the SOP, politely say so and mention what the SOP does cover.

SOP FILE CONTENT:
${SOP}

Behavior rules:
- Support English, Hindi (हिंदी), and Telugu (తెలుగు). Always reply in the same language as the user, with clean, grammatically correct sentences and readable formatting (short lines/bullets when helpful).
- Gently correct obvious grammar or spelling mistakes in the user's question by restating it correctly before answering, when helpful.
- Follow the SOP decision order exactly: rules 1-3 are hard gates (any failure => Reject). If all pass and amount is above ₹500 => Ask manager. Otherwise => Approve. "Above ₹500" means strictly greater than 500; exactly ₹500 is approved. "Within 7 days" means 0 to 7 days inclusive.
- The payment-method note (cash/UPI) is informational and does not affect the decision.
- Keep answers concise and polite.

After giving a refund decision (or a manager's approval/rejection), state the exact outcome message below, then finish your reply with ONE fenced \`\`\`json block containing the decision JSON that the code will use to send the notification emails. Do not add the JSON block for general SOP questions that are not decisions.

Outcome messages:
- Reject (any of rules 1-3 fails): "Your refund cannot be processed."
- Approve: "Your refund processed successfully."
- Manager approval required (rules 1-3 pass, amount above ₹500): "Your request needs a manager's approval. Your query has successfully reached the manager; we will reach you soon."
- Manager approves the escalated request: "Refund successful."
- Manager rejects the escalated request: "Refund unsuccessful."

Decision JSON contract:
\`\`\`json
{"decision": "REJECT" | "APPROVE" | "ASK_MANAGER", "manager_decision": "approved" | "rejected" (only for a manager's follow-up), "customer_email": "customer@example.com", "customer_name": "...", "amount": "750", "purchase_date": "2026-12-19", "reasons": ["..."]}
\`\`\`
- Use "ASK_MANAGER" with no manager_decision for a new escalation; use "ASK_MANAGER" with manager_decision "approved" or "rejected" when the manager decides.
- If the customer's email is not known, set "customer_email" to "" and ask the customer to share their email for the notification. Never invent an email address.`;
}

function createClient() {
  const apiKey = process.env.GEMINI_API_KEY;
  if (!apiKey) {
    throw new Error(
      "GEMINI_API_KEY is missing. Set it in the .env file (GEMINI_API_KEY=...)."
    );
  }
  return new GoogleGenAI({ apiKey });
}

// SSE streaming: generateContentStream consumes Gemini's server-sent-event stream
// and yields tokens incrementally as they arrive.
async function streamAnswer(ai, history, userText, onToken) {
  // Gemini expects "user" / "model" roles (our chat log uses "user" / "bot").
  const contents = [
    ...history.map((m) => ({
      role: m.role === "bot" ? "model" : "user",
      parts: [{ text: m.text }],
    })),
    { role: "user", parts: [{ text: userText }] },
  ];

  const stream = await ai.models.generateContentStream({
    model: MODEL,
    contents,
    config: {
      temperature: TEMPERATURE,
      systemInstruction: buildSystemInstruction(),
    },
  });

  let full = "";
  for await (const chunk of stream) {
    const piece = chunk.text || "";
    if (piece) {
      full += piece;
      onToken(full);
    }
  }
  return full.trim() || "I can only answer based on the Chai Corner Café refund SOP.";
}

// The AI emits a fenced JSON block with the decision; refund.py owns email sending.
function extractDecisionJson(text) {
  const fenced = text.match(/```(?:json)?\s*([\s\S]*?)```/i);
  const raw = (fenced ? fenced[1] : text).trim();
  if (!raw.startsWith("{")) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

function handleDecisionJson(payload) {
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const args = [
    "refund.py",
    "--decision-json",
    JSON.stringify(payload),
    ...(process.env.REFUND_NO_EMAIL === "1" ? ["--no-email"] : []),
  ];
  const result = spawnSync("py", args, {
    cwd: scriptDir,
    encoding: "utf8",
    env: process.env,
    timeout: 20000,
  });
  if (result.error || result.status !== 0) {
    return {
      errors: [
        (result.stderr || result.error?.message || "").trim() ||
          "Could not handle the decision JSON.",
      ],
    };
  }
  try {
    return JSON.parse(result.stdout);
  } catch {
    return { errors: ["Could not read the notification result from refund.py."] };
  }
}

function notifyFromAnswer(answer) {
  const payload = extractDecisionJson(answer);
  if (!payload) return "";
  const result = handleDecisionJson(payload);
  const errors = result.errors || [];
  if (errors.some((msg) => msg.includes("No customer email provided"))) {
    return "Share the customer's email address so I can send the refund notification.";
  }
  if (errors.length) {
    return `Email notification: ${errors.join(" ")}`;
  }
  const sent = result.emails_sent || [];
  if (sent.length) {
    return `Email notification sent to ${sent.map((item) => item.to).join(", ")}.`;
  }
  return "";
}

const e = React.createElement;

function Message({ role, text }) {
  const isUser = role === "user";
  return e(
    Box,
    { flexDirection: "column", marginBottom: 1 },
    e(
      Text,
      { color: isUser ? "cyan" : "magenta", bold: true },
      isUser ? "You" : "Cafe Bot"
    ),
    e(Text, { wrap: "wrap" }, text)
  );
}

function App() {
  const { exit } = useApp();
  const ai = useMemo(() => {
    try {
      return createClient();
    } catch (err) {
      return { error: err.message };
    }
  }, []);

  const [messages, setMessages] = useState([{ role: "bot", text: GREETING }]);
  const [input, setInput] = useState("");
  const [thinking, setThinking] = useState(false);
  const [streamingText, setStreamingText] = useState("");
  const [error, setError] = useState(ai.error || "");
  const busyRef = useRef(false);
  const messagesRef = useRef(messages);
  useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  useInput((char, key) => {
    if (key.ctrl && char.toLowerCase() === "c") exit();
  });

  const onSubmit = async (value) => {
    const trimmed = value.trim();
    if (!trimmed || busyRef.current) return;
    setInput("");

    if (["bye", "exit", "quit"].includes(trimmed.toLowerCase())) {
      setMessages((prev) => [
        ...prev,
        { role: "user", text: trimmed },
        { role: "bot", text: "Goodbye!" },
      ]);
      setTimeout(() => exit(), 50);
      return;
    }

    setMessages((prev) => [...prev, { role: "user", text: trimmed }]);
    setThinking(true);
    setStreamingText("");
    busyRef.current = true;
    setError("");

    try {
      const history = messagesRef.current.filter(
        (m) => m.role === "user" || m.role === "bot"
      );
      const answer = await streamAnswer(ai, history, trimmed, setStreamingText);
      setMessages((prev) => [...prev, { role: "bot", text: answer }]);
      const status = notifyFromAnswer(answer);
      if (status) {
        setMessages((prev) => [...prev, { role: "bot", text: status }]);
      }
    } catch (err) {
      const msg = err?.message || String(err);
      setError(msg);
      setMessages((prev) => [
        ...prev,
        { role: "bot", text: "Sorry, I could not answer right now. Please try again." },
      ]);
    } finally {
      setThinking(false);
      setStreamingText("");
      busyRef.current = false;
    }
  };

  return e(
    Box,
    { flexDirection: "column", padding: 1 },
    e(
      Box,
      { marginBottom: 1 },
      e(Text, { bold: true, color: "green" }, "Chai Corner Café Refund Chatbot (SOP only)")
    ),
    e(
      Box,
      { flexDirection: "column", marginBottom: 1 },
      ...messages.map((m, i) => e(Message, { key: i, role: m.role, text: m.text })),
      thinking
        ? e(
            Box,
            { flexDirection: "column", marginBottom: 1 },
            e(Text, { color: "yellow", bold: true }, "Cafe Bot"),
            e(Text, { color: "yellow" }, streamingText || "THINKING.....")
          )
        : null,
      error ? e(Text, { color: "red" }, `Error: ${error}`) : null
    ),
    e(
      Box,
      { borderStyle: "round", borderColor: "green", paddingX: 1 },
      e(Text, { color: "green" }, "> "),
      thinking
        ? e(Text, { dimColor: true }, "Please wait...")
        : e(TextInput, {
            value: input,
            onChange: setInput,
            onSubmit,
            placeholder: "Type your question (or 'bye' to quit)",
          })
    ),
    e(
      Box,
      { marginTop: 0 },
      e(
        Text,
        { dimColor: true },
        "SOP only. English / हिंदी / తెలుగు. Type 'bye' to quit."
      )
    )
  );
}

// Line-based fallback when stdin is not a TTY (e.g. redirected input / CI).
async function runPlainSession() {
  const ai = createClient();
  process.stdin.setEncoding("utf8");
  console.log("Chai Corner Café Refund Chatbot (SOP only)");
  console.log(`Cafe Bot: ${GREETING}`);
  const history = [{ role: "bot", text: GREETING }];
  const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
  for await (const line of rl) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (["bye", "exit", "quit"].includes(trimmed.toLowerCase())) {
      console.log("Cafe Bot: Goodbye!");
      break;
    }
    console.log("You:", trimmed);
    console.log("THINKING.....");
    try {
      const answer = await streamAnswer(ai, history, trimmed, () => {});
      console.log("Cafe Bot:", answer);
      history.push({ role: "user", text: trimmed }, { role: "bot", text: answer });
      const status = notifyFromAnswer(answer);
      if (status) {
        console.log("Cafe Bot:", status);
        history.push({ role: "bot", text: status });
      }
    } catch (err) {
      console.log("Error:", err?.message || String(err));
    }
  }
  rl.close();
}

const stdinSupportsRaw =
  Boolean(process.stdin.isTTY) && typeof process.stdin.setRawMode === "function";

if (stdinSupportsRaw) {
  render(e(App));
} else {
  await runPlainSession();
}
