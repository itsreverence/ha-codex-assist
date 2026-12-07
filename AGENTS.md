# AGENTS.md

Public Home Assistant custom integration backed by OpenAI Codex / ChatGPT OAuth.

- Keep code generic and publishable; never include personal entity IDs, private hosts, tokens, or unredacted screenshots.
- Document that downstream Codex endpoints are undocumented and not a stable public API contract.
- Keep spoken responses free of raw URLs and never attach a separate Sources card.
- Update `README.md` (and wiki after merging to `main`) when user-visible behavior changes.
- Verify with `uv run ruff check .`, `uv run pytest -q`, `uv run python scripts/check_mutations.py --suite fast`, and `tests_ha/` in `.venv-ha`.
