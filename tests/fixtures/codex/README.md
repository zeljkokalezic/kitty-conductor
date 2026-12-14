Logs written by the real Codex CLI (`codex exec --json`, 0.177.4) against a local stand-in model server,
with paths shortened. `usage_limit.jsonl` is Codex's own output when the model API answers 429
`usage_limit_reached`. The tests read them; nothing here talks to OpenAI.
