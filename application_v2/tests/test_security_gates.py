"""Tests for Stage Q1: SEC01 (SAST/SCA/IaC/secrets & audited exceptions), SEC02 (CI policy), SEC05 (provenance)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from xgpu.security import (
    ArtifactProvenance,
    ProvenanceErrorCode,
    ProvenanceVerificationError,
    TrustedReleasePolicy,
    sha256_file,
    verify_provenance,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_GATE_SCRIPT = REPO_ROOT / "ci-gate.py"


def _load_ci_gate():
    spec = importlib.util.spec_from_file_location("ci_gate_mod", CI_GATE_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _run_gate(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CI_GATE_SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


# --- SEC01: SAST, SCA, IaC, secrets, scanner errors, and expiring exceptions ---------------------


def test_sec01_semgrep_blocks_finding_and_blocks_scanner_errors(tmp_path: Path):
    clean = tmp_path / "clean.json"
    clean.write_text(json.dumps({"results": [], "errors": []}), encoding="utf-8")
    assert _run_gate(tmp_path, "semgrep", str(clean), "--fail-on", "ERROR").returncode == 0

    finding = tmp_path / "finding.json"
    finding.write_text(
        json.dumps(
            {
                "results": [
                    {
                        "check_id": "python.lang.security.audit.subprocess-shell-true",
                        "path": "app.py",
                        "start": {"line": 12},
                        "extra": {"severity": "ERROR"},
                    }
                ],
                "errors": [],
            }
        ),
        encoding="utf-8",
    )
    assert _run_gate(tmp_path, "semgrep", str(finding), "--fail-on", "ERROR").returncode == 1

    # Scanner error MUST NEVER pass as clean
    errored = tmp_path / "errored.json"
    errored.write_text(
        json.dumps({"results": [], "errors": [{"level": "error", "message": "rule fetch failed"}]}),
        encoding="utf-8",
    )
    res = _run_gate(tmp_path, "semgrep", str(errored), "--fail-on", "ERROR")
    assert res.returncode == 1
    assert "fatal error" in res.stdout


def test_sec01_trivy_sca_and_expiring_audited_exceptions(tmp_path: Path):
    vuln_report = tmp_path / "trivy-fs.json"
    vuln_report.write_text(
        json.dumps(
            {
                "Results": [
                    {
                        "Target": "requirements.txt",
                        "Vulnerabilities": [
                            {
                                "VulnerabilityID": "CVE-2026-99999",
                                "PkgName": "demo-lib",
                                "InstalledVersion": "1.0.0",
                                "FixedVersion": "1.0.1",
                                "Severity": "CRITICAL",
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert _run_gate(tmp_path, "trivy", str(vuln_report), "--name", "sca-fs", "--fail-on", "CRITICAL").returncode == 1

    # Active audited exception with owner, reason and future expiry allows it
    valid_exc = tmp_path / "exc-valid.json"
    valid_exc.write_text(
        json.dumps(
            {
                "exceptions": [
                    {
                        "id": "CVE-2026-99999",
                        "gate": "sca-fs",
                        "owner": "security-team",
                        "reason": "Mitigated behind gateway while upstream patch is validated",
                        "expires_on": "2027-01-15",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert (
        _run_gate(
            tmp_path,
            "trivy",
            str(vuln_report),
            "--name",
            "sca-fs",
            "--fail-on",
            "CRITICAL",
            "--exceptions",
            str(valid_exc),
            "--today",
            "2026-12-10",
        ).returncode
        == 0
    )

    # Expired exception FAILS the gate
    res_expired = _run_gate(
        tmp_path,
        "trivy",
        str(vuln_report),
        "--name",
        "sca-fs",
        "--fail-on",
        "CRITICAL",
        "--exceptions",
        str(valid_exc),
        "--today",
        "2027-02-01",
    )
    assert res_expired.returncode == 1
    assert "expired" in res_expired.stdout.lower()


def test_sec01_trivy_iac_blocks_risky_manifest_and_passes_clean(tmp_path: Path):
    risky = tmp_path / "iac-risky.json"
    risky.write_text(
        json.dumps(
            {
                "Results": [
                    {
                        "Target": "Dockerfile",
                        "Misconfigurations": [
                            {
                                "ID": "DS002",
                                "Title": "Image user should not be 'root'",
                                "Severity": "HIGH",
                                "Status": "FAIL",
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert _run_gate(tmp_path, "trivy-config", str(risky), "--fail-on", "HIGH,CRITICAL").returncode == 1

    clean = tmp_path / "iac-clean.json"
    clean.write_text(json.dumps({"Results": [{"Target": "Dockerfile", "Misconfigurations": []}]}), encoding="utf-8")
    assert _run_gate(tmp_path, "trivy-config", str(clean), "--fail-on", "HIGH,CRITICAL").returncode == 0


# --- SEC02: CI runner isolation, SHA-pinned actions, and workflow trust boundaries ---------------


def test_sec02_repo_workflows_pass_ci_policy_audit(tmp_path: Path):
    res = _run_gate(tmp_path, "ci-policy", str(REPO_ROOT / ".github" / "workflows"))
    assert res.returncode == 0, res.stdout + res.stderr


def test_sec02_ci_policy_rejects_unpinned_actions_pull_request_target_and_floating_images(tmp_path: Path):
    ci_gate = _load_ci_gate()
    bad_dir = tmp_path / "workflows"
    bad_dir.mkdir()
    (bad_dir / "bad.yml").write_text(
        "\n".join(
            [
                "name: bad",
                "on: [pull_request_target]",
                "env:",
                "  SEMGREP_IMAGE: semgrep/semgrep:latest",
                "jobs:",
                "  build:",
                "    runs-on: ubuntu-latest",
                "    steps:",
                "      - uses: actions/checkout@v5",
            ]
        ),
        encoding="utf-8",
    )
    violations = ci_gate.audit_workflows(bad_dir)
    joined = "\n".join(violations)
    assert "missing top-level 'permissions:'" in joined
    assert "forbidden 'pull_request_target'" in joined
    assert "not pinned to full 40-char SHA" in joined
    assert "uses floating :latest" in joined


# --- SEC05: Verifiable release provenance, digest pinning, and issuer/workflow allowlist ---------


def test_sec05_provenance_verification_passes_valid_and_rejects_tampering(tmp_path: Path):
    artifact = tmp_path / "xgpu-infra-0.1.0.tar.gz"
    artifact.write_bytes(b"deterministic-release-bytes")
    actual_digest = sha256_file(artifact)
    sbom_digest = "sha256:" + "a" * 64
    commit_sha = "1" * 40

    policy = TrustedReleasePolicy(
        allowed_issuers=frozenset({"https://token.actions.githubusercontent.com"}),
        allowed_workflows=frozenset(
            {"TBS093A/render-app-backend/.github/workflows/release.yml@refs/heads/develop"}
        ),
        allowed_repositories=frozenset({"TBS093A/render-app-backend"}),
    )

    valid = ArtifactProvenance(
        schema_version="1",
        artifact_name="render-app-backend",
        version="2.1.0",
        repository="TBS093A/render-app-backend",
        commit_sha=commit_sha,
        digest=actual_digest,
        builder_workflow="TBS093A/render-app-backend/.github/workflows/release.yml@refs/heads/develop",
        issuer="https://token.actions.githubusercontent.com",
        sbom_digest=sbom_digest,
    )
    # Valid artifact from trusted SHA & release workflow passes
    verify_provenance(valid, actual_digest=actual_digest, policy=policy, expected_commit_sha=commit_sha)

    # Tampered artifact digest is rejected
    tampered_digest = "sha256:" + "f" * 64
    with pytest.raises(ProvenanceVerificationError) as exc_digest:
        verify_provenance(valid, actual_digest=tampered_digest, policy=policy, expected_commit_sha=commit_sha)
    assert ProvenanceErrorCode.DIGEST_MISMATCH in exc_digest.value.codes

    # Untrusted issuer and untrusted workflow are rejected
    bad_origin = ArtifactProvenance.from_dict(
        {
            **valid.to_dict(),
            "issuer": "https://untrusted.example.invalid",
            "builder_workflow": "attacker/fork/.github/workflows/release.yml@refs/heads/main",
            "sbom_digest": "invalid",
        }
    )
    with pytest.raises(ProvenanceVerificationError) as exc_origin:
        verify_provenance(bad_origin, actual_digest=actual_digest, policy=policy, expected_commit_sha=commit_sha)
    assert {
        ProvenanceErrorCode.UNTRUSTED_ISSUER,
        ProvenanceErrorCode.UNTRUSTED_WORKFLOW,
        ProvenanceErrorCode.MISSING_SBOM,
    }.issubset(exc_origin.value.codes)
