"""The replica gives a chat model its chat template; other models get the plain prompt.

serve.py imports torch, so the text helpers are taken from its source and run on their own.
"""

import ast
from pathlib import Path

SERVE = Path(__file__).resolve().parents[1] / "xgpu" / "workloads" / "inference_scripts" / "serve.py"
HELPERS = {"_extract_prompt", "_max_new_tokens", "_messages", "_text_input"}


def _helpers() -> dict:
    tree = ast.parse(SERVE.read_text(encoding="utf-8"))
    keep = [
        node
        for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name in HELPERS)
        or (isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "MAX_NEW_TOKENS" for t in node.targets))
    ]
    namespace: dict = {}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "serve.py", "exec"), namespace)
    return namespace


class ChatTokenizer:
    chat_template = "{% for m in messages %}...{% endfor %}"

    def apply_chat_template(self, messages, tokenize, add_generation_prompt):
        assert tokenize is False and add_generation_prompt is True
        turns = "".join(f"<|{m['role']}|>{m['content']}" for m in messages)
        return turns + "<|assistant|>"


class PlainTokenizer:
    chat_template = None


class Pipeline:
    def __init__(self, tokenizer):
        self.tokenizer = tokenizer


def test_a_bare_prompt_to_a_chat_model_is_wrapped_as_a_user_turn():
    text_input = _helpers()["_text_input"]
    got = text_input(Pipeline(ChatTokenizer()), {"prompt": "Write a haiku about GPUs."})
    assert got == "<|user|>Write a haiku about GPUs.<|assistant|>"


def test_chat_messages_keep_their_roles():
    text_input = _helpers()["_text_input"]
    messages = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}]
    got = text_input(Pipeline(ChatTokenizer()), {"prompt": "system: Be brief.\nuser: Hi", "messages": messages})
    assert got == "<|system|>Be brief.<|user|>Hi<|assistant|>"


def test_a_model_without_a_chat_template_gets_the_plain_prompt():
    text_input = _helpers()["_text_input"]
    assert text_input(Pipeline(PlainTokenizer()), {"prompt": "Once upon a time"}) == "Once upon a time"


def test_max_new_tokens_reads_either_name_and_is_bounded():
    limit = _helpers()["_max_new_tokens"]
    assert limit({}) == 128
    assert limit({"max_tokens": 50}) == 50
    assert limit({"max_new_tokens": 10**6}) == 1024
