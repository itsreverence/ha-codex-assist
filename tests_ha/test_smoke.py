"""Smoke tests against a real Home Assistant instance.

These verify the integration wires into real HA APIs (config entries,
conversation platform, AI Task platform, chat log streaming) instead of the
lightweight fakes used by the main test suite. The Codex backend and selected
tool, authentication, and discovery responses are stubbed.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import MappingProxyType, SimpleNamespace

import pytest
import voluptuous as vol
from codex_entries import MockConfigEntry, codex_entry, subentry_of
from homeassistant.components import conversation
from homeassistant.components.conversation import trace as conversation_trace
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigSubentry,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm, selector
from homeassistant.setup import async_setup_component

from custom_components.codex_assist import DOMAIN
from custom_components.codex_assist.ai_task import (
    _structured_data_from_text,
    _structured_output_format,
)
from custom_components.codex_assist.codex_client import (
    CodexClient,
    CodexResponseItemDelta,
    CodexTextDelta,
    CodexToolCall,
    CodexToolCallDelta,
)
from custom_components.codex_assist.codex_runtime import runtime_token_coordinator
from custom_components.codex_assist.config_flow import (
    CONF_PROMPT,
    SECTION_ADVANCED_SETTINGS,
    SECTION_CHAT_SETTINGS,
    SECTION_IMAGE_SETTINGS,
)
from custom_components.codex_assist.diagnostics import (
    REDACTED,
    async_get_config_entry_diagnostics,
)

CREDENTIALS = {
    # Not a JWT, so the runtime treats it as non-expiring and skips refresh.
    "access_token": "test-access-token",
    "refresh_token": "test-refresh-token",
}


async def _setup_entry(
    hass: HomeAssistant, entry: MockConfigEntry | None = None
) -> MockConfigEntry:
    # The conversation component requires the core homeassistant component
    # (exposed-entities registry) to be set up first.
    assert await async_setup_component(hass, "homeassistant", {})
    entry = entry or codex_entry(CREDENTIALS)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _reply(hass: HomeAssistant, agent_id: str, monkeypatch, text: str) -> str:
    async def fake_stream_turn(self: CodexClient, **kwargs: object):
        yield CodexTextDelta(text)

    monkeypatch.setattr(CodexClient, "stream_turn", fake_stream_turn)
    result = await conversation.async_converse(hass, "Hello", None, Context(), agent_id=agent_id)
    return result.response.speech["plain"]["speech"]


async def test_setup_creates_conversation_and_ai_task_entities(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("conversation.codex_assist") is not None
    assert hass.states.get("ai_task.codex_assist_ai_task") is not None


async def test_unload_entry_cleans_up(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_token_coordinator_survives_reload_but_not_removal(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    coordinator = runtime_token_coordinator(entry)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert runtime_token_coordinator(entry) is coordinator

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert runtime_token_coordinator(await _setup_entry(hass)) is not coordinator


async def test_conversation_turn_streams_codex_reply(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup_entry(hass)

    async def fake_stream_turn(self: CodexClient, **kwargs: object):
        tools = kwargs["tools"]
        assert isinstance(tools, list)
        function_tools = [tool for tool in tools if tool.get("type") == "function"]
        assert function_tools
        assert all(isinstance(tool.get("parameters"), dict) for tool in function_tools)
        yield CodexTextDelta("The porch light is on.")

    monkeypatch.setattr(CodexClient, "stream_turn", fake_stream_turn)

    result = await conversation.async_converse(
        hass,
        "Is the porch light on?",
        None,
        Context(),
        agent_id="conversation.codex_assist",
    )

    speech = result.response.speech["plain"]["speech"]
    assert speech == "The porch light is on."


def _ha_tool_result(data, *, error=False):
    """Return the tool response type required by the installed HA version."""
    if hasattr(llm, "ToolResult"):
        return llm.ToolResult(data=data, error=error)
    return data


@pytest.mark.parametrize("result_kind", ["state", "error", "empty"])
async def test_conversation_serializes_ha_tool_result(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    result_kind: str,
) -> None:
    """Replay tool data through HA's conversation loop without the removed shim."""
    await _setup_entry(hass)
    if hasattr(llm, "ToolResult"):
        # Simulate removal of the deprecated property, not the new result contract.
        monkeypatch.delattr(conversation.ToolResultContent, "tool_result", raising=False)
    hass.states.async_set("lock.test_door", "locked", {"friendly_name": "Test door"})
    state = hass.states.get("lock.test_door")
    assert state is not None
    tool_calls = []
    payload = (
        {"state": state}
        if result_kind == "state"
        else ({"error": "test_failure"} if result_kind == "error" else {})
    )

    class FakeApiInstance:
        api_prompt = "A read-only test tool is available."
        tools = [
            SimpleNamespace(
                name="HassTestState", description="Read a test state", parameters=vol.Schema({})
            )
        ]
        custom_serializer = None

        async def async_call_tool(self, tool_input: llm.ToolInput):
            tool_calls.append(tool_input)
            return _ha_tool_result(payload, error=result_kind == "error")

    async def fake_get_api(*args: object, **kwargs: object):
        return FakeApiInstance()

    monkeypatch.setattr(llm, "async_get_api", fake_get_api)
    calls = []

    async def fake_stream_turn(self: CodexClient, **kwargs: object):
        calls.append(kwargs["input_items"])
        if len(calls) == 1:
            yield CodexToolCallDelta(
                CodexToolCall(id="state-query-1", name="HassTestState", arguments={})
            )
            return
        yield CodexTextDelta("The test door is locked.")

    monkeypatch.setattr(CodexClient, "stream_turn", fake_stream_turn)

    result = await conversation.async_converse(
        hass,
        "Is the test door locked?",
        None,
        Context(),
        agent_id="conversation.codex_assist",
    )

    assert result.response.speech["plain"]["speech"] == "The test door is locked."
    assert len(tool_calls) == 1
    assert tool_calls[0].tool_name == "HassTestState"
    assert len(calls) == 2
    tool_outputs = [item for item in calls[1] if item.get("type") == "function_call_output"]
    assert len(tool_outputs) == 1
    assert tool_outputs[0]["call_id"] == "state-query-1"
    output = json.loads(tool_outputs[0]["output"])
    if result_kind == "state":
        assert output["state"]["entity_id"] == state.entity_id
        assert output["state"]["state"] == "locked"
        assert output["state"]["attributes"] == {"friendly_name": "Test door"}
        assert output["state"]["last_changed"] == state.last_changed.isoformat()
    else:
        assert output == ({"error": "test_failure"} if result_kind == "error" else {})


@pytest.mark.parametrize("final_reply", ["answer", "unexpected_tool"])
async def test_conversation_finishes_after_tool_limit(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    final_reply: str,
) -> None:
    """Exercise the bounded conversation through real HA tool execution and replay."""
    await _setup_entry(hass)
    executed_calls = []
    requests = []

    class ReadOnlyTool(llm.Tool):
        name = "HassTestReading"
        description = "Return a harmless test reading."
        integration = DOMAIN
        parameters = vol.Schema({})

        async def async_call(self, hass, tool_input, llm_context):
            executed_calls.append(tool_input.id)
            return _ha_tool_result({"reading": len(executed_calls)})

    class ReadingAPI(llm.API):
        async def async_get_api_instance(self, llm_context):
            return llm.APIInstance(
                api=self,
                api_prompt="A read-only test tool is available.",
                llm_context=llm_context,
                tools=[ReadOnlyTool()],
            )

    async def get_api(hass, api_id, llm_context):
        return await ReadingAPI(
            hass=hass, id="test_reading", name="Test reading"
        ).async_get_api_instance(llm_context)

    monkeypatch.setattr(llm, "async_get_api", get_api)

    async def stream_turn(self: CodexClient, **kwargs):
        requests.append(kwargs)
        turn = len(requests)
        if turn <= 5 or final_reply == "unexpected_tool":
            yield CodexToolCallDelta(
                CodexToolCall(id=f"call-{turn}", name="HassTestReading", arguments={})
            )
        else:
            yield CodexTextDelta("I collected five readings.")

    monkeypatch.setattr(CodexClient, "stream_turn", stream_turn)

    result = await conversation.async_converse(
        hass,
        "Collect the test readings.",
        None,
        Context(),
        agent_id="conversation.codex_assist",
    )
    await hass.async_block_till_done()

    assert executed_calls == [f"call-{index}" for index in range(1, 6)]
    assert len(requests) == 6
    assert all(
        any(tool.get("name") == "HassTestReading" for tool in request["tools"])
        for request in requests[:5]
    )
    assert requests[-1]["tools"] == []
    outputs = [
        item for item in requests[-1]["input_items"] if item.get("type") == "function_call_output"
    ]
    assert [(item["call_id"], json.loads(item["output"])) for item in outputs] == [
        (f"call-{index}", {"reading": index}) for index in range(1, 6)
    ]
    speech = result.response.speech["plain"]["speech"]
    if final_reply == "answer":
        assert speech == "I collected five readings."
    else:
        assert speech == "Sorry, I couldn't complete that."


@pytest.mark.parametrize("content_type", ["tool_result", "tool_args"])
async def test_chat_log_serializes_timestamps_with_real_ha_helper(
    hass: HomeAssistant,
    content_type: str,
) -> None:
    from custom_components.codex_assist.conversation import _codex_input_from_chat_log

    payload = {"updated_at": datetime(2026, 9, 30, 12, 0, tzinfo=UTC), "count": 1}
    if content_type == "tool_result":
        content = conversation.ToolResultContent(
            agent_id="conversation.codex_assist",
            tool_call_id="call-1",
            tool_name="HassTestTool",
            **(
                {"result": _ha_tool_result(payload)}
                if hasattr(llm, "ToolResult")
                else {"tool_result": payload}
            ),
        )
        field = "output"
    else:
        content = conversation.AssistantContent(
            agent_id="conversation.codex_assist",
            tool_calls=[llm.ToolInput(id="call-1", tool_name="HassTestTool", tool_args=payload)],
        )
        field = "arguments"

    items = await _codex_input_from_chat_log(hass, SimpleNamespace(content=[content]))

    assert len(items) == 1
    assert items[0]["call_id"] == "call-1"
    assert json.loads(items[0][field]) == {"updated_at": "2026-09-30T12:00:00+00:00", "count": 1}


async def test_conversation_replays_native_codex_output_on_next_turn(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_trace.async_clear_traces()
    await _setup_entry(hass)
    caplog.set_level(logging.DEBUG, logger=conversation.ChatLog.__module__)
    reasoning = {
        "id": "rs_1",
        "type": "reasoning",
        "encrypted_content": "encrypted-state",
        "summary": [],
    }
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "phase": "final_answer",
        "content": [{"type": "output_text", "text": "First reply.", "annotations": []}],
    }
    calls: list[list[dict[str, object]]] = []

    async def fake_stream_turn(self: CodexClient, **kwargs: object):
        input_items = kwargs["input_items"]
        assert isinstance(input_items, list)
        calls.append(input_items)
        if len(calls) == 1:
            yield CodexTextDelta("First reply.")
            yield CodexResponseItemDelta(reasoning)
            yield CodexResponseItemDelta(message)
            return
        yield CodexTextDelta("Second reply.")

    monkeypatch.setattr(CodexClient, "stream_turn", fake_stream_turn)

    first = await conversation.async_converse(
        hass,
        "First question",
        None,
        Context(),
        agent_id="conversation.codex_assist",
    )
    second = await conversation.async_converse(
        hass,
        "Second question",
        first.conversation_id,
        Context(),
        agent_id="conversation.codex_assist",
    )

    assert second.response.speech["plain"]["speech"] == "Second reply."
    assert calls[1] == [
        {"role": "user", "content": "First question"},
        reasoning,
        message,
        {"role": "user", "content": "Second question"},
    ]
    assert "encrypted-state" not in caplog.text
    assert "CodexNativeState(item_count=2)" in caplog.text
    serialized_traces = [trace.as_dict() for trace in conversation_trace.async_get_traces()]
    serialized_trace_text = str(serialized_traces)
    assert "encrypted-state" not in serialized_trace_text
    assert "'redacted': True" in serialized_trace_text
    assert "'item_count': 2" in serialized_trace_text


async def test_web_search_enabled_handoff_delivers_final_speech_without_source_card(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup_entry(hass, codex_entry(CREDENTIALS, conversation={"web_search": True}))

    fake_tool = SimpleNamespace(
        name="HassTestTool",
        description="A harmless test tool",
        parameters=vol.Schema({}),
    )

    class FakeApiInstance:
        api_prompt = "A harmless test tool is available."
        tools = [fake_tool]
        custom_serializer = None

        async def async_call_tool(self, tool_input: llm.ToolInput):
            assert tool_input.tool_name == "HassTestTool"
            return _ha_tool_result({"success": True})

    async def fake_get_api(*args: object, **kwargs: object) -> FakeApiInstance:
        return FakeApiInstance()

    monkeypatch.setattr(llm, "async_get_api", fake_get_api)

    call_count = 0

    async def fake_stream_turn(self: CodexClient, **kwargs: object):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            yield CodexTextDelta("I found the background information.")
            yield CodexToolCallDelta(
                CodexToolCall(
                    id="call-1",
                    name="HassTestTool",
                    arguments={},
                )
            )
            return
        yield CodexTextDelta("The harmless tool completed successfully.")

    monkeypatch.setattr(CodexClient, "stream_turn", fake_stream_turn)

    result = await conversation.async_converse(
        hass,
        "Research this and use the harmless tool.",
        None,
        Context(),
        agent_id="conversation.codex_assist",
    )

    assert call_count == 2
    assert result.response.speech["plain"]["speech"] == (
        "The harmless tool completed successfully."
    )
    assert not result.response.card


async def test_diagnostics_redact_tokens_on_real_entry(hass: HomeAssistant) -> None:
    entry = await _setup_entry(
        hass, codex_entry(CREDENTIALS, conversation={"prompt": "Synthetic agent prompt marker"})
    )
    data = {**entry.data, "prompt": "Synthetic stored prompt marker"}
    options = {"prompt": "Synthetic options prompt marker", "web_search": False}
    hass.config_entries.async_update_entry(entry, data=data, options=options)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["entry"]["data"] == {
        "access_token": REDACTED,
        "refresh_token": REDACTED,
        "prompt": REDACTED,
    }
    assert diagnostics["entry"]["options"] == {"prompt": REDACTED, "web_search": False}
    assert entry.data == data
    assert entry.options == options
    assert {
        (s["subentry_type"], s["data"]["model"], s["data"].get("prompt"))
        for s in diagnostics["subentries"]
    } == {
        ("conversation", "gpt-5.4", REDACTED),
        ("ai_task_data", "gpt-5.4", None),
    }
    assert subentry_of(entry, "conversation").data["prompt"] == "Synthetic agent prompt marker"
    assert "test-access-token" not in str(diagnostics)
    assert "Synthetic stored prompt marker" not in str(diagnostics)
    assert "Synthetic options prompt marker" not in str(diagnostics)
    assert "Synthetic agent prompt marker" not in str(diagnostics)


async def test_reconfigure_conversation_agent_uses_real_subentry_contract(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = await _setup_entry(
        hass, codex_entry(CREDENTIALS, conversation={"reasoning_summary": "detailed"})
    )
    subentry = subentry_of(entry, "conversation")

    from custom_components.codex_assist.codex_models import ModelCatalog

    async def fake_model_ids(*args, **kwargs):
        return ModelCatalog(("gpt-5.4",), "discovered")

    monkeypatch.setattr(
        "custom_components.codex_assist.config_flow.async_entry_model_catalog",
        fake_model_ids,
    )

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "conversation"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry.subentry_id},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert [key.schema for key in result["data_schema"].schema] == [
        SECTION_CHAT_SETTINGS,
        SECTION_ADVANCED_SETTINGS,
    ]
    advanced_section = next(
        value
        for key, value in result["data_schema"].schema.items()
        if key.schema == SECTION_ADVANCED_SETTINGS
    )
    prompt_selector = next(
        value for key, value in advanced_section.schema.schema.items() if key.schema == CONF_PROMPT
    )
    assert isinstance(prompt_selector, selector.TextSelector)
    assert prompt_selector.config["multiline"] is True
    prompt = "# House rules\n\n- **Never** unlock doors.\n- Reply concisely."

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        user_input={
            SECTION_CHAT_SETTINGS: {
                "model": "gpt-5.4",
                "text_verbosity": "low",
                "web_search": True,
            },
            SECTION_ADVANCED_SETTINGS: {
                "prompt": prompt,
                "reasoning_effort": "medium",
                "llm_hass_api": ["assist"],
            },
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert dict(entry.subentries[subentry.subentry_id].data) == {
        "model": "gpt-5.4",
        "prompt": prompt,
        "reasoning_effort": "medium",
        "reasoning_summary": "detailed",
        "text_verbosity": "low",
        "web_search": True,
        "llm_hass_api": ["assist"],
    }
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("conversation.codex_assist") is not None


async def test_reconfigure_ai_task_saves_image_defaults(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = await _setup_entry(hass)
    subentry = subentry_of(entry, "ai_task_data")

    from custom_components.codex_assist.codex_models import ModelCatalog

    async def fake_model_ids(*args, **kwargs):
        return ModelCatalog(("gpt-5.4",), "discovered")

    monkeypatch.setattr(
        "custom_components.codex_assist.config_flow.async_entry_model_catalog",
        fake_model_ids,
    )

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "ai_task_data"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry.subentry_id},
    )
    assert [key.schema for key in result["data_schema"].schema] == [
        SECTION_CHAT_SETTINGS,
        SECTION_ADVANCED_SETTINGS,
        SECTION_IMAGE_SETTINGS,
    ]

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        user_input={
            SECTION_CHAT_SETTINGS: {
                "model": "gpt-5.4",
                "text_verbosity": "low",
                "web_search": True,
            },
            SECTION_ADVANCED_SETTINGS: {"reasoning_effort": "medium"},
            SECTION_IMAGE_SETTINGS: {
                "image_model": "gpt-image-2-high",
                "image_size": "1536x1024",
            },
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert dict(entry.subentries[subentry.subentry_id].data) == {
        "model": "gpt-5.4",
        "text_verbosity": "low",
        "web_search": True,
        "reasoning_effort": "medium",
        "image_model": "gpt-image-2-high",
        "image_size": "1536x1024",
    }


def test_structured_output_uses_real_home_assistant_schema_converter() -> None:
    task = SimpleNamespace(
        name="Porch state",
        structure=vol.Schema({vol.Required("state"): vol.In(["on", "off"])}),
    )
    chat_log = SimpleNamespace(llm_api=None)

    text_format = _structured_output_format(task, chat_log)

    assert text_format is not None
    assert text_format["type"] == "json_schema"
    assert text_format["name"] == "porch_state"
    assert text_format["schema"]["required"] == ["state"]
    assert text_format["schema"]["properties"]["state"]["enum"] == ["on", "off"]


def test_structured_output_serializes_text_selector_for_strict_codex_schema() -> None:
    task = SimpleNamespace(
        name="Home comfort",
        structure=vol.Schema(
            {
                vol.Required("summary"): selector.TextSelector(),
                vol.Optional("note"): selector.TextSelector(),
            }
        ),
    )
    chat_log = SimpleNamespace(llm_api=None)

    text_format = _structured_output_format(task, chat_log)

    assert text_format is not None
    assert text_format["strict"] is True
    assert text_format["schema"] == {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "note": {"type": ["string", "null"]},
        },
        "required": ["summary", "note"],
        "additionalProperties": False,
    }


def test_structured_output_preserves_composition_and_nullable_semantics() -> None:
    structure = vol.Schema(
        {
            vol.Required("nullable"): vol.Any(str, None),
            vol.Required("choices"): [
                vol.Any(
                    {
                        vol.Required("kind"): "a",
                        vol.Optional("note", default="default note"): str,
                    },
                    {
                        vol.Required("kind"): "b",
                        vol.Optional("count"): int,
                    },
                )
            ],
        }
    )
    task = SimpleNamespace(name="Composed output", structure=structure)

    text_format = _structured_output_format(task, SimpleNamespace(llm_api=None))

    assert text_format is not None
    nullable_schema = text_format["schema"]["properties"]["nullable"]
    assert nullable_schema["type"] == ["string", "null"]
    assert "nullable" not in nullable_schema
    assert _structured_data_from_text(
        '{"nullable":null,"choices":[{"kind":"a","note":null},{"kind":"b","count":null}]}',
        structure,
    ) == {
        "nullable": None,
        "choices": [{"kind": "a", "note": "default note"}, {"kind": "b"}],
    }


def test_structured_output_restores_composed_key_placeholders() -> None:
    structure = vol.Schema({vol.Required(vol.Any("email", "phone")): str})
    task = SimpleNamespace(name="Contact output", structure=structure)

    text_format = _structured_output_format(task, SimpleNamespace(llm_api=None))

    assert text_format is not None
    assert _structured_data_from_text('{"email":"person@example.com","phone":null}', structure) == {
        "email": "person@example.com"
    }


def test_structured_output_restores_optional_defaults_inside_all() -> None:
    structure = vol.Schema(
        {
            vol.Required("payload"): vol.All(
                {
                    vol.Required("name"): str,
                    vol.Optional("note", default="fallback"): str,
                }
            )
        }
    )
    task = SimpleNamespace(name="All output", structure=structure)

    text_format = _structured_output_format(task, SimpleNamespace(llm_api=None))

    assert text_format is not None
    note_schema = text_format["schema"]["properties"]["payload"]["properties"]["note"]
    assert note_schema["type"] == ["string", "null"]
    assert _structured_data_from_text('{"payload":{"name":"x","note":null}}', structure) == {
        "payload": {"name": "x", "note": "fallback"}
    }


async def test_new_setup_discovers_models_after_owned_sign_in(hass, monkeypatch):
    from unittest.mock import AsyncMock

    from custom_components.codex_assist.codex_auth import (
        CodexAuthorizationCode,
        CodexDeviceCode,
        CodexTokenSet,
    )

    auth = SimpleNamespace(
        request_device_code=AsyncMock(
            return_value=CodexDeviceCode(
                user_code="TEST-CODE",
                device_auth_id="test-device",
                interval=5,
                verification_uri="https://auth.openai.com/codex/device",
            )
        ),
        poll_device_code=AsyncMock(return_value=CodexAuthorizationCode("test-code", "verifier")),
        exchange_authorization_code=AsyncMock(
            return_value=CodexTokenSet("test-access", "test-refresh")
        ),
    )
    monkeypatch.setattr(
        "custom_components.codex_assist.config_flow.CodexAssistConfigFlow._auth_client",
        lambda self: auth,
    )
    discover = AsyncMock(return_value=["future-model", "gpt-5.6-terra"])
    monkeypatch.setattr(
        "custom_components.codex_assist.config_flow.fetch_codex_model_ids", discover
    )
    result = await hass.config_entries.flow.async_init("codex_assist", context={"source": "user"})
    assert result["step_id"] == "user"
    assert not result["data_schema"].schema
    discover.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input={})
    assert result["step_id"] == "device"
    discover.assert_not_awaited()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input={})
    assert result["step_id"] == "model"
    model_field, model_selector = next(iter(result["data_schema"].schema.items()))
    assert model_field.default() == "future-model"
    assert [o["value"] for o in model_selector.config["options"]] == [
        "future-model",
        "gpt-5.6-terra",
    ]
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"model": "invented-model"}
        )
    monkeypatch.setattr(
        "custom_components.codex_assist.async_setup_entry", AsyncMock(return_value=True)
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={"model": "future-model"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.version == 2
    assert dict(entry.data) == {"access_token": "test-access", "refresh_token": "test-refresh"}
    assert {(s.subentry_type, s.title, s.data["model"]) for s in entry.subentries.values()} == {
        ("conversation", "Codex Assist", "future-model"),
        ("ai_task_data", "Codex Assist AI Task", "future-model"),
    }


async def test_reconfigure_preserves_saved_model_when_account_list_changes(hass, monkeypatch):
    from custom_components.codex_assist.codex_models import ModelCatalog

    entry = await _setup_entry(hass)
    subentry = subentry_of(entry, "ai_task_data")

    async def catalog(*args, **kwargs):
        return ModelCatalog(("new-model",), "discovered")

    monkeypatch.setattr(
        "custom_components.codex_assist.config_flow.async_entry_model_catalog", catalog
    )
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "ai_task_data"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry.subentry_id},
    )
    section = next(
        v for k, v in result["data_schema"].schema.items() if k.schema == SECTION_CHAT_SETTINGS
    )
    field, select = next((k, v) for k, v in section.schema.schema.items() if k.schema == "model")
    assert field.default() == "gpt-5.4"
    assert select.config["options"][-1]["label"].endswith("(saved; not currently listed)")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        user_input={
            SECTION_CHAT_SETTINGS: {"text_verbosity": "low"},
            SECTION_ADVANCED_SETTINGS: {},
            SECTION_IMAGE_SETTINGS: {},
        },
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.subentries[subentry.subentry_id].data["model"] == "gpt-5.4"
    assert entry.subentries[subentry.subentry_id].data["text_verbosity"] == "low"


async def test_periodic_refreshes_are_cancelled_when_entry_unloads(hass, monkeypatch):
    from datetime import timedelta
    from unittest.mock import AsyncMock, Mock

    cancels = {}
    callbacks = {}

    def track(hass_arg, callback, interval):
        assert hass_arg is hass
        callbacks[interval] = callback
        return cancels.setdefault(interval, Mock())

    refresh_models = AsyncMock()
    refresh_usage = AsyncMock()
    monkeypatch.setattr("homeassistant.helpers.event.async_track_time_interval", track)
    monkeypatch.setattr(
        "custom_components.codex_assist.model_discovery.async_entry_model_catalog",
        refresh_models,
    )
    monkeypatch.setattr(
        "custom_components.codex_assist.usage_refresh.async_refresh_entry_usage", refresh_usage
    )
    entry = await _setup_entry(hass)
    models, usage = timedelta(hours=6), timedelta(minutes=5)
    assert set(callbacks) == {models, usage}
    refresh_models.assert_not_awaited()
    refresh_usage.assert_not_awaited()
    await callbacks[models](None)
    refresh_models.assert_awaited_once_with(hass, entry)
    await callbacks[usage](None)
    refresh_usage.assert_awaited_once_with(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    for cancel in cancels.values():
        cancel.assert_called_once()


async def test_v1_entry_migrates_settings_and_keeps_entity_ids(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Codex Assist",
        unique_id=DOMAIN,
        version=1,
        data={
            **CREDENTIALS,
            "model": "setup-model",
            "prompt": "Reauth-copied prompt.",
            "reasoning_summary": "detailed",
        },
        options={
            "model": "options-model",
            "prompt": "Options prompt.",
            "text_verbosity": "low",
            "web_search": True,
            "image_size": "1536x1024",
        },
    )
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    conversation_entry = entity_registry.async_get_or_create(
        "conversation", DOMAIN, entry.entry_id, config_entry=entry
    )
    entity_registry.async_update_entity(
        conversation_entry.entity_id, new_entity_id="conversation.renamed_agent"
    )
    ai_task_entry = entity_registry.async_get_or_create(
        "ai_task", DOMAIN, f"{entry.entry_id}_ai_task", config_entry=entry
    )
    entity_registry.async_update_entity(
        ai_task_entry.entity_id, new_entity_id="ai_task.renamed_tasks"
    )

    assert await async_setup_component(hass, "homeassistant", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 2
    assert dict(entry.data) == CREDENTIALS
    assert dict(entry.options) == {}
    conversation_subentry = subentry_of(entry, "conversation")
    ai_task_subentry = subentry_of(entry, "ai_task_data")
    assert conversation_subentry.title == "Codex Assist"
    assert dict(conversation_subentry.data) == {
        "model": "options-model",
        "prompt": "Options prompt.",
        "reasoning_summary": "detailed",
        "text_verbosity": "low",
        "web_search": True,
    }
    assert ai_task_subentry.title == "Codex Assist AI Task"
    assert dict(ai_task_subentry.data) == {
        "model": "options-model",
        "reasoning_summary": "detailed",
        "text_verbosity": "low",
        "web_search": True,
        "image_size": "1536x1024",
    }
    for entity_id, subentry in (
        ("conversation.renamed_agent", conversation_subentry),
        ("ai_task.renamed_tasks", ai_task_subentry),
    ):
        registry_entry = entity_registry.async_get(entity_id)
        assert registry_entry.config_subentry_id == subentry.subentry_id
        assert registry_entry.unique_id == subentry.subentry_id
        assert hass.states.get(entity_id) is not None
    agent_rows = [
        row for row in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        if row.domain != "sensor"
    ]
    assert len(agent_rows) == 2
    assert await _reply(hass, "conversation.renamed_agent", monkeypatch, "Still here.") == (
        "Still here."
    )


async def test_v1_entry_without_registry_entries_migrates_to_default_entity_ids(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=DOMAIN, version=1, data={**CREDENTIALS, "model": "gpt-5.4"}
    )

    await _setup_entry(hass, entry)

    assert entry.version == 2
    assert hass.states.get("conversation.codex_assist") is not None
    assert hass.states.get("ai_task.codex_assist_ai_task") is not None


async def test_future_entry_version_is_not_loaded(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, version=3, data=dict(CREDENTIALS))
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_added_conversation_agent_gets_its_own_working_entity(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.codex_assist.codex_models import ModelCatalog

    entry = await _setup_entry(hass)

    async def catalog(*args, **kwargs):
        return ModelCatalog(("gpt-5.4", "second-model"), "discovered")

    monkeypatch.setattr(
        "custom_components.codex_assist.config_flow.async_entry_model_catalog", catalog
    )
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "conversation"), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        user_input={
            "name": "Kitchen agent",
            SECTION_CHAT_SETTINGS: {"model": "second-model"},
            SECTION_ADVANCED_SETTINGS: {"prompt": "Talk like a chef."},
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    new_subentry = next(s for s in entry.subentries.values() if s.title == "Kitchen agent")
    entity_id = er.async_get(hass).async_get_entity_id(
        "conversation", DOMAIN, new_subentry.subentry_id
    )
    assert entity_id == "conversation.kitchen_agent"
    seen: list[dict] = []

    async def fake_stream_turn(self: CodexClient, **kwargs: object):
        seen.append(kwargs)
        yield CodexTextDelta("Bonjour.")

    monkeypatch.setattr(CodexClient, "stream_turn", fake_stream_turn)
    result = await conversation.async_converse(
        hass, "Hello", None, Context(), agent_id=entity_id
    )
    assert result.response.speech["plain"]["speech"] == "Bonjour."
    assert seen[0]["model"] == "second-model"
    assert "Talk like a chef." in seen[0]["instructions"]
    assert await _reply(hass, "conversation.codex_assist", monkeypatch, "Original.") == (
        "Original."
    )


async def test_token_rotation_does_not_reload_but_agent_changes_do(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass)
    unloads: list[str] = []
    entry.async_on_unload(lambda: unloads.append("unloaded"))

    hass.config_entries.async_update_entry(
        entry, data={"access_token": "rotated-access", "refresh_token": "rotated-refresh"}
    )
    await hass.async_block_till_done()
    assert unloads == []
    assert entry.state is ConfigEntryState.LOADED

    hass.config_entries.async_update_subentry(
        entry, subentry_of(entry, "conversation"), title="Renamed agent"
    )
    await hass.async_block_till_done()
    assert unloads == ["unloaded"]
    assert entry.state is ConfigEntryState.LOADED


async def test_removing_a_subentry_removes_its_entity(hass: HomeAssistant) -> None:
    entry = await _setup_entry(hass)
    subentry = subentry_of(entry, "ai_task_data")

    assert hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    await hass.async_block_till_done()

    assert er.async_get(hass).async_get_entity_id("ai_task", DOMAIN, subentry.subentry_id) is None
    assert hass.states.get("ai_task.codex_assist_ai_task") is None
    assert hass.states.get("conversation.codex_assist") is not None
    assert entry.state is ConfigEntryState.LOADED


async def test_v2_entry_adopts_v1_registry_rows_left_by_an_unsaved_registry(
    hass: HomeAssistant,
) -> None:
    entry = codex_entry(CREDENTIALS)
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    for platform, v1_unique_id, entity_id in (
        ("conversation", entry.entry_id, "conversation.renamed_agent"),
        ("ai_task", f"{entry.entry_id}_ai_task", "ai_task.renamed_tasks"),
    ):
        registry_entry = entity_registry.async_get_or_create(
            platform, DOMAIN, v1_unique_id, config_entry=entry
        )
        entity_registry.async_update_entity(registry_entry.entity_id, new_entity_id=entity_id)

    await _setup_entry(hass, entry)

    for entity_id, subentry_type in (
        ("conversation.renamed_agent", "conversation"),
        ("ai_task.renamed_tasks", "ai_task_data"),
    ):
        subentry = subentry_of(entry, subentry_type)
        assert entity_registry.async_get(entity_id).unique_id == subentry.subentry_id
        assert hass.states.get(entity_id) is not None
    agent_rows = [
        row for row in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        if row.domain != "sensor"
    ]
    assert len(agent_rows) == 2


async def test_entry_agent_id_stays_on_the_first_agent_after_adding_another(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _setup_entry(hass)
    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data=MappingProxyType({"model": "second-model"}),
            subentry_type="conversation",
            title="Second agent",
            unique_id=None,
        ),
    )
    await hass.async_block_till_done()
    assert hass.states.get("conversation.second_agent") is not None

    seen: list[dict] = []

    async def fake_stream_turn(self: CodexClient, **kwargs: object):
        seen.append(kwargs)
        yield CodexTextDelta("First.")

    monkeypatch.setattr(CodexClient, "stream_turn", fake_stream_turn)
    await conversation.async_converse(hass, "Hello", None, Context(), agent_id=entry.entry_id)
    assert seen[0]["model"] == "gpt-5.4"


async def test_deleting_the_only_agent_releases_the_entry_agent_id(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _setup_entry(hass)
    seen: list[dict] = []

    async def fake_stream_turn(self: CodexClient, **kwargs: object):
        seen.append(kwargs)
        yield CodexTextDelta("Still here.")

    monkeypatch.setattr(CodexClient, "stream_turn", fake_stream_turn)
    assert hass.config_entries.async_remove_subentry(
        entry, subentry_of(entry, "conversation").subentry_id
    )
    await hass.async_block_till_done()

    assert hass.states.get("conversation.codex_assist") is None
    with pytest.raises(Exception):  # noqa: B017
        await conversation.async_converse(
            hass, "Hello", None, Context(), agent_id=entry.entry_id
        )
    assert seen == []
