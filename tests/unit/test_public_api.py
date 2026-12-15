# Copyright 2026 Exabeam, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Public API behavior tests for package-level ergonomics and lifecycle safety."""

import importlib.metadata

import pytest

import observra as telemetry
from observra.core.events import create_event


def _dist_installed(name: str) -> bool:
    try:
        importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


# Checks the distribution, not sys.modules, so a stubbed google.adk from another
# test module can never make this look installed (see issue #130).
requires_adk = pytest.mark.skipif(not _dist_installed("google-adk"), reason="requires the [adk] extra")


@pytest.fixture(autouse=True)
def _cleanup_pipeline():
    """Ensure module-level async pipeline state is reset per test."""
    yield
    worker = getattr(telemetry, "_worker", None)
    if worker is not None:
        worker._shutdown()
    telemetry._worker = None
    telemetry._queue = None
    telemetry._queue_proxy.set_target(None)


def test_import_star_does_not_raise_for_missing_optional_adapters():
    """Wildcard import must not fail when optional adapter extras are absent."""
    namespace = {}
    exec("from observra import *", namespace, namespace)
    assert "initialize" in namespace
    assert set(telemetry.__all__).issubset(set(namespace.keys()))


def test_shutdown_noop_before_initialize():
    """shutdown() must be a silent no-op when initialize() was never called."""
    telemetry._worker = None
    telemetry.shutdown()  # must not raise


def test_shutdown_drains_pending_events(tmp_path):
    """shutdown() must drain the queue so tail events reach the backend."""
    path = tmp_path / "telemetry.jsonl"
    telemetry.initialize(backend="jsonl", path=str(path))

    for i in range(5):
        telemetry.emit("test_event", message=f"event-{i}")

    telemetry.shutdown()

    lines = path.read_text().strip().splitlines()
    assert len(lines) >= 5


def test_shutdown_is_idempotent(tmp_path):
    """Calling shutdown() twice must not raise."""
    path = tmp_path / "telemetry.jsonl"
    telemetry.initialize(backend="jsonl", path=str(path))

    telemetry.shutdown()
    telemetry.shutdown()  # second call — must not raise


def test_shutdown_respects_timeout(tmp_path):
    """shutdown(timeout=...) must propagate to the worker join."""
    path = tmp_path / "telemetry.jsonl"
    telemetry.initialize(backend="jsonl", path=str(path))

    telemetry.shutdown(timeout=10.0)

    assert not telemetry._worker._thread.is_alive()


def test_shutdown_with_zero_timeout(tmp_path):
    """shutdown(timeout=0) should not block indefinitely."""
    path = tmp_path / "telemetry.jsonl"
    telemetry.initialize(backend="jsonl", path=str(path))

    telemetry.shutdown(timeout=0)


def test_initialize_invalid_backend_raises_value_error():
    """initialize() must fail fast for unknown backend types."""
    with pytest.raises(ValueError, match="Unknown backend type"):
        telemetry.initialize(backend="does-not-exist")


def test_initialize_replaces_existing_worker(tmp_path):
    """Repeated initialize() should replace old worker instead of leaking threads."""
    path1 = tmp_path / "telemetry1.jsonl"
    path2 = tmp_path / "telemetry2.jsonl"

    telemetry.initialize(backend="jsonl", path=str(path1))
    old_worker = telemetry._worker
    assert old_worker is not None
    assert old_worker._thread.is_alive()

    telemetry.initialize(backend="jsonl", path=str(path2))
    new_worker = telemetry._worker
    assert new_worker is not None
    assert new_worker is not old_worker
    assert new_worker._thread.is_alive()
    assert not old_worker._thread.is_alive()


def test_initialize_failure_keeps_existing_pipeline(tmp_path):
    """A failed reinitialize attempt must not tear down a healthy pipeline."""
    path1 = tmp_path / "telemetry.jsonl"
    telemetry.initialize(backend="jsonl", path=str(path1))

    old_worker = telemetry._worker
    assert old_worker is not None
    assert old_worker._thread.is_alive()

    with pytest.raises(ValueError, match="Unknown backend type"):
        telemetry.initialize(backend="does-not-exist")

    assert telemetry._worker is old_worker
    assert telemetry._worker._thread.is_alive()


@requires_adk
def test_plugin_survives_reinit(tmp_path):
    """Adapters created before re-init should enqueue to the new queue."""
    import time

    path1 = tmp_path / "telemetry1.jsonl"
    path2 = tmp_path / "telemetry2.jsonl"

    telemetry.initialize(backend="jsonl", path=str(path1))
    plugin = telemetry.create_plugin()

    # Re-initialize with a different backend
    telemetry.initialize(backend="jsonl", path=str(path2))
    new_queue = telemetry._queue

    # Emit through the old plugin — should reach the NEW queue
    event = create_event("test_event", data={"after_reinit": True})
    plugin._queue.put_nowait(event)

    # Give the worker a moment to drain
    time.sleep(0.1)
    assert new_queue.get_stats()["enqueued"] >= 1


def test_initialize_misrouted_kwargs_warning(tmp_path, caplog):
    """initialize() must warn if it receives kwargs meant for other APIs (e.g. adapters)."""
    import logging

    path1 = tmp_path / "telemetry1.jsonl"

    # Valid kwargs should not emit a warning
    with caplog.at_level(logging.WARNING):
        telemetry.initialize(backend="jsonl", path=str(path1), queue_size=10, max_bytes=1000)
    assert not caplog.records

    caplog.clear()

    # Misrouted kwarg must trigger a warning
    with caplog.at_level(logging.WARNING):
        telemetry.initialize(backend="jsonl", path=str(path1), cost_threshold_usd=5)

    assert any("cost_threshold_usd" in record.message for record in caplog.records if record.levelname == "WARNING")


def test_misrouted_kwargs_warning_names_resolvable_apis(tmp_path, caplog):
    """Every `observra.<name>(...)` the warning recommends must exist at the top level (#92).

    The warning used to point at configure_redactor() and initialize_session()
    while neither was exported from the package, so following its advice failed.
    """
    import logging
    import re

    with caplog.at_level(logging.WARNING):
        telemetry.initialize(
            backend="jsonl",
            path=str(tmp_path / "telemetry.jsonl"),
            custom_patterns=[],
            session_id="s",
            cost_threshold_usd=1,
            pricing_config="pricing.json",
        )

    messages = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert messages, "misrouted kwargs must produce a warning"

    recommended = set(re.findall(r"observra\.([A-Za-z_]+)\(", " ".join(messages)))
    assert {"configure_redactor", "create_plugin", "initialize_session"} <= recommended
    for name in recommended:
        assert callable(getattr(telemetry, name, None)), (
            f"warning recommends observra.{name}() but observra.{name} is not exported"
        )


def test_configure_redactor_exported_and_applies_custom_patterns():
    """observra.configure_redactor must resolve at top level and affect cold-path events (#92)."""
    from observra.core.context import initialize_trace

    assert "configure_redactor" in telemetry.__all__
    assert telemetry.configure_redactor is telemetry.core.events.configure_redactor

    initialize_trace()
    try:
        telemetry.configure_redactor(custom_patterns=[(r"ACME_TOKEN_[A-Z0-9]+", "ACME_TOKEN")])
        event = create_event("model_error", error_message="auth failed with ACME_TOKEN_ABC123")
        assert "[REDACTED:ACME_TOKEN]" in event.data["error_message"]
        assert "ACME_TOKEN_ABC123" not in event.data["error_message"]
    finally:
        telemetry.configure_redactor()  # restore built-in patterns for other tests


# ── Public API Surface Stability ─────────────────────────────────────────────

_PUBLIC_API_STABLE_SURFACE = frozenset(
    {
        "initialize",
        "shutdown",
        "create_plugin",
        "create_logging_handler",
        "emit",
        "initialize_session",
        "configure_redactor",  # #92: warning guidance must be directly callable
        "get_stats",
        "get_metrics",  # Phase 38 OBS-01: stable self-metrics API
        "observability",  # Phase 38 OBS-01: observability module
        "TelemetryEvent",
        "StorageBackend",
        "ADKAdapter",
        "ClaudeAdapter",
        "OpenAIAdapter",
        "LangChainAdapter",
        "PydanticAIAdapter",
    }
)


def test_public_api_snapshot():
    """public.py __all__ matches the frozen v1.0 surface manifest (D-04)."""
    import observra.public as pub

    assert set(pub.__all__) == _PUBLIC_API_STABLE_SURFACE, (
        "Public API surface has drifted. Update _PUBLIC_API_STABLE_SURFACE deliberately if this change is intentional."
    )


def test_public_api_import_does_not_leak_framework_sdks():
    """Importing observra.public must not trigger framework SDK imports."""
    import sys

    before = set(sys.modules.keys())
    import observra.public  # noqa: F401

    after = set(sys.modules.keys())
    new_mods = after - before
    framework_modules = [
        m
        for m in new_mods
        if any(
            fw in m
            for fw in [
                "google.adk",
                "anthropic",
                "openai",
                "langchain",
                "pydantic_ai",
            ]
        )
    ]
    assert framework_modules == [], f"Framework modules leaked: {framework_modules}"
