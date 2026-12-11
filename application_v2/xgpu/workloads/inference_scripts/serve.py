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
import threading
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
        generated = run(
            _text_input(run, data), max_new_tokens=_max_new_tokens(data), return_full_text=False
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


def _cancel_path(name):
    req_id = name[:-5] if name.endswith(".json") else name
    return os.path.join(args["requests"], f"{req_id}.cancel")


def _is_cancelled(name):
    return os.path.exists(_cancel_path(name))


def _append_chunk(name, tokens, done=False, error=None):
    """Append a JSONL chunk event so the agent relays tokens incrementally during generation."""
    req_id = name[:-5] if name.endswith(".json") else name
    chunks_path = os.path.join(args["responses"], f"{req_id}.chunks.jsonl")
    record = {"tokens": list(tokens), "done": bool(done)}
    if error is not None:
        record["error"] = str(error)[:1000]
    with open(chunks_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
        handle.flush()


def _extract_prompt(data):
    prompt = str(data.get("prompt") or "")
    if not prompt and isinstance(data.get("messages"), list):
        prompt = "\n".join(f"{m.get('role', 'user')}: {m.get('content', '')}" for m in data["messages"])
    return prompt


def _max_new_tokens(data):
    return max(1, min(int(data.get("max_new_tokens") or data.get("max_tokens") or 128), MAX_NEW_TOKENS))


def _messages(data):
    if isinstance(data.get("messages"), list) and data["messages"]:
        return [
            {"role": str(m.get("role", "user")), "content": str(m.get("content", ""))}
            for m in data["messages"]
        ]
    return [{"role": "user", "content": str(data.get("prompt") or "")}]


def _text_input(run, data):
    """What the model reads: a chat model gets its chat template (an instruct model given bare
    text often answers with its end token at once: an empty reply); any other the plain prompt."""
    tokenizer = getattr(run, "tokenizer", None)
    if tokenizer is not None and getattr(tokenizer, "chat_template", None):
        return tokenizer.apply_chat_template(_messages(data), tokenize=False, add_generation_prompt=True)
    return _extract_prompt(data)


def _answer_transformers_stream(run, data, name):
    from transformers import TextIteratorStreamer

    prompt = _text_input(run, data)
    tokens = _max_new_tokens(data)
    tokenizer = getattr(run, "tokenizer", None)
    if tokenizer is None:
        out = answer(run, data)
        if out.get("text"):
            _append_chunk(name, [out["text"]], done=True)
        return out

    streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
    worker_error = []

    def _generate():
        try:
            run(prompt, max_new_tokens=tokens, return_full_text=False, streamer=streamer)
        except Exception as exc:  # pragma: no cover - surfaced to caller
            worker_error.append(exc)

    thread = threading.Thread(target=_generate, daemon=True)
    thread.start()
    parts = []
    cancelled = False
    for piece in streamer:
        if _is_cancelled(name):
            cancelled = True
            break
        if piece:
            parts.append(piece)
            _append_chunk(name, [piece], done=False)
    if not cancelled:
        thread.join(timeout=5.0)
    if worker_error and not cancelled:
        raise worker_error[0]
    if cancelled:
        _append_chunk(name, [], done=True, error="Client disconnected")
        return {"text": "".join(parts), "cancelled": True}
    _append_chunk(name, [], done=True)
    return {"text": "".join(parts)}


def _build_engine():
    runtime = args.get("runtime", "simple-transformers")
    if runtime == "vllm":
        try:
            from vllm import EngineArgs, LLMEngine

            engine_args = EngineArgs(
                model=args["model"],
                tensor_parallel_size=int(args.get("tensor_parallel_size", 1)),
                gpu_memory_utilization=float(args.get("gpu_memory_utilization", 0.90)),
            )
            return ("vllm-step", LLMEngine.from_engine_args(engine_args))
        except Exception:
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


def _answer_vllm_step(engine, data, name):
    """True incremental token streaming & live cancellation via vLLM LLMEngine.step()."""
    from vllm import SamplingParams

    prompt = _extract_prompt(data)
    tokens = max(1, min(int(data.get("max_new_tokens") or data.get("max_tokens") or 128), MAX_NEW_TOKENS))
    temp = float(data.get("temperature", 0.7))
    stream = bool(data.get("stream", False))
    req_id = name[:-5] if name.endswith(".json") else name
    engine.add_request(req_id, prompt, SamplingParams(max_tokens=tokens, temperature=temp))
    emitted = ""
    cancelled = False
    while engine.has_unfinished_requests():
        if _is_cancelled(name):
            try:
                engine.abort_request(req_id)
            except Exception:
                pass
            cancelled = True
            break
        step_outputs = engine.step()
        for req_out in step_outputs:
            if getattr(req_out, "request_id", None) != req_id:
                continue
            full_text = req_out.outputs[0].text if req_out.outputs else ""
            delta = full_text[len(emitted) :]
            if delta:
                emitted = full_text
                if stream:
                    _append_chunk(name, [delta], done=False)
            if getattr(req_out, "finished", False):
                break
    if stream:
        _append_chunk(name, [], done=True, error="Client disconnected" if cancelled else None)
    result = {"text": emitted, "runtime": "vllm"}
    if cancelled:
        result["cancelled"] = True
    return result


def _answer_vllm(engine, data, name):
    from vllm import SamplingParams

    prompt = _extract_prompt(data)
    tokens = max(1, min(int(data.get("max_new_tokens") or data.get("max_tokens") or 128), MAX_NEW_TOKENS))
    temp = float(data.get("temperature", 0.7))
    stream = bool(data.get("stream", False))
    outputs = engine.generate([prompt], SamplingParams(max_tokens=tokens, temperature=temp))
    text = outputs[0].outputs[0].text if outputs and outputs[0].outputs else ""
    if stream:
        _append_chunk(name, [text] if text else [], done=True)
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
            if engine_kind == "vllm-step":
                out = _answer_vllm_step(run, payload, name)
            elif engine_kind == "vllm":
                out = _answer_vllm(run, payload, name)
            elif payload.get("stream") and args["task"] == "text-generation":
                out = _answer_transformers_stream(run, payload, name)
            else:
                out = answer(run, payload)
            body = {"output": out}
        except Exception as exc:  # a bad request must not stop the replica
            body = {"error": f"{type(exc).__name__}: {exc}"[:1000]}
        write(name, body)
        for stale in (path, _cancel_path(name)):
            try:
                os.remove(stale)
            except FileNotFoundError:
                pass


