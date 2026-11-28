# Copyright 2026 Exabeam, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Cross-SDK adapter conformance matrix for shared telemetry guarantees.

The framework SDKs are optional extras, so this module provides minimal
stand-ins for the SDK base classes each adapter imports. The stand-ins are
scoped to this module: the ``adapter_matrix`` fixture installs them through
``pytest.MonkeyPatch`` (only for packages that are not actually installed),
imports the adapter classes against them, and on teardown restores
``sys.modules`` and drops the ``observra.adapters`` modules that were bound to
the stubs. Later test modules therefore never see a fake ``google``,
``agents``, ``langchain_core`` or ``opentelemetry`` package (issue #130).
"""

from __future__ import annotations

import importlib
import inspect
import sys
import types
import warnings
from unittest.mock import MagicMock

import pytest

from observra.core.adapter import FrameworkAdapter
from observra.core.events import EventType, create_event

FRAMEWORKS = ["adk", "claude", "openai", "langgraph", "pydantic-ai"]


def _module(monkeypatch: pytest.MonkeyPatch, name: str) -> types.ModuleType:
    """Return the real module ``name`` if it is installed, else a stub registered via ``monkeypatch``.

    Real packages are never shadowed: the stub is only created when the import
    fails. Parents must be resolved before children so the stub can be attached
    to its parent as an attribute (also via ``monkeypatch``, so it is undone).
    """
    try:
        return importlib.import_module(name)
    except ImportError:
        pass

    stub = types.ModuleType(name)
    monkeypatch.setitem(sys.modules, name, stub)
    parent_name, _, child = name.rpartition(".")
    if parent_name:
        monkeypatch.setattr(sys.modules[parent_name], child, stub, raising=False)
    return stub


def _ensure_attr(monkeypatch: pytest.MonkeyPatch, module: types.ModuleType, name: str, value: object) -> None:
    """Set ``module.name = value`` only when the module does not already provide it."""
    if not hasattr(module, name):
        monkeypatch.setattr(module, name, value, raising=False)


def _install_openai_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide agents.tracing stand-ins for the OpenAI adapter import."""

    class _StubTracingProcessor:
        def on_trace_start(self, trace):
            pass

        def on_trace_end(self, trace):
            pass

        def on_span_start(self, span):
            pass

        def on_span_end(self, span):
            pass

        def shutdown(self):
            pass

        def force_flush(self):
            pass

    class _StubSpanData:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _StubAgentSpanData(_StubSpanData):
        pass

    class _StubGenerationSpanData(_StubSpanData):
        pass

    class _StubFunctionSpanData(_StubSpanData):
        pass

    class _StubHandoffSpanData(_StubSpanData):
        pass

    _module(monkeypatch, "agents")
    tracing_mod = _module(monkeypatch, "agents.tracing")
    span_data_mod = _module(monkeypatch, "agents.tracing.span_data")

    _ensure_attr(monkeypatch, tracing_mod, "TracingProcessor", _StubTracingProcessor)
    _ensure_attr(monkeypatch, span_data_mod, "AgentSpanData", _StubAgentSpanData)
    _ensure_attr(monkeypatch, span_data_mod, "GenerationSpanData", _StubGenerationSpanData)
    _ensure_attr(monkeypatch, span_data_mod, "FunctionSpanData", _StubFunctionSpanData)
    _ensure_attr(monkeypatch, span_data_mod, "HandoffSpanData", _StubHandoffSpanData)


def _install_langchain_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide langchain_core stand-ins for the LangChain adapter import."""

    class _StubBaseCallbackHandler:
        pass

    _module(monkeypatch, "langchain_core")
    _module(monkeypatch, "langchain_core.callbacks")
    callbacks_base_mod = _module(monkeypatch, "langchain_core.callbacks.base")
    outputs_mod = _module(monkeypatch, "langchain_core.outputs")

    _ensure_attr(monkeypatch, callbacks_base_mod, "BaseCallbackHandler", _StubBaseCallbackHandler)
    _ensure_attr(monkeypatch, outputs_mod, "LLMResult", type("LLMResult", (), {}))


def _install_pydantic_ai_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide OpenTelemetry SDK stand-ins for the Pydantic AI adapter import."""

    class _StubSpanProcessor:
        def on_start(self, span, parent_context=None):
            pass

        def on_end(self, span):
            pass

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=None):
            return True

    _module(monkeypatch, "opentelemetry")
    _module(monkeypatch, "opentelemetry.sdk")
    otel_sdk_trace_mod = _module(monkeypatch, "opentelemetry.sdk.trace")

    _ensure_attr(monkeypatch, otel_sdk_trace_mod, "SpanProcessor", _StubSpanProcessor)
    _ensure_attr(monkeypatch, otel_sdk_trace_mod, "ReadableSpan", type("ReadableSpan", (), {}))


def _install_adk_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide google.adk.plugins stand-ins for the ADK adapter import."""

    class _StubBasePlugin:
        def __init__(self, name: str = "") -> None:
            self.name = name

    _module(monkeypatch, "google")
    _module(monkeypatch, "google.adk")
    plugins_mod = _module(monkeypatch, "google.adk.plugins")

    _ensure_attr(monkeypatch, plugins_mod, "BasePlugin", _StubBasePlugin)


_STUB_INSTALLERS = (
    _install_openai_stubs,
    _install_langchain_stubs,
    _install_pydantic_ai_stubs,
    _install_adk_stubs,
)

_ADAPTER_IMPORTS = {
    "adk": ("observra.adapters.adk.plugin", "TelemetryPlugin"),
    "claude": ("observra.adapters.claude.adapter", "ClaudeAdapter"),
    "openai": ("observra.adapters.openai.adapter", "OpenAIAdapter"),
    "langgraph": ("observra.adapters.langchain.adapter", "LangChainAdapter"),
    "pydantic-ai": ("observra.adapters.pydantic_ai.adapter", "PydanticAIAdapter"),
}


def _is_adapter_module(name: str) -> bool:
    return name == "observra.adapters" or name.startswith("observra.adapters.")


@pytest.fixture(scope="module")
def adapter_matrix():
    """Map framework name -> adapter class, imported against module-scoped SDK stubs.

    On teardown the MonkeyPatch context removes every stub from ``sys.modules``
    (and detaches it from any real parent package), and the ``observra.adapters``
    modules imported during this module are dropped too, so a later test that
    has the real SDK re-imports them against the real base classes instead of
    getting a cached module bound to the stubs.
    """
    modules_before = set(sys.modules)
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            for install in _STUB_INSTALLERS:
                install(monkeypatch)
            yield {
                framework: getattr(importlib.import_module(module_name), class_name)
                for framework, (module_name, class_name) in _ADAPTER_IMPORTS.items()
            }
    finally:
        for name in set(sys.modules) - modules_before:
            if _is_adapter_module(name):
                del sys.modules[name]


@pytest.fixture(scope="module")
def agent_span_data(adapter_matrix):
    """``agents.tracing.span_data.AgentSpanData`` (real or stub) while the matrix stubs are live."""
    return importlib.import_module("agents.tracing.span_data").AgentSpanData


CANONICAL_EVENT_TYPES = {value for key, value in vars(EventType).items() if key.isupper() and isinstance(value, str)}


def _new_adapter(adapter_cls, queue=None):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return adapter_cls(queue=queue)


def _assert_required_fields(event, expected_framework: str) -> None:
    assert event.event_id
    assert event.trace_id
    assert event.session_id
    assert event.span_id
    assert event.timestamp > 0
    assert event.framework == expected_framework


async def _emit_smoke_event(framework: str, adapter, agent_span_data) -> None:
    if framework == "adk":
        context = types.SimpleNamespace(agent_name="matrix-agent", user_id="user-1")
        await adapter.on_user_message_callback(invocation_context=context, user_message="hello")
        return

    if framework == "claude":
        await adapter._on_stop({"stop_hook_active": True}, "hook-1", None)
        return

    if framework == "openai":
        span_data = agent_span_data(name="matrix-agent")
        span = types.SimpleNamespace(span_data=span_data)
        adapter.on_span_start(span)
        return

    if framework == "langgraph":
        adapter.on_chain_start({"name": "root-chain"}, {"prompt": "hello"}, run_id="run-1", parent_run_id=None)
        return

    if framework == "pydantic-ai":
        span = types.SimpleNamespace(
            name="execute_tool calculator",
            attributes={"gen_ai.tool.name": "calculator"},
        )
        adapter.on_end(span)
        return

    raise AssertionError(f"Unhandled framework: {framework}")


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_adapter_protocol_contract(framework, adapter_matrix):
    """Every adapter must satisfy FrameworkAdapter and expose canonical framework name."""
    adapter = _new_adapter(adapter_matrix[framework], queue=None)
    assert isinstance(adapter, FrameworkAdapter)
    assert adapter.framework_name == framework

    stats = adapter.get_adapter_stats()
    assert stats["framework"] == framework
    assert "error_count" in stats
    assert "dropped_events" in stats


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_adapter_emit_routes_to_queue(framework, adapter_matrix):
    """Every adapter must route events through queue.put_nowait when queue is provided."""
    mock_queue = MagicMock()
    adapter = _new_adapter(adapter_matrix[framework], queue=mock_queue)
    event = create_event(event_type=EventType.USER_MESSAGE, framework=framework)

    adapter.emit(event)
    mock_queue.put_nowait.assert_called_once_with(event)


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_adapter_emit_tracks_dropped_events(framework, adapter_matrix):
    """Disabling an adapter must increment dropped_events instead of raising."""
    adapter = _new_adapter(adapter_matrix[framework], queue=None)
    before = adapter.get_adapter_stats()["dropped_events"]
    adapter._enabled = False

    adapter.emit(create_event(event_type=EventType.USER_MESSAGE, framework=framework))
    after = adapter.get_adapter_stats()["dropped_events"]
    assert after == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_adapter_callback_smoke_emits_canonical_event(framework, adapter_matrix, agent_span_data):
    """Each adapter's native callback path must emit canonical event_type + required fields."""
    adapter = _new_adapter(adapter_matrix[framework], queue=None)
    before = len(adapter.events)

    result = _emit_smoke_event(framework, adapter, agent_span_data)
    if inspect.isawaitable(result):
        await result

    assert len(adapter.events) == before + 1
    event = adapter.events[-1]
    assert event.event_type in CANONICAL_EVENT_TYPES
    _assert_required_fields(event, framework)
