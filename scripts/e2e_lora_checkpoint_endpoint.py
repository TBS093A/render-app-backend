#!/usr/bin/env python3
"""Reproducible Review #3 E2E runner:
Catalog AI model -> Sealed dataset -> LoRA fine-tuning -> Worker interrupt ->
Checkpoint resume -> Exported AiModel -> InferenceEndpoint -> /endpoints/{id}/invoke.

Works against any running XGPU control plane + agent (GPU with --device CUDA, or CPU with --device CPU).

Example:
    python3 scripts/e2e_lora_checkpoint_endpoint.py \\
        --base-url http://127.0.0.1:8000 \\
        --email e2e@xgpu.local \\
        --password strong-password \\
        --model-dir ./tiny-model \\
        --dataset-file ./train.jsonl \\
        --device CUDA
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _http(
    method: str,
    url: str,
    *,
    body: dict[str, Any] | bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> tuple[int, Any]:
    hdrs = dict(headers or {})
    data: bytes | None = None
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(body, bytes):
        data = body
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return resp.status, {}
            try:
                return resp.status, json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return resp.status, raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} failed with HTTP {exc.code}: {detail}") from exc


def _upload_presigned_post(upload: dict[str, Any], rel_name: str, payload: bytes) -> None:
    """Upload a single file using an S3/MinIO presigned POST policy."""
    boundary = "----xgpuE2EBoundary987654321"
    fields = dict(upload.get("fields", {}))
    key = fields.get("key", "")
    if "${filename}" in key:
        fields["key"] = key.replace("${filename}", rel_name)
    elif key.endswith("/"):
        fields["key"] = key + rel_name

    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f"Content-Disposition: form-data; name=\"file\"; filename=\"{rel_name}\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    parts.append(payload)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        upload["url"],
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        if resp.status not in (200, 201, 204):
            raise RuntimeError(f"Presigned upload of {rel_name} failed: HTTP {resp.status}")


def _authenticate(base_url: str, email: str, password: str) -> dict[str, str]:
    try:
        _http("POST", f"{base_url}/users/register", body={"email": email, "password": password})
    except RuntimeError:
        pass  # user already exists
    _, token_resp = _http("POST", f"{base_url}/users/login", body={"email": email, "password": password})
    token = token_resp.get("access_token") or token_resp.get("token")
    if not token:
        raise RuntimeError(f"Login succeeded without token: {token_resp}")
    return {"Authorization": f"Bearer {token}"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="XGPU E2E: Catalog -> LoRA -> Interrupt -> Resume -> Endpoint Invoke")
    parser.add_argument(
        "--base-url",
        "--backend-url",
        dest="base_url",
        default="http://127.0.0.1:8000",
        help="XGPU backend API URL",
    )
    parser.add_argument("--email", "--username", dest="email", default="e2e@xgpu.local")
    parser.add_argument("--password", default="XgpuE2ePass!2026")
    parser.add_argument("--model-dir", type=Path, required=True, help="Local directory with base HF model files")
    parser.add_argument("--dataset-file", type=Path, required=True, help="Local JSONL training dataset file")
    parser.add_argument("--device", default="CUDA", help="CUDA or CPU (case-insensitive)")
    parser.add_argument("--prompt", default="What is XGPU?")
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--checkpoint-every-steps", type=int, default=5)
    parser.add_argument("--poll-seconds", type=float, default=3.0)
    parser.add_argument("--timeout-seconds", type=int, default=1800)
    parser.add_argument(
        "--interrupt-cmd",
        default="",
        help="Optional shell command to kill/restart the worker mid-training once progress > 0.25",
    )
    args = parser.parse_args(argv)
    device = args.device.upper()
    if device not in ("CUDA", "CPU"):
        raise SystemExit(f"Unsupported --device {args.device!r}; expected CUDA or CPU")
    args.device = device
    base = args.base_url.rstrip("/")

    print(f"[1/6] Authenticating against {base} ...")
    headers = _authenticate(base, args.email, args.password)

    print(f"[2/6] Uploading base AI model from {args.model_dir} ...")
    _, model = _http("POST", f"{base}/ai/models", headers=headers, body={"name": f"e2e-base-{int(time.time())}"})
    upload_policy = model.get("upload") or {}
    for file_path in sorted(p for p in args.model_dir.rglob("*") if p.is_file()):
        rel = file_path.relative_to(args.model_dir).as_posix()
        _upload_presigned_post(upload_policy, rel, file_path.read_bytes())
    print(f"      -> ai_model_id={model['id']}")

    print(f"[3/6] Uploading & sealing dataset {args.dataset_file} ...")
    _, ds = _http("POST", f"{base}/datasets", headers=headers, body={"name": f"e2e-sft-{int(time.time())}"})
    _upload_presigned_post(ds.get("upload") or {}, args.dataset_file.name, args.dataset_file.read_bytes())
    _http("POST", f"{base}/datasets/{ds['id']}/seal", headers=headers)
    print(f"      -> dataset_id={ds['id']} (sealed)")

    print("[4/6] Submitting lora-finetune job (merge=True, resume_from_checkpoint=True) ...")
    _, job = _http(
        "POST",
        f"{base}/jobs",
        headers=headers,
        body={
            "workload_type": "lora-finetune",
            "params": {
                "ai_model_id": model["id"],
                "dataset_id": ds["id"],
                "device": args.device,
                "epochs": args.epochs,
                "merge": True,
                "checkpoint_every_steps": args.checkpoint_every_steps,
                "resume_from_checkpoint": True,
                "name": f"e2e-lora-ft-{int(time.time())}",
            },
        },
    )
    job_id = job["id"]
    print(f"      -> job_id={job_id}")

    deadline = time.monotonic() + args.timeout_seconds
    interrupted = False
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError(f"Timed out waiting for LoRA job {job_id}")
        _, state = _http("GET", f"{base}/jobs/{job_id}", headers=headers)
        status = state["status"]
        progress = state.get("progress", 0.0)
        print(f"      status={status} progress={progress:.2f}")
        if args.interrupt_cmd and not interrupted and status == "RUNNING" and progress >= 0.25:
            import subprocess

            print(f"      [INTERRUPT] Running worker fault injection: {args.interrupt_cmd}")
            subprocess.run(args.interrupt_cmd, shell=True, check=False)
            interrupted = True
        if status == "SUCCEEDED":
            break
        if status in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"LoRA job {job_id} ended with {status}: {state}")
        time.sleep(args.poll_seconds)

    exported_model_id = state["result"]["ai_model_id"]
    print(f"[5/6] Fine-tuned model exported -> ai_model_id={exported_model_id}, metrics={state['result'].get('metrics')}")

    _, ep = _http(
        "POST",
        f"{base}/endpoints",
        headers=headers,
        body={
            "name": f"e2e-endpoint-{int(time.time())}",
            "params": {"ai_model_id": exported_model_id, "task": "text-generation", "device": args.device},
        },
    )
    ep_id = ep["id"]
    print(f"[6/6] Created endpoint {ep_id}; invoking with prompt={args.prompt!r} ...")
    status_code, inv = _http(
        "POST",
        f"{base}/endpoints/{ep_id}/invoke",
        headers=headers,
        body={"input": {"prompt": args.prompt}, "wait_seconds": 30},
        timeout=60,
    )
    req_id = inv["id"]
    while inv.get("status") not in ("DONE", "FAILED"):
        if time.monotonic() > deadline:
            raise TimeoutError(f"Timed out waiting for endpoint request {req_id}")
        time.sleep(args.poll_seconds)
        _, inv = _http("GET", f"{base}/endpoints/{ep_id}/requests/{req_id}", headers=headers)

    if inv["status"] != "DONE":
        raise RuntimeError(f"Inference request failed: {inv}")
    print(f"SUCCESS (HTTP {status_code}): output={json.dumps(inv['output'], ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
