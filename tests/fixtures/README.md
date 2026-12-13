# Fixtures

- `balance-legacy.json` - a real `GET http://localhost:11434/api/balance` response,
  captured on the Mac mini on 2026-12-13. Legacy plan shape: `included.session` and
  `included.weekly` with `remaining_percent` and `resets_at` (Ollama docs, Balance API).
- `quota_out.txt` - the 429 shape Ollama documents for an exhausted usage limit
  (`docs.ollama.com/api/errors`: 429 = request rate or usage limit exceeded, body
  `{"error": "..."}`), as Claude Code prints an API error.

The real quota-out text from Claude Code is still unrecorded: the ticket asks for a
headless call run until the session quota is exhausted. That needs a real exhaustion
(the session had ~97% left on 2026-12-13), so the trial Night replaces `quota_out.txt`.
Pause detection does not depend on this text alone: after an engine error Nightly also
reads `included.session.remaining_percent` from the balance endpoint, which is
authoritative.
