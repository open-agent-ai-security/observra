# Copyright 2026 Exabeam, Inc.
# SPDX-License-Identifier: Apache-2.0

"""LlamaIndexAdapter: LlamaIndex adapter for agent telemetry.

Hooks into LlamaIndex's instrumentation dispatcher (``llama_index.core.instrumentation``)
with one span handler and one event handler, and satisfies the FrameworkAdapter
Protocol. LlamaIndex spans and events are mapped to TelemetryEvents:

    Workflow.run span (top level)   -> session_start / session_end (+ user_message)
    Workflow.run span (nested)      -> agent_start / agent_end
    agent step spans                -> agent_start / agent_end when the active agent changes
    LLM chat/complete span          -> model_response (LLM*EndEvent) or model_error (span drop)
    BaseTool.call / acall span      -> tool_start, then tool_end or tool_error
    "handoff" tool (AgentWorkflow)  -> agent_handoff with source and target agent

One agent or workflow run is one session: every event of the run, including the
events of all agents in a multi-agent ``AgentWorkflow``, carries the same
``session_id`` and ``trace_id``. The ids are resolved from LlamaIndex's own span
tree, so concurrent runs do not mix.

LlamaIndex nests LLM spans (``achat`` calls ``chat``, ``chat`` may call
``complete``). Only the outermost LLM span emits, so one model call is one
``model_response``. For streaming calls LlamaIndex closes the span before the
stream is consumed; the event is emitted when the final LLM end event arrives.

Observation-only guarantee: every handler catches all exceptions internally so
the LlamaIndex run is never disrupted by telemetry errors.

Usage::

    import observra

    observra.initialize(backend="jsonl", path="telemetry.jsonl")
    adapter = observra.create_plugin("llamaindex")  # attaches to the root dispatcher

    response = await agent.run(user_msg="Hello")  # your agent, unchanged
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from llama_index.core.base.llms.base import BaseLLM
from llama_index.core.bridge.pydantic import PrivateAttr
from llama_index.core.instrumentation import get_dispatcher
from llama_index.core.instrumentation.event_handlers import BaseEventHandler
from llama_index.core.instrumentation.events.llm import LLMChatEndEvent, LLMCompletionEndEvent
from llama_index.core.instrumentation.span import BaseSpan
from llama_index.core.instrumentation.span_handlers import BaseSpanHandler
from llama_index.core.tools import BaseTool

from observra.adapters.utils import normalize_llamaindex_tokens, safe_serialize
from observra.core.context import session_id_var, span_id_var, trace_id_var
from observra.core.cost import CostCalculator
from observra.core.dedup import register_emission, reset_dedup
from observra.core.events import TelemetryEvent, create_event
from observra.core.injection import detect_injection_patterns
from observra.core.utils import generate_ulid

try:  # Workflows (and the agents built on them) are optional in old llama-index-core.
    from llama_index.core.workflow import Workflow
except ImportError:  # pragma: no cover - depends on the installed llama-index-core
    Workflow = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

FRAMEWORK = "llamaindex"

# LLM methods that are one model call. Other instrumented LLM methods (predict,
# chat_with_tools, ...) only wrap these, so they are tracked as plain spans.
_LLM_CALL_METHODS = frozenset(
    {
        "chat",
        "achat",
        "complete",
        "acomplete",
        "stream_chat",
        "astream_chat",
        "stream_complete",
        "astream_complete",
    }
)
_TOOL_CALL_METHODS = frozenset({"call", "acall"})

# Name of the tool AgentWorkflow injects to pass control to another agent.
_HANDOFF_TOOL = "handoff"

_KIND_RUN = "run"
_KIND_LLM = "llm"
_KIND_TOOL = "tool"
_KIND_OTHER = "other"


@dataclass
class _Run:
    """State shared by every span under one root LlamaIndex span."""

    trace_id: str
    session_id: str
    is_session: bool = False
    current_agent: Optional[str] = None
    cost: Decimal = field(default_factory=lambda: Decimal("0"))
    cost_threshold_emitted: bool = False
    # Error of the most recently dropped step, cleared when the run moves on.
    last_error: Optional[BaseException] = None


@dataclass
class _Span:
    """What the adapter remembers about one open LlamaIndex span."""

    kind: str
    run: _Run
    span_id: str
    started: float
    is_root: bool = False
    name: Optional[str] = None
    instance_id: Optional[int] = None
    tool_kwargs: Any = None
    exited: bool = False
    inner_llm: bool = False
    outer_agent: Optional[str] = None


class _ObservraSpanHandler(BaseSpanHandler[BaseSpan]):
    """LlamaIndex span handler that forwards span lifecycle to the adapter."""

    _adapter: Any = PrivateAttr()

    def __init__(self, adapter: "LlamaIndexAdapter") -> None:
        super().__init__()
        self._adapter = adapter

    @classmethod
    def class_name(cls) -> str:
        return "ObservraSpanHandler"

    def span_enter(
        self,
        id_: str,
        bound_args: Any,
        instance: Optional[Any] = None,
        parent_id: Optional[str] = None,
        tags: Optional[dict] = None,
        **kwargs: Any,
    ) -> None:
        self._adapter._on_span_enter(id_, bound_args, instance, parent_id)

    def span_exit(
        self,
        id_: str,
        bound_args: Any,
        instance: Optional[Any] = None,
        result: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        self._adapter._on_span_exit(id_, result)

    def span_drop(
        self,
        id_: str,
        bound_args: Any,
        instance: Optional[Any] = None,
        err: Optional[BaseException] = None,
        **kwargs: Any,
    ) -> None:
        self._adapter._on_span_drop(id_, err)

    # The adapter keeps its own span table, so the base-class bookkeeping
    # (open_spans / completed_spans) is intentionally unused.
    def new_span(self, *args: Any, **kwargs: Any) -> Optional[BaseSpan]:
        return None

    def prepare_to_exit_span(self, *args: Any, **kwargs: Any) -> Optional[BaseSpan]:
        return None

    def prepare_to_drop_span(self, *args: Any, **kwargs: Any) -> Optional[BaseSpan]:
        return None


class _ObservraEventHandler(BaseEventHandler):
    """LlamaIndex event handler that forwards LLM end events to the adapter."""

    _adapter: Any = PrivateAttr()

    def __init__(self, adapter: "LlamaIndexAdapter") -> None:
        super().__init__()
        self._adapter = adapter

    @classmethod
    def class_name(cls) -> str:
        return "ObservraEventHandler"

    def handle(self, event: Any, **kwargs: Any) -> None:
        self._adapter._on_event(event)


class LlamaIndexAdapter:
    """LlamaIndex adapter that captures agent, model, and tool activity.

    Satisfies the FrameworkAdapter Protocol:
        - framework_name property returns "llamaindex"
        - emit() routes events to queue or in-memory list
        - get_adapter_stats() returns error/drop counters

    The adapter owns a span handler and an event handler. ``instrument()``
    attaches both to a LlamaIndex dispatcher (the root dispatcher by default);
    ``observra.create_plugin("llamaindex")`` does this for you.

    Usage::

        adapter = LlamaIndexAdapter(capture_tool_data=True)
        adapter.instrument()
        response = await agent.run(user_msg="Hello")
        events = adapter.events  # captured TelemetryEvent list
    """

    def __init__(
        self,
        queue=None,
        cost_calculator: Optional[CostCalculator] = None,
        cost_threshold_usd=None,
        capture_tool_data: bool = False,
        payload_max_bytes: int = 4096,
        max_tracked_spans: int = 10000,
    ) -> None:
        """Initialize LlamaIndexAdapter.

        Args:
            queue: Optional DropOldestQueue for async event processing.
                   If None, events are stored in-memory.
            cost_calculator: Optional CostCalculator. If None, creates one from
                             the co-located pricing.json.
            cost_threshold_usd: Optional cost threshold in USD. When the summed
                                 model cost of one run reaches the threshold,
                                 emits cost_threshold_exceeded (once per run).
            capture_tool_data: If True, serialize tool args and results into events.
                                Default False for privacy.
            payload_max_bytes: Max length of serialized tool data (default 4096).
            max_tracked_spans: Upper bound on remembered open spans. The oldest
                               entries are evicted first, so a stream that is
                               never consumed cannot grow memory without bound.
        """
        self._queue = queue
        self._events: list[TelemetryEvent] = []
        self._enabled: bool = True
        self._cost_threshold = cost_threshold_usd
        self._capture_tool_data = capture_tool_data
        self._payload_max_bytes = payload_max_bytes
        self._max_tracked_spans = max_tracked_spans
        self._error_count: int = 0
        self._dropped_events: int = 0
        self._events_captured: int = 0

        # LlamaIndex span id -> _Span, oldest first.
        self._spans: OrderedDict[str, _Span] = OrderedDict()
        self._lock = threading.RLock()

        # Session shared by calls made outside any workflow/agent run
        # (a bare llm.chat(), a query engine). Created on first use.
        self._ambient_session_id: Optional[str] = None

        self._span_handler = _ObservraSpanHandler(self)
        self._event_handler = _ObservraEventHandler(self)
        self._dispatcher: Any = None

        if cost_calculator is not None:
            self._cost_calculator = cost_calculator
        else:
            pricing_path = Path(__file__).parent / "pricing.json"
            self._cost_calculator = CostCalculator(str(pricing_path))

        logger.debug(
            f"LlamaIndexAdapter initialized (queue={'async' if queue else 'in-memory'}, "
            f"threshold={'$' + str(cost_threshold_usd) if cost_threshold_usd else 'none'}, "
            f"capture_tool_data={capture_tool_data})"
        )

    # ========================================================================
    # FrameworkAdapter Protocol
    # ========================================================================

    @property
    def framework_name(self) -> str:
        """Return the framework identifier for this adapter."""
        return FRAMEWORK

    def emit(self, event: TelemetryEvent) -> None:
        """Route event to queue or in-memory list (FrameworkAdapter Protocol).

        Observation-only guarantee: never raises. Includes the dedup check: if
        the explicit ``log.*()`` API already emitted the same
        (event_type, span_id) pair, this emission is skipped.

        Args:
            event: TelemetryEvent to store
        """
        if not self._enabled:
            self._dropped_events += 1
            return
        try:
            if not register_emission(event.event_type, event.span_id):
                logger.debug(f"Dedup skip in adapter emit: {event.event_type}")
                return
            if self._queue is not None:
                self._queue.put_nowait(event)
            else:
                self._events.append(event)
            self._events_captured += 1
        except Exception as e:
            self._error_count += 1
            logger.error(f"emit() error for event {event.event_type}: {e}", exc_info=True)

    def get_adapter_stats(self) -> dict:
        """Return adapter-level error and drop counters for monitoring."""
        return {
            "framework": self.framework_name,
            "error_count": self._error_count,
            "dropped_events": self._dropped_events,
            "events_captured": self._events_captured,
        }

    @property
    def events(self) -> list[TelemetryEvent]:
        """Return copy of internal event list to prevent external mutation."""
        return self._events.copy()

    # ========================================================================
    # Dispatcher wiring
    # ========================================================================

    @property
    def span_handler(self) -> BaseSpanHandler:
        """The LlamaIndex span handler owned by this adapter."""
        return self._span_handler

    @property
    def event_handler(self) -> BaseEventHandler:
        """The LlamaIndex event handler owned by this adapter."""
        return self._event_handler

    def instrument(self, dispatcher: Any = None) -> "LlamaIndexAdapter":
        """Attach the adapter's handlers to a LlamaIndex dispatcher.

        Args:
            dispatcher: Dispatcher to attach to. Defaults to the root
                        dispatcher, which sees every LlamaIndex span and event.

        Returns:
            The adapter, so the call can be chained. Calling it again while
            attached is a no-op.
        """
        if self._dispatcher is not None:
            return self
        target = dispatcher if dispatcher is not None else get_dispatcher()
        target.add_span_handler(self._span_handler)
        target.add_event_handler(self._event_handler)
        self._dispatcher = target
        return self

    def uninstrument(self) -> None:
        """Detach the adapter's handlers from the dispatcher they were attached to."""
        target = self._dispatcher
        if target is None:
            return
        self._dispatcher = None
        try:
            if self._span_handler in target.span_handlers:
                target.span_handlers.remove(self._span_handler)
            if self._event_handler in target.event_handlers:
                target.event_handlers.remove(self._event_handler)
        except Exception as e:
            self._error_count += 1
            logger.error(f"LlamaIndexAdapter error in uninstrument: {e}", exc_info=True)

    # ========================================================================
    # Span lifecycle
    # ========================================================================

    def _on_span_enter(self, id_: str, bound_args: Any, instance: Any, parent_id: Optional[str]) -> None:
        try:
            with self._lock:
                parent = self._spans.get(parent_id) if parent_id else None
                method = _method_name(id_)
                kind = _classify(instance, method)

                # LlamaIndex nests LLM spans (achat -> chat -> complete) and may
                # route a tool's acall through call. Only the outermost reports.
                inner_llm = kind == _KIND_LLM and self._has_llm_ancestor(parent_id)
                if inner_llm:
                    kind = _KIND_OTHER
                if (
                    kind == _KIND_TOOL
                    and parent is not None
                    and parent.kind == _KIND_TOOL
                    and parent.instance_id == id(instance)
                ):
                    kind = _KIND_OTHER

                # A workflow started from inside another run has a step span as its
                # parent. A run whose parent is itself a run span is a sibling:
                # older llama-index-core versions leave the previous run's span
                # active in the caller's context, so two runs started back to
                # back look nested when they are not.
                if kind == _KIND_RUN and parent is not None and parent.kind == _KIND_RUN:
                    parent = None

                is_root = parent is None
                if parent is not None:
                    parent.run.last_error = None  # the run is still making progress
                run = parent.run if parent is not None else self._new_run(is_session=kind == _KIND_RUN)
                span = _Span(
                    kind=kind,
                    run=run,
                    span_id=generate_ulid(),
                    started=time.monotonic(),
                    is_root=is_root,
                    instance_id=id(instance) if instance is not None else None,
                    inner_llm=inner_llm,
                )
                self._track(id_, span)

                arguments = getattr(bound_args, "arguments", None) or {}
                if kind == _KIND_RUN:
                    self._enter_run(span, instance, arguments)
                elif kind == _KIND_LLM:
                    span.name = _model_name(instance)
                elif kind == _KIND_TOOL:
                    self._enter_tool(span, instance, arguments)
                elif run.is_session:
                    self._track_active_agent(span, arguments)
        except Exception as e:
            self._error_count += 1
            logger.error(f"LlamaIndexAdapter error in span_enter: {e}", exc_info=True)

    def _on_span_exit(self, id_: str, result: Any) -> None:
        try:
            with self._lock:
                span = self._spans.get(id_)
                if span is None:
                    return
                if span.kind == _KIND_LLM:
                    # A streaming call exits its span before the stream is read.
                    # Keep the span until the LLM end event reports the usage.
                    span.exited = True
                    return
                self._forget(id_)
                if span.kind == _KIND_RUN:
                    # Older llama-index-core versions exit (not drop) the run span
                    # of a failed run, with no result. The failed step's error is
                    # then the reason the run ended.
                    error = span.run.last_error if result is None and span.is_root else None
                    self._exit_run(span, error=error)
                elif span.kind == _KIND_TOOL:
                    self._exit_tool(span, result)
        except Exception as e:
            self._error_count += 1
            logger.error(f"LlamaIndexAdapter error in span_exit: {e}", exc_info=True)

    def _on_span_drop(self, id_: str, err: Optional[BaseException]) -> None:
        try:
            with self._lock:
                span = self._forget(id_)
                if span is None:
                    return
                if span.kind == _KIND_RUN:
                    self._exit_run(span, error=err)
                elif span.kind == _KIND_TOOL:
                    self._emit(
                        span,
                        "tool_error",
                        tool_name=span.name,
                        error_message=str(err) if err is not None else None,
                        error_type_name=type(err).__name__ if err is not None else None,
                    )
                elif span.kind == _KIND_LLM:
                    self._emit(
                        span,
                        "model_error",
                        model_name=span.name,
                        error_message=str(err) if err is not None else None,
                        error_type_name=type(err).__name__ if err is not None else None,
                        duration_ms=_elapsed_ms(span),
                    )
                elif err is not None and type(err).__name__ != "WorkflowDone":
                    # WorkflowDone is how older workflow runtimes signal a normal finish.
                    span.run.last_error = err
        except Exception as e:
            self._error_count += 1
            logger.error(f"LlamaIndexAdapter error in span_drop: {e}", exc_info=True)

    def _on_event(self, event: Any) -> None:
        try:
            if not isinstance(event, (LLMChatEndEvent, LLMCompletionEndEvent)):
                return
            with self._lock:
                span_id = getattr(event, "span_id", None)
                span = self._spans.get(span_id) if span_id else None
                if span is None or span.kind != _KIND_LLM:
                    return  # inner span of a nested call, or a span we never saw
                self._forget(span_id)
                self._emit_model_response(span, getattr(event, "response", None))
        except Exception as e:
            self._error_count += 1
            logger.error(f"LlamaIndexAdapter error in event handler: {e}", exc_info=True)

    # ========================================================================
    # Runs and agents
    # ========================================================================

    def _new_run(self, is_session: bool) -> _Run:
        if is_session:
            session_id = generate_ulid()
        else:
            if self._ambient_session_id is None:
                self._ambient_session_id = generate_ulid()
            session_id = self._ambient_session_id
        return _Run(trace_id=generate_ulid(), session_id=session_id, is_session=is_session)

    def _enter_run(self, span: _Span, instance: Any, arguments: dict) -> None:
        name = getattr(instance, "name", None)
        named = isinstance(name, str) and bool(name)
        span.name = name if named else type(instance).__name__

        if not span.is_root:
            # A workflow started from inside another run joins that run's session
            # as a sub-agent. A named agent starts its turn here; an unnamed
            # workflow (e.g. AgentWorkflow) is followed through its step events.
            run = span.run
            span.outer_agent = run.current_agent
            if named and run.current_agent != span.name:
                run.current_agent = span.name
                self._emit(span, "agent_start", agent_name=span.name)
            return

        self._stamp_context(span)
        reset_dedup()
        self._emit(span, "session_start", agent_name=span.name)

        text = _user_message_text(arguments)
        if text:
            patterns = detect_injection_patterns(text)
            self._emit(
                span,
                "user_message",
                agent_name=span.name,
                user_message_text=text,
                has_injection_patterns=len(patterns) > 0,
                injection_patterns=patterns if patterns else None,
            )

    def _exit_run(self, span: _Span, error: Optional[BaseException]) -> None:
        run = span.run
        if not span.is_root:
            if run.current_agent is not None and run.current_agent != span.outer_agent:
                self._emit(span, "agent_end", agent_name=run.current_agent)
            run.current_agent = span.outer_agent  # the outer agent resumes its turn
            return

        if run.current_agent is not None:
            self._emit(span, "agent_end", agent_name=run.current_agent)
            run.current_agent = None

        kwargs: dict[str, Any] = {"session_cost_usd": float(run.cost)}
        if error is not None:
            kwargs["error_message"] = str(error)
            kwargs["result"] = "failure"
        self._emit(span, "session_end", agent_name=span.name, **kwargs)

        # The run is over: release anything still tracked for it. Older
        # llama-index-core versions never close some workflow step spans.
        for stale in [key for key, value in self._spans.items() if value.run is run]:
            del self._spans[stale]

    def _track_active_agent(self, span: _Span, arguments: dict) -> None:
        """Follow AgentWorkflow's active agent from the step events it passes around."""
        step_event = arguments.get("ev")
        name = getattr(step_event, "current_agent_name", None)
        run = span.run
        if not isinstance(name, str) or not name or name == run.current_agent:
            return
        if run.current_agent is not None:
            self._emit(span, "agent_end", agent_name=run.current_agent)
        run.current_agent = name
        self._emit(span, "agent_start", agent_name=name)

    # ========================================================================
    # Tools
    # ========================================================================

    def _enter_tool(self, span: _Span, instance: Any, arguments: dict) -> None:
        span.name = _tool_name(instance)
        span.tool_kwargs = _tool_arguments(arguments)

        kwargs: dict[str, Any] = {}
        if self._capture_tool_data and span.tool_kwargs:
            kwargs["tool_args"] = safe_serialize(span.tool_kwargs, self._payload_max_bytes)
        self._emit(span, "tool_start", tool_name=span.name, **kwargs)

    def _exit_tool(self, span: _Span, result: Any) -> None:
        if getattr(result, "is_error", False):
            self._emit(
                span,
                "tool_error",
                tool_name=span.name,
                error_message=_tool_result_text(result),
            )
            return

        kwargs: dict[str, Any] = {"duration_ms": _elapsed_ms(span)}
        if self._capture_tool_data:
            if span.tool_kwargs:
                kwargs["tool_args"] = safe_serialize(span.tool_kwargs, self._payload_max_bytes)
            if result is not None:
                kwargs["tool_result"] = safe_serialize(_tool_result_text(result), self._payload_max_bytes)
        self._emit(span, "tool_end", tool_name=span.name, **kwargs)

        if span.name == _HANDOFF_TOOL and isinstance(span.tool_kwargs, dict):
            target = span.tool_kwargs.get("to_agent")
            if isinstance(target, str) and target:
                self._emit(
                    span,
                    "agent_handoff",
                    source_agent=span.run.current_agent,
                    target_agent=target,
                    trigger_tool=_HANDOFF_TOOL,
                )

    # ========================================================================
    # Model calls
    # ========================================================================

    def _emit_model_response(self, span: _Span, response: Any) -> None:
        run = span.run
        model_name = span.name or "unknown"
        kwargs: dict[str, Any] = {"duration_ms": _elapsed_ms(span)}

        tokens = normalize_llamaindex_tokens(response)
        cost: Optional[Decimal] = None
        if tokens is not None:
            cost = self._cost_calculator.calculate_cost(
                model_name,
                tokens.input_tokens,
                tokens.output_tokens,
                tokens.cached_tokens or 0,
            )
            kwargs.update(
                cost_usd=float(cost),
                input_tokens=tokens.input_tokens,
                output_tokens=tokens.output_tokens,
                total_tokens=tokens.total_tokens,
            )
            if tokens.cached_tokens is not None:
                kwargs["cached_tokens"] = tokens.cached_tokens
            if tokens.reasoning_tokens is not None:
                kwargs["reasoning_tokens"] = tokens.reasoning_tokens

        self._emit(span, "model_response", model_name=model_name, **kwargs)

        if cost is None:
            return
        run.cost += cost
        if (
            self._cost_threshold is not None
            and not run.cost_threshold_emitted
            and float(run.cost) >= float(self._cost_threshold)
        ):
            run.cost_threshold_emitted = True
            self._emit(
                span,
                "cost_threshold_exceeded",
                session_cost_usd=float(run.cost),
                threshold_usd=float(self._cost_threshold),
                exceeded=True,
            )

    # ========================================================================
    # Helpers
    # ========================================================================

    def _emit(self, span: _Span, event_type: str, **kwargs: Any) -> None:
        """Create an event stamped with the span's run identity and emit it."""
        self._stamp_context(span)
        if "agent_name" not in kwargs and span.run.current_agent is not None:
            kwargs["agent_name"] = span.run.current_agent
        self.emit(create_event(event_type=event_type, framework=FRAMEWORK, **kwargs))

    def _stamp_context(self, span: _Span) -> None:
        """Point observra's context at this span's run before an event is built.

        LlamaIndex runs workflow steps in their own asyncio tasks, so the ids are
        taken from the adapter's span table rather than from whatever context the
        handler happens to be called in.
        """
        trace_id_var.set(span.run.trace_id)
        session_id_var.set(span.run.session_id)
        span_id_var.set(span.span_id)

    def _track(self, id_: str, span: _Span) -> None:
        self._spans[id_] = span
        while len(self._spans) > self._max_tracked_spans:
            self._spans.popitem(last=False)

    def _forget(self, id_: Optional[str]) -> Optional[_Span]:
        return self._spans.pop(id_, None) if id_ else None

    def _has_llm_ancestor(self, parent_id: Optional[str]) -> bool:
        """True when the parent span is an LLM call that is still running.

        LlamaIndex nests LLM spans directly (achat -> chat -> complete), and the
        inner spans are tracked as plain spans, so the immediate parent is enough.
        """
        parent = self._spans.get(parent_id) if parent_id else None
        if parent is None:
            return False
        return (parent.kind == _KIND_LLM and not parent.exited) or parent.inner_llm


def _method_name(span_id: str) -> str:
    """Extract the method name from a LlamaIndex span id (``Class.method-<uuid4>``)."""
    head = span_id.rsplit("-", 5)[0]
    return head.rsplit(".", 1)[-1]


def _classify(instance: Any, method: str) -> str:
    if instance is None:
        return _KIND_OTHER
    if Workflow is not None and isinstance(instance, Workflow) and method == "run":
        return _KIND_RUN
    if isinstance(instance, BaseLLM) and method in _LLM_CALL_METHODS:
        return _KIND_LLM
    if isinstance(instance, BaseTool) and method in _TOOL_CALL_METHODS:
        return _KIND_TOOL
    return _KIND_OTHER


def _model_name(instance: Any) -> str:
    """Best-effort model name for an LLM instance."""
    try:
        name = instance.metadata.model_name
        if isinstance(name, str) and name and name != "unknown":
            return name
    except Exception:
        pass
    name = getattr(instance, "model", None)
    if isinstance(name, str) and name:
        return name
    return type(instance).__name__


def _tool_name(instance: Any) -> str:
    try:
        name = instance.metadata.name
        if isinstance(name, str) and name:
            return name
    except Exception:
        pass
    return type(instance).__name__


def _tool_arguments(arguments: dict) -> Any:
    """Return the tool's call arguments from the bound arguments of call/acall."""
    # LlamaIndex injects the workflow Context into tools that ask for it (the
    # built-in handoff tool does). It is framework plumbing, not a tool argument.
    kwargs = {k: v for k, v in (arguments.get("kwargs") or {}).items() if not _is_workflow_context(v)}
    args = arguments.get("args")
    rest = {k: v for k, v in arguments.items() if k not in ("self", "args", "kwargs")}
    if kwargs and not args and not rest:
        return kwargs
    merged: dict[str, Any] = dict(rest)
    if args:
        merged["args"] = list(args)
    if kwargs:
        merged.update(kwargs)
    return merged or None


def _is_workflow_context(value: Any) -> bool:
    return any(cls.__name__ == "Context" for cls in type(value).__mro__)


def _tool_result_text(result: Any) -> str:
    content = getattr(result, "content", None)
    if isinstance(content, str):
        return content
    return str(result)


def _user_message_text(arguments: dict) -> Optional[str]:
    """Find the user message of a workflow run in its bound arguments."""
    sources = [arguments]
    if isinstance(arguments.get("kwargs"), dict):
        sources.append(arguments["kwargs"])
    for source in sources:
        start_event = source.get("start_event")
        message = getattr(start_event, "user_msg", None) if start_event is not None else None
        if message is None:
            message = source.get("user_msg")
        if message is None:
            continue
        if isinstance(message, str):
            return message or None
        content = getattr(message, "content", None)
        if isinstance(content, str) and content:
            return content
    return None


def _elapsed_ms(span: _Span) -> float:
    return (time.monotonic() - span.started) * 1000.0
