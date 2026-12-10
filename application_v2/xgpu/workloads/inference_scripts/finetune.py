# LoRA / QLoRA fine-tuning of a causal language model (transformers + peft), run in
# XGPU_INFERENCE_IMAGE by the lora-finetune workload as ``python -c "ARGS = {...}; <this file>"``.
# Not imported by the backend.
#
# ARGS:
#   model        directory of the base model (a Hugging Face snapshot)
#   device       CUDA | CPU
#   items        directory of the training files: .txt/.md (one example per file), .jsonl (one per line),
#                .json (a list of examples); an example is {"text"} or {"prompt", "completion"}
#   out          output directory: the LoRA adapter (or with merge the merged model), the tokenizer, metrics.json
#   epochs, learning_rate, batch_size, gradient_accumulation, max_length, eval_fraction, seed,
#   lora_r, lora_alpha, lora_dropout, target_modules (null: peft's default for the model type),
#   load_in_4bit (QLoRA, CUDA only), merge (save the base model with the adapter merged in)
#
# Prints "Progress:<0..1000>" as training advances and "Metrics:{...}" with each log.

import hashlib
import json
import os
import random
import shutil
import sys
from datetime import datetime, timezone

import torch
from peft import LoraConfig, get_peft_model
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    DataCollatorForLanguageModeling,
    Trainer,
    TrainerCallback,
    TrainingArguments,
)

args = ARGS  # noqa: F821 - defined by the backend in front of this script


def device():
    if args["device"] == "CUDA":
        if not torch.cuda.is_available():
            sys.exit("CUDA requested but no GPU is visible in the container")
        return "cuda"
    if args["load_in_4bit"]:
        sys.exit("load_in_4bit needs a CUDA device")
    return "cpu"


def example_text(example):
    if isinstance(example, str):
        return example
    if isinstance(example, dict):
        if isinstance(example.get("text"), str):
            return example["text"]
        if isinstance(example.get("prompt"), str) and isinstance(example.get("completion"), str):
            return example["prompt"] + example["completion"]
    return None


def examples():
    texts = []
    for path in sorted(os.path.join(args["items"], name) for name in os.listdir(args["items"])):
        with open(path, encoding="utf-8", errors="replace") as handle:
            if path.endswith(".jsonl"):
                texts += [example_text(json.loads(line)) for line in handle if line.strip()]
            elif path.endswith(".json"):
                data = json.load(handle)
                texts += [example_text(item) for item in (data if isinstance(data, list) else [data])]
            else:
                texts.append(handle.read())
    texts = [text for text in texts if text and text.strip()]
    if not texts:
        sys.exit("no training examples: use .txt, .jsonl ({text} or {prompt, completion}) or .json files")
    return texts


def _sha256_file(path: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def discover_resume_checkpoint(resume_dir: str | None) -> tuple[str | None, int]:
    """Verify a downloaded committed checkpoint generation in ``resume_dir`` before resuming (T02 + T03).

    Returns ``(checkpoint_subdir_path, generation_number)`` or ``(None, 0)``.
    """
    if not resume_dir or not os.path.isdir(resume_dir):
        return None, 0
    manifest_path = os.path.join(resume_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        return None, 0
    try:
        with open(manifest_path, encoding="utf-8") as handle:
            manifest = json.load(handle)
    except Exception:
        return None, 0
    if manifest.get("status") != "COMMITTED" or not manifest.get("shards"):
        return None, 0
    for shard in manifest["shards"]:
        rel = str(shard["path"]).lstrip("/")
        full = os.path.join(resume_dir, rel)
        if not os.path.isfile(full):
            return None, 0
        actual, _ = _sha256_file(full)
        if actual != shard.get("sha256"):
            return None, 0
    ckpt_dirs = sorted(
        d
        for d in os.listdir(resume_dir)
        if d.startswith("checkpoint-") and os.path.isdir(os.path.join(resume_dir, d))
    )
    if not ckpt_dirs:
        return None, 0
    return os.path.join(resume_dir, ckpt_dirs[-1]), int(manifest.get("generation", 0))


def commit_local_generation(
    checkpoints_root: str,
    hf_checkpoint_dir: str,
    *,
    generation: int,
    step: int,
    keep_last: int,
    metrics: dict | None = None,
) -> str:
    """Publish a Hugging Face checkpoint into an atomic ``gen-<NNNNNN>`` directory (manifest written last)."""
    gen_name = f"gen-{generation:06d}"
    gen_dir = os.path.join(checkpoints_root, gen_name)
    ckpt_basename = os.path.basename(hf_checkpoint_dir.rstrip(os.sep))
    target_ckpt = os.path.join(gen_dir, ckpt_basename)
    os.makedirs(gen_dir, exist_ok=True)
    if os.path.exists(target_ckpt):
        shutil.rmtree(target_ckpt)
    shutil.copytree(hf_checkpoint_dir, target_ckpt)

    shards = []
    for root, _dirs, files in os.walk(target_ckpt):
        for fname in sorted(files):
            abs_path = os.path.join(root, fname)
            rel_path = os.path.relpath(abs_path, gen_dir).replace(os.sep, "/")
            digest, size = _sha256_file(abs_path)
            shards.append({"path": rel_path, "sha256": digest, "size_bytes": size, "rank": 0})

    manifest = {
        "generation": generation,
        "step": int(step),
        "world_size": 1,
        "status": "COMMITTED",
        "shards": shards,
        "metrics": dict(metrics or {}),
        "committed_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp_manifest = os.path.join(gen_dir, ".manifest.json.tmp")
    final_manifest = os.path.join(gen_dir, "manifest.json")
    with open(tmp_manifest, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, sort_keys=True)
    os.replace(tmp_manifest, final_manifest)

    # Prune older local generations beyond retention limit
    existing_gens = sorted(
        d
        for d in os.listdir(checkpoints_root)
        if d.startswith("gen-") and os.path.isdir(os.path.join(checkpoints_root, d))
    )
    if keep_last >= 1 and len(existing_gens) > keep_last:
        for stale in existing_gens[:-keep_last]:
            shutil.rmtree(os.path.join(checkpoints_root, stale), ignore_errors=True)
    return final_manifest


class Examples(torch.utils.data.Dataset):
    def __init__(self, encoded):
        self.encoded = encoded

    def __len__(self):
        return len(self.encoded)

    def __getitem__(self, index):
        return self.encoded[index]


class Report(TrainerCallback):
    def on_log(self, _args, state, _control, logs=None, **_kwargs):
        if logs:
            print("Metrics:" + json.dumps({"step": state.global_step, **logs}), flush=True)
        if state.max_steps:
            print(f"Progress:{int(1000 * state.global_step / state.max_steps)}", flush=True)


class CheckpointCommitCallback(TrainerCallback):
    """Wraps each Trainer checkpoint save into a commit-manifest-last generation under /work/out/checkpoints."""

    def __init__(self, checkpoints_root: str, staging_root: str, *, initial_generation: int, keep_last: int):
        self.checkpoints_root = checkpoints_root
        self.staging_root = staging_root
        self.generation = initial_generation
        self.keep_last = keep_last

    def on_save(self, _args, state, _control, **_kwargs):
        ckpt_dir = os.path.join(self.staging_root, f"checkpoint-{state.global_step}")
        if not os.path.isdir(ckpt_dir):
            return
        self.generation += 1
        last_metrics = state.log_history[-1] if state.log_history else {}
        commit_local_generation(
            self.checkpoints_root,
            ckpt_dir,
            generation=self.generation,
            step=state.global_step,
            keep_last=self.keep_last,
            metrics=last_metrics,
        )


def main():
    target = device()
    random.seed(args["seed"])
    torch.manual_seed(args["seed"])

    tokenizer = AutoTokenizer.from_pretrained(args["model"], local_files_only=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    texts = examples()
    random.shuffle(texts)
    held_out = int(len(texts) * args["eval_fraction"])
    eval_texts, train_texts = texts[:held_out], texts[held_out:]
    encode = lambda batch: [tokenizer(text, truncation=True, max_length=args["max_length"]) for text in batch]  # noqa: E731
    train, evaluation = Examples(encode(train_texts)), Examples(encode(eval_texts)) if eval_texts else None

    options = {"local_files_only": True}
    if args["load_in_4bit"]:
        from transformers import BitsAndBytesConfig

        options["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=torch.bfloat16
        )
    bf16 = target == "cuda" and torch.cuda.is_bf16_supported()
    options["torch_dtype"] = torch.bfloat16 if bf16 else torch.float32
    model = AutoModelForCausalLM.from_pretrained(args["model"], **options)
    model = get_peft_model(
        model,
        LoraConfig(
            r=args["lora_r"],
            lora_alpha=args["lora_alpha"],
            lora_dropout=args["lora_dropout"],
            target_modules=args["target_modules"],
            task_type="CAUSAL_LM",
        ),
    )

    policy = args.get("checkpoint_policy") or {}
    save_every_steps = int(policy.get("save_every_steps", args.get("checkpoint_every_steps", 50)))
    keep_last = int(policy.get("keep_last", args.get("checkpoint_keep_last", 2)))
    keep_best_metric = policy.get("keep_best_metric", args.get("checkpoint_keep_best_metric"))
    resume_enabled = bool(policy.get("resume_from_latest", args.get("resume_from_checkpoint", True)))

    checkpoints_root = os.path.join(args["out"], "checkpoints")
    hf_staging_dir = os.path.join(args["out"], ".hf-checkpoints")
    os.makedirs(checkpoints_root, exist_ok=True)
    os.makedirs(hf_staging_dir, exist_ok=True)

    resume_path, prior_gen = (
        discover_resume_checkpoint(args.get("resume_dir")) if resume_enabled else (None, 0)
    )

    save_strategy = "steps" if save_every_steps > 0 else "epoch"
    load_best = bool(keep_best_metric and evaluation is not None)
    eval_strategy = (save_strategy if load_best else "epoch") if evaluation else "no"
    train_kwargs = {
        "output_dir": hf_staging_dir,
        "num_train_epochs": args["epochs"],
        "learning_rate": args["learning_rate"],
        "per_device_train_batch_size": args["batch_size"],
        "per_device_eval_batch_size": args["batch_size"],
        "gradient_accumulation_steps": args["gradient_accumulation"],
        "logging_steps": 1,
        "eval_strategy": eval_strategy,
        "save_strategy": save_strategy,
        "save_total_limit": keep_last,
        "report_to": [],
        "seed": args["seed"],
        "use_cpu": target == "cpu",
        "bf16": bf16,
    }
    if save_strategy == "steps":
        train_kwargs["save_steps"] = save_every_steps
        if eval_strategy == "steps":
            train_kwargs["eval_steps"] = save_every_steps
    if load_best:
        train_kwargs["load_best_model_at_end"] = True
        train_kwargs["metric_for_best_model"] = keep_best_metric
        train_kwargs["greater_is_better"] = not str(keep_best_metric).endswith("loss")

    trainer = Trainer(
        model=model,
        args=TrainingArguments(**train_kwargs),
        train_dataset=train,
        eval_dataset=evaluation,
        data_collator=DataCollatorForLanguageModeling(tokenizer, mlm=False),
        callbacks=[
            Report(),
            CheckpointCommitCallback(
                checkpoints_root,
                hf_staging_dir,
                initial_generation=prior_gen,
                keep_last=keep_last,
            ),
        ],
    )
    outcome = trainer.train(resume_from_checkpoint=resume_path)
    metrics = {
        "train_loss": outcome.training_loss,
        "steps": outcome.global_step,
        "train_examples": len(train),
        "eval_examples": len(evaluation) if evaluation else 0,
    }
    if evaluation:
        metrics["eval_loss"] = trainer.evaluate()["eval_loss"]

    shutil.rmtree(hf_staging_dir, ignore_errors=True)
    if args["merge"]:
        model = model.merge_and_unload()  # a plain model again: usable without peft
    model.save_pretrained(args["out"])
    tokenizer.save_pretrained(args["out"])
    with open(os.path.join(args["out"], "metrics.json"), "w", encoding="utf-8") as out:
        json.dump(metrics, out)
    print("Metrics:" + json.dumps(metrics), flush=True)


main()
