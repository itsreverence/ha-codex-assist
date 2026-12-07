"""Executable architectural, security, token-rotation, and release-hygiene guardrails.

These checks mechanically enforce repo invariants that previously lived as prose docs
and skills.
"""

from __future__ import annotations

import ast
import importlib
import re
import struct
import subprocess
import zlib
from pathlib import Path

from custom_components.codex_assist.diagnostics import TO_REDACT
from tests.ha_fakes import install_homeassistant_fakes

ROOT = Path(__file__).resolve().parent.parent
INTEGRATION_DIR = ROOT / "custom_components" / "codex_assist"
PURE_MODULES = (
    "codex_auth.py",
    "codex_client.py",
    "codex_image.py",
    "codex_models.py",
    "codex_protocol.py",
    "codex_runtime.py",
    "codex_usage.py",
    "error_formatting.py",
)
# Integration modules allowed to resolve or refresh OAuth tokens via RuntimeTokenCoordinator.
# Adding a new caller requires modeling it in tests/test_codex_runtime_interleavings.py first.
TOKEN_REFRESH_CALLERS = frozenset(
    {"ai_task", "codex_runtime", "conversation", "model_discovery", "usage_refresh"}
)
FORBIDDEN_EXTERNAL_CREDENTIAL_MARKERS = (
    re.compile(r"(?:^|[/\\~])\.codex(?:$|[/\\])"),
    re.compile(r"\bauth\.json\b"),
    re.compile(r"\bCODEX_HOME\b"),
    re.compile(r"\bOPENAI_API_KEY\b"),
    re.compile(r"\.config/openai"),
)
FORBIDDEN_INTEGRATION_ATTRS = frozenset(
    {
        "runtime_data",
        "register_view",
        "register_static_path",
        "async_register_static_paths",
    }
)
FORBIDDEN_INTEGRATION_NAMES = frozenset({"HomeAssistantView"})
SECRET_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{20,}\.eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"https?://(?:192\.168\.|10\.|172\.(?:1[6-9]|2\d|3[01])\.)\d+"),
)


def _integration_asts() -> dict[str, tuple[str, ast.AST]]:
    result: dict[str, tuple[str, ast.AST]] = {}
    for path in sorted(INTEGRATION_DIR.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        result[path.stem] = (source, ast.parse(source, filename=str(path)))
    return result


def test_no_raw_service_bridge_upload_service_or_public_endpoints():
    for module, (_source, tree) in _integration_asts().items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id not in FORBIDDEN_INTEGRATION_NAMES, (
                    f"{module}.py references forbidden HTTP endpoint type {node.id}"
                )
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_INTEGRATION_ATTRS, (
                    f"{module}.py accesses forbidden attribute .{node.attr}"
                )
                if node.attr in {"async_call", "async_register", "register"} and isinstance(
                    node.value, ast.Attribute
                ):
                    assert node.value.attr != "services", (
                        f"{module}.py calls services.{node.attr}; route actions through HA LLM APIs"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert "webhook" not in node.module, (
                    f"{module}.py imports webhook module {node.module}"
                )


def test_no_external_tool_credential_borrowing():
    for module, (_source, tree) in _integration_asts().items():
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            for pattern in FORBIDDEN_EXTERNAL_CREDENTIAL_MARKERS:
                assert pattern.search(node.value) is None, (
                    f"{module}.py references external credential store {node.value!r}; "
                    "Codex Assist must own its own OAuth credentials"
                )


def test_token_rotation_callers_stay_within_modeled_coordinator_boundary():
    resolve_or_refresh_modules: set[str] = set()
    direct_auth_refresh_modules: set[str] = set()

    for module, (_source, tree) in _integration_asts().items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            attr = node.func.attr
            if attr in {"resolve", "refresh_after_rejection"}:
                resolve_or_refresh_modules.add(module)
            elif attr == "refresh" and module != "codex_auth":
                direct_auth_refresh_modules.add(module)

    extra = resolve_or_refresh_modules - TOKEN_REFRESH_CALLERS
    assert not extra, (
        f"Unmodeled token-coordinator caller(s): {extra}. "
        "Model the caller in tests/test_codex_runtime_interleavings.py before adding it."
    )
    assert direct_auth_refresh_modules == {"codex_runtime"}, (
        f"Only codex_runtime.py may call auth_client.refresh(); found {direct_auth_refresh_modules}"
    )


def test_pure_codex_modules_have_no_homeassistant_imports():
    for filename in PURE_MODULES:
        path = INTEGRATION_DIR / filename
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("homeassistant"), (
                        f"{filename} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("homeassistant"), (
                    f"{filename} imports from {node.module}"
                )


def test_safe_defaults_for_web_search_and_llm_api(monkeypatch):
    install_homeassistant_fakes(monkeypatch)
    config_flow = importlib.reload(
        importlib.import_module("custom_components.codex_assist.config_flow")
    )
    assert config_flow.DEFAULT_WEB_SEARCH is False
    assert config_flow.DEFAULT_LLM_HASS_API == ["assist"]


def test_diagnostics_redacts_required_sensitive_keys():
    assert {"access_token", "refresh_token", "prompt"} <= TO_REDACT


def _png_corner_alphas(path: Path) -> list[int]:
    """Decode RGBA PNG corner alpha values with stdlib only."""
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a valid PNG"
    offset = 8
    width = height = bit_depth = color_type = 0
    idat = bytearray()
    while offset < len(data):
        length = struct.unpack("!I", data[offset : offset + 4])[0]
        tag = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        offset += 12 + length
        if tag == b"IHDR":
            width, height, bit_depth, color_type, _c, _f, interlace = struct.unpack(
                "!IIBBBBB", payload
            )
            assert bit_depth == 8 and color_type == 6 and interlace == 0, (
                f"{path} must be non-interlaced 8-bit RGBA "
                f"(got depth={bit_depth}, type={color_type})"
            )
        elif tag == b"IDAT":
            idat.extend(payload)
        elif tag == b"IEND":
            break

    raw = zlib.decompress(bytes(idat))
    bpp = 4
    stride = width * bpp
    recon = bytearray(height * stride)

    def paeth(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        if pa <= pb and pa <= pc:
            return a
        return b if pb <= pc else c

    pos = 0
    for y in range(height):
        flt = raw[pos]
        pos += 1
        row_start = y * stride
        for x in range(stride):
            val = raw[pos]
            pos += 1
            left = recon[row_start + x - bpp] if x >= bpp else 0
            up = recon[row_start - stride + x] if y > 0 else 0
            up_left = recon[row_start - stride + x - bpp] if (y > 0 and x >= bpp) else 0
            if flt == 0:
                recon[row_start + x] = val
            elif flt == 1:
                recon[row_start + x] = (val + left) & 0xFF
            elif flt == 2:
                recon[row_start + x] = (val + up) & 0xFF
            elif flt == 3:
                recon[row_start + x] = (val + ((left + up) >> 1)) & 0xFF
            elif flt == 4:
                recon[row_start + x] = (val + paeth(left, up, up_left)) & 0xFF
            else:
                raise AssertionError(f"Unsupported PNG filter {flt}")

    def alpha_at(px: int, py: int) -> int:
        return recon[py * stride + px * bpp + 3]

    return [
        alpha_at(0, 0),
        alpha_at(width - 1, 0),
        alpha_at(0, height - 1),
        alpha_at(width - 1, height - 1),
    ]


def test_brand_png_icons_have_transparent_corners():
    for rel in ("assets/codex-assist-icon.png", "custom_components/codex_assist/brand/icon.png"):
        assert _png_corner_alphas(ROOT / rel) == [0, 0, 0, 0]


def test_tracked_files_contain_no_secrets_or_private_lan_urls():
    tracked = subprocess.check_output(
        ["git", "ls-files"], cwd=ROOT, text=True
    ).splitlines()
    for rel in tracked:
        if rel.startswith(("tests/", "tests_ha/")) or not rel.endswith(
            (".py", ".md", ".json", ".yml", ".yaml", ".toml")
        ):
            continue
        text = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
        for pattern in SECRET_PATTERNS:
            match = pattern.search(text)
            assert match is None, f"Potential secret or private URL in {rel}"


async def test_coordinator_state_is_cleared_on_new_sign_in(monkeypatch):
    """Any per-entry state added to RuntimeTokenCoordinator must be cleared on reauth."""
    from custom_components.codex_assist.codex_runtime import (
        RuntimeTokenCoordinator,
        runtime_token_coordinator,
    )
    from custom_components.codex_assist.codex_usage import CodexQuotaSnapshot

    install_homeassistant_fakes(monkeypatch)
    config_flow = importlib.reload(
        importlib.import_module("custom_components.codex_assist.config_flow")
    )

    coordinator_attrs = set(vars(RuntimeTokenCoordinator()))
    assert coordinator_attrs == {"_refresh_lock", "model_cache", "usage_tracker"}, (
        f"New per-entry state on RuntimeTokenCoordinator ({coordinator_attrs}) must be "
        "cleared in config_flow._forget_previous_sign_in and covered by this test."
    )

    class FakeEntry:
        pass

    entry = FakeEntry()
    coordinator = runtime_token_coordinator(entry)

    async def fake_models():
        return ["account-a-model"]

    async def fake_quota():
        return CodexQuotaSnapshot(plan_type="plus")

    await coordinator.model_cache.async_get(fake_models)
    await coordinator.usage_tracker.async_refresh_quota(fake_quota)
    assert coordinator.model_cache._models == ("account-a-model",)
    assert coordinator.usage_tracker.quota.plan_type == "plus"

    config_flow._forget_previous_sign_in(entry)
    assert coordinator.model_cache._models is None
    assert coordinator.usage_tracker.quota.plan_type is None


def test_markdown_links_point_to_existing_files():
    """Relative markdown links in tracked docs must resolve to existing repo files."""
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    tracked = subprocess.check_output(
        ["git", "ls-files", "*.md"], cwd=ROOT, text=True
    ).splitlines()
    for rel in tracked:
        md_path = ROOT / rel
        text = md_path.read_text(encoding="utf-8")
        for target in link_re.findall(text):
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            clean = target.split("#", 1)[0].strip()
            if not clean:
                continue
            resolved = (md_path.parent / clean).resolve()
            assert resolved.exists(), f"Broken relative markdown link {target!r} in {rel}"
