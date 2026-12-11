"""python -c scripts rebase /work paths onto XGPU_WORK_ROOT (native agents have no /work)."""

import json
import os
import subprocess
import sys

from xgpu.workloads.ai import python_command

ARGS = {"model": "/work/in/model", "nested": {"out": ["/work/out/x.json"]}, "root": "/work", "other": "/workshop", "n": 3}
SCRIPT = "print(json.dumps(ARGS))"


def _run(env_root):
    command = python_command(SCRIPT, ARGS)
    env = {k: v for k, v in os.environ.items() if k != "XGPU_WORK_ROOT"}
    if env_root is not None:
        env["XGPU_WORK_ROOT"] = env_root
    out = subprocess.run([sys.executable, *command[1:]], env=env, capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_container_paths_stay_as_they_are_in_a_container():
    assert _run(None) == ARGS
    assert _run("/work") == ARGS


def test_a_native_agent_gets_paths_under_its_attempt_folder(tmp_path):
    root = str(tmp_path / "attempt-7" / "work")
    got = _run(root)
    assert got["model"] == os.path.join(root, "in", "model")
    assert got["nested"]["out"] == [os.path.join(root, "out", "x.json")]
    assert got["root"] == root
    assert got["other"] == "/workshop"  # only /work itself or below it
    assert got["n"] == 3
