from __future__ import annotations

import base64
import json
import logging
import traceback
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from codex_entries import MockConfigEntry, codex_entry, update_settings
from homeassistant.components import ai_task, media_source
from homeassistant.components.conversation.chat_log import Attachment, ChatLog, UserContent
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

from custom_components.codex_assist.conversation import _codex_input_from_chat_log

ENTITY_ID = "ai_task.codex_assist_ai_task"
# A synthetic 1x1 PNG, not a camera snapshot or a real backend output.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNoaGgAAAMEAYFL"
    "09IQAAAAAElFTkSuQmCC"
)


@pytest.fixture
async def task_entry(hass: HomeAssistant, tmp_path: Path) -> MockConfigEntry:
    """Load the provider and real media sources into an isolated HA instance."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "media_source", {})
    entry = codex_entry(
        # Non-expiring synthetic credential: real coordination, no auth HTTP.
        {"access_token": "test-access-token", "refresh_token": "test-refresh-token"},
        ai_task={"image_model": "gpt-image-2-high", "image_size": "1536x1024"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def backend(monkeypatch: pytest.MonkeyPatch):
    """Supply SSE at the external HTTP boundary and capture the real request."""
    requests: list[dict] = []
    events: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="".join(f"data: {json.dumps(event)}\n\n" for event in events),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(
            "custom_components.codex_assist.ai_task.get_async_client", lambda hass: client
        )
        yield requests, events


def _reply(events: list[dict], text: str) -> None:
    events.append({"type": "response.output_text.delta", "delta": text})


async def test_generate_data_returns_native_plain_text_result(
    hass: HomeAssistant, task_entry: MockConfigEntry, backend
) -> None:
    """GENERATE_DATA must admit and deliver a real HA result, not just a flag."""
    requests, events = backend
    _reply(events, "A concise task response.")
    events.append({"type": "response.completed", "response": {"status": "completed"}})

    result = await ai_task.async_generate_data(
        hass,
        task_name="Plain task",
        entity_id=ENTITY_ID,
        instructions="Summarize the task.",
    )

    assert isinstance(result, ai_task.GenDataTaskResult)
    assert result.data == "A concise task response."
    assert result.conversation_id
    assert result.as_dict() == {
        "conversation_id": result.conversation_id,
        "data": "A concise task response.",
    }
    assert len(requests) == 1
    assert requests[0]["input"] == [{"role": "user", "content": "Summarize the task."}]
    assert "format" not in requests[0].get("text", {})


async def test_generate_data_service_delivers_selector_validated_structure(
    hass: HomeAssistant, task_entry: MockConfigEntry, backend
) -> None:
    """Service selectors must reach Codex as schema and return data, not JSON text."""
    await update_settings(hass, task_entry, "ai_task_data", web_search=True)
    requests, events = backend
    _reply(events, '{"summary":"All clear.","note":null}')
    events.append({"type": "response.completed", "response": {"status": "completed"}})

    result = await hass.services.async_call(
        "ai_task",
        "generate_data",
        {
            "task_name": "Status report",
            "entity_id": ENTITY_ID,
            "instructions": "Return a status report.",
            "structure": {
                "summary": {"required": True, "selector": {"text": {}}},
                "note": {"selector": {"text": {}}},
            },
        },
        blocking=True,
        return_response=True,
    )

    assert result is not None
    assert result["data"] == {"summary": "All clear."}
    assert result["conversation_id"]
    assert len(requests) == 1
    assert requests[0]["input"] == [{"role": "user", "content": "Return a status report."}]
    assert "format" in requests[0].get(
        "text", {}
    ), "structured AI Task request has no JSON schema format"
    assert requests[0]["text"]["format"] == {
        "type": "json_schema",
        "name": "status_report",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "note": {"type": ["string", "null"]},
            },
            "required": ["summary", "note"],
            "additionalProperties": False,
        },
    }
    assert not any(
        "web_search" in (tool.get("type"), tool.get("name"))
        for tool in requests[0].get("tools", [])
    )


async def test_generate_data_service_sends_local_image_attachment(
    hass: HomeAssistant, task_entry: MockConfigEntry, tmp_path: Path, backend
) -> None:
    """SUPPORT_ATTACHMENTS must survive HA media resolution and reach backend HTTP."""
    await hass.async_add_executor_job((tmp_path / "attachment.png").write_bytes, PNG_BYTES)
    requests, events = backend
    _reply(events, "The supplied image was received.")
    events.append({"type": "response.completed", "response": {"status": "completed"}})

    result = await hass.services.async_call(
        "ai_task",
        "generate_data",
        {
            "task_name": "Image description",
            "entity_id": ENTITY_ID,
            "instructions": "Describe the supplied image.",
            "attachments": [
                {
                    "media_content_id": "media-source://media_source/local/attachment.png",
                    "media_content_type": "image/png",
                }
            ],
        },
        blocking=True,
        return_response=True,
    )

    assert result is not None
    assert result["data"] == "The supplied image was received."
    assert result["conversation_id"]
    assert len(requests) == 1
    content = requests[0]["input"][0]["content"]
    assert isinstance(content, list)
    assert len(content) == 2
    assert content[0] == {"type": "input_text", "text": "Describe the supplied image."}
    assert content[1]["type"] == "input_image"
    prefix, encoded = content[1]["image_url"].split(",", 1)
    assert prefix == "data:image/png;base64"
    assert base64.b64decode(encoded, validate=True) == PNG_BYTES


async def test_generate_image_service_persists_native_result_as_media(
    hass: HomeAssistant, task_entry: MockConfigEntry, tmp_path: Path, backend
) -> None:
    """GENERATE_IMAGE must deliver native metadata, persisted bytes, and signed media."""
    requests, events = backend
    _reply(events, "A simple synthetic landscape.")
    events.append(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "image_generation_call",
                "result": base64.b64encode(PNG_BYTES).decode(),
            },
        }
    )
    events.append({"type": "response.completed", "response": {"status": "completed"}})

    result = await hass.services.async_call(
        "ai_task",
        "generate_image",
        {
            "task_name": "Test landscape",
            "entity_id": ENTITY_ID,
            "instructions": "Draw a simple landscape.",
        },
        blocking=True,
        return_response=True,
    )

    assert result is not None
    assert result["conversation_id"]
    assert result["mime_type"] == "image/png"
    assert (result["width"], result["height"]) == (1536, 1024)
    assert result["model"] == "gpt-image-2-high"
    assert result["revised_prompt"] == "A simple synthetic landscape."
    assert "image_data" not in result
    assert result["media_source_id"].startswith("media-source://ai_task/image/")
    media = await media_source.async_resolve_media(hass, result["media_source_id"], None)
    assert media.mime_type == "image/png"
    assert media.path is not None
    assert media.path.parent == tmp_path / "ai_task" / "image"
    assert await hass.async_add_executor_job(media.path.read_bytes) == PNG_BYTES
    signed_url = urlsplit(result["url"])
    assert signed_url.path == media.url
    assert parse_qs(signed_url.query)["authSig"]
    assert len(requests) == 1
    assert requests[0]["input"] == [{"role": "user", "content": "Draw a simple landscape."}]
    image_tool = next(tool for tool in requests[0]["tools"] if tool["type"] == "image_generation")
    assert image_tool["size"] == "1536x1024"
    assert image_tool["quality"] == "high"


@pytest.mark.parametrize("service", ["generate_data", "generate_image"])
@pytest.mark.parametrize("failure", ["oversized", "unreadable"])
async def test_ai_task_service_rejects_unusable_image_before_backend_request(
    hass: HomeAssistant,
    task_entry: MockConfigEntry,
    tmp_path: Path,
    backend,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    service: str,
    failure: str,
) -> None:
    marker = "synthetic-private-attachment"
    path = tmp_path / f"{marker}.png"
    payload = PNG_BYTES if failure == "unreadable" else b"x" * (10 * 1024 * 1024 + 1)
    await hass.async_add_executor_job(path.write_bytes, payload)
    requests, events = backend
    _reply(events, "This request must not reach the backend.")
    events.append(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "image_generation_call",
                "result": base64.b64encode(PNG_BYTES).decode(),
            },
        }
    )
    open_attempts = []
    real_open = Path.open

    def open_attachment(candidate, *args, **kwargs):
        if candidate == path:
            open_attempts.append(candidate)
            raise PermissionError(13, marker, str(candidate))
        return real_open(candidate, *args, **kwargs)

    if failure == "unreadable":
        monkeypatch.setattr(Path, "open", open_attachment)
    expected = (
        "Codex Assist could not read an image attachment"
        if failure == "unreadable"
        else "Codex Assist image attachment exceeds the 10 MiB per-file limit"
    )

    with pytest.raises(HomeAssistantError, match=expected) as caught:
        await hass.services.async_call(
            "ai_task",
            service,
            {
                "task_name": "Invalid attachment",
                "entity_id": ENTITY_ID,
                "instructions": "Describe or redraw the supplied image.",
                "attachments": [
                    {
                        "media_content_id": f"media-source://media_source/local/{path.name}",
                        "media_content_type": "image/png",
                    }
                ],
            },
            blocking=True,
            return_response=True,
        )

    assert requests == []
    assert marker not in str(caught.value)
    assert marker not in "".join(traceback.format_exception(caught.value))
    integration_logs = "\n".join(
        logging.Formatter().format(record)
        for record in caplog.records
        if record.name.startswith("custom_components.codex_assist")
    )
    assert marker not in integration_logs
    assert expected in integration_logs
    if failure == "unreadable":
        assert open_attempts == [path]
    stored_images = await hass.async_add_executor_job(
        lambda: list((tmp_path / "ai_task" / "image").glob("*"))
    )
    assert stored_images == []


async def test_real_chat_log_discards_unreadable_old_attachment(hass, tmp_path):
    old = UserContent(
        content="Discarded turn",
        attachments=[Attachment(
            media_content_id="synthetic-old-image",
            mime_type="image/png",
            path=tmp_path / "missing-old-image.png",
        )],
    )
    log = ChatLog(hass=hass, conversation_id="synthetic-history", content=[
        old, *[UserContent(content=f"Retained {i}") for i in range(24)]
    ])

    assert await _codex_input_from_chat_log(hass, log) == [
        {"role": "user", "content": f"Retained {i}"} for i in range(24)
    ]
    assert log.content[0] is old
    assert len(log.content) == 25


@pytest.mark.skipif(not hasattr(ai_task.AITaskEntityFeature, "EVALUATE"), reason="HA < 2026.11")
async def test_experimental_decisions_native_action(
    hass: HomeAssistant, task_entry: MockConfigEntry, backend
) -> None:
    """Opt-in permits the native evaluation action using a strict, tool-free response."""
    await update_settings(
        hass, task_entry, "ai_task_data", experimental_evaluation=True, web_search=True
    )
    requests, events = backend
    _reply(events, '{"red":0.75,"color":[0.75,0.25],"score":[0.25,0.25,0.5]}')
    events.append({"type": "response.completed", "response": {"status": "completed"}})
    questions = {
        "red": {"type": "noul", "instructions": "Red?"},
        "color": {
            "type": "choice",
            "instructions": "Which color?",
            "criteria": {"red": "Red", "blue": "Blue"},
        },
        "score": {
            "type": "score",
            "instructions": "Score?",
            "criteria": ["zero", "one", "two"],
        },
    }
    result = await hass.services.async_call(
        "ai_task",
        "evaluate",
        {"task_name": "Synthetic", "entity_id": ENTITY_ID, "questions": questions, "state": "Test"},
        blocking=True,
        return_response=True,
    )
    assert result["answers"]["red"]["noul"] == 0.75
    assert result["answers"]["color"]["choice"] == "red"
    assert result["answers"]["color"]["probabilities"] == {"red": 0.75, "blue": 0.25}
    assert result["answers"]["score"]["score"] == 1.25
    assert len(requests) == 1
    assert requests[0]["text"]["format"]["strict"] is True
    assert not requests[0].get("tools")


@pytest.mark.skipif(not hasattr(ai_task.AITaskEntityFeature, "EVALUATE"), reason="HA < 2026.11")
async def test_experimental_decisions_reject_invalid_distribution(
    hass: HomeAssistant, task_entry: MockConfigEntry, backend
) -> None:
    await update_settings(hass, task_entry, "ai_task_data", experimental_evaluation=True)
    requests, events = backend
    _reply(events, '{"color":[0.8,0.8]}')
    events.append({"type": "response.completed", "response": {"status": "completed"}})
    with pytest.raises(HomeAssistantError, match="Invalid experimental"):
        await ai_task.async_evaluate(
            hass,
            task_name="Synthetic",
            entity_id=ENTITY_ID,
            state="Test",
            questions={
                "color": {
                    "type": "choice",
                    "instructions": "Which?",
                    "criteria": {"red": "Red", "blue": "Blue"},
                },
            },
        )
    assert len(requests) == 1


@pytest.mark.skipif(not hasattr(ai_task.AITaskEntityFeature, "EVALUATE"), reason="HA < 2026.11")
async def test_experimental_decisions_disabled_by_default(
    hass: HomeAssistant, task_entry: MockConfigEntry, backend
) -> None:
    requests, _events = backend
    with pytest.raises(HomeAssistantError):
        await ai_task.async_evaluate(
            hass,
            task_name="Synthetic",
            entity_id=ENTITY_ID,
            state="Test",
            questions={"red": {"type": "noul", "instructions": "Red?"}},
        )
    assert requests == []


@pytest.mark.skipif(not hasattr(ai_task.AITaskEntityFeature, "EVALUATE"), reason="HA < 2026.11")
async def test_experimental_decisions_carries_native_attachment(
    hass: HomeAssistant, task_entry: MockConfigEntry, tmp_path: Path, backend
) -> None:
    await update_settings(hass, task_entry, "ai_task_data", experimental_evaluation=True)
    await hass.async_add_executor_job((tmp_path / "synthetic.png").write_bytes, PNG_BYTES)
    requests, events = backend
    _reply(events, '{"image":0.9}')
    events.append({"type": "response.completed", "response": {"status": "completed"}})
    result = await ai_task.async_evaluate(
        hass,
        task_name="Synthetic image",
        entity_id=ENTITY_ID,
        questions={"image": {"type": "noul", "instructions": "Image present?"}},
        attachments=[
            {
                "media_content_id": "media-source://media_source/local/synthetic.png",
                "media_content_type": "image/png",
            }
        ],
    )
    assert result.answers["image"].noul == 0.9
    content = requests[0]["input"][0]["content"]
    assert content[1]["type"] == "input_image"
    assert base64.b64decode(content[1]["image_url"].split(",", 1)[1]) == PNG_BYTES
    assert not requests[0].get("tools")


@pytest.mark.skipif(not hasattr(ai_task.AITaskEntityFeature, "EVALUATE"), reason="HA < 2026.11")
async def test_decisions_preference_respects_opt_out(
    hass: HomeAssistant, task_entry: MockConfigEntry, backend
) -> None:
    """A saved Decisions preference must stop working when the user opts out."""
    await update_settings(hass, task_entry, "ai_task_data", experimental_evaluation=True)
    hass.data[ai_task.DATA_PREFERENCES].async_set_preferences(evaluate_entity_id=ENTITY_ID)
    requests, events = backend
    _reply(events, '{"red":0.75}')
    events.append({"type": "response.completed", "response": {"status": "completed"}})
    task = {
        "task_name": "Synthetic",
        "questions": {"red": {"type": "noul", "instructions": "Red?"}},
        "state": "Red",
    }

    result = await hass.services.async_call(
        "ai_task", "evaluate", task, blocking=True, return_response=True
    )
    assert result["answers"]["red"]["noul"] == 0.75

    await update_settings(hass, task_entry, "ai_task_data", experimental_evaluation=False)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "ai_task", "evaluate", task, blocking=True, return_response=True
        )
    assert len(requests) == 1
