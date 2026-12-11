"""Production observability integration tests:
1. Durable multi-replica PostgreSQL TelemetryStore (logs, GPU samples, traces, alerts).
2. Standard OTLP/HTTP JSON ingest (/telemetry/v1/otlp/v1/{logs,traces,metrics}).
3. Grafana Loki & Grafana Tempo QueryGateway read adapters with server-enforced project isolation.
4. Automatic W3C traceparent propagation & span recording across API -> Scheduler -> Agent.
5. Live inference TTFT Prometheus histogram instrumentation on /invoke and /v1/chat/completions (SSE & non-streaming).
"""

from __future__ import annotations

import http.server
import json
import re
import threading
import urllib.parse

from xgpu.telemetry.gpu_health import DeviceHealthSample, HardwareAlert
from xgpu.telemetry.ports import LogRecord, TraceSpan
from xgpu.telemetry.sql_store import (
    CompositeTelemetryStore,
    LokiLogQueryAdapter,
    SqlTelemetryStore,
    TempoTraceQueryAdapter,
)
from xgpu.telemetry.tracing import parse_traceparent

MODEL_FILES = ("config.json", "model.safetensors", "tokenizer.json")


def _create_project(client, headers: dict, org_name: str, proj_name: str) -> int:
    org = client.post(
        "/organizations",
        json={"name": org_name, "slug": org_name.lower().replace(" ", "-")},
        headers=headers,
    )
    assert org.status_code in (200, 201), org.text
    proj = client.post(
        f"/organizations/{org.json()['id']}/projects",
        json={"name": proj_name, "slug": proj_name.lower().replace(" ", "-")},
        headers=headers,
    )
    assert proj.status_code in (200, 201), proj.text
    return proj.json()["id"]


def _ttft_count(metrics_text: str) -> float:
    m = re.search(r"^xgpu_inference_ttft_seconds_count\s+([0-9.eE+-]+)$", metrics_text, re.MULTILINE)
    return float(m.group(1)) if m else 0.0


def test_sql_telemetry_store_persists_across_replicas_with_project_isolation(api, client):
    """Durable SqlTelemetryStore survives restarts and is shared across distinct replica store instances."""
    alice = api.user("obs_alice")
    bob = api.user("obs_bob")
    proj_a = _create_project(client, alice, "ObsOrgA", "ObsProjA")
    proj_b = _create_project(client, bob, "ObsOrgB", "ObsProjB")

    replica_a = SqlTelemetryStore()
    replica_b = SqlTelemetryStore()

    replica_a.append_log(
        LogRecord(
            project_id=proj_a,
            server_id=11,
            source="xgpu-agent",
            level="INFO",
            message="checkpoint saved cleanly",
            trace_id="a" * 32,
            operation_id="op-durable-1",
        )
    )
    replica_a.append_span(
        TraceSpan(
            trace_id="a" * 32,
            span_id="1" * 16,
            parent_span_id=None,
            service="xgpu-backend",
            name="api.submit_job",
            project_id=proj_a,
            duration_ms=7.5,
        )
    )
    replica_a.record_gpu_samples(
        server_id=11,
        project_id=proj_a,
        samples=[DeviceHealthSample(device_uuid="GPU-durable-0", gpu_util_pct=88.5, temperature_c=67.0)],
    )
    replica_a.emit_alert(
        HardwareAlert(
            alert_id="alert-durable-1",
            server_id=11,
            project_id=proj_a,
            device_uuid="GPU-durable-0",
            attempt_id=None,
            severity="WARNING",
            category="gpu_thermal",
            code="GPU_THROTTLED",
            detail="thermal throttle",
        )
    )

    # Second independent store instance (simulating another backend replica / restart) sees all records
    assert len(replica_b.query_logs(project_id=proj_a, operation_id="op-durable-1")) == 1
    assert len(replica_b.get_trace(trace_id="a" * 32, project_id=proj_a)) == 1
    assert len(replica_b.query_gpu_history(project_id=proj_a, server_id=11)) == 1
    assert len(replica_b.list_alerts(project_id=proj_a, server_id=11)) == 1

    # Strict project isolation on every query method
    assert replica_b.query_logs(project_id=proj_b) == []
    assert replica_b.get_trace(trace_id="a" * 32, project_id=proj_b) == []
    assert replica_b.query_gpu_history(project_id=proj_b) == []
    assert replica_b.list_alerts(project_id=proj_b) == []


def test_otlp_http_json_ingest_logs_traces_and_dcgm_metrics(api, client):
    """Standard OTLP/HTTP JSON endpoints accept OpenTelemetry Collector otlphttp payloads."""
    alice = api.user("otlp_alice")
    proj_id = _create_project(client, alice, "OtlpOrg", "OtlpProj")
    srv = api.server(alice, name="otlp-gpu-node", gpus=[{"uuid": "GPU-OTLP-0", "index": 0, "name": "H100", "memory": 81920}])

    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"

    # 1) OTLP/HTTP JSON Logs
    logs_resp = client.post(
        "/telemetry/v1/otlp/v1/logs",
        params={"project_id": proj_id},
        headers=alice,
        json={
            "resourceLogs": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "otel-collector"}},
                            {"key": "xgpu.server_id", "value": {"intValue": str(srv["id"])}},
                        ]
                    },
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "timeUnixNano": "1733900000000000000",
                                    "severityText": "WARN",
                                    "body": {"stringValue": "NVLink retry burst detected"},
                                    "traceId": trace_id,
                                    "attributes": [
                                        {"key": "xgpu.operation_id", "value": {"stringValue": "op-otlp-9"}},
                                    ],
                                }
                            ]
                        }
                    ],
                }
            ]
        },
    )
    assert logs_resp.status_code == 200, logs_resp.text
    assert logs_resp.json()["accepted"] == 1
    assert logs_resp.json()["partialSuccess"] == {}

    queried_logs = client.get("/telemetry/v1/logs", params={"project_id": proj_id, "trace_id": trace_id}, headers=alice)
    assert queried_logs.status_code == 200
    assert len(queried_logs.json()["items"]) == 1
    assert queried_logs.json()["items"][0]["message"] == "NVLink retry burst detected"
    assert queried_logs.json()["items"][0]["level"] == "WARN"

    # 2) OTLP/HTTP JSON Traces
    traces_resp = client.post(
        "/telemetry/v1/otlp/v1/traces",
        params={"project_id": proj_id},
        headers=alice,
        json={
            "resourceSpans": [
                {
                    "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "vllm-worker"}}]},
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "traceId": trace_id,
                                    "spanId": "00f067aa0ba902b7",
                                    "parentSpanId": "00f067aa0ba902b0",
                                    "name": "vllm.prefill",
                                    "startTimeUnixNano": "1733900000000000000",
                                    "endTimeUnixNano": "1733900000045000000",
                                    "status": {"code": 1},
                                    "attributes": [{"key": "tokens", "value": {"intValue": "128"}}],
                                }
                            ]
                        }
                    ],
                }
            ]
        },
    )
    assert traces_resp.status_code == 200, traces_resp.text
    assert traces_resp.json()["accepted"] == 1

    queried_trace = client.get(f"/telemetry/v1/traces/{trace_id}", params={"project_id": proj_id}, headers=alice)
    assert queried_trace.status_code == 200
    spans = queried_trace.json()["spans"]
    assert len(spans) == 1
    assert spans[0]["name"] == "vllm.prefill"
    assert spans[0]["duration_ms"] == 45.0
    assert spans[0]["attributes"]["tokens"] == 128

    # 3) OTLP/HTTP JSON DCGM GPU Metrics
    metrics_resp = client.post(
        "/telemetry/v1/otlp/v1/metrics",
        params={"project_id": proj_id},
        headers=alice,
        json={
            "resourceMetrics": [
                {
                    "resource": {
                        "attributes": [{"key": "xgpu.server_id", "value": {"intValue": str(srv["id"])}}]
                    },
                    "scopeMetrics": [
                        {
                            "metrics": [
                                {
                                    "name": "DCGM_FI_DEV_GPU_UTIL",
                                    "gauge": {
                                        "dataPoints": [
                                            {
                                                "asDouble": 93.5,
                                                "attributes": [
                                                    {"key": "UUID", "value": {"stringValue": "GPU-OTLP-0"}},
                                                    {"key": "modelName", "value": {"stringValue": "H100"}},
                                                ],
                                            }
                                        ]
                                    },
                                },
                                {
                                    "name": "DCGM_FI_DEV_GPU_TEMP",
                                    "gauge": {
                                        "dataPoints": [
                                            {
                                                "asDouble": 64.0,
                                                "attributes": [{"key": "UUID", "value": {"stringValue": "GPU-OTLP-0"}}],
                                            }
                                        ]
                                    },
                                },
                            ]
                        }
                    ],
                }
            ]
        },
    )
    assert metrics_resp.status_code == 200, metrics_resp.text
    assert metrics_resp.json()["accepted"] == 1

    queried_metrics = client.get("/telemetry/v1/metrics", params={"project_id": proj_id, "server_id": srv["id"]}, headers=alice)
    assert queried_metrics.status_code == 200
    items = queried_metrics.json()["items"]
    assert len(items) == 1
    assert items[0]["device_uuid"] == "GPU-OTLP-0"
    assert items[0]["gpu_util_pct"] == 93.5
    assert items[0]["temperature_c"] == 64.0


def test_loki_and_tempo_query_gateway_adapters_enforce_project_isolation(api, client):
    """QueryGateway reads from Loki (/loki/api/v1/query_range) and Tempo (/api/traces/{id}) with tenant isolation."""
    seen_loki_queries: list[str] = []

    class _StubHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/loki/api/v1/query_range":
                qs = urllib.parse.parse_qs(parsed.query)
                query = (qs.get("query") or [""])[0]
                seen_loki_queries.append(query)
                body = {
                    "status": "success",
                    "data": {
                        "resultType": "streams",
                        "result": [
                            {
                                "stream": {
                                    "service_name": "xgpu-agent",
                                    "xgpu_project_id": "42",
                                    "level": "INFO",
                                    "trace_id": "deadbeef" * 4,
                                },
                                "values": [["1733900000000000000", "line from loki"]],
                            }
                        ],
                    },
                }
            elif parsed.path.startswith("/api/traces/"):
                tid = parsed.path.rsplit("/", 1)[-1]
                body = {
                    "batches": [
                        {
                            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "tempo-svc"}}]},
                            "scopeSpans": [
                                {
                                    "spans": [
                                        {
                                            "traceId": tid,
                                            "spanId": "1111111111111111",
                                            "name": "tempo.allowed",
                                            "startTimeUnixNano": "1733900000000000000",
                                            "endTimeUnixNano": "1733900000010000000",
                                            "attributes": [{"key": "xgpu.project_id", "value": {"intValue": "42"}}],
                                        },
                                        {
                                            "traceId": tid,
                                            "spanId": "2222222222222222",
                                            "name": "tempo.other_tenant",
                                            "startTimeUnixNano": "1733900000000000000",
                                            "endTimeUnixNano": "1733900000010000000",
                                            "attributes": [{"key": "xgpu.project_id", "value": {"intValue": "99"}}],
                                        },
                                    ]
                                }
                            ],
                        }
                    ]
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _StubHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        composite = CompositeTelemetryStore(
            SqlTelemetryStore(),
            loki=LokiLogQueryAdapter(base),
            tempo=TempoTraceQueryAdapter(base),
        )
        logs = composite.query_logs(project_id=42, trace_id="deadbeef" * 4)
        assert len(logs) == 1
        assert logs[0]["message"] == "line from loki"
        assert 'xgpu_project_id="42"' in seen_loki_queries[0]

        # Tempo adapter MUST filter out project 99 span when querying project 42
        spans_42 = composite.get_trace(trace_id="deadbeef" * 4, project_id=42)
        assert [s["name"] for s in spans_42] == ["tempo.allowed"]
        spans_99 = composite.get_trace(trace_id="deadbeef" * 4, project_id=99)
        assert [s["name"] for s in spans_99] == ["tempo.other_tenant"]
    finally:
        server.shutdown()
        server.server_close()


def test_automatic_w3c_traceparent_end_to_end_api_scheduler_agent(api, client):
    """Submitting a job automatically propagates W3C traceparent across API -> Scheduler -> Agent."""
    alice = api.user("trace_alice")
    proj_id = _create_project(client, alice, "TraceOrg", "TraceProj")
    srv = api.server(alice, name="trace-node", capabilities=("blender-render",))
    model = api.blend_model(alice)

    incoming_trace_id = "0af7651916cd43dd8448eb211c80319c"
    incoming_parent_span = "b7ad6b7169203331"
    incoming_tp = f"00-{incoming_trace_id}-{incoming_parent_span}-01"

    submit_resp = client.post(
        "/jobs",
        json={
            "workload_type": "blender-render",
            "project_id": proj_id,
            "params": {"model_id": model["id"], "start_frame": 1, "end_frame": 1},
        },
        headers={**alice, "traceparent": incoming_tp},
    )
    assert submit_resp.status_code == 201, submit_resp.text
    echoed_tp = submit_resp.headers.get("traceparent")
    parsed_api = parse_traceparent(echoed_tp)
    assert parsed_api is not None
    assert parsed_api[0] == incoming_trace_id
    api_span_id = parsed_api[1]
    assert api_span_id != incoming_parent_span

    # Scheduler reconciles and propagates child traceparent onto Attempt
    report = api.schedule()
    assert report.assigned == 1

    hb = api.heartbeat(srv)
    assert len(hb["assignments"]) == 1
    assignment = hb["assignments"][0]
    sched_tp = assignment.get("traceparent")
    parsed_sched = parse_traceparent(sched_tp)
    assert parsed_sched is not None
    assert parsed_sched[0] == incoming_trace_id
    sched_span_id = parsed_sched[1]
    assert sched_span_id != api_span_id

    # Agent sends RUNNING and SUCCEEDED carrying its own child W3C traceparent
    attempt_id = assignment["attempt_id"]
    agent_span_id = "a1b2c3d4e5f60708"
    agent_tp = f"00-{incoming_trace_id}-{agent_span_id}-01"

    r_run = client.post(
        f"/agent/v1/attempts/{attempt_id}/events",
        json={"status": "RUNNING"},
        headers={**srv["agent"], "traceparent": agent_tp},
    )
    assert r_run.status_code == 200
    r_done = client.post(
        f"/agent/v1/attempts/{attempt_id}/events",
        json={"status": "SUCCEEDED"},
        headers={**srv["agent"], "traceparent": agent_tp},
    )
    assert r_done.status_code == 200

    # QueryGateway returns the complete 3-hop linked distributed trace automatically
    trace_resp = client.get(f"/telemetry/v1/traces/{incoming_trace_id}", params={"project_id": proj_id}, headers=alice)
    assert trace_resp.status_code == 200, trace_resp.text
    spans = trace_resp.json()["spans"]
    assert [(s["service"], s["name"]) for s in spans] == [
        ("xgpu-backend", "api.submit_job"),
        ("xgpu-scheduler", "scheduler.assign"),
        ("xgpu-agent", "agent.execute"),
    ]
    assert spans[0]["span_id"] == api_span_id
    assert spans[0]["parent_span_id"] == incoming_parent_span
    assert spans[1]["span_id"] == sched_span_id
    assert spans[1]["parent_span_id"] == api_span_id
    assert spans[2]["span_id"] == agent_span_id
    assert spans[2]["parent_span_id"] == sched_span_id


def test_inference_ttft_histogram_instrumented_on_invoke_and_sse_chat(api, client):
    """Non-streaming /invoke records request duration (never TTFT); SSE streaming records true first-token TTFT."""
    alice = api.user("ttft_alice")
    model = api.ai_model(alice, MODEL_FILES, name="ttft-model")
    node = api.server(alice, name="ttft-worker", capabilities=("inference-server",), gpu_memory_mb=0)

    def _duration_count(metrics_text: str) -> float:
        m = re.search(r"^xgpu_inference_request_duration_seconds_count\s+([0-9.eE+-]+)$", metrics_text, re.MULTILINE)
        return float(m.group(1)) if m else 0.0

    ep = client.post(
        "/endpoints",
        headers=alice,
        json={
            "name": "ttft-endpoint",
            "params": {"ai_model_id": model["id"], "task": "text-generation", "device": "CPU"},
            "min_replicas": 1,
        },
    ).json()

    api.schedule()
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    attempt_id = assignment["attempt_id"]
    api.event(node, attempt_id, status="RUNNING", ready=True)

    metrics_before = client.get("/metrics").text
    ttft_before = _ttft_count(metrics_before)
    dur_before = _duration_count(metrics_before)

    # 1) Synchronous /endpoints/{id}/invoke answered by background worker thread
    def _answer_one():
        claimed = client.post(
            f"/agent/v1/attempts/{attempt_id}/requests",
            json={"limit": 1, "wait_seconds": 5},
            headers=node["agent"],
        ).json()["requests"]
        if claimed:
            client.post(
                f"/agent/v1/attempts/{attempt_id}/responses",
                json={"answers": [{"id": claimed[0]["id"], "output": {"text": "hello"}}]},
                headers=node["agent"],
            )

    t1 = threading.Thread(target=_answer_one, daemon=True)
    t1.start()
    inv = client.post(
        f"/endpoints/{ep['id']}/invoke",
        headers=alice,
        json={"input": {"prompt": "hi"}, "wait_seconds": 5},
    )
    t1.join(timeout=5)
    assert inv.status_code == 200, inv.text
    metrics_after_invoke = client.get("/metrics").text
    assert _duration_count(metrics_after_invoke) == dur_before + 1.0
    assert _ttft_count(metrics_after_invoke) == ttft_before  # /invoke must NOT pollute TTFT

    # 2) Streaming SSE /v1/chat/completions records TTFT on first streamed token
    def _stream_tokens():
        claimed = client.post(
            f"/agent/v1/attempts/{attempt_id}/requests",
            json={"limit": 1, "wait_seconds": 5},
            headers=node["agent"],
        ).json()["requests"]
        if claimed:
            req_id = claimed[0]["id"]
            client.post(
                f"/agent/v1/attempts/{attempt_id}/chunks",
                json={"request_id": req_id, "tokens": ["Hello", " world"], "done": True},
                headers=node["agent"],
            )

    t2 = threading.Thread(target=_stream_tokens, daemon=True)
    t2.start()
    sse_resp = client.post(
        "/v1/chat/completions",
        headers=alice,
        json={
            "model": ep["id"],
            "messages": [{"role": "user", "content": "Say hello"}],
            "stream": True,
            "wait_seconds": 5,
        },
    )
    t2.join(timeout=5)
    assert sse_resp.status_code == 200, sse_resp.text
    assert "Hello" in sse_resp.text
    metrics_after_sse = client.get("/metrics").text
    assert _ttft_count(metrics_after_sse) == ttft_before + 1.0
    assert _duration_count(metrics_after_sse) == dur_before + 2.0
