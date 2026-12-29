"""Span identity and parent-correlation properties for the simplified projection."""

from __future__ import annotations

import unittest

from lyte_engine.telemetry import normalize_otel_spans


def _span(trace_id: str, span_id: str, service: str, **extra: str) -> dict[str, str]:
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "service": service,
        "name": "operation",
        **extra,
    }


class SpanIdentityTests(unittest.TestCase):
    def test_same_span_id_in_distinct_traces_is_valid(self) -> None:
        spans = [_span("trace-a", "span-1", "gateway"), _span("trace-b", "span-1", "worker")]
        result = normalize_otel_spans(spans)
        self.assertEqual(result["span_count"], 2)
        self.assertEqual(result["trace_count"], 2)
        self.assertEqual(result["orphan_span_count"], 0)
        self.assertEqual(result["service_graph"]["edges"], [])

    def test_cross_trace_parent_id_collision_is_not_an_edge(self) -> None:
        spans = [
            _span("trace-a", "parent", "gateway"),
            _span("trace-b", "child", "worker", parent_span_id="parent"),
        ]
        for ordered in (spans, list(reversed(spans))):
            result = normalize_otel_spans(ordered)
            self.assertEqual(result["orphan_span_count"], 1)
            self.assertEqual(result["trace_continuity"], 0.5)
            self.assertEqual(result["service_graph"]["edges"], [])

    def test_same_trace_parent_still_forms_observed_edge_in_either_order(self) -> None:
        spans = [
            _span("trace-a", "parent", "gateway"),
            _span("trace-a", "child", "worker", parent_span_id="parent"),
        ]
        for ordered in (spans, list(reversed(spans))):
            result = normalize_otel_spans(ordered)
            self.assertEqual(result["orphan_span_count"], 0)
            self.assertEqual(result["service_graph"]["edges"], [
                {
                    "from": "gateway",
                    "to": "worker",
                    "span_count": 1,
                    "relation": "OBSERVED_TRACE_EDGE",
                    "causality_claimed": False,
                }
            ])

    def test_same_trace_and_span_id_still_rejected(self) -> None:
        spans = [_span("trace-a", "span-1", "gateway"), _span("trace-a", "span-1", "worker")]
        with self.assertRaisesRegex(ValueError, "unique in a batch"):
            normalize_otel_spans(spans)

    def test_overlong_identity_is_rejected_not_truncated_into_another_span(self) -> None:
        for field, value in (
            ("trace_id", "a" * 65),
            ("span_id", "b" * 33),
            ("parent_span_id", "c" * 33),
        ):
            with self.subTest(field=field):
                span = _span("trace-a", "span-1", "gateway")
                span[field] = value
                with self.assertRaisesRegex(ValueError, "bounded lengths"):
                    normalize_otel_spans([span])


if __name__ == "__main__":
    unittest.main()
