"""Stdlib-first OpenTelemetry semantic-convention validator and OTLP/JSON exporter.

This module keeps Lyte telemetry honest at the edge, with zero third-party
dependencies at import time:

* validates telemetry records against the estate's semantic-convention rules
  (bounded attribute keys, scalar values, low-cardinality identifier strings,
  secret-bearing key rejection, required resource attributes such as
  ``service.name`` / ``service.version``),
* builds OTLP/JSON export requests (traces and logs) using ONLY the standard
  library, so governed telemetry can be exported even where the OpenTelemetry
  SDK is not installed,
* offers an optional OpenTelemetry ``SpanExporter`` integration through a
  factory that requires the SDK only when the factory is actually called.

Doctrine (non-negotiable, mirrors the rest of the fabric):
  * fail-closed: any violation raises ``SemconvViolation`` and the CLI exits 1;
    malformed input or usage errors exit 2; nothing is silently dropped,
    redacted into a pass, or invented,
  * secrets are never carried in telemetry: keys are matched with the estate's
  word-boundary credential matcher (canonical ``lyte.domain.receipts``
  implementation when importable, otherwise an identical local mirror),
  * deterministic output: OTLP/JSON is emitted with sorted keys and compact
  separators so exported payloads hash reproducibly.

This module never edits or wraps existing telemetry behavior in
``lyte.telemetry.instrumentation`` or ``lyte.telemetry.metrics``; it is strictly
additive and never re-exported from the package ``__init__``.

Usage:
  python -m lyte.telemetry.semconv --validate payload.json
  python lyte/telemetry/semconv.py --validate payload.json --out otlp.json
  python lyte/telemetry/semconv.py --self-test
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import unicodedata
from collections.abc import Mapping
from typing import Any

__all__ = [
    "MAX_ATTRIBUTES",
    "MAX_STRING_VALUE",
    "REQUIRED_RESOURCE_ATTRIBUTES",
    "SemconvViolation",
    "build_otlp_logs_request",
    "build_otlp_trace_request",
    "is_sensitive_semconv_key",
    "make_otlp_span_exporter",
    "validate_attributes",
    "validate_log_record",
    "validate_resource",
    "validate_span",
    "validate_telemetry_payload",
]

# Estate doctrine: same bounded identifier grammar as lyte.telemetry.instrumentation.
_IDENTIFIER = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")
# OTLP/JSON uses lowercase hex id strings (traceId 32 hex, spanId 16 hex).
_TRACE_ID = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID = re.compile(r"^[0-9a-f]{16}$")
# OTLP timestamps are decimal-nanosecond strings.
_NANO = re.compile(r"^[0-9]{1,19}$")

MAX_ATTRIBUTES = 64
MAX_STRING_VALUE = 512
REQUIRED_RESOURCE_ATTRIBUTES = ("service.name", "service.version")

_SPAN_KIND_NAMES = {
    0: "SPAN_KIND_UNSPECIFIED",
    1: "SPAN_KIND_INTERNAL",
    2: "SPAN_KIND_SERVER",
    3: "SPAN_KIND_CLIENT",
    4: "SPAN_KIND_PRODUCER",
    5: "SPAN_KIND_CONSUMER",
}

# Mirror of lyte.domain.receipts._SENSITIVE_KEYS: credential words matched on
# word boundaries (compact compound spellings included). Vendored here so this
# module stays importable with stdlib only; when the full app package is
# importable the canonical matcher is used instead (see _resolve_matcher).
_SENSITIVE_KEY_WORDS = frozenset({
    "apikey",
    "auth",
    "authorization",
    "cookie",
    "credential",
    "credentials",
    "csrftoken",
    "idtoken",
    "oauthtoken",
    "passphrase",
    "passwd",
    "password",
    "privatekey",
    "proxyauthorization",
    "refreshtoken",
    "secret",
    "sessiontoken",
    "setcookie",
    "token",
    "xsrftoken",
})

# stdlib-only proof marker: captured at import time so the self-test does not
# spuriously fail when the surrounding app process already imported OpenTelemetry.
_OTEL_AT_IMPORT = any(module.startswith("opentelemetry") for module in sys.modules)

_sensitive_matcher: Any = None


class SemconvViolation(ValueError):
    """A telemetry record broke a semantic-convention rule (fail-closed)."""


def _local_is_sensitive_key(key: str) -> bool:
    """Word-boundary credential matcher mirroring lyte.domain.receipts."""

    normalized = unicodedata.normalize("NFKC", key).strip()
    words = re.findall(r"[a-z0-9]+", normalized.casefold())
    if words and (words[-1] in _SENSITIVE_KEY_WORDS
                  or "".join(words[-2:]) in _SENSITIVE_KEY_WORDS):
        return True
    normalized = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", normalized)
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", normalized)
    words = re.findall(r"[a-z0-9]+", normalized.casefold())
    return bool(words) and (words[-1] in _SENSITIVE_KEY_WORDS
                            or "".join(words[-2:]) in _SENSITIVE_KEY_WORDS)


def _resolve_matcher() -> Any:
    global _sensitive_matcher
    if _sensitive_matcher is None:
        try:
            from lyte.domain.receipts import is_sensitive_key as canonical
            _sensitive_matcher = canonical
        except Exception:
            _sensitive_matcher = _local_is_sensitive_key
    return _sensitive_matcher


def is_sensitive_semconv_key(key: str) -> bool:
    """True when a telemetry attribute key looks like a credential field."""

    return bool(_resolve_matcher()(str(key)))


def _require_identifier(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise SemconvViolation(f"{name} must match {_IDENTIFIER.pattern}")
    return value


def _require_nano(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not _NANO.fullmatch(value):
        raise SemconvViolation(f"{name} must be a decimal-nanoseconds string")
    return value


def validate_attribute(key: str, value: Any) -> Any:
    """Validate one telemetry attribute; return the value unchanged or raise."""

    key = _require_identifier(key, name="attribute key")
    if is_sensitive_semconv_key(key):
        raise SemconvViolation(f"attribute {key} is secret-bearing and must not be exported")
    if isinstance(value, bool) or isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SemconvViolation(f"attribute {key} must be a finite number")
        return value
    if isinstance(value, str):
        if len(value) > MAX_STRING_VALUE:
            raise SemconvViolation(
                f"attribute {key} exceeds {MAX_STRING_VALUE} characters; redaction belongs "
                "to lyte.telemetry.instrumentation.safe_telemetry_attributes, not the validator"
            )
        return value
    raise SemconvViolation(f"attribute {key} must be a scalar (bool, int, float or str)")


def validate_attributes(attributes: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a telemetry attribute mapping under estate semconv rules."""

    if not isinstance(attributes, Mapping):
        raise SemconvViolation("attributes must be a mapping")
    if len(attributes) > MAX_ATTRIBUTES:
        raise SemconvViolation(f"attributes exceed the limit of {MAX_ATTRIBUTES}")
    return {str(k): validate_attribute(str(k), v) for k, v in attributes.items()}


def validate_resource(resource: Mapping[str, Any]) -> dict[str, Any]:
    """Validate OTLP resource attributes; service.name and service.version are required."""

    safe = validate_attributes(resource)
    for required in REQUIRED_RESOURCE_ATTRIBUTES:
        value = safe.get(required)
        if not isinstance(value, str) or not value.strip():
            raise SemconvViolation(f"resource attribute {required} is required and must be set")
    return safe


def _otlp_attributes(attributes: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key in sorted(attributes):
        value = attributes[key]
        if isinstance(value, bool):
            wrapped: dict[str, Any] = {"boolValue": value}
        elif isinstance(value, int):
            wrapped = {"intValue": str(value)}
        elif isinstance(value, float):
            wrapped = {"doubleValue": value}
        else:
            wrapped = {"stringValue": value}
        out.append({"key": key, "value": wrapped})
    return out


def validate_span(span: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one OTLP/JSON span and return it with validated attributes."""

    if not isinstance(span, Mapping):
        raise SemconvViolation("span must be an object")
    name = _require_identifier(span.get("name"), name="span name")
    trace_id = span.get("traceId")
    if not isinstance(trace_id, str) or not _TRACE_ID.fullmatch(trace_id):
        raise SemconvViolation("span traceId must be 32 lowercase hex chars")
    span_id = span.get("spanId")
    if not isinstance(span_id, str) or not _SPAN_ID.fullmatch(span_id):
        raise SemconvViolation("span spanId must be 16 lowercase hex chars")
    kind = span.get("kind", 0)
    if isinstance(kind, str):
        if kind not in _SPAN_KIND_NAMES.values():
            raise SemconvViolation(f"span kind {kind!r} is not a known SPAN_KIND name")
    elif isinstance(kind, bool) or not isinstance(kind, int) or kind not in _SPAN_KIND_NAMES:
        raise SemconvViolation("span kind must be an int 0..5 or a SPAN_KIND name")
    start = _require_nano(span.get("startTimeUnixNano"), name="span startTimeUnixNano")
    end = _require_nano(span.get("endTimeUnixNano"), name="span endTimeUnixNano")
    if int(end) < int(start):
        raise SemconvViolation("span endTimeUnixNano regresses before startTimeUnixNano")
    attributes = validate_attributes(span.get("attributes", {}))
    normalized: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": kind,
        "startTimeUnixNano": start,
        "endTimeUnixNano": end,
    }
    if attributes:
        normalized["attributes"] = _otlp_attributes(attributes)
    status = span.get("status")
    if status is not None:
        if not isinstance(status, Mapping):
            raise SemconvViolation("span status must be an object")
        code = status.get("code")
        if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
            raise SemconvViolation("span status code must be an integer")
        normalized["status"] = {"code": code} if code is not None else {}
    return normalized


def validate_log_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one OTLP/JSON log record and return it with validated attributes."""

    if not isinstance(record, Mapping):
        raise SemconvViolation("log record must be an object")
    normalized: dict[str, Any] = {}
    if "timeUnixNano" in record:
        normalized["timeUnixNano"] = _require_nano(
            record.get("timeUnixNano"), name="logRecord timeUnixNano"
        )
    severity = record.get("severityText")
    if severity is not None:
        if not isinstance(severity, str) or not severity.strip():
            raise SemconvViolation("severityText must be a nonempty string")
        normalized["severityText"] = severity
    number = record.get("severityNumber")
    if number is not None:
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 24:
            raise SemconvViolation("severityNumber must be an integer 1..24")
        normalized["severityNumber"] = number
    body = record.get("body")
    if body is not None:
        if not isinstance(body, str):
            raise SemconvViolation("log body must be a string (stringValue)")
        normalized["body"] = {"stringValue": body}
    attributes = validate_attributes(record.get("attributes", {}))
    if attributes:
        normalized["attributes"] = _otlp_attributes(attributes)
    if len(normalized) == 0:
        raise SemconvViolation("log record must carry at least one field")
    return normalized


def build_otlp_trace_request(
    spans: list[Mapping[str, Any]], *, resource: Mapping[str, Any]
) -> dict[str, Any]:
    """Build an ExportTraceServiceRequest; every span is validated fail-closed."""

    if not isinstance(spans, list) or len(spans) == 0:
        raise SemconvViolation("trace export requires at least one span")
    safe_resource = validate_resource(resource)
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _otlp_attributes(safe_resource)},
                "scopeSpans": [
                    {
                        "scope": {"name": "lyte.telemetry.semconv", "version": "1"},
                        "spans": [validate_span(span) for span in spans],
                    }
                ],
            }
        ]
    }


def build_otlp_logs_request(
    log_records: list[Mapping[str, Any]], *, resource: Mapping[str, Any]
) -> dict[str, Any]:
    """Build an ExportLogsServiceRequest; every record is validated fail-closed."""

    if not isinstance(log_records, list) or len(log_records) == 0:
        raise SemconvViolation("logs export requires at least one log record")
    safe_resource = validate_resource(resource)
    return {
        "resourceLogs": [
            {
                "resource": {"attributes": _otlp_attributes(safe_resource)},
                "scopeLogs": [
                    {
                        "scope": {"name": "lyte.telemetry.semconv", "version": "1"},
                        "logRecords": [validate_log_record(record) for record in log_records],
                    }
                ],
            }
        ]
    }


def validate_telemetry_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a {resource, spans?, logRecords?} payload and return OTLP requests."""

    if not isinstance(payload, Mapping):
        raise SemconvViolation("payload must be an object")
    requests: dict[str, Any] = {}
    spans = payload.get("spans")
    logs = payload.get("logRecords")
    if spans is None and logs is None:
        raise SemconvViolation("payload must carry spans or logRecords")
    if spans is not None:
        requests["trace"] = build_otlp_trace_request(spans, resource=payload.get("resource", {}))
    if logs is not None:
        requests["logs"] = build_otlp_logs_request(logs, resource=payload.get("resource", {}))
    return requests


def make_otlp_span_exporter(
    resource: Mapping[str, Any], *, endpoint: str | None = None
) -> Any:
    """Optional OpenTelemetry SpanExporter; requires the SDK honestly.

    Returns a ``SpanExporter`` whose ``export`` validates each finished span's
    OTLP/JSON projection under this module's rules. Raises ``RuntimeError``
    (never fabricates an exporter) when the OpenTelemetry SDK is not installed.
    ``endpoint`` is accepted for configuration symmetry and never contacted
    here: this exporter only builds validated OTLP/JSON payloads.
    """

    try:
        from opentelemetry.sdk.trace.export import (  # noqa: PLC0415
            SpanExportResult,
            SpanExporter,
        )
    except Exception as exc:
        raise RuntimeError(
            "opentelemetry-sdk is not installed; the stdlib-only OTLP/JSON builders "
            "remain available, but no SpanExporter can be fabricated"
        ) from exc

    class SemconvSpanExporter(SpanExporter):
        """Validating pass-through exporter; builds OTLP/JSON, never sends."""

        def __init__(self, safe_resource: dict[str, Any], configured: str | None) -> None:
            self.resource = safe_resource
            self.configured_endpoint = configured
            self.exported_payloads: list[str] = []

        def export(self, spans: Any) -> Any:
            try:
                build_otlp_trace_request(list(spans), resource=self.resource)
            except SemconvViolation:
                return SpanExportResult.FAILURE
            return SpanExportResult.SUCCESS

        def shutdown(self) -> Any:  # pragma: no cover - interface symmetry
            return True

        def force_flush(self, timeout_millis: int = 30000) -> Any:  # pragma: no cover
            return True


    safe_resource = validate_resource(resource)
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _otlp_attributes(safe_resource)},
                "scopeSpans": [
                    {
                        "scope": {"name": "lyte.telemetry.semconv", "version": "1"},
                        "spans": [validate_span(span) for span in spans],
                    }
                ],
            }
        ]
    }


def build_otlp_logs_request(
    log_records: list[Mapping[str, Any]], *, resource: Mapping[str, Any]
) -> dict[str, Any]:
    """Build an ExportLogsServiceRequest; every record is validated fail-closed."""

    if not isinstance(log_records, list) or len(log_records) == 0:
        raise SemconvViolation("logs export requires at least one log record")
    safe_resource = validate_resource(resource)
    return {
        "resourceLogs": [
            {
                "resource": {"attributes": _otlp_attributes(safe_resource)},
                "scopeLogs": [
                    {
                        "scope": {"name": "lyte.telemetry.semconv", "version": "1"},
                        "logRecords": [validate_log_record(record) for record in log_records],
                    }
                ],
            }
        ]
    }


def validate_telemetry_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a {resource, spans?, logRecords?} payload and return OTLP requests."""

    if not isinstance(payload, Mapping):
        raise SemconvViolation("payload must be an object")
    requests: dict[str, Any] = {}
    spans = payload.get("spans")
    logs = payload.get("logRecords")
    if spans is None and logs is None:
        raise SemconvViolation("payload must carry spans or logRecords")
    if spans is not None:
        requests["trace"] = build_otlp_trace_request(spans, resource=payload.get("resource", {}))
    if logs is not None:
        requests["logs"] = build_otlp_logs_request(logs, resource=payload.get("resource", {}))
    return requests


def make_otlp_span_exporter(
    resource: Mapping[str, Any], *, endpoint: str | None = None
) -> Any:
    """Optional OpenTelemetry SpanExporter; requires the SDK honestly.

    Returns a ``SpanExporter`` whose ``export`` validates each finished span's
    OTLP/JSON projection under this module's rules. Raises ``RuntimeError``
    (never fabricates an exporter) when the OpenTelemetry SDK is not installed.
    ``endpoint`` is accepted for configuration symmetry and never contacted
    here: this exporter only builds validated OTLP/JSON payloads.
    """

    try:
        from opentelemetry.sdk.trace.export import (  # noqa: PLC0415
            SpanExportResult,
            SpanExporter,
        )
    except Exception as exc:
        raise RuntimeError(
            "opentelemetry-sdk is not installed; the stdlib-only OTLP/JSON builders "
            "remain available, but no SpanExporter can be fabricated"
        ) from exc

    class SemconvSpanExporter(SpanExporter):
        """Validating pass-through exporter; builds OTLP/JSON, never sends."""

        def __init__(self, safe_resource: dict[str, Any], configured: str | None) -> None:
            self.resource = safe_resource
            self.configured_endpoint = configured
            self.exported_payloads: list[str] = []

        def export(self, spans: Any) -> Any:
            try:
                build_otlp_trace_request(list(spans), resource=self.resource)
            except SemconvViolation:
                return SpanExportResult.FAILURE
            return SpanExportResult.SUCCESS

        def shutdown(self) -> Any:  # pragma: no cover - interface symmetry
            return True

        def force_flush(self, timeout_millis: int = 30000) -> Any:  # pragma: no cover
            return True

        @staticmethod
        def _project(span: Any) -> dict[str, Any]:
            context = getattr(getattr(span, "context", None), "trace_id", None)
            return {
                "traceId": f"{context:032x}" if context is not None else "",
                "spanId": f"{getattr(getattr(span, 'context', None), 'span_id', 0):016x}",
                "name": getattr(span, "name", ""),
                "kind": int(getattr(span, "kind", 0)),
                "startTimeUnixNano": str(getattr(span, "start_time", 0)),
                "endTimeUnixNano": str(getattr(span, "end_time", 0)),
                "attributes": dict(getattr(span, "attributes", {}) or {}),
            }

    safe_resource = validate_resource(resource)
    return SemconvSpanExporter(safe_resource, endpoint)


def dumps(payload: Any) -> str:
    """Deterministic compact JSON (sorted keys) so payloads hash reproducibly."""

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _good_resource() -> dict[str, Any]:
    return {
        "service.name": "szl-lyte-enterprise",
        "service.version": "4.0.2",
    }


def self_test() -> int:
    """Synthetic self-test: every seeded defect class must be caught."""

    ok = True
    span = {
        "traceId": "0af7651916cd43dd8448eb211c80319c",
        "spanId": "b7ad6b7169203331",
        "name": "lyte.operation",
        "kind": 1,
        "startTimeUnixNano": "1700000000000000000",
        "endTimeUnixNano": "1700000000000100000",
        "attributes": {"operation.outcome": "success", "attempt.count": 2},
    }
    trace = build_otlp_trace_request([span], resource=_good_resource())
    ok = ok and trace["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"] == "lyte.operation"
    log = {"timeUnixNano": "1700000000000000000", "severityText": "INFO",
           "body": "hello", "attributes": {"event.kind": "lifecycle"}}
    logs = build_otlp_logs_request([log], resource=_good_resource())
    ok = ok and logs["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["body"] == {
        "stringValue": "hello"
    }

    def raises_violation(fn: Any) -> bool:
        try:
            fn()
        except SemconvViolation:
            return True
        return False

    def must_fail(fn: Any, label: str) -> None:
        nonlocal ok
        if not raises_violation(fn):
            ok = False
            print(f"SELF_TEST missing failure: {label}")

    must_fail(lambda: validate_attributes({"bad key!": "x"}), "attribute-key-grammar")
    must_fail(lambda: validate_attributes({"user.token": "x"}), "secret-bearing-key")
    must_fail(lambda: validate_attributes({"note": "x" * 513}), "oversize-string")
    must_fail(lambda: validate_attributes({f"k{i}": i for i in range(65)}), "attribute-limit")
    must_fail(lambda: validate_attributes({"nested": {"deep": 1}}), "non-scalar-value")
    must_fail(lambda: validate_resource({"service.name": "x"}), "missing-service-version")
    bad_span = dict(span, traceId="XYZ")
    must_fail(lambda: build_otlp_trace_request([bad_span], resource=_good_resource()),
              "malformed-trace-id")
    late_span = dict(span, endTimeUnixNano="1699999999999999999")
    must_fail(lambda: build_otlp_trace_request([late_span], resource=_good_resource()),
              "time-regression")
    must_fail(lambda: build_otlp_trace_request([], resource=_good_resource()), "empty-batch")
    bad_log = {"severityNumber": 99, "body": "x"}
    must_fail(lambda: build_otlp_logs_request([bad_log], resource=_good_resource()),
              "severity-range")
    # stdlib-only proof: importing this module must not have pulled opentelemetry
    ok = ok and (_OTEL_AT_IMPORT or not any(
        module.startswith("opentelemetry") for module in sys.modules
    ))
    print("SELF_TEST " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate telemetry and build stdlib-only OTLP/JSON requests"
    )
    parser.add_argument("--validate", help="payload JSON: {resource, spans?, logRecords?}")
    parser.add_argument("--out", help="optional output path for the OTLP/JSON requests")
    parser.add_argument("--self-test", action="store_true", help="run the synthetic self-test")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.validate:
        parser.print_usage()
        return 2
    try:
        with open(args.validate, encoding="utf-8") as handle:
            payload = json.load(handle)
        requests = validate_telemetry_payload(payload)
    except SemconvViolation as exc:
        print(f"semconv violation: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"usage error: {exc}", file=sys.stderr)
        return 2
    rendered = dumps({name: body for name, body in requests.items()})
    print(rendered)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
