from __future__ import annotations

import importlib
from unittest.mock import AsyncMock

import pytest

from custom_components.codex_assist.codex_auth import (
    CodexAuthorizationCode,
    CodexAuthTemporaryError,
    CodexDeviceCode,
    CodexTokenSet,
)
from tests.ha_fakes import FakeConfigEntry, install_homeassistant_fakes


class FakeAuthClient:
    def __init__(self):
        self.device_code = CodexDeviceCode(
            user_code="ABCD-EFGH",
            device_auth_id="device-1",
            verification_uri="https://auth.openai.com/codex/device",
            interval=7,
        )
        self.poll_result = CodexAuthorizationCode("auth-code-1", "verifier-1")
        self.tokens = CodexTokenSet("access-1", "refresh-1")
        self.requested = 0
        self.polls = []
        self.exchanges = []

    async def request_device_code(self):
        self.requested += 1
        return self.device_code

    async def poll_device_code(self, *, device_auth_id, user_code):
        self.polls.append((device_auth_id, user_code))
        return self.poll_result

    async def exchange_authorization_code(self, authorization):
        self.exchanges.append(authorization)
        return self.tokens


@pytest.fixture
def config_flow_module(monkeypatch):
    install_homeassistant_fakes(monkeypatch)
    module = importlib.import_module("custom_components.codex_assist.config_flow")
    module = importlib.reload(module)
    monkeypatch.setattr(module, "fetch_codex_model_ids", AsyncMock(return_value=["account-model"]))
    return module


@pytest.mark.asyncio
async def test_config_flow_requests_device_code_before_showing_pairing_form(
    config_flow_module,
):
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    flow._auth_client = lambda: auth

    result = await flow.async_step_user({"model": "gpt-5.4"})

    assert auth.requested == 1
    assert result["type"] == "form"
    assert result["step_id"] == "device"
    assert result["description_placeholders"] == {
        "verification_uri": "https://auth.openai.com/codex/device",
        "user_code": "ABCD-EFGH",
        "interval": "7",
    }
    assert not hasattr(flow, "unique_id")
    assert not hasattr(flow, "duplicate_checked")


@pytest.mark.asyncio
async def test_config_flow_creates_entry_only_after_device_token_exchange(
    config_flow_module,
):
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    flow._auth_client = lambda: auth
    flow._device_code = auth.device_code
    flow.source = "user"

    flow.hass = object()
    result = await flow.async_step_device_wait()
    assert result["step_id"] == "model"
    assert not result.get("data")
    result = await flow.async_step_model({"model": "account-model"})

    assert auth.polls == [("device-1", "ABCD-EFGH")]
    assert auth.exchanges == [CodexAuthorizationCode("auth-code-1", "verifier-1")]
    assert flow.unique_id == "codex_assist"
    assert flow.duplicate_checked is True
    assert result["type"] == "create_entry"
    assert result["title"] == "Codex Assist"
    assert result["data"] == {"access_token": "access-1", "refresh_token": "refresh-1"}
    subentries = {s["subentry_type"]: s for s in result["subentries"]}
    assert subentries["conversation"]["title"] == "Codex Assist"
    assert subentries["conversation"]["data"] == {
        "model": "account-model",
        "prompt": config_flow_module.DEFAULT_PROMPT,
        "reasoning_effort": "low",
        "text_verbosity": "medium",
        "web_search": False,
        "llm_hass_api": ["assist"],
    }
    assert subentries["ai_task_data"]["title"] == "Codex Assist AI Task"
    assert subentries["ai_task_data"]["data"] == {
        "model": "account-model",
        "reasoning_effort": "low",
        "text_verbosity": "medium",
        "web_search": False,
        "image_model": "gpt-image-2-medium",
        "image_size": "1024x1024",
    }


@pytest.mark.asyncio
async def test_config_flow_pending_authorization_keeps_same_device_code(
    config_flow_module,
):
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    auth.poll_result = None
    flow._auth_client = lambda: auth
    await flow.async_step_user({})

    result = await flow.async_step_device_wait()

    assert result["type"] == "form"
    assert result["step_id"] == "device"
    assert result["errors"] == {"base": "authorization_pending"}
    assert result["description_placeholders"]["user_code"] == "ABCD-EFGH"
    assert auth.requested == 1


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["user", "reconfigure", "reauth_confirm"])
async def test_an_unapproved_code_expires_after_fifteen_minutes(
    config_flow_module, monkeypatch, step
):
    # OpenAI answers an expired code exactly like an unapproved one.
    clock = FakeClock()
    monkeypatch.setattr(config_flow_module, "monotonic", clock)
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    auth.poll_result = None
    flow._auth_client = lambda: auth
    await getattr(flow, f"async_step_{step}")({})

    clock.now += 15 * 60 - 1
    assert (await flow.async_step_device_wait())["errors"] == {"base": "authorization_pending"}

    clock.now += 1
    result = await flow.async_step_device_wait()
    assert result["step_id"] == step
    assert result["errors"] == {"base": "device_code_expired"}

    result = await getattr(flow, f"async_step_{step}")({})
    assert result["step_id"] == "device"
    assert auth.requested == 2


@pytest.mark.asyncio
async def test_an_approval_that_arrives_after_fifteen_minutes_still_signs_in(
    config_flow_module, monkeypatch
):
    clock = FakeClock()
    monkeypatch.setattr(config_flow_module, "monotonic", clock)
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    flow._auth_client = lambda: auth
    flow.hass = object()
    flow.source = "user"
    await flow.async_step_user({})

    clock.now += 60 * 60
    result = await flow.async_step_device_wait()

    assert result["step_id"] == "model"


@pytest.mark.asyncio
async def test_reauth_replaces_only_the_credentials(config_flow_module):
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    flow._auth_client = lambda: auth
    flow._device_code = auth.device_code
    flow.source = "reauth"
    flow.reauth_entry = _signed_in_entry()

    result = await flow.async_step_device_wait()

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert flow.reauth_entry.data == {"access_token": "access-1", "refresh_token": "refresh-1"}


def _schema_defaults(data_schema) -> dict[str, object]:
    return {
        field.schema: field.default
        for field in data_schema.schema
        if hasattr(field, "default")
    }


def _section_defaults(data_schema, section_name) -> dict[str, object]:
    sections = {field.schema: validator for field, validator in data_schema.schema.items()}
    return _schema_defaults(sections[section_name].schema)


def test_web_search_option_is_default_off_and_preserves_opt_in(config_flow_module):
    keys = config_flow_module.SUBENTRY_SETTING_KEYS["conversation"]
    default_schema = config_flow_module._settings_schema(
        {}, model_options=["gpt-5.4"], keys=keys
    )
    enabled_schema = config_flow_module._settings_schema(
        {"web_search": True}, model_options=["gpt-5.4"], keys=keys
    )

    section_name = config_flow_module.SECTION_CHAT_SETTINGS
    assert _section_defaults(default_schema, section_name)["web_search"] is False
    assert _section_defaults(enabled_schema, section_name)["web_search"] is True


def _signed_in_entry():
    return FakeConfigEntry(data={"access_token": "old-access", "refresh_token": "old-refresh"})


@pytest.mark.asyncio
async def test_reconfigure_only_asks_user_to_sign_in_again(config_flow_module):
    flow = config_flow_module.CodexAssistConfigFlow()
    flow.source = "reconfigure"
    flow.reconfigure_entry = _signed_in_entry()

    result = await flow.async_step_reconfigure()

    assert result["type"] == "form"
    assert result["step_id"] == "reconfigure"
    assert _schema_defaults(result["data_schema"]) == {}


@pytest.mark.asyncio
async def test_reconfigure_updates_existing_entry_after_device_token_exchange(
    config_flow_module,
):
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    flow._auth_client = lambda: auth
    flow._device_code = auth.device_code
    flow.source = "reconfigure"
    flow.reconfigure_entry = _signed_in_entry()

    result = await flow.async_step_device_wait()

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert flow.reconfigure_entry.data == {
        "access_token": "access-1",
        "refresh_token": "refresh-1",
    }


def _failing_device_code_request(auth):
    async def request_device_code():
        raise CodexAuthTemporaryError("Codex device-code request failed with status 503")

    auth.request_device_code = request_device_code


@pytest.mark.asyncio
async def test_reconfigure_device_code_request_failure_shows_error(config_flow_module, caplog):
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    _failing_device_code_request(auth)
    flow._auth_client = lambda: auth
    flow.source = "reconfigure"
    flow.reconfigure_entry = _signed_in_entry()

    result = await flow.async_step_reconfigure({})

    assert result["type"] == "form"
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "device_code_request_failed"}
    assert _schema_defaults(result["data_schema"]) == {}
    assert "device-code request failed with status 503" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["user", "reauth_confirm"])
async def test_device_code_request_failure_logs_its_cause(config_flow_module, caplog, step):
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    _failing_device_code_request(auth)
    flow._auth_client = lambda: auth

    result = await getattr(flow, f"async_step_{step}")({})

    assert result["step_id"] == step
    assert result["errors"] == {"base": "device_code_request_failed"}
    assert "Could not request a Codex device code" in caplog.text
    assert "status 503" in caplog.text


@pytest.mark.asyncio
async def test_device_sign_in_failure_logs_its_cause(config_flow_module, caplog):
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()

    async def exchange_authorization_code(authorization):
        raise CodexAuthTemporaryError("Codex token exchange failed with status 500")

    auth.exchange_authorization_code = exchange_authorization_code
    flow._auth_client = lambda: auth
    flow._device_code = auth.device_code

    result = await flow.async_step_device_wait()

    assert result["errors"] == {"base": "device_code_auth_failed"}
    assert "token exchange failed with status 500" in caplog.text
    assert "auth-code-1" not in caplog.text


async def test_model_step_rejects_an_unadvertised_model(config_flow_module):
    flow = config_flow_module.CodexAssistConfigFlow()
    flow.hass = object()
    flow._credentials = {"access_token": "access-1", "refresh_token": "refresh-1"}
    await flow.async_step_model()
    result = await flow.async_step_model({"model": "guessed-model"})
    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_model"}


async def test_model_step_empty_success_does_not_create_entry(config_flow_module, monkeypatch):
    monkeypatch.setattr(config_flow_module, "fetch_codex_model_ids", AsyncMock(return_value=[]))
    flow = config_flow_module.CodexAssistConfigFlow()
    flow.hass = object()
    flow._credentials = {"access_token": "access-1"}
    result = await flow.async_step_model()
    assert result["errors"] == {"base": "no_models"}
    assert not result["data_schema"].schema
    result = await flow.async_step_model({})
    assert result["type"] == "form"


async def test_model_step_labels_fallback_on_discovery_failure(config_flow_module, monkeypatch):
    from custom_components.codex_assist.codex_models import ModelDiscoveryError

    monkeypatch.setattr(
        config_flow_module, "fetch_codex_model_ids", AsyncMock(side_effect=ModelDiscoveryError())
    )
    flow = config_flow_module.CodexAssistConfigFlow()
    flow.hass = object()
    flow._credentials = {"access_token": "access-1"}
    result = await flow.async_step_model()
    assert "unverified" in result["description_placeholders"]["model_status"]
    saved = await flow.async_step_model({"model": _schema_defaults(result["data_schema"])["model"]})
    assert saved["type"] == "create_entry"


async def test_reauthentication_clears_previous_accounts_discovery_cache(config_flow_module):
    entry = _signed_in_entry()
    cache = config_flow_module.runtime_token_coordinator(entry).model_cache

    async def old_models():
        return ["old-account-model"]

    await cache.async_get(old_models)
    flow = config_flow_module.CodexAssistConfigFlow()
    auth = FakeAuthClient()
    flow._auth_client = lambda: auth
    flow._device_code = auth.device_code
    flow.source = "reauth"
    flow.reauth_entry = entry
    await flow.async_step_device_wait()
    called = []

    async def new_models():
        called.append(True)
        return ["new-account-model"]

    assert (await cache.async_get(new_models)).models == ("new-account-model",)
    assert called


def test_experimental_evaluation_is_only_persisted_when_enabled(config_flow_module):
    settings = config_flow_module.subentry_settings
    assert settings("ai_task_data", {"experimental_evaluation": False}) == {}
    assert settings("ai_task_data", {"experimental_evaluation": True}) == {
        "experimental_evaluation": True
    }
    assert settings("conversation", {"experimental_evaluation": True}) == {}
