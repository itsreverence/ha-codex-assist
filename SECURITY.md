# Security Policy

## Supported versions

Codex Assist is experimental pre-1.0 software. Security fixes are applied to the latest release only.

## Reporting a vulnerability

Please do not open a public issue containing credentials, tokens, cookies, Home Assistant secrets, private URLs, or private logs.

Use GitHub's private vulnerability reporting / security advisory flow if it is available for this repository. If private reporting is not available, contact the repository maintainer privately before sharing sensitive details.

Include:

- Home Assistant version
- Codex Assist version or commit
- a minimal description of the issue
- redacted logs or reproduction steps

Do not include raw access tokens, refresh tokens, device codes, cookies, full Home Assistant config entries, or screenshots containing private URLs.

## Security stance

By default Codex Assist uses Home Assistant's normal Assist LLM API and exposed-entity controls. It does not add a custom raw service-call bridge of its own. Each conversation agent can instead be given other LLM APIs that Home Assistant provides, such as the admin-only Home Assistant API or an MCP server's API. Those reach beyond the Assist exposure model, and Home Assistant enforces their own access rules, such as admin-only use.

The diagram below covers the device-control path. Hosted search and AI Task have separate data paths described after it.

![Codex Assist device-control safety model](assets/codex-assist-safety-model.png)

Codex or ChatGPT may request an action, but Codex Assist routes that request through the Home Assistant LLM APIs chosen for that agent. With the default Assist API, Home Assistant limits execution to the entities exposed to Assist.

Every Assist conversation request sends the user's message, the conversation history Home Assistant supplies, and the instructions Home Assistant builds for that agent's LLM APIs to the Codex backend, whether or not hosted web search is on. With the default Assist API, those instructions describe the entities you have exposed to Assist. In Home Assistant 2026.10 the description lists each exposed entity's names, domain, areas, and aliases, and entity states are sent when the model calls Home Assistant's live-context tool. Other Home Assistant versions can differ. With only the Assist API, entities you have not exposed are not described. An agent with no LLM APIs sends no entity information. Other APIs you give an agent return their own data to Codex: the admin-only Home Assistant API can read unexposed entities, templates, and system information, and an MCP server returns whatever its tools produce.

Hosted web search is disabled by default. When enabled, the Codex backend may use the current model turn, including the conversation context already supplied for Assist, to formulate a search. The model's search queries go to the same backend. Codex Assist adds only the Home Assistant country setting as an approximate search location (no city, coordinates, or zone), and does not bypass Home Assistant's exposed-entity boundary. Codex Assist does not extract citation links into a separate Sources card. Search text, including URLs, remains available to the model and in private native replay state. Guidance against URLs in generated answers is not an output filter.

AI Task prompts and supported image attachments are sent to the Codex backend when you run those tasks. Attachment handling is limited to image files, at most four files, 10 MiB per file, and 20 MiB total. Generated images are returned through Home Assistant's native AI Task result type. Structured tasks keep hosted web search disabled to preserve schema-constrained output.

The usage sensors read quota headers and events from those responses and poll the Codex account usage endpoint about every 15 minutes with the stored sign-in. The poll sends no Home Assistant data. Codex Assist keeps only the quota fields of the reply. The email, user ID, and account ID it also returns are never read, stored, or shown in entity state.

Stateless Assist conversations may retain completed provider output items, including encrypted reasoning state, internal search messages, search queries, source URLs, and bounded search-result text, in Home Assistant's in-memory chat log so they can be replayed to the same backend on later turns. Codex Assist does not decrypt this state or add it to integration diagnostics or persistent configuration. Native state is deep-copy isolated and redacted from normal debug formatting, delta listeners, and conversation trace serialization. Treat Home Assistant process memory and any diagnostic or memory-dump artifacts as sensitive even though this integration does not add a persistence path for native transcript state.

## Entity exposure guidance

Only expose entities you intentionally want an Assist conversation agent to read or control.

Be especially careful with:

- locks
- alarms
- garage doors
- covers and gates
- water shutoff valves
- security cameras and security controls
- HVAC modes or setpoints that could create safety or cost issues
- scripts, scenes, buttons, or switches that trigger broad automations

If in doubt, keep the entity unexposed and test with harmless read-only entities or lights first.

## Credential handling

If a Codex / ChatGPT token, Home Assistant token, cookie, device code, or private Home Assistant URL is exposed:

1. revoke or rotate the affected credential;
2. re-authenticate the integration if needed;
3. remove the sensitive material from logs, screenshots, issues, and commits;
4. avoid posting the raw secret in public follow-up discussion.

Codex Assist stores authentication material in Home Assistant's config entry storage. Treat Home Assistant backups, diagnostics, and logs as sensitive unless you have reviewed and redacted them.

Integration diagnostics replace `access_token`, `refresh_token`, and `prompt` values with `**REDACTED**` in config entry data, options, and each conversation agent's and the AI Task's settings. Other settings remain visible, and the stored configuration is unchanged. This redaction applies to integration diagnostics, not backups or logs. Review diagnostic files before sharing them.
