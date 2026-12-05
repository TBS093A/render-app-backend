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

import json
import os
import random
import sys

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

    trainer = Trainer(
        model=model,
        args=TrainingArguments(
            output_dir="/tmp/xgpu-train",
            num_train_epochs=args["epochs"],
            learning_rate=args["learning_rate"],
            per_device_train_batch_size=args["batch_size"],
            per_device_eval_batch_size=args["batch_size"],
            gradient_accumulation_steps=args["gradient_accumulation"],
            logging_steps=1,
            eval_strategy="epoch" if evaluation else "no",
            save_strategy="no",
            report_to=[],
            seed=args["seed"],
            use_cpu=target == "cpu",
            bf16=bf16,
        ),
        train_dataset=train,
        eval_dataset=evaluation,
        data_collator=DataCollatorForLanguageModeling(tokenizer, mlm=False),
        callbacks=[Report()],
    )
    outcome = trainer.train()
    metrics = {
        "train_loss": outcome.training_loss,
        "steps": outcome.global_step,
        "train_examples": len(train),
        "eval_examples": len(evaluation) if evaluation else 0,
    }
    if evaluation:
        metrics["eval_loss"] = trainer.evaluate()["eval_loss"]

    if args["merge"]:
        model = model.merge_and_unload()  # a plain model again: usable without peft
    model.save_pretrained(args["out"])
    tokenizer.save_pretrained(args["out"])
    with open(os.path.join(args["out"], "metrics.json"), "w", encoding="utf-8") as out:
        json.dump(metrics, out)
    print("Metrics:" + json.dumps(metrics), flush=True)


main()
