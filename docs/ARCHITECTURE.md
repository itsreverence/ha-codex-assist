# Architecture

Codex Assist is a Home Assistant custom integration backed by Codex / ChatGPT access. It registers a native Assist conversation agent and a native AI Task provider.

```mermaid
flowchart LR
    Assist[Home Assistant Assist] --> Conversation[Codex Assist conversation agents]
    AITask[Home Assistant AI Task] --> Provider[Codex Assist AI Task provider]

    Conversation --> Runtime[Runtime and token coordinator]
    Provider --> Runtime
    Runtime --> Codex[Codex-compatible backend]

    Conversation --> Bridge[Home Assistant LLM APIs chosen per agent, Assist by default]
    Bridge --> Exposed[Entities exposed to Assist]

    Codex --> Reply[Streamed conversation reply]
    Codex --> Search[Optional web search on the Codex search endpoint]
    Search --> Codex
    Codex --> TaskResult[Text, structured data, or generated image]
    Codex --> Usage[Diagnostic usage sensors]

    Reply --> Assist
    TaskResult --> AITask
```

## Main components

- **Config flow** handles Codex-style device-code sign-in. The config entry stores only the OAuth tokens. Reauthentication and reconfiguration replace those tokens and leave agent settings untouched.
- **Config subentries** hold agent settings. Each `conversation` subentry is one Assist conversation agent with its own name, model, prompt, reasoning effort, response length, and web-search toggle. An `ai_task_data` subentry holds the AI Task model, web-search, reasoning, and image-generation settings. `SUBENTRY_SETTING_KEYS` in `config_flow.py` defines which keys each type owns, and the setup flow, subentry flows, and migration all filter through it. Each subentry gets its own service device named after the subentry, and its entity's unique ID is the subentry ID.
- **Subentry reloads** come from an update listener that compares subentry types, titles, and data with a snapshot taken at setup. Adding, editing, or removing an agent reloads the entry. Token rotation also writes the config entry, so changes to entry data alone never reload it.
- **Version 1 migration** moves settings from entry data and options into one `conversation` subentry and one `ai_task_data` subentry, re-points the existing conversation and AI Task registry entries to them without changing their entity IDs, and leaves only the tokens in entry data.
- **Model discovery** uses only visible model IDs returned for the signed-in account. An entry-scoped, in-memory cache survives temporary failures; a small, explicitly unverified fallback list is used only before a successful result.
- **Conversation agents** register one conversation entity per `conversation` subentry, such as `conversation.codex_assist`, for Home Assistant Assist pipelines. Each agent reads its subentry settings at request time.
- **AI Task entity** registers a native provider per `ai_task_data` subentry for text, structured data, supported image attachments, and image generation. It uses fixed AI Task instructions, not a conversation agent's prompt.
- **Runtime token coordinator** serializes refresh-token rotation per config entry. Concurrent Conversation and AI Task requests reuse the winning refresh instead of invalidating one another. The coordinator outlives entry reloads, so a request that is still refreshing keeps the lock that later requests wait on. Its in-memory model list, usage tracker, and retry backoff also survive a reload. Reauthentication and reconfiguration still clear the model list and the account quota.
- **Usage sensors** are diagnostic sensors on one service device for the sign-in. They show the account's quota windows, bonus resets, and extra credits, and this instance's token, cache, and request totals. See [Usage sensors](#usage-sensors).
- **Codex client** sends requests to the Codex-compatible service interface and normalizes its response stream. Text/tool and image streams share a completion reader. Success requires `response.completed`; EOF or `[DONE]` alone is not success. The reader stops at completion without waiting for the connection to close and preserves explicit backend error classifications. Text can stream before completion, but tool calls are held until completion so a truncated response cannot dispatch native actions. Each tool call comes from its completed `function_call` item in `response.output_item.done`, as in Codex CLI. Argument deltas and `response.function_call_arguments.done` are ignored. A completed call without a call ID, a name, or arguments that parse to a JSON object, or one that repeats an earlier call ID, fails the turn instead of running. An interrupted image stream fails even if it supplied a preview. Existing preview-image acceptance after completion is unchanged.
- **Native transcript state** retains completed provider output items for stateless replay. The state is deep-copy isolated and remains opaque to normal Home Assistant logs, listeners, and conversation traces, which receive only redacted metadata.
- **Hosted web search** is an explicit option. To avoid reported failures of the built-in search tool on the Codex backend, the client offers a `web_search` function and sends its calls to `alpha/search`, an undocumented endpoint also used by Codex CLI. This is a restricted query/direct-URL adapter, not an implementation of the CLI's complete search protocol. Each `stream_turn` invocation allows at most four search calls across four rounds, then removes the search tool for synthesis; a batch exceeding the remaining call budget or a search call after removal fails explicitly. A Home Assistant tool handoff ends that invocation. Search-only rounds stay inside the client: their text and annotations are withheld from visible output, while their complete ordinary function-call/output history, messages, and reasoning items are retained privately in `CodexNativeState`. That evidence is replayed after an HA tool handoff and on later user turns even when the final answer omits searched facts or URLs. In mixed search and HA rounds, HA tools take priority: search calls are not executed but receive explicit skipped outputs, preserving call/output closure and the round's reasoning. Consequently, search-enabled answer text waits for response completion while search remains available. Results use the Home Assistant country setting. Search text, including URLs, remains available to the model. Completed provider items retain their raw annotations for private replay. The integration does not extract citations or attach a separate Sources card. Native search-reference continuation and full-page extraction are not promised.
- **Home Assistant tool bridge** maps model-requested tool calls into the Home Assistant LLM APIs the agent was given in its `llm_hass_api` setting. An agent without that setting gets `["assist"]`, and an empty list gives no tools. Home Assistant merges several APIs into one, refuses admin-only APIs without an admin user, and executes every call. The integration never calls services directly. It leaves out any tool whose name the Responses API would reject (anything outside `[A-Za-z0-9_-]{1,64}`), and, while hosted web search is on, a tool named `web_search`, so an API cannot shadow the hosted search tool. AI Task entities offer no Home Assistant tools.

## Assist conversation flow

1. Home Assistant sends a voice or chat request through an Assist pipeline using one of the Codex Assist conversation entities.
2. Codex Assist refreshes its stored Codex or ChatGPT token if needed.
3. Codex Assist sends the conversation to the Codex-compatible backend.
4. If Codex requests a Home Assistant tool call, Codex Assist waits for that backend response to complete, then maps the request into the agent's Home Assistant LLM APIs.
5. Home Assistant validates and executes the tool call. With the default Assist API, its normal exposed-entity controls apply.
6. When search is enabled, the integration asks the model to keep raw URLs, markdown links, and source blocks out of speech and use human-readable source names only, without guaranteeing compliance. Conversation responses have no separate Sources card. Custom API consumers no longer receive Sources metadata in `response.card`. The previously inspected stock Assist browser did not render it.
7. Codex Assist returns the final response to Home Assistant.

`_instructions_for_turn` appends conversation-only clarification guidance after
Home Assistant assembles the configured prompt, Assist LLM API context, template
values, and extra system prompt. Optional search speech guidance is included
alongside it. The model is asked to resolve ambiguous actions or targets before execution and to place one
concise, direct clarification question last, with language-appropriate question
punctuation and nothing after it. Ordinary answers, completed actions, and
cancellation should not acquire unnecessary closing questions.

This composition leaves agent prompts and chat-log system content unchanged.
Each request, including auth retries and native tool handoffs, appends the internal
guidance once. AI Task continues to use its existing instruction path. The guidance
is a model instruction, not an execution guard.

`conversation.async_get_result_from_chat_log` still supplies the result and
continuation flag. In the tested HA versions, the final assistant message triggers
continuation when its stripped text ends in `?`, ASCII `;` (U+003B), or fullwidth `？`.
Other punctuation, including Arabic `؟`, does not match. The integration preserves
the model's text and language, conversation ID, and history. It does not override
continuation flags, microphone settings, timeouts, or cancellation behavior.
Scripted contract tests establish this routing, not live model compliance or
physical satellite listening.

For stateless multi-turn requests, Codex Assist keeps completed provider output items in Home Assistant's in-memory chat log and replays them before later user or function-output items. This can include encrypted reasoning state and assistant message phase. The integration does not decrypt that state. Native state is removed from normal delta listeners, uses redacted debug formatting, and serializes as an item count rather than provider content in conversation traces.

Conversation and AI Task retain the existing single auth-refresh retry only
while the current stream invocation has not delivered text or tool deltas to
its caller. Hidden search-round output and raw response items do not prevent
that retry.
An auth failure after delivered output keeps its authentication classification
but cannot trigger replay. Incomplete streams have no automatic retry, and
failed streams do not publish completed native transcript state. Text already
streamed to a listener cannot be retracted.

Each backend response has a private text ledger. Message IDs and output indices
identify the same record, and content indices distinguish its text parts.
Completed assistant message items can supply missing text or an exact missing
suffix. Recovery preserves whitespace, excludes explicit commentary, and fails
on conflicting identities, divergent text, or insertion before text already
delivered. Anonymous text can be reconciled only in a single-message,
single-part response. Repeated identified completions do not repeat speech.
The ledger retains transitions between delivered text parts, coalescing only
adjacent chunks of the same part. Once delivery leaves a message or content part,
that message or part cannot resume, even when output indices are absent. The
existing parts dictionary identifies prior delivery, so transition history is
bounded by distinct delivered parts. Known numeric ordering is checked on new
transitions and alias binding, even when completion supplies no missing suffix.
The ledger does not recover from `response.completed` snapshots. Recovered text
passes through the existing search-round buffer and still requires response
completion.

The shared Conversation and AI Task adapter rejects successful exhaustion with
neither nonblank text nor an allowed tool handoff, before publishing native
state. Neither successful nor failed conversation responses attach a Sources card.

Replay keeps whole user turns within a 24-item history budget when rebuilding
input from the Home Assistant chat log. Older turns are dropped as complete
groups, including their search and HA tool pairs. The current turn grows with
each search and tool round, so it is always kept whole and may exceed that
budget, up to 128 items when rebuilt from the chat log. Internal search rounds
within a single `stream_turn` invocation append search calls and results directly
before returning to the chat log. Beyond the 128-item chat-log ceiling, the owner
fails explicitly rather than dropping evidence, splitting tool pairs, or
stripping reasoning. Search retention does not implement the CLI's encrypted
search-output or ref-ID protocol.

### Conversation error boundary

The conversation owner maps caught exceptions to fixed speech locally. Only
`_start_reauth_result`, which starts reauthentication, selects "Codex Assist needs
attention in Home Assistant." Rate-limit exceptions select "Codex Assist cannot
process this request because of an account or usage limit." Other caught failures,
including authentication failures without reauthentication, select "Sorry, I
couldn't complete that." Attachment and history-limit validation failures also use
this generic response. More detailed speech based on typed validation errors is a
separate follow-up. The shared validators and AI Task error formatter are unchanged.

Conversation-owned failure logs contain a fixed stage, the exception class,
fixed retry and reauthentication decisions, and the innermost integration filename
and line number from the caught exception's traceback. External frames and exception
chains are not reported. The location is `unknown` if no integration frame exists.
The validation catch uses `request_preparation_or_tool_processing` because it also
covers input preparation. Logs omit exception messages, formatted tracebacks, source
text, locals, absolute paths, response bodies, and URLs. Existing catch boundaries,
cancellation propagation, refresh limits, and reauthentication actions are
unchanged. A failed final synthesis does not replay completed native actions.

Each conversation request appends short-error guidance after the configured
prompt and HA context, alongside optional search speech guidance. It asks the model
to omit unsolicited diagnostics, error codes, request IDs, HTTP details, stack
traces, and reporting instructions. Explicitly requested troubleshooting remains
allowed. This is prompt guidance, not an output filter. Model-generated text,
already streamed text, and HA-native errors converted into tool results can
still contain details. Framework-owned `ConverseError` results pass through
unchanged. This boundary does not promise secrecy across all HA logs or traces.

## AI Task flow

1. Home Assistant sends an AI Task request to the Codex Assist AI Task entity.
2. For data-generation tasks, Codex Assist translates the instructions and supported image attachments into Codex-compatible input items.
3. If Home Assistant supplies a structure, Codex Assist sends it as a native JSON Schema response format and validates the returned data against that structure. Hosted web search stays disabled for this path to preserve structured output.
4. For image-generation tasks, Codex Assist requests an image using the configured quality and size.
5. Codex Assist returns text, structured data, or generated image bytes through Home Assistant's native AI Task result types.

Normal Assist conversation surfaces may not expose an upload button even though Home Assistant chat-log objects can carry attachments internally. Use AI Task surfaces that advertise attachment support when testing native attachments.

The shared attachment reader returns `list[tuple[str, bytes]]` through HA's executor.
It ignores non-image MIME types and raises a fixed `ValueError` if an image has no
path, cannot be read, or exceeds 10 MiB. OS errors have suppressed exception chains
so owner logs do not expose filenames. The four-image count, 20 MiB aggregate limit,
bounded reads, and file-growth checks apply before conversion returns any images.
Both AI Task owners and the conversation owner report rejection before a model request.

User turns with blank instructions are omitted by the existing converter, including
their attachments. This change does not add support for image-only blank turns.

History conversion selects whole turns within the 24-item history budget (keeping
the current turn whole up to 128 items) before reading images. Discarded
attachments are never opened. Retained attachments follow the same rejection
rules, and complete native reasoning and tool groups stay together.

## Authentication failures

`CodexAuthClient` owns transport and response validation for all four auth POSTs.
HTTP transport errors, malformed JSON, non-object responses, and invalid required
credential fields become `CodexAuthTemporaryError`. Credentials must be nonempty
strings. Messages omit response bodies and credentials, and translated transport
and JSON exceptions suppress their raw traceback chains.

Polling HTTP 403 and 404 remain pending. Refresh HTTP 400, 401, and 403 require
reauthentication. A successful refresh can omit `refresh_token` or return null
or a blank string to retain the previous token. A non-string replacement value
fails before persistence.

The coordinator retains a still-valid access token after a temporary proactive
refresh failure. An expired or already rejected token cannot use that fallback.
Temporary failures preserve stored credentials and report discovery as unavailable,
with cached models retained. The auth boundary adds no automatic retries.

## Model discovery lifecycle

First setup completes device-code sign-in before model selection. Authenticated
discovery is refreshed when an agent's settings open and every six hours while the entry is
loaded, independently of Assist requests. The periodic callback is cancelled on
unload. Agent settings and periodic discovery resolve and refresh credentials through the
same token coordinator as conversation and AI Task. An HTTP 401 triggers at most
one coordinated refresh and retry.

Each entry caches only model IDs in memory. Results are immutable, concurrent
refreshes are coalesced, successful requests are debounced for 30 seconds, and
failed requests have a 60-second retry backoff. Reauthentication and reconfiguration
clear the cache and invalidate any in-flight result from the previous sign-in.
Successful empty lists remain empty; malformed responses, HTTP errors, and network
failures are distinguished from successful discovery. Cached results and fallback
suggestions are labeled in the form.

The first discovered model in the account’s priority order is preselected for new
setups. Existing models are never changed by discovery:
an absent saved model remains as an explicitly labeled saved choice. The runtime
does not switch models or replay device-control requests after a model rejection.
Image-generation model choices remain a separate curated set. See
[MODEL_DISCOVERY.md](MODEL_DISCOVERY.md) for user-facing behavior.

## Schema conversion compatibility

Assist tool parameters and structured AI Task output use the converter exposed
by Home Assistant's LLM helper. Home Assistant 2026.9 uses Probatio's
`to_openapi`; older supported versions use `convert` from voluptuous-openapi.
Home Assistant 2026.10 no longer exposes a converter on the helper, so Codex
Assist then falls back to `probatio.to_openapi`, which Home Assistant core calls
directly. The helper lookups come first, so an older release with Probatio also
installed still uses its own converter.
The converter must match the helper's serializer and unsupported-value sentinel,
even when both libraries are installed. Home Assistant supplies the matching
library; Codex Assist does not install a separate schema converter.

## Tool-result compatibility

Conversation and AI Task replay share the chat-log conversion path. On HA
2026.10 and newer, it reads `ToolResultContent.result.data`. Older supported
versions expose the same payload as `tool_result`. Codex receives the data
as JSON in `function_call_output`, not the Home Assistant wrapper. Both paths
use Home Assistant's serializer for values such as states and timestamps.

## Prompt caching and usage

Like Codex CLI, every Responses request carries a `session_id` header and a
matching `prompt_cache_key`. The value is a UUID derived from the agent's config
subentry ID, so each conversation agent and the AI Task entity has its own
session. It stays the same across that agent's conversations, auth retries,
reloads, and restarts, and it does not reveal the subentry ID. Agents differ in
prompt, model, or tools, so a shared session would mix prefixes that cannot reuse
each other's cache. Releases before subentries derived the value from the entry
ID, so the first request after upgrading starts with a cold cache. A live probe
found that the backend reused the cached prompt prefix (system prompt,
exposed-entity context, and tool definitions) only when the header was present. With it, about 97% of
a 6,300-token Assist prompt came from the cache, including on the first turn of
a new conversation and after a 10-minute gap. The backend's caching rules are
not a public contract and may change.

Each completed response logs its token usage at debug level for the
`custom_components.codex_assist.codex_client` logger: input, cached input,
output, and reasoning tokens. The log line contains counts only. The same
counts feed the token sensors.

## Usage sensors

`codex_usage.py` parses quota and token usage into frozen types at the backend
boundary and keeps them in the entry's `UsageTracker`, which lives on the
runtime token coordinator and survives reloads. The parsers read only the fields
they name. The usage endpoint also returns the account's email, user ID, and
account ID, and those are never read.

Quota has three sources:

- the `x-codex-*` headers of every Responses request, a rate-limited (HTTP 429)
  one included, parsed as Codex CLI's `rate_limits.rs` does;
- default-account `codex.rate_limits` stream events (model-specific named limit
  buckets are ignored);
- a poll of `GET /backend-api/wham/usage`, the only source of bonus resets and
  the `allowed` and `limit_reached` flags.

Windows are classified by duration so single-window weekly plans populate the
weekly sensors instead of the 5-hour sensors. Headers and events overlay the
fields they carry onto the last poll without erasing an existing reset time on a
partial window update. A poll replaces the whole snapshot. The entry checks
every 5 minutes whether a poll is due: 15 minutes after a success, 5 minutes
after a failure, and 15 minutes after HTTP 429 or a rejected sign-in. Setup does
not poll, so the first poll comes at the first check. Polls resolve and refresh
credentials through the token coordinator with one retry after a 401, like model
discovery, and never start reauthentication. Reauthentication and
reconfiguration clear the quota and its backoff, and in-flight polls and streams
from the previous sign-in are discarded by generation so the previous account's
quota never shows.

The token sensors add the `response.completed` usage of every Conversation and
AI Task response, including tool rounds, search rounds, and image generation.
They are `total_increasing` and continue from their last state after a restart.
Each counter adds its restored value once per tracker, so a reload does not
count it again. The cache hit rate is cached input tokens over input tokens
across those totals and persists both totals in its own restore state so it
survives restarts even if either counter entity is disabled. The totals belong
to this Home Assistant instance, not the account, and reauthentication keeps
them. The quota fields come from the same undocumented service interface as the
rest of the integration and may change.

## Security boundary

Codex or ChatGPT may suggest an action, but Home Assistant remains the execution boundary. Every tool call goes through a Home Assistant LLM API that the user chose for that agent. With the default Assist API, device control is limited to entities exposed to Assist. The admin-only Home Assistant API and MCP server APIs reach further, and choosing them is an explicit, per-agent decision.

Prompts, conversation context, supported AI Task attachments, and hosted-search requests leave the Home Assistant instance when the corresponding feature is used. See [../SECURITY.md](../SECURITY.md) for the full data and control boundaries.

## Intentional non-goals

Codex Assist should not:

- add a custom raw Home Assistant service-call bridge;
- bypass Home Assistant's Assist exposure model;
- require users to expose every entity in their Home Assistant instance;
- add a separate attachment-upload service;
- run a separate always-on local Codex server;
- store screenshots, device codes, access tokens, refresh tokens, cookies, or private Home Assistant URLs in the repository.

## Upstream compatibility

Codex Assist follows the authentication approach used by the official OpenAI Codex CLI. The downstream Codex service interface is not presented as a stable public API contract for third-party Home Assistant integrations. Compatibility may change with upstream Codex updates.
