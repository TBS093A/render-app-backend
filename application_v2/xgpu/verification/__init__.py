"""Result verification for work done on other users' nodes.

After a task succeeds on a node the job owner does not own, a sample of its work may be re-done on
another node (a check task, see ``sampling``); when the check succeeds the reconciler compares the
two outputs (``service.judge_checks``). Agreement raises both nodes' reputation; a disagreement
rejects the original attempt, re-runs the task elsewhere and lowers the node's reputation. Nodes
with a poor record get no more work from other users (``scheduling.placement``).
"""
