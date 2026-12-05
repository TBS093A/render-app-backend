# Text-to-image generation with diffusers (Stable Diffusion, SDXL, Flux, ...), run in
# XGPU_INFERENCE_IMAGE by the image-generation workload as ``python -c "ARGS = {...}; <this file>"``.
# Not imported by the backend.
#
# ARGS:
#   model       directory of the pipeline (a diffusers snapshot: model_index.json, unet/, vae/, ...)
#   device      CUDA | CPU
#   prompts     the job's prompts; items refer to them by position
#   negative_prompt, width, height, steps, guidance_scale
#   items       [{"index": n, "prompt": position in prompts, "seed": s}]
#   out         output directory: images/img_<index>.png and metadata/<start>_<end>.jsonl
#
# The noise of each image comes from a CPU generator seeded with its own seed, so the same item
# starts from the same latents on any node. Prints "Item:<index>" after each image.

import json
import os
import sys

import torch
from diffusers import AutoPipelineForText2Image

args = ARGS  # noqa: F821 - defined by the backend in front of this script


def device():
    if args["device"] == "CUDA":
        if not torch.cuda.is_available():
            sys.exit("CUDA requested but no GPU is visible in the container")
        return "cuda"
    return "cpu"


def main():
    target = device()
    dtype = torch.float16 if target == "cuda" else torch.float32
    pipe = AutoPipelineForText2Image.from_pretrained(args["model"], torch_dtype=dtype, local_files_only=True)
    pipe = pipe.to(target)
    pipe.set_progress_bar_config(disable=True)

    items = args["items"]
    images_dir = os.path.join(args["out"], "images")
    os.makedirs(images_dir, exist_ok=True)
    os.makedirs(os.path.join(args["out"], "metadata"), exist_ok=True)
    metadata = os.path.join(args["out"], "metadata", f"{items[0]['index']:06d}_{items[-1]['index']:06d}.jsonl")

    with open(metadata, "w", encoding="utf-8") as out:
        for item in items:
            prompt = args["prompts"][item["prompt"]]
            options = {
                "prompt": prompt,
                "width": args["width"],
                "height": args["height"],
                "num_inference_steps": args["steps"],
                "guidance_scale": args["guidance_scale"],
                "generator": torch.Generator(device="cpu").manual_seed(item["seed"]),
            }
            if args.get("negative_prompt"):
                options["negative_prompt"] = args["negative_prompt"]  # not every pipeline takes one
            image = pipe(**options).images[0]
            name = f"images/img_{item['index']:06d}.png"
            image.save(os.path.join(args["out"], name))
            record = {"index": item["index"], "file": name, "prompt": prompt, "seed": item["seed"]}
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
            print(f"Item:{item['index']}", flush=True)


main()
