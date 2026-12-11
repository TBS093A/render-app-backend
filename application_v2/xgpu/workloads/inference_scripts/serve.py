# A replica of an inference endpoint, run in XGPU_INFERENCE_IMAGE by the inference-server
# workload as ``python -c "ARGS = {...}; <this file>"``. Not imported by the backend.
#
# ARGS:
#   task       text-generation | embeddings | caption | ocr | classification
#   device     CUDA | CPU
#   model      directory of the model (a Hugging Face snapshot)
#   requests   directory the agent writes each request into, as <id>.json (complete files only)
#   responses  directory the agent sends back from: <id>.json, {"output": ...} or {"error": "..."}
#
# The container has no network: the agent relays the requests. The model is loaded once, then
# every request is answered in arrival order until the replica is stopped.

import base64
import io
import json
import os
import sys
import time

import torch
from transformers import pipeline

args = ARGS  # noqa: F821 - defined by the backend in front of this script

PIPELINES = {
    "text-generation": "text-generation",
    "embeddings": "feature-extraction",
    "caption": "image-to-text",
    "ocr": "image-to-text",
    "classification": "image-classification",
}
MAX_NEW_TOKENS = 1024
MAX_TOP_K = 20


def device():
    if args["device"] == "CUDA":
        if not torch.cuda.is_available():
            sys.exit("CUDA requested but no GPU is visible in the container")
        return 0
    return -1


def image(data):
    from PIL import Image

    return Image.open(io.BytesIO(base64.b64decode(data["image_base64"]))).convert("RGB")


def answer(run, data):
    task = args["task"]
    if task == "text-generation":
        tokens = max(1, min(int(data.get("max_new_tokens", 128)), MAX_NEW_TOKENS))
        generated = run(
            str(data["prompt"]), max_new_tokens=tokens, return_full_text=False
        )
        return {"text": generated[0]["generated_text"]}
    if task == "embeddings":
        vectors = torch.as_tensor(run(str(data["text"]))).squeeze(0)
        pooled = torch.nn.functional.normalize(vectors.mean(dim=0), dim=0)
        return {"embedding": [round(v, 6) for v in pooled.tolist()]}
    if task == "classification":
        top_k = max(1, min(int(data.get("top_k", 5)), MAX_TOP_K))
        return {
            "labels": [
                {"label": r["label"], "score": round(r["score"], 6)}
                for r in run(image(data), top_k=top_k)
            ]
        }
    return {"text": run(image(data))[0]["generated_text"]}  # caption, ocr


def write(name, body):
    """Atomically: the agent sends only complete files."""
    partial = os.path.join(args["responses"], f".{name}.tmp")
    with open(partial, "w", encoding="utf-8") as handle:
        json.dump(body, handle)
    os.replace(partial, os.path.join(args["responses"], name))


def _build_engine():
    runtime = args.get("runtime", "simple-transformers")
    if runtime == "vllm":
        from vllm import LLM

        return (
            "vllm",
            LLM(
                model=args["model"],
                tensor_parallel_size=int(args.get("tensor_parallel_size", 1)),
                gpu_memory_utilization=float(args.get("gpu_memory_utilization", 0.90)),
            ),
        )
    return ("transformers", pipeline(PIPELINES[args["task"]], model=args["model"], device=device()))


def _answer_vllm(engine, data):
    from vllm import SamplingParams

    prompt = str(data.get("prompt") or "")
    if not prompt and isinstance(data.get("messages"), list):
        prompt = "\n".join(f"{m.get('role', 'user')}: {m.get('content', '')}" for m in data["messages"])
    tokens = max(1, min(int(data.get("max_new_tokens") or data.get("max_tokens") or 128), MAX_NEW_TOKENS))
    temp = float(data.get("temperature", 0.7))
    outputs = engine.generate([prompt], SamplingParams(max_tokens=tokens, temperature=temp))
    text = outputs[0].outputs[0].text if outputs and outputs[0].outputs else ""
    return {"text": text, "runtime": "vllm"}


engine_kind, run = _build_engine()
os.makedirs(args["requests"], exist_ok=True)
os.makedirs(args["responses"], exist_ok=True)
print(f"Ready ({engine_kind})", flush=True)
while True:
    names = sorted(
        n
        for n in os.listdir(args["requests"])
        if n.endswith(".json") and not n.startswith(".")
    )
    if not names:
        time.sleep(0.05)
        continue
    for name in names:
        path = os.path.join(args["requests"], name)
        try:
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
                out = _answer_vllm(run, payload) if engine_kind == "vllm" else answer(run, payload)
                body = {"output": out}
        except Exception as exc:  # a bad request must not stop the replica
            body = {"error": f"{type(exc).__name__}: {exc}"[:1000]}
        write(name, body)
        os.remove(path)

