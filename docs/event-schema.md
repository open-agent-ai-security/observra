<!--
  Copyright 2026 Exabeam, Inc.
  SPDX-License-Identifier: Apache-2.0
-->
# Event Schema

The Common Information Model (CIM) defines the canonical event structure for all telemetry events emitted by observra.

## Schema Source

The single source of truth is [`schema/cim_schema.toml`](../schema/cim_schema.toml).

## Versioning

observra has two independently-versioned surfaces (see [STABILITY.md](../STABILITY.md)):

| Surface | Source | How it reaches a record |
|---------|--------|-------------------------|
| Library / package version | `__version__` (semver) | the `library_version` field on every emitted record |
| CIM / event-schema version | `CIM_VERSION` in `core/cim.py` (from `schema/cim_schema.toml`) | the `schema` anchor (`observra:<major>.<minor>`) on the OTel backends; on native JSONL/webhook records, inferred from `library_version` |

These move independently: a library patch release does not change the schema version, and a new optional CIM field bumps the schema minor without requiring a library major.

## Event Envelope

Every event serialized by observra contains:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `event_id` | string (ULID) | yes | Unique event identifier |
| `timestamp` | float (Unix epoch) | yes | Event timestamp |
| `trace_id` | string (ULID) | yes | Distributed trace identifier |
| `session_id` | string (ULID) | yes | Session identifier |
| `span_id` | string (ULID) | yes | Current span identifier |
| `event_type` | string | yes | One of the defined CIM event types |
| `framework` | string | no | Source framework (adk, claude, openai, langgraph, pydantic-ai, mcp) |
| `agent_name` | string | no | Name of the agent |
| `tool_name` | string | no | Name of the tool being called |
| `model_name` | string | no | Name of the model being used |
| `skill_name` | string | no | MCP skill identifier |
| `data` | object | no | Event-specific payload (CIM fields, detection annotations) |
| `host` | string | no | Hostname of the emitting machine |
| `user` | string | no | OS user running the process |
| `os` | string | no | Operating system description |
| `arch` | string | no | CPU architecture (normalized) |
| `library_version` | string | no | observra package version |

## Serialization Formats

All backends serialize the same logical `TelemetryEvent` dataclass:

- **JSONL** (`backends/jsonl.py`): `dataclasses.asdict(event)` → one JSON object per line
- **Webhook** (`backends/webhook.py`): `dataclasses.asdict(event)` → HTTP POST body
- **OTel Spans** (`backends/otel.py`): Maps event fields to OpenTelemetry span attributes
- **OTel Logs** (`backends/otel_log.py`): Maps event fields to OTel LogRecord body
- **Exabeam** (`senders/exabeam.py`): Curated field subset via `build_payload()` / `build_raw_payload()`

The schema version is carried as a `schema` anchor (`observra:<major>.<minor>`) by the OTel backends (spans and logs). The native `asdict()` serializations (JSONL, webhook) do not stamp it — those records carry `library_version`, from which the schema version can be inferred. See [STABILITY.md](../STABILITY.md) for the consumer contract.

## Detection Annotations

Security markers are evaluated at event-build time and stamped into `data`
alongside the event's CIM fields. They are *signal only* — observra never
alters the text it scans. All of them are optional keys (schema MINOR
additions), so consumers must tolerate their absence.

| Field | Type | Set on | Description |
|-------|------|--------|-------------|
| `has_injection_patterns` | boolean | `user_message` (and any event carrying `user_message_text`) | Text matched a known *visible* prompt-injection regex (`core/injection.py`) |
| `injection_patterns` | array of string | same | Matched pattern names, e.g. `INSTRUCTION_OVERRIDE`; `null` when none |
| `has_smuggling_patterns` | boolean | same | Text contained invisible or control code points with no legitimate use inside a value (`core/smuggling.py`) — the standard way to hide instructions from reviewers and from the regex detector |
| `smuggling_patterns` | array of string | same | Class names present: `ZERO_WIDTH`, `BIDI_CONTROL`, `INVISIBLE_OPERATOR`, `FORMAT_CONTROL`, `INTERLINEAR_ANNOTATION`, `TAG_CHARS`, `VARIATION_SELECTOR_SUPPLEMENT`, `C0_CONTROL`, `C1_CONTROL`; `null` when none |
| `smuggling_char_count` | integer | same | Number of flagged code points, for SIEM thresholding; `null` when none |
| `triggered_rules` | array of string | any | Detection rule names that fired (`core/rules.py`, mirrored in `examples/siem_parser.json`) |
| `max_severity` | string | any | Highest severity among `triggered_rules`: `high`, `medium` or `low` |

The two text detectors are complementary by construction: the regex detector
catches visible injection phrasing, the smuggling detector catches the
zero-width splicing and bidi/tag-character tricks used to defeat it. Added in
schema `1.1` (smuggling fields); see [STABILITY.md](../STABILITY.md).

## Event Types

See [`schema/cim_schema.toml`](../schema/cim_schema.toml) for the full catalog of event types, actions, and classification rules.
