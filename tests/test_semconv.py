"""Tests for lyte.telemetry.semconv (stdlib-first semconv validator + OTLP/JSON exporter).

The module is deliberately dependency-free, so these tests run with or without
the app's third-party packages: they import the module by package when possible
and fall back to a direct file load so the stdlib-only contract stays proven.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SEMCONV_FILE = REPO_ROOT / "lyte" / "telemetry" / "semconv.py"

GOOD_RESOURCE = {"service.name": "szl-lyte-enterprise", "service.version": "4.0.2"}
GOOD_SPAN = {
    "traceId": "0af7651916cd43dd8448eb211c80319c",
    "spanId": "b7ad6b7169203331",
    "name": "lyte.operation",
    "kind": 1,
    "startTimeUnixNano": "1700000000000000000",
    "endTimeUnixNano": "1700000000000100000",
    "attributes": {"operation.outcome": "success", "attempt.count": 2, "flag.on": True},
}


def _load_module():
    try:
        from lyte.telemetry import semconv  # noqa: F401

        return semconv
    except ImportError:
        spec = importlib.util.spec_from_file_location("lyte.telemetry.semconv", SEMCONV_FILE)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module


semconv = _load_module()


def _expect_violation(fn, label):
    try:
        fn()
    except semconv.SemconvViolation:
        return
    raise AssertionError(f"expected SemconvViolation for {label}")


def test_self_test_passes():
    assert semconv.self_test() == 0


def test_no_stomp_of_existing_telemetry_symbols():
    """The module must not shadow any symbol already exported by lyte.telemetry."""
    existing = {
        "LyteMetrics",
        "OperationObservation",
        "TelemetryConfig",
        "TelemetryRuntime",
        "build_tracer_provider",
        "configure_telemetry",
        "instrument_fastapi",
        "operation_span",
        "safe_telemetry_attributes",
        "setup_telemetry",
        "structured_log_event",
    }
    assert set(semconv.__all__).isdisjoint(existing)
    assert not (set(dir(semconv)) & existing)


def test_valid_span_exports_otlp_json():
    request = semconv.build_otlp_trace_request([GOOD_SPAN], resource=GOOD_RESOURCE)
    assert request["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"] == "lyte.operation"
    resource_attributes = request["resourceSpans"][0]["resource"]["attributes"]
    keys = [item["key"] for item in resource_attributes]
    assert keys == sorted(keys)
    span = request["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    values = {item["key"]: item["value"] for item in span["attributes"]}
    assert values["attempt.count"] == {"intValue": "2"}
    assert values["flag.on"] == {"boolValue": True}


def test_attribute_key_grammar_rejected():
    _expect_violation(
        lambda: semconv.validate_attributes({"bad key!": "x"}), "attribute key grammar"
    )
    _expect_violation(lambda: semconv.validate_attributes({"": "x"}), "empty attribute key")


def test_secret_bearing_keys_rejected():
    _expect_violation(lambda: semconv.validate_attributes({"user.token": "x"}), "qualified token")
    _expect_violation(lambda: semconv.validate_attributes({"apiKey": "x"}), "compact api key")


def test_oversize_string_rejected():
    _expect_violation(lambda: semconv.validate_attributes({"note": "x" * 513}), "oversize string")


def test_attribute_limit_rejected():
    _expect_violation(
        lambda: semconv.validate_attributes({f"key{i}": i for i in range(65)}), "attribute limit"
    )


def test_non_scalar_value_rejected():
    _expect_violation(lambda: semconv.validate_attributes({"nested": {"deep": 1}}), "non scalar")
    _expect_violation(lambda: semconv.validate_attributes({"nan": float("inf")}), "non finite")


def test_resource_requires_service_attributes():
    _expect_violation(lambda: semconv.validate_resource({"service.name": "x"}), "missing version")
    _expect_violation(lambda: semconv.validate_resource({"service.version": "1"}), "missing name")
    _expect_violation(lambda: semconv.validate_resource({"service.name": ""}), "blank name")


def test_span_id_and_time_rules():
    bad_id = dict(GOOD_SPAN, traceId="XYZ")
    _expect_violation(
        lambda: semconv.build_otlp_trace_request([bad_id], resource=GOOD_RESOURCE),
        "malformed trace id",
    )
    for field, value in (("traceId", "0" * 32), ("spanId", "0" * 16)):
        zero_id = dict(GOOD_SPAN, **{field: value})
        _expect_violation(
            lambda zero_id=zero_id: semconv.build_otlp_trace_request(
                [zero_id], resource=GOOD_RESOURCE
            ),
            f"all-zero {field}",
        )
    bad_kind = dict(GOOD_SPAN, kind=9)
    _expect_violation(
        lambda: semconv.build_otlp_trace_request([bad_kind], resource=GOOD_RESOURCE),
        "unknown span kind",
    )
    regressed = dict(GOOD_SPAN, endTimeUnixNano="1699999999999999999")
    _expect_violation(
        lambda: semconv.build_otlp_trace_request([regressed], resource=GOOD_RESOURCE),
        "time regression",
    )
    _expect_violation(
        lambda: semconv.build_otlp_trace_request([], resource=GOOD_RESOURCE), "empty batch"
    )


def test_span_status_code_enum():
    for code in (0, 1, 2):
        span = semconv.validate_span(dict(GOOD_SPAN, status={"code": code}))
        assert span["status"]["code"] == code
    for code in (-1, 3, True):
        _expect_violation(
            lambda code=code: semconv.validate_span(dict(GOOD_SPAN, status={"code": code})),
            f"invalid span status code {code!r}",
        )


def test_log_record_rules():
    good = {"timeUnixNano": "1700000000000000000", "severityText": "INFO", "body": "hello"}
    request = semconv.build_otlp_logs_request([good], resource=GOOD_RESOURCE)
    record = request["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    assert record["body"] == {"stringValue": "hello"}
    _expect_violation(
        lambda: semconv.build_otlp_logs_request(
            [{"severityNumber": 99, "body": "x"}], resource=GOOD_RESOURCE
        ),
        "severity range",
    )
    _expect_violation(
        lambda: semconv.build_otlp_logs_request(
            [{"body": {"deep": "x"}}], resource=GOOD_RESOURCE
        ),
        "non string body",
    )
    _expect_violation(
        lambda: semconv.build_otlp_logs_request([{}], resource=GOOD_RESOURCE), "empty record"
    )


def test_payload_requires_spans_or_logs():
    _expect_violation(lambda: semconv.validate_telemetry_payload({}), "empty payload")


def test_deterministic_dumps():
    first = semconv.dumps(semconv.build_otlp_trace_request([GOOD_SPAN], resource=GOOD_RESOURCE))
    second = semconv.dumps(semconv.build_otlp_trace_request([GOOD_SPAN], resource=GOOD_RESOURCE))
    assert first == second
    assert json.loads(first)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"]


def _otel_sdk_available():
    """Probe for the OTel SDK without an import statement: the dependency
    contract classifies module paths, and a bare ``import opentelemetry`` is
    unclassified (the namespace is matched by module path, never bare)."""
    try:
        return importlib.util.find_spec("opentelemetry.sdk") is not None
    except ImportError:
        return False


def test_exporter_factory_is_honest_about_the_sdk():
    if _otel_sdk_available():
        exporter = semconv.make_otlp_span_exporter(GOOD_RESOURCE)
        assert callable(exporter.export)
    else:
        try:
            semconv.make_otlp_span_exporter(GOOD_RESOURCE)
        except RuntimeError as exc:
            assert "opentelemetry-sdk" in str(exc)
        else:
            raise AssertionError("expected an honest RuntimeError without the SDK")


def test_sdk_exporter_preserves_status_code_without_error_description():
    """The optional SDK adapter must not turn ERROR into an unlabelled span."""
    if not _otel_sdk_available():
        return

    from types import SimpleNamespace

    from opentelemetry.sdk.trace.export import SpanExportResult
    from opentelemetry.trace.status import Status, StatusCode

    exporter = semconv.make_otlp_span_exporter(GOOD_RESOURCE)
    context = SimpleNamespace(
        trace_id=int(GOOD_SPAN["traceId"], 16),
        span_id=int(GOOD_SPAN["spanId"], 16),
    )
    for code in (StatusCode.UNSET, StatusCode.OK, StatusCode.ERROR):
        span = SimpleNamespace(
            context=context,
            name=GOOD_SPAN["name"],
            kind=GOOD_SPAN["kind"],
            start_time=int(GOOD_SPAN["startTimeUnixNano"]),
            end_time=int(GOOD_SPAN["endTimeUnixNano"]),
            attributes=GOOD_SPAN["attributes"],
            status=Status(code, "private error detail" if code is StatusCode.ERROR else None),
        )
        assert exporter.export([span]) == SpanExportResult.SUCCESS
        payload = exporter.exported_payloads[-1]
        projected = json.loads(payload)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        assert projected["status"] == {"code": code.value}
        assert "private error detail" not in payload

    for status in (None, "absent"):
        values = {key: value for key, value in vars(span).items() if key != "status"}
        if status is None:
            values["status"] = None
        no_status = SimpleNamespace(**values)
        assert exporter.export([no_status]) == SpanExportResult.SUCCESS
        projected = json.loads(exporter.exported_payloads[-1])
        assert "status" not in projected["resourceSpans"][0]["scopeSpans"][0]["spans"][0]

    count = len(exporter.exported_payloads)
    malformed = SimpleNamespace(**{**vars(span), "status": SimpleNamespace()})
    assert exporter.export([malformed]) == SpanExportResult.FAILURE
    assert len(exporter.exported_payloads) == count

    invalid = SimpleNamespace(**{**vars(span), "status": SimpleNamespace(status_code=3)})
    assert exporter.export([invalid]) == SpanExportResult.FAILURE
    assert len(exporter.exported_payloads) == count


def test_cli_runs_self_test_standalone():
    """python lyte/telemetry/semconv.py --self-test must pass with stdlib only."""
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SEMCONV_FILE), "--self-test"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SELF_TEST PASS" in result.stdout


def test_cli_validate_payload():
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        payload = {
            "resource": GOOD_RESOURCE,
            "spans": [GOOD_SPAN],
            "logRecords": [{"timeUnixNano": "1700000000000000000", "body": "hello"}],
        }
        good_file = root / "good.json"
        good_file.write_text(json.dumps(payload), encoding="utf-8")
        out_file = root / "otlp.json"
        assert semconv.main(["--validate", str(good_file), "--out", str(out_file)]) == 0
        assert json.loads(out_file.read_text(encoding="utf-8"))["trace"]

        bad_file = root / "bad.json"
        bad_file.write_text(
            json.dumps({"resource": GOOD_RESOURCE, "spans": [{"name": "x"}]}), encoding="utf-8"
        )
        assert semconv.main(["--validate", str(bad_file)]) == 1

        assert semconv.main(["--validate", str(root / "missing.json")]) == 2
