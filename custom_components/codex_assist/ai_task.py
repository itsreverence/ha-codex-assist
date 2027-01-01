from __future__ import annotations

import copy
import logging
import re
from typing import TYPE_CHECKING, Any

import httpx
import voluptuous as vol
from homeassistant.components import ai_task, conversation
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.util import slugify
from homeassistant.util.json import json_loads

from .codex_auth import (
    CodexAuthClient,
    CodexAuthTemporaryError,
    CodexReauthRequiredError,
    CodexTokenSet,
)
from .codex_client import (
    CodexAuthenticationError,
    CodexClient,
    CodexImageResult,
    CodexModelUnavailableError,
    CodexRateLimitError,
    codex_session_id,
)
from .codex_image import DEFAULT_IMAGE_MODEL, DEFAULT_IMAGE_SIZE, image_size_dimensions
from .codex_models import DEFAULT_CHAT_MODEL
from .codex_runtime import runtime_token_coordinator
from .config_flow import (
    CONF_EXPERIMENTAL_EVALUATION,
    CONF_IMAGE_MODEL,
    CONF_IMAGE_SIZE,
    CONF_MODEL,
    CONF_WEB_SEARCH,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_REASONING_SUMMARY,
    DEFAULT_TEXT_VERBOSITY,
    DEFAULT_WEB_SEARCH,
    SUBENTRY_AI_TASK,
)
from .conversation import (
    MAX_TOOL_ITERATIONS,
    _codex_input_from_chat_log,
    _codex_tools_from_chat_log,
    _instructions_from_chat_log,
    _refresh_runtime_tokens,
    _run_tool_rounds,
    _stream_codex_turn_into_chat_log,
)
from .decision_adapter import decision_format, decision_prompt, parse_decisions
from .entity import CodexAssistSubentryEntity
from .error_formatting import request_failure_text
from .schema_compat import to_openapi

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry, ConfigSubentry
    from homeassistant.core import HomeAssistant

LOGGER = logging.getLogger(__name__)

AI_TASK_INSTRUCTIONS = "You are a concise Home Assistant AI Task agent."

_MODEL_UNAVAILABLE_MESSAGE = (
    "The selected model is unavailable. Open Codex Assist settings for the AI Task "
    "entity and choose a different Chat model under Everyday settings."
)
_RATE_LIMIT_MESSAGE = (
    "Codex Assist has hit your ChatGPT/Codex usage limit or is being rate limited. "
    "Wait a while and try again, or check your plan's usage limits."
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    for subentry in entry.subentries.values():
        if subentry.subentry_type == SUBENTRY_AI_TASK:
            async_add_entities(
                [CodexAssistAITaskEntity(entry, subentry)],
                config_subentry_id=subentry.subentry_id,
            )


class CodexAssistAITaskEntity(ai_task.AITaskEntity, CodexAssistSubentryEntity):
    """AI Task entity for Codex Assist.

    Home Assistant AI Task explicitly supports attachment inputs through the
    SUPPORT_ATTACHMENTS feature flag. Normal Assist conversation surfaces may
    carry chat-log attachments internally, but they do not expose an equivalent
    conversation feature flag or process-service attachment schema.
    """

    _attr_supported_features = (
        ai_task.AITaskEntityFeature.GENERATE_DATA
        | ai_task.AITaskEntityFeature.GENERATE_IMAGE
        | ai_task.AITaskEntityFeature.SUPPORT_ATTACHMENTS
    )

    def __init__(self, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        super().__init__(entry, subentry)
        evaluate = getattr(ai_task.AITaskEntityFeature, "EVALUATE", None)
        if evaluate is not None and subentry.data.get(CONF_EXPERIMENTAL_EVALUATION, False):
            self._attr_supported_features |= evaluate

    async def _async_evaluate(
        self, task: ai_task.EvaluationTask
    ) -> ai_task.EvaluationTaskResult:
        """Evaluate using experimental model-estimated distributions."""
        if not self.subentry.data.get(CONF_EXPERIMENTAL_EVALUATION, False):
            raise HomeAssistantError("Experimental Codex evaluation is disabled")
        from homeassistant.helpers.chat_session import async_get_chat_session

        gen_task = ai_task.GenDataTask(
            name=task.name,
            instructions=decision_prompt(task.state, task.questions),
            attachments=task.attachments,
        )
        with async_get_chat_session(self.hass, context=self._context) as session:
            async with self._async_get_ai_task_chat_log(
                session, gen_task, self._context
            ) as chat_log:
                text = await self._async_generate_text(
                    chat_log, text_format=decision_format(task.questions), web_search=False
                )
        try:
            answers = parse_decisions(text, task.questions)
        except (ValueError, TypeError, OverflowError) as err:
            raise HomeAssistantError("Invalid experimental Codex evaluation response") from err

        native = {}
        for key, answer in answers.items():
            kind = answer.pop("type")
            if kind == "noul":
                native[key] = ai_task.NoulAnswer(**answer)
            elif kind == "choice":
                native[key] = ai_task.ChoiceAnswer(**answer)
            else:
                native[key] = ai_task.ScoreAnswer(**answer)
        return ai_task.EvaluationTaskResult(answers=native)

    async def _async_generate_data(
        self,
        task: ai_task.GenDataTask,
        chat_log: conversation.ChatLog,
    ) -> ai_task.GenDataTaskResult:
        """Generate data from instructions and optional HA-native attachments."""
        text = await self._async_generate_text(
            chat_log,
            task=task,
            web_search=bool(self.subentry.data.get(CONF_WEB_SEARCH, DEFAULT_WEB_SEARCH)),
        )
        return ai_task.GenDataTaskResult(
            conversation_id=chat_log.conversation_id,
            data=_structured_data_from_text(text, task.structure),
        )

    async def _async_generate_text(
        self,
        chat_log: conversation.ChatLog,
        *,
        task: ai_task.GenDataTask | None = None,
        text_format: dict[str, Any] | None = None,
        web_search: bool,
    ) -> str:
        """Reuse the normal auth, usage tracking, and structured response path."""
        settings = self.subentry.data
        model = settings.get(CONF_MODEL, DEFAULT_CHAT_MODEL)
        reasoning_effort = settings.get("reasoning_effort", DEFAULT_REASONING_EFFORT)
        reasoning_summary = settings.get("reasoning_summary", DEFAULT_REASONING_SUMMARY)
        text_verbosity = settings.get("text_verbosity", DEFAULT_TEXT_VERBOSITY)

        http_client = get_async_client(self.hass)
        auth_client = CodexAuthClient(http_client=http_client)
        try:
            tokens = await runtime_token_coordinator(self.entry).resolve(
                lambda: self.entry.data,
                auth_client=auth_client,
                async_update_entry_data=lambda data: self.hass.config_entries.async_update_entry(
                    self.entry,
                    data=data,
                ),
            )
        except CodexReauthRequiredError as err:
            LOGGER.warning("Codex Assist AI Task authentication failed: %s", err)
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                "Codex Assist needs you to sign in again. Open Home Assistant "
                "repairs or the integration page to reauthenticate."
            ) from err
        except (CodexAuthTemporaryError, RuntimeError) as err:
            LOGGER.exception("Codex Assist AI Task authentication failed")
            raise HomeAssistantError(
                request_failure_text("Codex Assist AI Task failed", err)
            ) from err

        usage = runtime_token_coordinator(self.entry).usage_tracker
        codex = CodexClient(
            http_client=http_client,
            access_token=tokens.access_token,
            session_id=codex_session_id(self.subentry.subentry_id),
            on_usage=usage.record_turn_usage,
            on_rate_limits=(
                usage.passive_quota_recorder()
                if tokens.access_token == self.entry.data.get("access_token")
                else None
            ),
        )
        try:
            if task is not None:
                text_format = _structured_output_format(task, chat_log)
            await _run_codex_ai_task_chat_log(
                hass=self.hass,
                entry=self.entry,
                auth_client=auth_client,
                tokens=tokens,
                codex=codex,
                chat_log=chat_log,
                entity_id=self.entity_id or "",
                model=model,
                prompt=AI_TASK_INSTRUCTIONS,
                reasoning_effort=reasoning_effort,
                reasoning_summary=reasoning_summary,
                text_verbosity=text_verbosity,
                text_format=text_format,
                web_search=web_search,
            )
        except CodexModelUnavailableError as err:
            raise HomeAssistantError(_MODEL_UNAVAILABLE_MESSAGE) from err
        except CodexRateLimitError as err:
            LOGGER.warning("Codex Assist AI Task hit usage or rate limit: %s", err)
            raise HomeAssistantError(_RATE_LIMIT_MESSAGE) from err
        except (httpx.HTTPError, RuntimeError) as err:
            if isinstance(err, CodexReauthRequiredError):
                LOGGER.warning("Codex Assist AI Task needs reauth after auth retry: %s", err)
                self.entry.async_start_reauth(self.hass)
                raise HomeAssistantError(
                    "Codex Assist needs you to sign in again. Open Home Assistant "
                    "repairs or the integration page to reauthenticate."
                ) from err
            LOGGER.exception("Codex Assist AI Task model request failed")
            raise HomeAssistantError(
                request_failure_text("Codex Assist AI Task failed", err)
            ) from err
        except (ValueError, TypeError) as err:
            LOGGER.exception("Codex Assist AI Task response handling failed")
            raise HomeAssistantError(
                f"Codex Assist AI Task response handling failed: {err}"
            ) from err

        if not isinstance(chat_log.content[-1], conversation.AssistantContent):
            raise HomeAssistantError("Codex Assist AI Task did not produce a response")

        return chat_log.content[-1].content or ""

    async def _async_generate_image(
        self,
        task: ai_task.GenImageTask,
        chat_log: conversation.ChatLog,
    ) -> ai_task.GenImageTaskResult:
        """Generate an image from instructions and optional HA-native attachments."""
        settings = self.subentry.data
        chat_model = settings.get(CONF_MODEL, DEFAULT_CHAT_MODEL)
        image_model = settings.get(CONF_IMAGE_MODEL, DEFAULT_IMAGE_MODEL)
        image_size = settings.get(CONF_IMAGE_SIZE, DEFAULT_IMAGE_SIZE)

        http_client = get_async_client(self.hass)
        auth_client = CodexAuthClient(http_client=http_client)
        try:
            tokens = await runtime_token_coordinator(self.entry).resolve(
                lambda: self.entry.data,
                auth_client=auth_client,
                async_update_entry_data=lambda data: self.hass.config_entries.async_update_entry(
                    self.entry,
                    data=data,
                ),
            )
        except CodexReauthRequiredError as err:
            LOGGER.warning("Codex Assist AI Task authentication failed: %s", err)
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                "Codex Assist needs you to sign in again. Open Home Assistant "
                "repairs or the integration page to reauthenticate."
            ) from err
        except (CodexAuthTemporaryError, RuntimeError) as err:
            LOGGER.exception("Codex Assist AI Task authentication failed")
            raise HomeAssistantError(
                request_failure_text("Codex Assist image generation failed", err)
            ) from err

        usage = runtime_token_coordinator(self.entry).usage_tracker
        codex = CodexClient(
            http_client=http_client,
            access_token=tokens.access_token,
            session_id=codex_session_id(self.subentry.subentry_id),
            on_usage=usage.record_turn_usage,
            on_rate_limits=(
                usage.passive_quota_recorder()
                if tokens.access_token == self.entry.data.get("access_token")
                else None
            ),
        )
        try:
            result = await _generate_codex_ai_task_image(
                hass=self.hass,
                entry=self.entry,
                auth_client=auth_client,
                tokens=tokens,
                codex=codex,
                chat_log=chat_log,
                task=task,
                chat_model=chat_model,
                image_model=image_model,
                image_size=image_size,
            )
        except CodexModelUnavailableError as err:
            if err.rejected_model != chat_model:
                raise HomeAssistantError(
                    "A model required for image generation is unavailable."
                ) from err
            raise HomeAssistantError(_MODEL_UNAVAILABLE_MESSAGE) from err
        except CodexRateLimitError as err:
            LOGGER.warning(
                "Codex Assist AI Task image generation hit usage or rate limit: %s",
                err,
            )
            raise HomeAssistantError(_RATE_LIMIT_MESSAGE) from err
        except (httpx.HTTPError, RuntimeError) as err:
            if isinstance(err, CodexReauthRequiredError):
                LOGGER.warning(
                    "Codex Assist AI Task image generation needs reauth after auth retry: %s",
                    err,
                )
                self.entry.async_start_reauth(self.hass)
                raise HomeAssistantError(
                    "Codex Assist needs you to sign in again. Open Home Assistant "
                    "repairs or the integration page to reauthenticate."
                ) from err
            LOGGER.exception("Codex Assist AI Task image request failed")
            raise HomeAssistantError(
                request_failure_text("Codex Assist image generation failed", err)
            ) from err
        except (ValueError, TypeError) as err:
            LOGGER.exception("Codex Assist AI Task image response handling failed")
            raise HomeAssistantError(f"Codex Assist image response handling failed: {err}") from err

        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(
                agent_id=self.entity_id,
                content=result.revised_prompt or "",
            )
        )

        width, height = image_size_dimensions(image_size)
        return ai_task.GenImageTaskResult(
            image_data=result.image_data,
            conversation_id=chat_log.conversation_id,
            mime_type=result.mime_type,
            width=width,
            height=height,
            model=result.model,
            revised_prompt=result.revised_prompt,
        )


async def _run_codex_ai_task_chat_log(
    *,
    hass: HomeAssistant,
    entry: ConfigEntry,
    auth_client: CodexAuthClient,
    tokens: CodexTokenSet,
    codex: CodexClient,
    chat_log: conversation.ChatLog,
    entity_id: str,
    model: str,
    prompt: str,
    reasoning_effort: str,
    reasoning_summary: str,
    text_verbosity: str,
    text_format: dict[str, Any] | None = None,
    web_search: bool = False,
) -> None:
    """Run Codex over an AI Task chat log with one auth refresh retry."""
    async def run_tool_round(_round_number: int, allow_tools: bool) -> bool:
        nonlocal codex, tokens
        try:
            await _stream_codex_turn_into_chat_log(
                chat_log=chat_log,
                codex=codex,
                entity_id=entity_id,
                model=model,
                instructions=_instructions_from_chat_log(chat_log, prompt),
                input_items=await _codex_input_from_chat_log(hass, chat_log),
                tools=(
                    _codex_tools_from_chat_log(
                        chat_log,
                        enable_web_search=_web_search_enabled(web_search, text_format=text_format),
                    )
                    if allow_tools
                    else []
                ),
                reasoning_effort=reasoning_effort,
                reasoning_summary=reasoning_summary,
                text_verbosity=text_verbosity,
                text_format=text_format,
                allow_tools=allow_tools,
            )
        except CodexAuthenticationError as err:
            if not err.retry_allowed:
                raise
            LOGGER.warning(
                "Codex Assist AI Task access token was rejected; refreshing and retrying once: %s",
                err,
            )
            try:
                tokens = await _refresh_runtime_tokens(hass, entry, auth_client, tokens)
            except CodexReauthRequiredError:
                raise
            codex = codex.with_access_token(tokens.access_token)
            try:
                await _stream_codex_turn_into_chat_log(
                    chat_log=chat_log,
                    codex=codex,
                    entity_id=entity_id,
                    model=model,
                    instructions=_instructions_from_chat_log(chat_log, prompt),
                    input_items=await _codex_input_from_chat_log(hass, chat_log),
                    tools=(
                        _codex_tools_from_chat_log(
                            chat_log,
                            enable_web_search=_web_search_enabled(
                                web_search, text_format=text_format
                            ),
                        )
                        if allow_tools
                        else []
                    ),
                    reasoning_effort=reasoning_effort,
                    reasoning_summary=reasoning_summary,
                    text_verbosity=text_verbosity,
                    text_format=text_format,
                    allow_tools=allow_tools,
                )
            except CodexAuthenticationError as retry_err:
                raise CodexReauthRequiredError(
                    "Codex access token was rejected after refresh"
                ) from retry_err
        return bool(chat_log.unresponded_tool_results)

    await _run_tool_rounds(
        max_tool_rounds=MAX_TOOL_ITERATIONS,
        run_iteration=run_tool_round,
    )


async def _generate_codex_ai_task_image(
    *,
    hass: HomeAssistant,
    entry: ConfigEntry,
    auth_client: CodexAuthClient,
    tokens: CodexTokenSet,
    codex: CodexClient,
    chat_log: conversation.ChatLog,
    task: ai_task.GenImageTask,
    chat_model: str,
    image_model: str,
    image_size: str,
) -> CodexImageResult:
    """Run Codex image generation with one auth refresh retry."""
    try:
        return await codex.generate_image(
            prompt=task.instructions,
            input_items=await _codex_input_from_chat_log(hass, chat_log),
            chat_model=chat_model,
            image_model=image_model,
            size=image_size,
        )
    except CodexAuthenticationError as err:
        LOGGER.warning(
            "Codex Assist AI Task image access token was rejected; "
            "refreshing and retrying once: %s",
            err,
        )
        tokens = await _refresh_runtime_tokens(hass, entry, auth_client, tokens)
        codex = codex.with_access_token(tokens.access_token)
        try:
            return await codex.generate_image(
                prompt=task.instructions,
                input_items=await _codex_input_from_chat_log(hass, chat_log),
                chat_model=chat_model,
                image_model=image_model,
                size=image_size,
            )
        except CodexAuthenticationError as retry_err:
            raise CodexReauthRequiredError(
                "Codex image access token was rejected after refresh"
            ) from retry_err


def _web_search_enabled(
    configured: bool,
    *,
    text_format: dict[str, Any] | None,
) -> bool:
    """Enable search only when citations cannot corrupt structured output."""
    return configured and text_format is None


def _structured_output_format(
    task: ai_task.GenDataTask,
    chat_log: conversation.ChatLog,
) -> dict[str, Any] | None:
    """Convert the Home Assistant AI Task structure to a Responses text format."""
    if not task.structure:
        return None
    custom_serializer = (
        chat_log.llm_api.custom_serializer
        if chat_log.llm_api is not None
        else llm.selector_serializer
    )
    schema = copy.deepcopy(to_openapi(task.structure, custom_serializer=custom_serializer))
    _apply_codex_strict_schema(schema)
    return {
        "type": "json_schema",
        "name": _structured_output_name(task.name),
        "strict": True,
        "schema": schema,
    }


def _apply_codex_strict_schema(schema: Any) -> None:
    """Make a converted schema strict without erasing optional-field semantics."""
    if isinstance(schema, list):
        for item in schema:
            _apply_codex_strict_schema(item)
        return
    if not isinstance(schema, dict):
        return

    if schema.pop("nullable", False):
        _make_schema_nullable(schema)

    properties = schema.get("properties")
    if isinstance(properties, dict):
        required = set(schema.get("required", []))
        for name, property_schema in properties.items():
            _apply_codex_strict_schema(property_schema)
            if name not in required:
                _make_schema_nullable(property_schema)
        schema["required"] = list(properties)
        schema["additionalProperties"] = False

    for key, value in schema.items():
        if key != "properties":
            _apply_codex_strict_schema(value)

    schema_type = schema.get("type")
    if schema_type == "object" or (
        isinstance(schema_type, list) and "object" in schema_type
    ):
        schema["additionalProperties"] = False


def _make_schema_nullable(schema: Any) -> None:
    """Represent an optional property as required-but-nullable for strict mode."""
    if not isinstance(schema, dict):
        return

    enum = schema.get("enum")
    if isinstance(enum, list) and None not in enum:
        enum.append(None)

    schema_type = schema.get("type")
    if isinstance(schema_type, str) and schema_type != "null":
        schema["type"] = [schema_type, "null"]
    elif isinstance(schema_type, list) and "null" not in schema_type:
        schema_type.append("null")
    elif schema_type is None and not isinstance(enum, list):
        non_null_schema = dict(schema)
        schema.clear()
        schema["anyOf"] = [non_null_schema, {"type": "null"}]


def _structured_output_name(name: str) -> str:
    """Return a nonempty Responses-compatible format name."""
    normalized = re.sub(r"[^A-Za-z0-9_-]", "_", slugify(name)).strip("_")
    return normalized[:64] or "structured_output"


def _structured_data_from_text(text: str, structure: Any | None) -> Any:
    """Return plain text or validated structured data for AI Task requests."""
    if not structure:
        return text
    try:
        data = json_loads(text)
    except ValueError as err:
        LOGGER.error(
            "Failed to parse Codex Assist AI Task JSON response (%s chars)",
            len(text),
        )
        raise HomeAssistantError("Codex Assist AI Task returned invalid JSON") from err
    try:
        return structure(_remove_optional_null_values(data, structure))
    except vol.Invalid as err:
        raise HomeAssistantError(
            "Codex Assist AI Task response did not match the requested structure"
        ) from err


def _remove_optional_null_values(data: Any, structure: Any) -> Any:
    """Restore omitted optional fields after strict mode represents them as null."""
    schema = structure.schema if isinstance(structure, vol.Schema) else structure
    if isinstance(schema, vol.Any):
        for validator in schema.validators:
            normalized = _remove_optional_null_values(data, validator)
            try:
                vol.Schema(validator)(normalized)
            except vol.Invalid:
                continue
            return normalized
        return data
    if isinstance(schema, vol.All):
        normalized = data
        for validator in schema.validators:
            normalized = _remove_optional_null_values(normalized, validator)
        return normalized
    if isinstance(data, list):
        if isinstance(schema, list) and len(schema) == 1:
            return [_remove_optional_null_values(item, schema[0]) for item in data]
        return data
    if not isinstance(data, dict) or not isinstance(schema, dict):
        return data

    normalized = dict(data)
    for key, value_schema in schema.items():
        key_name = getattr(key, "schema", key)
        if isinstance(key_name, vol.Any):
            for candidate_key in key_name.validators:
                try:
                    present = candidate_key in normalized
                except TypeError:
                    continue
                if not present:
                    continue
                if normalized[candidate_key] is None:
                    del normalized[candidate_key]
                else:
                    normalized[candidate_key] = _remove_optional_null_values(
                        normalized[candidate_key], value_schema
                    )
            continue
        if key_name not in normalized:
            continue
        if (
            isinstance(key, vol.Optional)
            and not isinstance(key, vol.Required)
            and normalized[key_name] is None
        ):
            del normalized[key_name]
        else:
            normalized[key_name] = _remove_optional_null_values(
                normalized[key_name], value_schema
            )
    return normalized
