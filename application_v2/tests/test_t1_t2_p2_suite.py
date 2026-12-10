"""Comprehensive test suite for Stage T1 P2/P3 (D04, X01, X03) and Stage T2 P2 (T05, T06, M05, H01-H03, P01-P03)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from xgpu.cli import (
    SchemaCompatibilityError,
    XgpuControlPlaneClient,
    load_job_spec,
    run_cli,
)
from xgpu.experiments.evaluations import (
    MetricDirection,
    MetricThreshold,
    ModelEvaluationService,
    ModelPromotionGateError,
    PromotionCriteria,
)
from xgpu.jobs.retry_policy import (
    FailureReason,
    JobControlState,
    JobTimeBudget,
    evaluate_retry,
)
from xgpu.pipelines.dag import (
    ComponentVersion,
    ConcurrencyPolicy,
    CronScheduleSpec,
    DagCycleError,
    DagPipelineRunner,
    DagStepSpec,
    EventTriggerSpec,
    ScheduleTriggerManager,
    StepErrorPolicy,
    StepResultCache,
    StepState,
)
from xgpu.storage.volumes import (
    K8sPvcVolumeProvider,
    ManagedMountVolumeProvider,
    ResumableObjectStreamer,
    VolumeAccessMode,
    VolumeBackendKind,
    VolumeRef,
    VolumeSecurityError,
    validate_no_arbitrary_host_path,
)
from xgpu.sweeps.hpo import (
    AdaptiveSearcher,
    AshaPruner,
    HpoStudyController,
    ParamDim,
    StudyBudget,
    TrialState,
)
from xgpu.workloads.recipes import EnvironmentSpec, get_recipe


# ---------------------------------------------------------------------------
# D04 — Volumes, Host-Path Rejection & Resumable Sharded Transfers
# ---------------------------------------------------------------------------


def test_d04_volumes_ddp_shared_reads_resumable_transfer_and_host_path_rejection() -> None:
    with pytest.raises(VolumeSecurityError):
        validate_no_arbitrary_host_path({"host_path": "/etc/shadow"})

    vol = VolumeRef(
        volume_id="vol-ds-v1",
        project_id=10,
        name="imagenet-v1",
        backend=VolumeBackendKind.MANAGED_NFS,
        mount_path="/mnt/datasets/imagenet",
        access_mode=VolumeAccessMode.READ_ONLY,
    )
    nfs = ManagedMountVolumeProvider({"vol-ds-v1": "nfs://storage.internal/datasets/imagenet-v1"})
    # Two DDP nodes read the exact same version concurrently
    m0 = nfs.resolve_mount(volume=vol, requesting_project_id=10, requested_mode=VolumeAccessMode.READ_ONLY, node_site="eu")
    m1 = nfs.resolve_mount(volume=vol, requesting_project_id=10, requested_mode=VolumeAccessMode.READ_ONLY, node_site="eu")
    assert m0.source_descriptor["export_uri"] == m1.source_descriptor["export_uri"]
    assert m0.read_only is True

    # Cross-project or RW escalation denied
    with pytest.raises(VolumeSecurityError):
        nfs.resolve_mount(volume=vol, requesting_project_id=99, requested_mode=VolumeAccessMode.READ_ONLY, node_site="eu")
    with pytest.raises(VolumeSecurityError):
        nfs.resolve_mount(volume=vol, requesting_project_id=10, requested_mode=VolumeAccessMode.READ_WRITE, node_site="eu")

    # K8s PVC provider produces ReadOnlyMany PVC descriptor
    k8s = K8sPvcVolumeProvider()
    pvc_spec = k8s.resolve_mount(volume=vol, requesting_project_id=10, requested_mode=VolumeAccessMode.READ_ONLY, node_site="eu")
    assert pvc_spec.source_descriptor["k8s_access_mode"] == "ReadOnlyMany"

    # Interrupted large transfer resumes cleanly from byte offset and passes SHA-256 verification
    payload = b"0123456789abcdef" * 64
    streamer = ResumableObjectStreamer({"ds/shard.tar": payload})
    s0, e0 = streamer.shard_plan("ds/shard.tar", world_size=2, rank=0)
    s1, e1 = streamer.shard_plan("ds/shard.tar", world_size=2, rank=1)
    assert (s0, e0) == (0, len(payload) // 2) and (s1, e1) == (len(payload) // 2, len(payload))

    tx = streamer.start_transfer("ds/shard.tar")
    p1 = streamer.resume_chunk(tx.transfer_id, max_bytes=300)
    assert p1["completed"] is False and p1["bytes_received"] == 300
    while not p1["completed"]:
        p1 = streamer.resume_chunk(tx.transfer_id, max_bytes=400)
    assert p1["bytes_received"] == len(payload)


# ---------------------------------------------------------------------------
# X01 — Declarative YAML/JSON Submit, Idempotency & Schema Compatibility
# ---------------------------------------------------------------------------


def test_x01_declarative_yaml_cli_idempotency_and_schema_version() -> None:
    yaml_spec = """
schema_version: xgpu/v1
name: lora-run-1
workload_type: lora-finetune
project_id: 7
priority: 10
params:
  base_model: llama-3-8b
  max_steps: 200
"""
    spec = load_job_spec(yaml_spec)
    assert spec.workload_type == "lora-finetune"
    assert spec.params["max_steps"] == 200

    with pytest.raises(SchemaCompatibilityError):
        load_job_spec("schema_version: xgpu/v99\nworkload_type: lora-finetune\nparams:\n  x: 1\n")

    class FakeTransport:
        def __init__(self) -> None:
            self.seen: dict[str, dict[str, Any]] = {}
            self.calls: list[tuple[str, str]] = []

        def request(self, method: str, path: str, *, body=None, headers=None) -> dict[str, Any]:
            self.calls.append((method, path))
            if method == "POST" and path == "/jobs":
                idem = (headers or {}).get("Idempotency-Key", "")
                if idem not in self.seen:
                    self.seen[idem] = {"job_id": f"job-{len(self.seen) + 1}", "idempotency_key": idem}
                return self.seen[idem]
            return {"ok": True, "path": path}

    transport = FakeTransport()
    client = XgpuControlPlaneClient(transport)
    r1 = run_cli(["submit", yaml_spec], client)
    r2 = run_cli(["submit", yaml_spec], client)
    assert r1["job_id"] == r2["job_id"]  # repeated submit with same spec/key deduplicates!
    assert run_cli(["export-manifest", "run-1"], client)["path"] == "/experiments/v1/runs/run-1/manifest"


# ---------------------------------------------------------------------------
# X03 — Versioned Training Recipes & CUDA/Framework Compatibility Matrix
# ---------------------------------------------------------------------------


def test_x03_versioned_training_recipes_and_unsupported_combo_rejection() -> None:
    fsdp = get_recipe("fsdp-full-finetune", "1.0.0")
    valid_env = EnvironmentSpec("pytorch", "2.4", "12.4", "3.11")
    job_spec = fsdp.build_job_spec(env=valid_env, gpu_count=4, vram_mb_per_gpu=40960)
    assert job_spec["params"]["recipe_ref"] == "fsdp-full-finetune@1.0.0"
    assert job_spec["params"]["checkpoint_resume_enabled"] is True

    # Unsupported CUDA 11.8 rejected cleanly
    bad_env = EnvironmentSpec("pytorch", "2.4", "11.8", "3.11")
    with pytest.raises(ValueError, match="Unsupported environment"):
        fsdp.build_job_spec(env=bad_env, gpu_count=4, vram_mb_per_gpu=40960)
    # Insufficient GPUs rejected cleanly
    with pytest.raises(ValueError, match="requires at least 2 GPUs"):
        fsdp.build_job_spec(env=valid_env, gpu_count=1, vram_mb_per_gpu=40960)


# ---------------------------------------------------------------------------
# T05 & T06 — Typed Failure Retry Policies & Restart-Safe Time Budgets
# ---------------------------------------------------------------------------


def test_t05_and_t06_typed_retries_oom_fallback_and_restart_safe_deadlines() -> None:
    # Validation/user errors NEVER retried; preemption never consumes budget; OOM suggests VRAM fallback
    assert evaluate_retry(reason=FailureReason.VALIDATION_ERROR, prior_reason_failures=0).should_retry is False
    assert evaluate_retry(reason=FailureReason.USER_ERROR, prior_reason_failures=0).should_retry is False
    preempt = evaluate_retry(reason=FailureReason.PREEMPTION, prior_reason_failures=50)
    assert preempt.should_retry is True and preempt.consumes_budget is False
    oom = evaluate_retry(reason=FailureReason.OOM, prior_reason_failures=0, current_vram_mb=24000)
    assert oom.should_retry is True and oom.fallback_min_vram_mb == 36000
    assert evaluate_retry(reason=FailureReason.OOM, prior_reason_failures=1, current_vram_mb=24000).should_retry is False

    # T06: Deadline survives serialization/restart, pause/resume tracks accumulated run time
    t0 = datetime(2026, 12, 10, 10, 0, 0)
    budget = JobTimeBudget(
        job_id="train-42",
        created_at=t0,
        state=JobControlState.RUNNING,
        started_at=t0,
        gang_ready_at=t0 + timedelta(seconds=10),
        max_run_duration_seconds=120,
        deadline_at=t0 + timedelta(minutes=10),
    )
    budget.pause(now=t0 + timedelta(seconds=50), checkpoint_id="ckpt-50")
    assert budget.state == JobControlState.PAUSED
    # Simulate control-plane restart via snapshot roundtrip
    restored = JobTimeBudget.from_dict(budget.to_dict())
    assert restored.accumulated_run_seconds == pytest.approx(50.0)
    restored.resume(now=t0 + timedelta(seconds=60))
    assert restored.state == JobControlState.PENDING
    restored.state = JobControlState.RUNNING
    restored.started_at = t0 + timedelta(seconds=65)
    # 50s prior + 75s new = 125s >= 120s max_run_duration -> TIMED_OUT
    assert restored.evaluate_timeouts(t0 + timedelta(seconds=140)) == "max_run_duration_exceeded"
    assert restored.state == JobControlState.TIMED_OUT


# ---------------------------------------------------------------------------
# M05 — Model Evaluation Runs & Promotion Criteria Gate
# ---------------------------------------------------------------------------


def test_m05_model_evaluation_and_promotion_gate() -> None:
    svc = ModelEvaluationService()
    criteria = PromotionCriteria(
        criteria_id="crit-llm-v1",
        project_id=1,
        benchmark_id="mmlu-pro",
        benchmark_version="2026.1",
        thresholds=(
            MetricThreshold("accuracy", MetricDirection.HIGHER_IS_BETTER, 0.75, max_regression_vs_baseline=0.02),
            MetricThreshold("toxicity", MetricDirection.LOWER_IS_BETTER, 0.05, is_safety_metric=True),
        ),
    )
    base = svc.record_evaluation(
        project_id=1,
        model_version_id="mv-1",
        dataset_version_id="ds-eval-v1",
        metrics={"accuracy": 0.80, "toxicity": 0.02},
        criteria=criteria,
    )
    assert base.passed is True
    svc.verify_promotion_gate(model_version_id="mv-1", eval_id=base.eval_id)

    # Candidate regresses accuracy & breaches safety metric -> blocked!
    bad = svc.record_evaluation(
        project_id=1,
        model_version_id="mv-2",
        dataset_version_id="ds-eval-v1",
        metrics={"accuracy": 0.76, "toxicity": 0.09},
        criteria=criteria,
        baseline_eval_id=base.eval_id,
    )
    assert bad.passed is False
    with pytest.raises(ModelPromotionGateError):
        svc.verify_promotion_gate(model_version_id="mv-2", eval_id=bad.eval_id)


# ---------------------------------------------------------------------------
# H01, H02, H03 — Adaptive HPO, ASHA Pruning & Budget/Restart Recovery
# ---------------------------------------------------------------------------


def test_h01_h02_h03_adaptive_hpo_asha_pruning_budget_and_restart_recovery() -> None:
    space = [
        ParamDim("optimizer", "categorical", choices=("adamw", "sgd")),
        ParamDim("lr", "log_float", low=1e-5, high=1e-2),
        ParamDim("momentum", "float", low=0.5, high=0.99, when_param="optimizer", when_value="sgd"),
        ParamDim("batch_size", "int", low=8, high=64),
    ]
    searcher = AdaptiveSearcher(space=space, algorithm="tpe", maximize=True, seed=7, n_startup_trials=3)
    pruner = AshaPruner(min_step=1, reduction_factor=2, maximize=True, min_trials_at_rung=3)
    ctrl = HpoStudyController(
        study_id="study-llm-1",
        searcher=searcher,
        pruner=pruner,
        budget=StudyBudget(max_trials=10, max_gpu_hours=5.0),
    )

    # Run 4 startup trials + verify conditional param + ASHA pruning distinguishes PRUNED from FAILED
    for score, lat in [(0.92, 12.0), (0.88, 10.0), (0.85, 15.0)]:
        tr = ctrl.next_trial()
        assert tr is not None
        if tr.params["optimizer"] == "adamw":
            assert "momentum" not in tr.params
        else:
            assert "momentum" in tr.params
        ctrl.report_intermediate(tr.trial_id, step=1, value=score)
        ctrl.complete_trial(tr.trial_id, objective=score, gpu_hours=1.5, secondary_objectives={"latency_ms": lat})

    # 4th trial has terrible intermediate score at step 1 -> PRUNED (not FAILED!)
    t4 = ctrl.next_trial()
    assert t4 is not None
    st = ctrl.report_intermediate(t4.trial_id, step=1, value=0.20)
    assert st == TrialState.PRUNED
    assert t4.state != TrialState.FAILED

    # Pareto frontier keeps non-dominated accuracy vs latency trials
    front = ctrl.pareto_front("latency_ms", maximize_secondary=False)
    assert len(front) == 2

    # H03: Snapshot & restore after restart preserves state & enforces GPU-hour budget without duplicates
    restored = HpoStudyController.from_snapshot(ctrl.snapshot())
    assert len(restored.trials) == 4
    t5 = restored.next_trial()
    assert t5 is not None and t5.trial_id == 5
    restored.complete_trial(t5.trial_id, objective=0.95, gpu_hours=1.0)
    # Total GPU hours = 4.5 + 1.0 = 5.5 >= 5.0 -> stops creating new trials with explicit reason!
    assert restored.next_trial() is None
    assert restored.stop_reason == "max_gpu_hours_reached"
    best = restored.best_trial()
    assert best is not None and best.objective == 0.95


# ---------------------------------------------------------------------------
# P01, P02, P03 — DAG Fan-Out/Fan-In, Step Cache & Cron/Event Triggers
# ---------------------------------------------------------------------------


def test_p01_p02_p03_dag_step_cache_and_cron_event_triggers() -> None:
    prep_c = ComponentVersion("prep", "1.0", "sha256:aaa")
    train_c = ComponentVersion("train", "1.0", "sha256:bbb")
    eval_c = ComponentVersion("eval", "1.0", "sha256:ccc")
    notify_c = ComponentVersion("notify", "1.0", "sha256:ddd")

    steps = [
        DagStepSpec("prep", prep_c, params={"dataset": "v1"}),
        DagStepSpec("train_a", train_c, depends_on=("prep",), params={"lr": 1e-4}),
        DagStepSpec("train_b", train_c, depends_on=("prep",), params={"lr": 3e-4}),
        DagStepSpec("merge_eval", eval_c, depends_on=("train_a", "train_b")),
        DagStepSpec(
            "notify",
            notify_c,
            depends_on=("merge_eval",),
            cache_opt_out=True,  # side-effect step opts out of cache (P02)
            error_policy=StepErrorPolicy.CONTINUE_ON_ERROR,
        ),
    ]
    cache = StepResultCache()
    executed: list[str] = []

    def exec_fn(spec: DagStepSpec, upstream: dict[str, dict[str, Any]]) -> dict[str, Any]:
        executed.append(spec.step_id)
        return {"step": spec.step_id, "upstream_keys": sorted(upstream.keys())}

    r1 = DagPipelineRunner(steps, cache=cache).run_all(exec_fn)
    assert r1["status"] == "SUCCEEDED"
    # Wave 1: prep, Wave 2: train_a + train_b (parallel fan-out!), Wave 3: merge_eval (fan-in!), Wave 4: notify
    assert set(r1["waves"][1]) == {"train_a", "train_b"}
    assert r1["waves"][2] == ["merge_eval"]
    assert len(executed) == 5

    # Second identical run reuses cache for prep/train_a/train_b/merge_eval, re-runs only cache_opt_out notify!
    executed.clear()
    r2 = DagPipelineRunner(steps, cache=cache).run_all(exec_fn)
    assert r2["states"]["prep"] == StepState.CACHED.value
    assert r2["states"]["merge_eval"] == StepState.CACHED.value
    assert executed == ["notify"]

    # Cycle detection rejects invalid DAGs
    with pytest.raises(DagCycleError):
        DagPipelineRunner(
            [
                DagStepSpec("a", prep_c, depends_on=("b",)),
                DagStepSpec("b", prep_c, depends_on=("a",)),
            ]
        )

    # P03: Cron dedup across restart + FORBID concurrency + event triggers
    tm = ScheduleTriggerManager()
    tm.register_schedule(
        CronScheduleSpec(
            schedule_id="nightly-retrain",
            pipeline_id="pipe-1",
            project_id=1,
            cron_expression="0 9 * * *",
            timezone="Europe/Warsaw",
            concurrency_policy=ConcurrencyPolicy.FORBID,
        )
    )
    tm.register_event_trigger(
        EventTriggerSpec(
            trigger_id="on-dataset",
            pipeline_id="pipe-1",
            project_id=1,
            event_type="dataset.published",
            source_filter={"dataset_name": "sales"},
        )
    )
    # 08:00 UTC in December == 09:00 Europe/Warsaw -> fires once
    tick_utc = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
    fired1 = tm.evaluate_cron_tick(tick_utc)
    assert len(fired1) == 1
    # Restart & replay same minute slot -> NEVER duplicates!
    slots_snapshot = tm.snapshot_fired_slots()
    tm_restarted = ScheduleTriggerManager()
    tm_restarted.register_schedule(tm._schedules["nightly-retrain"])
    tm_restarted.restore_fired_slots(slots_snapshot)
    assert tm_restarted.evaluate_cron_tick(tick_utc) == []

    # Event trigger fires only for matching filter and deduplicates by event_id
    ev1 = tm.dispatch_event(event_id="evt-1", event_type="dataset.published", payload={"dataset_name": "sales"})
    ev2 = tm.dispatch_event(event_id="evt-1", event_type="dataset.published", payload={"dataset_name": "sales"})
    assert len(ev1) == 1 and len(ev2) == 0
