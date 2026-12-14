"""Tests for job executor."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from dateutil.rrule import HOURLY, rrule

from cronjob_scheduler import executor
from cronjob_scheduler.executor import (
    DEFAULT_SUCCESS_OUTPUT_CHARS,
    FAILURE_OUTPUT_CHARS,
    _head,
    _success_output_chars,
    _tail,
    execute_job,
)
from cronjob_scheduler.models import ANCHOR, Job


def create_test_job(job_id: str = "job1", command: str = "echo test") -> Job:
    """Helper to create a test job."""
    rule = rrule(HOURLY, dtstart=ANCHOR)
    return Job(
        id=job_id,
        container_id="container123",
        container_name="test-container",
        rrule=rule,
        command=command,
        next_run=ANCHOR,
    )


@pytest.mark.asyncio
async def test_execute_job_success(mocker):
    """Test successful job execution."""
    # Mock docker client
    mock_docker = MagicMock()
    mock_container = AsyncMock()
    mock_docker.containers.get = AsyncMock(return_value=mock_container)

    # Mock exec result with streaming output
    mock_msg = MagicMock()
    mock_msg.data = b"test output\n"

    mock_stream = AsyncMock()
    mock_stream.read_out = AsyncMock(side_effect=[mock_msg, None])

    mock_exec = AsyncMock()
    mock_exec.start = MagicMock(return_value=mock_stream)
    mock_exec.inspect = AsyncMock(return_value={"ExitCode": 0})
    mock_container.exec = AsyncMock(return_value=mock_exec)

    job = create_test_job(command="python test.py")

    exit_code = await execute_job(mock_docker, job)

    # Verify container.exec was called with correct command
    mock_docker.containers.get.assert_called_once_with("container123")
    mock_container.exec.assert_called_once()

    # Check the command was passed correctly
    call_args = mock_container.exec.call_args
    assert "python test.py" in str(call_args)

    assert exit_code == 0


@pytest.mark.asyncio
async def test_execute_job_failure(mocker):
    """Test job execution with non-zero exit code."""
    mock_docker = MagicMock()
    mock_container = AsyncMock()
    mock_docker.containers.get = AsyncMock(return_value=mock_container)

    # Mock exec result with failure
    mock_msg = MagicMock()
    mock_msg.data = b"error output\n"

    mock_stream = AsyncMock()
    mock_stream.read_out = AsyncMock(side_effect=[mock_msg, None])

    mock_exec = AsyncMock()
    mock_exec.start = MagicMock(return_value=mock_stream)
    mock_exec.inspect = AsyncMock(return_value={"ExitCode": 1})
    mock_container.exec = AsyncMock(return_value=mock_exec)

    job = create_test_job()

    exit_code = await execute_job(mock_docker, job)

    assert exit_code == 1


@pytest.mark.asyncio
async def test_execute_job_container_not_found(mocker):
    """Test execution when container doesn't exist."""
    mock_docker = MagicMock()

    # Simulate container not found
    from aiodocker.exceptions import DockerError

    mock_docker.containers.get = AsyncMock(
        side_effect=DockerError(status=404, data={"message": "No such container"})
    )

    job = create_test_job()

    exit_code = await execute_job(mock_docker, job)

    # Should return -1 or some error code
    assert exit_code == -1


@pytest.mark.asyncio
async def test_execute_job_exec_error(mocker):
    """Test execution when exec command fails."""
    mock_docker = MagicMock()
    mock_container = AsyncMock()
    mock_docker.containers.get = AsyncMock(return_value=mock_container)

    # Simulate exec error
    mock_container.exec = AsyncMock(side_effect=Exception("Exec failed"))

    job = create_test_job()

    exit_code = await execute_job(mock_docker, job)

    assert exit_code == -1


@pytest.mark.asyncio
async def test_execute_job_with_complex_command(mocker):
    """Test execution with complex shell command."""
    mock_docker = MagicMock()
    mock_container = AsyncMock()
    mock_docker.containers.get = AsyncMock(return_value=mock_container)

    mock_msg1 = MagicMock()
    mock_msg1.data = b"hello\n"
    mock_msg2 = MagicMock()
    mock_msg2.data = b"world\n"

    mock_stream = AsyncMock()
    mock_stream.read_out = AsyncMock(side_effect=[mock_msg1, mock_msg2, None])

    mock_exec = AsyncMock()
    mock_exec.start = MagicMock(return_value=mock_stream)
    mock_exec.inspect = AsyncMock(return_value={"ExitCode": 0})
    mock_container.exec = AsyncMock(return_value=mock_exec)

    job = create_test_job(command="bash -c 'echo hello && echo world'")

    exit_code = await execute_job(mock_docker, job)

    assert exit_code == 0
    mock_container.exec.assert_called_once()


def _make_recording_exec(exit_code: int = 0):
    """Build mocked docker/container/exec objects for a single execution."""
    mock_docker = MagicMock()
    mock_container = AsyncMock()
    mock_docker.containers.get = AsyncMock(return_value=mock_container)

    mock_msg = MagicMock()
    mock_msg.data = b"output\n"
    mock_stream = AsyncMock()
    mock_stream.read_out = AsyncMock(side_effect=[mock_msg, None])

    mock_exec = AsyncMock()
    mock_exec.start = MagicMock(return_value=mock_stream)
    mock_exec.inspect = AsyncMock(return_value={"ExitCode": exit_code})
    mock_container.exec = AsyncMock(return_value=mock_exec)
    return mock_docker, mock_container


@pytest.mark.asyncio
async def test_execute_job_injects_trace_context_into_exec_env(monkeypatch):
    """With an active recording span, the W3C trace context is passed to the exec env."""
    from opentelemetry.sdk.trace import TracerProvider

    import cronjob_scheduler.executor as executor_mod

    # Give the executor a real (recording) tracer so context injection produces a
    # traceparent. The executor imports `tracer` by value, so patch its own binding.
    provider = TracerProvider()
    monkeypatch.setattr(executor_mod, "tracer", provider.get_tracer("test"))

    mock_docker, mock_container = _make_recording_exec(exit_code=0)
    job = create_test_job(command="python sync.py")

    exit_code = await execute_job(mock_docker, job)

    assert exit_code == 0
    environment = mock_container.exec.call_args.kwargs["environment"]
    assert environment is not None
    assert "TRACEPARENT" in environment
    # W3C traceparent format: version-traceid-spanid-flags
    assert environment["TRACEPARENT"].count("-") == 3


@pytest.mark.asyncio
async def test_execute_job_no_trace_context_when_disabled(monkeypatch):
    """With telemetry disabled (no-op tracer), no trace env vars are injected."""
    from opentelemetry import trace

    import cronjob_scheduler.executor as executor_mod

    monkeypatch.setattr(executor_mod, "tracer", trace.get_tracer("noop"))

    mock_docker, mock_container = _make_recording_exec(exit_code=0)
    job = create_test_job(command="python sync.py")

    await execute_job(mock_docker, job)

    # No recording span -> empty carrier -> environment passed as None
    assert mock_container.exec.call_args.kwargs["environment"] is None


def test_tail_keeps_end_and_marks_truncation():
    """_tail returns the end of the text (where errors are) and flags truncation."""
    assert _tail("short output", 100) == "short output"

    long = "HEAD_NOISE" + "x" * (FAILURE_OUTPUT_CHARS + 500) + "TRACEBACK_END"
    out = _tail(long, FAILURE_OUTPUT_CHARS)
    assert "TRACEBACK_END" in out  # the tail (error) is kept
    assert "HEAD_NOISE" not in out  # the head (startup noise) is dropped
    assert out.startswith("…[truncated")


@pytest.mark.asyncio
async def test_execute_job_failure_logs_output_tail(caplog):
    """A failed job logs the tail of its output — the error — not just the head."""
    mock_docker = MagicMock()
    mock_container = AsyncMock()
    mock_docker.containers.get = AsyncMock(return_value=mock_container)

    # >200 chars of startup noise (what the old head-truncation showed), then the error.
    head = "INFO connecting to postgres...\n" * 40
    mock_msg = MagicMock()
    mock_msg.data = (head + "Traceback (most recent call last):\nRuntimeError: boom\n").encode()
    mock_stream = AsyncMock()
    mock_stream.read_out = AsyncMock(side_effect=[mock_msg, None])

    mock_exec = AsyncMock()
    mock_exec.start = MagicMock(return_value=mock_stream)
    mock_exec.inspect = AsyncMock(return_value={"ExitCode": 1})
    mock_container.exec = AsyncMock(return_value=mock_exec)

    with caplog.at_level("WARNING"):
        exit_code = await execute_job(mock_docker, create_test_job())

    assert exit_code == 1
    assert "RuntimeError: boom" in caplog.text  # the real error is now visible in the log


def _docker_running(output: str, exit_code: int = 0) -> MagicMock:
    """A Docker client whose one container prints ``output`` and exits with ``exit_code``."""
    mock_docker = MagicMock()
    mock_container = AsyncMock()
    mock_docker.containers.get = AsyncMock(return_value=mock_container)

    mock_msg = MagicMock()
    mock_msg.data = output.encode()
    mock_stream = AsyncMock()
    mock_stream.read_out = AsyncMock(side_effect=[mock_msg, None])

    mock_exec = AsyncMock()
    mock_exec.start = MagicMock(return_value=mock_stream)
    mock_exec.inspect = AsyncMock(return_value={"ExitCode": exit_code})
    mock_container.exec = AsyncMock(return_value=mock_exec)
    return mock_docker


def test_head_keeps_start_and_marks_truncation():
    """_head returns the start of the text (where a summary is) and flags truncation."""
    assert _head("short output", 100) == "short output"

    out = _head("SUMMARY_START" + "x" * 500 + "LATE_DETAIL", 100)
    assert out.startswith("SUMMARY_START")
    assert "LATE_DETAIL" not in out
    assert out.endswith("…[truncated to first 100 chars]")


def test_success_output_chars_default(monkeypatch):
    """Without the variable the limit is the default, which holds a summary of some lines."""
    monkeypatch.delenv("SUCCESS_OUTPUT_CHARS", raising=False)
    assert _success_output_chars() == DEFAULT_SUCCESS_OUTPUT_CHARS == 2000


def test_success_output_chars_from_environment(monkeypatch):
    """SUCCESS_OUTPUT_CHARS sets the limit; 0 is allowed."""
    monkeypatch.setenv("SUCCESS_OUTPUT_CHARS", " 500 ")
    assert _success_output_chars() == 500
    monkeypatch.setenv("SUCCESS_OUTPUT_CHARS", "0")
    assert _success_output_chars() == 0


@pytest.mark.parametrize("value", ["", "many", "-1", "1.5"])
def test_success_output_chars_refuses_a_value_that_is_no_count(monkeypatch, value):
    """A value that is not a whole number of 0 or more stops the scheduler at start."""
    monkeypatch.setenv("SUCCESS_OUTPUT_CHARS", value)
    with pytest.raises(ValueError, match="SUCCESS_OUTPUT_CHARS"):
        _success_output_chars()


@pytest.mark.asyncio
async def test_execute_job_success_logs_a_summary_longer_than_200_chars(caplog):
    """A successful job's summary of some hundred chars is logged whole, with no marker."""
    summary = "# sync\n\n" + "- figure: 12345\n" * 30 + "RESULT_AT_THE_END"
    assert 200 < len(summary) < DEFAULT_SUCCESS_OUTPUT_CHARS

    with caplog.at_level("INFO"):
        exit_code = await execute_job(_docker_running(summary), create_test_job())

    assert exit_code == 0
    assert "RESULT_AT_THE_END" in caplog.text
    assert "truncated" not in caplog.text


@pytest.mark.asyncio
async def test_execute_job_success_cuts_output_beyond_the_limit(caplog, monkeypatch):
    """Output beyond the limit is cut after its head, and the log says so."""
    monkeypatch.setattr(executor, "SUCCESS_OUTPUT_CHARS", 50)

    with caplog.at_level("INFO"):
        await execute_job(_docker_running("HEAD" + "x" * 500 + "LATE_DETAIL"), create_test_job())

    assert "Output: HEAD" in caplog.text
    assert "LATE_DETAIL" not in caplog.text
    assert "…[truncated to first 50 chars]" in caplog.text


@pytest.mark.asyncio
async def test_execute_job_success_logs_no_output_at_limit_zero(caplog, monkeypatch):
    """With the limit 0 a successful job is logged without any of its output."""
    monkeypatch.setattr(executor, "SUCCESS_OUTPUT_CHARS", 0)

    with caplog.at_level("INFO"):
        await execute_job(_docker_running("SECRET_LOOKING_OUTPUT"), create_test_job())

    assert "completed successfully (exit code: 0)" in caplog.text
    assert "SECRET_LOOKING_OUTPUT" not in caplog.text


@pytest.fixture
def exported_logs(monkeypatch):
    """Route the executor's job-output records and spans to in-memory SDK providers."""
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from cronjob_scheduler import telemetry

    logs = InMemoryLogRecordExporter()
    logger_provider = LoggerProvider(shutdown_on_exit=False)
    logger_provider.add_log_record_processor(SimpleLogRecordProcessor(logs))
    monkeypatch.setattr(telemetry, "output_logger", logger_provider.get_logger("test"))

    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider(shutdown_on_exit=False)
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    monkeypatch.setattr(executor, "tracer", tracer_provider.get_tracer("test"))

    return logs, spans


@pytest.mark.asyncio
async def test_execute_job_emits_its_output_as_a_log_record_of_the_run(exported_logs):
    """A successful job's output is one INFO record that carries the run's trace and span id."""
    from opentelemetry._logs import SeverityNumber

    logs, spans = exported_logs
    summary = "sync: created 3\n\n# Sync\n- complete: true"

    await execute_job(_docker_running(summary), create_test_job())

    [exported] = logs.get_finished_logs()
    record = exported.log_record
    [span] = spans.get_finished_spans()
    assert record.body == summary  # the whole multi-line output in one record
    assert record.severity_number == SeverityNumber.INFO
    assert dict(record.attributes) == {
        "cronjob.job_id": "job1",
        "cronjob.container_name": "test-container",
        "cronjob.status": "success",
        "cronjob.exit_code": 0,
    }
    assert record.trace_id == span.context.trace_id
    assert record.span_id == span.context.span_id


@pytest.mark.asyncio
async def test_execute_job_emits_a_failed_jobs_output_tail_as_a_warning(exported_logs):
    """A failed job's record is WARN and holds the tail of the output, where the error is."""
    from opentelemetry._logs import SeverityNumber

    logs, _ = exported_logs
    output = "noise\n" * 2000 + "RuntimeError: boom"

    await execute_job(_docker_running(output, exit_code=1), create_test_job())

    [exported] = logs.get_finished_logs()
    record = exported.log_record
    assert record.severity_number == SeverityNumber.WARN
    assert record.body.startswith("…[truncated to last")
    assert record.body.endswith("RuntimeError: boom")
    assert record.attributes["cronjob.status"] == "failure"
    assert record.attributes["cronjob.exit_code"] == 1


@pytest.mark.asyncio
async def test_execute_job_emits_no_record_for_a_job_that_printed_nothing(exported_logs):
    """No output, no record: the run's span already says that the job ran."""
    logs, spans = exported_logs
    mock_docker = _docker_running("")
    stream = mock_docker.containers.get.return_value.exec.return_value.start.return_value
    stream.read_out = AsyncMock(side_effect=[None])

    await execute_job(mock_docker, create_test_job())

    assert logs.get_finished_logs() == ()
    assert len(spans.get_finished_spans()) == 1


@pytest.mark.asyncio
async def test_execute_job_emits_no_record_at_limit_zero(exported_logs, monkeypatch):
    """SUCCESS_OUTPUT_CHARS=0 keeps a successful job's output out of the records too."""
    logs, _ = exported_logs
    monkeypatch.setattr(executor, "SUCCESS_OUTPUT_CHARS", 0)

    await execute_job(_docker_running("SECRET_LOOKING_OUTPUT"), create_test_job())

    assert logs.get_finished_logs() == ()


@pytest.mark.asyncio
async def test_execute_job_cuts_the_record_like_the_log_line(exported_logs, monkeypatch):
    """The record holds the same cut output as the scheduler's own log line."""
    logs, _ = exported_logs
    monkeypatch.setattr(executor, "SUCCESS_OUTPUT_CHARS", 50)

    await execute_job(_docker_running("HEAD" + "x" * 500 + "LATE_DETAIL"), create_test_job())

    [exported] = logs.get_finished_logs()
    assert exported.log_record.body.startswith("HEAD")
    assert exported.log_record.body.endswith("…[truncated to first 50 chars]")
