"""Tests for the OpenTelemetry integration."""

import os
import subprocess
import sys

import pytest
from opentelemetry.metrics import CallbackOptions

from cronjob_scheduler import telemetry
from cronjob_scheduler.telemetry import (
    cronjob_duration,
    cronjob_executions,
    init_telemetry,
    record_last_run,
    shutdown_telemetry,
)


def _observe() -> dict[str, int]:
    """Run the gauge callback and return {job_id: value}."""
    result: dict[str, int] = {}
    for obs in telemetry._observe_last_run(CallbackOptions()):
        job_id = (obs.attributes or {})["cronjob.job_id"]
        assert isinstance(job_id, str)
        result[job_id] = int(obs.value)
    return result


def test_init_telemetry_disabled_without_endpoint(monkeypatch):
    """Telemetry stays a no-op when no OTLP endpoint is configured."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)

    assert init_telemetry() is False


def test_init_telemetry_disabled_via_flag(monkeypatch):
    """OTEL_SDK_DISABLED=true forces telemetry off even with an endpoint set."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")

    assert init_telemetry() is False


def test_instruments_are_safe_to_record_when_disabled():
    """Recording on the instruments never raises, even with no provider installed."""
    cronjob_executions.add(1, {"cronjob.status": "success"})
    cronjob_duration.record(0.5, {"cronjob.status": "success"})
    record_last_run("job", "container", "success")


def test_last_run_gauge_holds_status_until_next_run(monkeypatch):
    """The gauge reports 1 for a failed job and only clears once that job succeeds again."""
    monkeypatch.setattr(telemetry, "_last_run_state", {})

    record_last_run("job-a", "c1", "failure")
    record_last_run("job-b", "c1", "success")
    observed = _observe()
    assert observed == {"job-a": 1, "job-b": 0}

    # A later success on the same job — and only that — clears its failed state.
    record_last_run("job-a", "c1", "success")
    assert _observe()["job-a"] == 0


def test_last_run_gauge_prunes_jobs_no_longer_scheduled(monkeypatch):
    """State for a redeployed-away job (old container hash) is dropped at export time."""
    monkeypatch.setattr(telemetry, "_last_run_state", {})

    # Same logical job (job-18) under an old container hash whose last run failed, and the
    # live one after a redeploy under a new hash that is running healthy.
    record_last_run("old-job-18", "old-container", "failure")
    record_last_run("new-job-18", "new-container", "success")

    # Only the redeployed container's job is still scheduled.
    monkeypatch.setattr(telemetry, "_live_job_ids_provider", lambda: {"new-job-18"})

    # The orphaned old-hash series must no longer be emitted; the live one stays at 0.
    assert _observe() == {"new-job-18": 0}
    # Pruning is authoritative: the stale key is gone from the backing state entirely.
    assert ("old-job-18", "old-container") not in telemetry._last_run_state


def test_last_run_gauge_emits_full_state_when_provider_raises(monkeypatch):
    """A raising live-job-ids provider must not take down the gauge; skip pruning instead."""
    monkeypatch.setattr(telemetry, "_last_run_state", {})
    record_last_run("old-job-18", "old-container", "failure")
    record_last_run("new-job-18", "new-container", "success")

    def _boom() -> set[str]:
        raise RuntimeError("dictionary changed size during iteration")

    monkeypatch.setattr(telemetry, "_live_job_ids_provider", _boom)

    # No pruning happened, so the full state (including the stale entry) is still emitted,
    # and nothing propagated out of the callback.
    assert _observe() == {"old-job-18": 1, "new-job-18": 0}


def test_last_run_gauge_treats_every_non_success_as_failed(monkeypatch):
    """failure, timeout and error all map to 1; only success maps to 0."""
    monkeypatch.setattr(telemetry, "_last_run_state", {})

    for status in ("failure", "timeout", "error"):
        record_last_run("job", "c1", status)
        assert _observe()["job"] == 1, status

    record_last_run("job", "c1", "success")
    assert _observe()["job"] == 0


def test_shutdown_is_safe_without_init():
    """shutdown_telemetry is a no-op when telemetry was never initialised."""
    shutdown_telemetry()


def test_build_resource_defaults_service_name(monkeypatch):
    """A default service.name is set only when the environment does not provide one."""
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)

    resource = telemetry._build_resource()
    assert resource.attributes["service.name"] == "cronjob-scheduler"


def test_build_resource_respects_env_service_name(monkeypatch):
    """An explicit OTEL_SERVICE_NAME wins over the built-in default."""
    monkeypatch.setenv("OTEL_SERVICE_NAME", "scheduler")
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)

    resource = telemetry._build_resource()
    assert resource.attributes["service.name"] == "scheduler"


def test_emit_job_output_is_safe_when_disabled():
    """Emitting a job's output never raises with no logger provider installed."""
    telemetry.emit_job_output(
        "out", job_id="job", container_name="c", status="success", exit_code=0
    )


def test_output_logs_are_on_unless_the_logs_exporter_is_none(monkeypatch):
    """OTEL_LOGS_EXPORTER=none turns the job-output records off; anything else leaves them on."""
    monkeypatch.delenv("OTEL_LOGS_EXPORTER", raising=False)
    assert telemetry._output_logs_enabled() is True
    monkeypatch.setenv("OTEL_LOGS_EXPORTER", "otlp")
    assert telemetry._output_logs_enabled() is True
    monkeypatch.setenv("OTEL_LOGS_EXPORTER", " None ")
    assert telemetry._output_logs_enabled() is False


def test_a_logs_endpoint_alone_enables_telemetry(monkeypatch):
    """The signal-specific logs endpoint counts as a configured endpoint."""
    for name in (
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    ):
        monkeypatch.delenv(name, raising=False)
    assert telemetry._telemetry_endpoint() is None
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "https://example.invalid/v1/logs")
    assert telemetry._telemetry_endpoint() == "https://example.invalid/v1/logs"


INIT_SCRIPT = """
import os
from opentelemetry import _logs
from opentelemetry.sdk._logs import LoggerProvider
from cronjob_scheduler import telemetry

from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

assert telemetry.init_telemetry() is True
installed = isinstance(_logs.get_logger_provider(), LoggerProvider)
if installed:
    # The module-level output_logger was created before the provider existed. It must
    # reach the provider installed since, or every record would be dropped in silence.
    exported = InMemoryLogRecordExporter()
    telemetry._logger_provider.add_log_record_processor(SimpleLogRecordProcessor(exported))
    telemetry.emit_job_output("out", job_id="j", container_name="c", status="success", exit_code=0)
    assert [each.log_record.body for each in exported.get_finished_logs()] == ["out"]
print("logs on" if installed and telemetry._logger_provider is not None else "logs off", flush=True)
os._exit(0)  # no flush to the endpoint, which does not exist
"""


@pytest.mark.parametrize(("logs_exporter", "expected"), [(None, "logs on"), ("none", "logs off")])
def test_init_telemetry_installs_the_logger_provider(logs_exporter, expected):
    """init_telemetry() sets up the logs signal with the locked SDK, unless it is off."""
    # In a process of its own, because the global providers can be set only once.
    env = {name: value for name, value in os.environ.items() if not name.startswith("OTEL_")}
    env["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://127.0.0.1:9"
    if logs_exporter:
        env["OTEL_LOGS_EXPORTER"] = logs_exporter

    done = subprocess.run(
        [sys.executable, "-c", INIT_SCRIPT], env=env, capture_output=True, text=True, timeout=60
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == expected
