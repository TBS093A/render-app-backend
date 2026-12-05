# Batch inference over files of a dataset, run in XGPU_INFERENCE_IMAGE by the batch-inference
# workload as ``python -c "ARGS = {...}; <this file>"``. Not imported by the backend.
#
# ARGS:
#   task       embeddings | transcription | ocr | caption | classification
#   device     CUDA | CPU
#   model      directory of the model (a Hugging Face snapshot: config.json, weights, tokenizer)
#   items      [{"index": n, "path": local file, "name": file name in the dataset}]
#   out        the JSONL file to write: one line per item, {"index", "file", <result>}
#   batch_size, top_k, max_chars
#
# Prints "Item:<index>" after each item (the agent turns it into progress). The model and the
# files are downloaded by the agent: the container needs no network.

import json
import os
import sys

import torch
from transformers import pipeline

args = ARGS  # noqa: F821 - defined by the backend in front of this script

PIPELINES = {
    "embeddings": "feature-extraction",
    "transcription": "automatic-speech-recognition",
    "ocr": "image-to-text",
    "caption": "image-to-text",
    "classification": "image-classification",
}


def device():
    if args["device"] == "CUDA":
        if not torch.cuda.is_available():
            sys.exit("CUDA requested but no GPU is visible in the container")
        return 0
    return -1


def load_input(item):
    task = args["task"]
    if task == "embeddings":
        with open(item["path"], encoding="utf-8", errors="replace") as handle:
            return handle.read(args["max_chars"])
    if task == "transcription":
        return item["path"]  # decoded by ffmpeg inside the pipeline
    from PIL import Image

    return Image.open(item["path"]).convert("RGB")


def embedding(output):
    # feature-extraction returns [1, tokens, dim]; mean pooling, L2-normalised
    vectors = torch.as_tensor(output).squeeze(0)
    pooled = vectors.mean(dim=0)
    return {"embedding": [round(v, 6) for v in torch.nn.functional.normalize(pooled, dim=0).tolist()]}


def result(output):
    task = args["task"]
    if task == "embeddings":
        return embedding(output)
    if task == "transcription":
        return {"text": output["text"].strip()}
    if task in ("ocr", "caption"):
        return {"text": output[0]["generated_text"].strip()}
    return {"labels": [{"label": o["label"], "score": round(float(o["score"]), 6)} for o in output]}


def main():
    torch.manual_seed(0)
    task = args["task"]
    options = {}
    if task == "transcription":
        options["chunk_length_s"] = 30
    if task == "classification":
        options["top_k"] = args["top_k"]
    pipe = pipeline(PIPELINES[task], model=args["model"], device=device(), **options)
    tokenizer = getattr(pipe, "tokenizer", None)
    if tokenizer is not None and tokenizer.pad_token is None and tokenizer.eos_token is not None:
        tokenizer.pad_token = tokenizer.eos_token  # GPT-2 style decoders: batching needs padding
    call = {"truncation": True} if task == "embeddings" else {}

    os.makedirs(os.path.dirname(args["out"]), exist_ok=True)
    with open(args["out"], "w", encoding="utf-8") as out:
        items = args["items"]
        for first in range(0, len(items), args["batch_size"]):
            batch = items[first : first + args["batch_size"]]
            outputs = pipe([load_input(item) for item in batch], batch_size=len(batch), **call)
            for item, output in zip(batch, outputs):
                record = {"index": item["index"], "file": item["name"], **result(output)}
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                print(f"Item:{item['index']}", flush=True)


main()
