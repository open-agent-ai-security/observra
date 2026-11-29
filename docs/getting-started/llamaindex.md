<!--
  Copyright 2026 Exabeam, Inc.
  SPDX-License-Identifier: Apache-2.0
-->
# LlamaIndex Setup

Capture every agent run, agent handoff, model call, tool use, and cost from a
LlamaIndex agent or workflow.

## Install

```bash
pip install observra[llamaindex]
```

The extra installs `llama-index-core`. Install the LlamaIndex LLM integration
you use (for example `llama-index-llms-openai`) as you normally would.

## Prerequisites

observra observes your agent — it does not provide model credentials. Configure
your LLM provider credentials as you normally would before adding telemetry:

```bash
export OPENAI_API_KEY=...        # or ANTHROPIC_API_KEY, GOOGLE_API_KEY, etc.
```

## Usage

Two added lines. Your agent code stays unchanged — there is nothing to pass to
the agent, the workflow, or the LLM.

```python
from llama_index.core.agent.workflow import FunctionAgent
from llama_index.llms.openai import OpenAI

from observra import create_plugin, initialize

# 1. Point telemetry at a backend (JSONL file shown here).
initialize(backend="jsonl", path="telemetry.jsonl")

# 2. Create the adapter. It attaches itself to LlamaIndex's root dispatcher.
adapter = create_plugin("llamaindex")


def multiply(a: float, b: float) -> float:
    """Multiply two numbers."""
    return a * b


agent = FunctionAgent(name="calculator", tools=[multiply], llm=OpenAI(model="gpt-4o-mini"))
response = await agent.run(user_msg="What is 6 times 7?")
```

Events are written to `telemetry.jsonl`, one JSON object per line:

```bash
cat telemetry.jsonl | jq   # install jq if it isn't already on your system
```

## How it works

LlamaIndex reports what it does through its
[instrumentation](https://developers.llamaindex.ai/python/framework/module_guides/observability/instrumentation/)
dispatcher: a *span* around every instrumented call and *events* inside those
spans. The adapter registers one span handler and one event handler on the
root dispatcher, so it sees every agent, workflow, tool, and LLM without being
passed to any of them.

- **One run is one session.** The top-level `agent.run()` / `workflow.run()`
  opens a session. Every event of that run carries the same `session_id` and
  `trace_id` — including the events of every agent in a multi-agent
  `AgentWorkflow`. The ids come from LlamaIndex's own span tree, so runs that
  execute concurrently are kept apart.
- **One model call is one event.** LlamaIndex nests LLM spans (`achat` calls
  `chat`, and some integrations route `chat` through `complete`). Only the
  outermost call emits `model_response`.
- **Streaming is handled.** For a streaming call LlamaIndex closes the span
  before the stream is read; the adapter emits `model_response` when the final
  usage arrives.
- **Calls outside a run** — a bare `llm.chat()` or a query engine — share one
  session per adapter, with a new `trace_id` per call.

## Multi-agent workflows

In an `AgentWorkflow`, the adapter follows which agent is active:

```python
from llama_index.core.agent.workflow import AgentWorkflow

workflow = AgentWorkflow(agents=[triage_agent, billing_agent], root_agent="triage")
await workflow.run(user_msg="I was charged twice")
```

- `agent_start` / `agent_end` mark each agent's turn.
- `agent_handoff` is emitted when an agent hands off, with `source_agent` and
  `target_agent`.
- `model_response`, `tool_start`, `tool_end`, and `tool_error` carry the
  `agent_name` of the agent that did the work.

## Token usage and cost

LlamaIndex has no single usage field — each LLM integration reports token
counts in its own place. The adapter reads all of the shapes used by the
OpenAI (Chat Completions and Responses), Anthropic, Gemini, Ollama, and Bedrock
Converse integrations, including cached and reasoning tokens where the provider
reports them. If an integration reports no usage, `model_response` is still
emitted, without token or cost fields.

Cost is computed using co-located pricing data, and the run total is reported
as `session_cost_usd` on `session_end`. To alert when a run's total cost
crosses a threshold:

```python
adapter = create_plugin("llamaindex", cost_threshold_usd=5.00)
```

This emits one `cost_threshold_exceeded` event per run, at the model call that
takes the run total past the limit.

## Capturing tool arguments and results

By default, tool inputs/outputs are **not** recorded (to avoid logging
sensitive payloads). Opt in on the adapter:

```python
adapter = create_plugin("llamaindex", capture_tool_data=True)
```

Payloads are truncated at 4KB and redacted for PII.

## Configuration

```python
initialize(
    backend="jsonl",
    path="telemetry.jsonl",
    queue_size=1000,  # bounded, drop-oldest queue
)
adapter = create_plugin(
    "llamaindex",
    capture_tool_data=False,  # opt in to record tool args/results
    cost_threshold_usd=None,  # per-run cost alerting threshold
    payload_max_bytes=4096,  # max serialized tool data size
)
```

To stop capturing, call `adapter.uninstrument()`.

To observe only part of an application, construct the adapter with
`create_plugin` and move it to a narrower dispatcher:

```python
from llama_index.core.instrumentation import get_dispatcher

adapter.uninstrument()
adapter.instrument(get_dispatcher("my_app.agents"))
```

For OTel/Dynatrace/Datadog export and production tuning, see
[Production Deployment](../production-deployment.md).

## Captured Events

- `session_start` / `session_end` — one agent or workflow run, with `session_cost_usd`
- `user_message` — the run's user message, with prompt-injection markers
- `agent_start` / `agent_end` — each agent's turn, and nested workflow runs
- `agent_handoff` — control passed between agents in an `AgentWorkflow`
- `model_response` — LLM calls with tokens, cost, and duration (any provider)
- `model_error` — failed LLM calls with error classification
- `tool_start` / `tool_end` — tool invocations with duration
- `tool_error` — tool failures with error classification
- `cost_threshold_exceeded` — cost alerting (if configured)

All events have `framework="llamaindex"` for SIEM filtering.

## Full example

See [`examples/llamaindex_adapter.py`](../../examples/llamaindex_adapter.py) for
a complete before/after walkthrough with a multi-agent workflow.
