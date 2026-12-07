## Summary

<!-- What user-visible problem or improvement does this address? -->

## Verification

<!-- List the exact checks and Home Assistant smokes performed. -->

- [ ] `uv run ruff check .`
- [ ] `uv run pytest -q`
- [ ] `uv run python scripts/check_mutations.py --suite fast`
- [ ] Real Home Assistant suite (`tests_ha/` with `requirements_test_ha.txt` and `requirements_test_ha_min.txt`) when behavior or dependency support changed
- [ ] Documentation updated when behavior, setup, compatibility, or safety changed
- [ ] No tokens, device codes, cookies, secrets, private URLs, or unredacted logs/screenshots included

## Compatibility and safety

<!-- Note Home Assistant/API compatibility, exposed-entity, authentication, or AI Task implications. Write "None" when not applicable. -->
