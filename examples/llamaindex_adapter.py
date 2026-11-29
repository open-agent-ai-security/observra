# Copyright 2026 Exabeam, Inc.
# SPDX-License-Identifier: Apache-2.0

"""How to add telemetry to a LlamaIndex agent or multi-agent workflow.

Install:
    pip install observra[llamaindex] llama-index-llms-openai   # Step 0 below uses OpenAI as the LLM

BEFORE (your existing agents):
    workflow = AgentWorkflow(agents=[triage, calculator], root_agent="triage")
    response = await workflow.run(user_msg="What is 6 times 7?")

AFTER (2 lines added, nothing else changes):
    from observra import create_plugin, initialize                 # 1. import
    initialize(backend="jsonl", path="telemetry.jsonl")              # 2. init storage
    adapter = create_plugin("llamaindex")                           # 3. attach to LlamaIndex

That's it. Every agent turn, handoff, LLM call, and tool use is captured.
The adapter listens on LlamaIndex's instrumentation dispatcher, so you do not
pass it to the agent, the workflow, or the LLM.
"""

# ── Step 0: Your existing LlamaIndex agents (unchanged) ─────────
#
# Building the agents needs `llama-index-llms-openai` + OPENAI_API_KEY (see Install).
# Wrapped in a function so this file imports for inspection without credentials.

from llama_index.core.agent.workflow import AgentWorkflow, FunctionAgent


def multiply(a: float, b: float) -> float:
    """Multiply two numbers."""
    return a * b


def build_workflow() -> AgentWorkflow:
    from llama_index.llms.openai import OpenAI

    llm = OpenAI(model="gpt-4o-mini")
    triage = FunctionAgent(
        name="triage",
        description="Decides which specialist should answer.",
        system_prompt="Hand arithmetic questions to the calculator agent.",
        llm=llm,
        can_handoff_to=["calculator"],
    )
    calculator = FunctionAgent(
        name="calculator",
        description="Answers arithmetic questions.",
        system_prompt="Use the multiply tool for multiplication.",
        tools=[multiply],
        llm=llm,
    )
    return AgentWorkflow(agents=[triage, calculator], root_agent="triage")


# ── Step 1: Add telemetry (2 lines) ─────────────────────────────

from observra import create_plugin, initialize  # noqa: E402

initialize(
    backend="jsonl",
    path="telemetry.jsonl",  # where events are stored
)
# create_plugin() connects the adapter to the pipeline initialize() built and
# attaches it to LlamaIndex's root dispatcher. Constructing LlamaIndexAdapter()
# directly leaves it unwired and unattached.
adapter = create_plugin("llamaindex")


# ── Step 2: Run your agents as usual ────────────────────────────

# import asyncio
#
# workflow = build_workflow()   # needs the deps + key above
# response = asyncio.run(workflow.run(user_msg="What is 6 times 7?"))

# The adapter captures these events automatically:
#   - session_start / session_end (one workflow run, with session_cost_usd)
#   - user_message (with prompt-injection markers)
#   - agent_start / agent_end (each agent's turn)
#   - agent_handoff (triage -> calculator, with source_agent / target_agent)
#   - model_response (with input/output tokens, cost, duration)
#   - model_error (failed LLM calls)
#   - tool_start / tool_end (with tool name, duration)
#   - tool_error (with error classification)
#   - cost_threshold_exceeded (if configured)
#
# All events have framework="llamaindex" for SIEM filtering, and every event
# of one run — across all of its agents — shares one session_id and trace_id.


# ── Optional: capture tool input/output payloads ────────────────
#
# adapter = create_plugin("llamaindex", capture_tool_data=True)
#
# This enables tool_args and tool_result in event data.


# ── Optional: alert on the cost of a run ────────────────────────
#
# adapter = create_plugin("llamaindex", cost_threshold_usd=5.00)
#
# Emits cost_threshold_exceeded once per run, when its total crosses the limit.


# ── Multi-provider support ──────────────────────────────────────
#
# Token usage is read from any LlamaIndex LLM integration:
#   - OpenAI (Chat Completions and Responses), Anthropic, Gemini,
#     Ollama, Bedrock Converse
#
# Pricing is calculated per-model regardless of provider.
