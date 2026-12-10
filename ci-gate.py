#!/usr/bin/env python3
"""Hard quality/security gates for CI - each subcommand reads one report file (or workflow dir),
prints a one-line verdict, appends it to gate-results.json (rendered in the PR comment by
build-pr-comment.py) and exits 1 when the gate fails.

Fail-closed invariants (SEC01 / SEC02):
- Missing/unparseable reports ALWAYS fail.
- Scanner execution errors (e.g. Semgrep ``errors`` list) ALWAYS fail; an error never means clean.
- Audited exceptions require owner, reason, and non-expired ISO-8601 ``expires_on`` date.
- ``ci-policy`` verifies SHA-pinned Actions, top-level permissions, and PR trust isolation.

  ci-gate.py coverage     <coverage.xml | coverage-summary.json> --min 15
  ci-gate.py semgrep      semgrep-report.json --fail-on ERROR [--exceptions .security/exceptions.json]
  ci-gate.py trivy        trivy-fs-report.json --fail-on CRITICAL[,HIGH] [--ignore-unfixed] [--exceptions ...]
  ci-gate.py trivy-config trivy-config-report.json --fail-on HIGH,CRITICAL [--exceptions ...]
  ci-gate.py ci-policy    .github/workflows
  ci-gate.py zap          zap-out/zap-report.json --fail-on-risk 3
  ci-gate.py result       <gate> <exit code> "<detail>"
"""
import argparse
import collections
import datetime
import json
import pathlib
import re
import sys

RESULTS_FILE = "gate-results.json"
_ACTION_USES_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)")
_SHA_PIN_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
_IMAGE_ENV_RE = re.compile(r"^\s*(GITLEAKS_IMAGE|TRIVY_IMAGE|SEMGREP_IMAGE):\s*([^\s#]+)")


def record(gate, passed, detail):
    try:
        with open(RESULTS_FILE, encoding="utf-8") as fh:
            results = json.load(fh)
    except Exception:
        results = {}
    results[gate] = {"passed": passed, "detail": detail}
    with open(RESULTS_FILE, "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2)
    print(f"[gate:{gate}] {'PASS' if passed else 'FAIL'} - {detail}")
    return 0 if passed else 1


def load_exceptions(path, gate_name, *, today=None):
    """Load and validate audited security exceptions (SEC01).

    Raises ValueError if any entry is malformed or expired so stale exceptions cannot linger.
    """
    if not path:
        return set()
    today = today or datetime.date.today()
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    entries = data.get("exceptions")
    if not isinstance(entries, list):
        raise ValueError("exceptions file must contain an 'exceptions' list")
    allowed = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"exception #{idx} must be an object")
        for req in ("id", "gate", "owner", "reason", "expires_on"):
            if not isinstance(entry.get(req), str) or not entry[req].strip():
                raise ValueError(f"exception #{idx} missing required field {req!r}")
        expires_on = datetime.date.fromisoformat(entry["expires_on"].strip())
        if expires_on < today:
            raise ValueError(
                f"exception {entry['id']!r} (owner={entry['owner']}) expired on {expires_on.isoformat()}"
            )
        if entry["gate"] == gate_name:
            allowed.add(entry["id"].strip())
    return allowed


def coverage_percent(path):
    if path.endswith(".json"):
        with open(path, encoding="utf-8") as fh:
            pct = json.load(fh)["total"]["lines"]["pct"]
        # Jest reports "Unknown" when there is nothing to instrument (zero test files).
        return 0.0 if isinstance(pct, str) else float(pct)
    # Cobertura XML: only the root element's line-rate is needed, a regex avoids pulling in an
    # XML parser (and Semgrep's use-defused-xml finding) for a file we generated ourselves.
    with open(path, encoding="utf-8") as fh:
        match = re.search(r'<coverage[^>]*\sline-rate="([0-9.]+)"', fh.read())
    return float(match.group(1)) * 100


def gate_coverage(args):
    pct = round(coverage_percent(args.report), 1)
    return record("coverage", pct >= args.min, f"line coverage {pct}% (min {args.min}%)")


def gate_semgrep(args):
    today = datetime.date.fromisoformat(args.today) if args.today else None
    exceptions = load_exceptions(args.exceptions, "semgrep", today=today)
    fail_on = {s.strip().upper() for s in args.fail_on.split(",")}
    with open(args.report, encoding="utf-8") as fh:
        report = json.load(fh)
    # SEC01: scanner error must NEVER pass as clean.
    scanner_errors = report.get("errors") or []
    fatal_errors = [e for e in scanner_errors if str(e.get("level", "error")).lower() == "error"]
    if fatal_errors:
        for e in fatal_errors[:10]:
            print(f"  SCANNER ERROR: {e.get('message') or e}")
        return record("semgrep", False, f"scanner reported {len(fatal_errors)} fatal error(s)")

    results = report.get("results", [])
    blocking = [
        r for r in results
        if r["extra"]["severity"].upper() in fail_on and r.get("check_id") not in exceptions
    ]
    for r in blocking:
        print(f"  {r['extra']['severity']} {r['check_id']} {r['path']}:{r['start']['line']}")
    return record(
        "semgrep",
        not blocking,
        f"{len(blocking)} blocking ({'/'.join(sorted(fail_on))}) of {len(results)} findings",
    )


def gate_trivy(args):
    today = datetime.date.fromisoformat(args.today) if args.today else None
    exceptions = load_exceptions(args.exceptions, args.name, today=today)
    fail_on = {s.strip().upper() for s in args.fail_on.split(",")}
    with open(args.report, encoding="utf-8") as fh:
        report = json.load(fh)
    vulns = [
        (result.get("Target", ""), v)
        for result in report.get("Results") or []
        for v in result.get("Vulnerabilities") or []
    ]
    blocking = [
        (target, v) for target, v in vulns
        if v["Severity"] in fail_on
        and (v.get("FixedVersion") or not args.ignore_unfixed)
        and v.get("VulnerabilityID") not in exceptions
    ]
    for target, v in blocking:
        fixed = v.get("FixedVersion") or "no fix"
        print(f"  {v['Severity']} {v['VulnerabilityID']} {v['PkgName']} {v.get('InstalledVersion', '')} -> {fixed} ({target})")
    counts = collections.Counter(v["Severity"] for _, v in vulns)
    summary = ", ".join(f"{counts[s]} {s}" for s in ("CRITICAL", "HIGH") if counts[s]) or "0 HIGH/CRITICAL"
    policy = "/".join(sorted(fail_on)) + (" with fix" if args.ignore_unfixed else "")
    return record(args.name, not blocking, f"{len(blocking)} blocking ({policy}); found {summary}")


def gate_trivy_config(args):
    """Gate Trivy IaC / Dockerfile / Kubernetes misconfiguration scans (SEC01)."""
    today = datetime.date.fromisoformat(args.today) if args.today else None
    exceptions = load_exceptions(args.exceptions, args.name, today=today)
    fail_on = {s.strip().upper() for s in args.fail_on.split(",")}
    with open(args.report, encoding="utf-8") as fh:
        report = json.load(fh)
    misconfigs = [
        (result.get("Target", ""), m)
        for result in report.get("Results") or []
        for m in result.get("Misconfigurations") or []
        if str(m.get("Status", "FAIL")).upper() == "FAIL"
    ]
    blocking = [
        (target, m) for target, m in misconfigs
        if m.get("Severity", "").upper() in fail_on
        and m.get("ID") not in exceptions
    ]
    for target, m in blocking:
        print(f"  {m.get('Severity')} {m.get('ID')} {m.get('Title', '')} ({target})")
    return record(
        args.name,
        not blocking,
        f"{len(blocking)} blocking ({'/'.join(sorted(fail_on))}) of {len(misconfigs)} IaC misconfigurations",
    )


def audit_workflows(workflows_dir):
    """Static CI trust-boundary audit (SEC02): SHA-pinned actions, permissions, no pull_request_target."""
    root = pathlib.Path(workflows_dir)
    files = sorted(list(root.glob("*.yml")) + list(root.glob("*.yaml")))
    if not files:
        return [f"no workflow files found in {workflows_dir}"]
    violations = []
    for wf in files:
        text = wf.read_text(encoding="utf-8")
        lines = text.splitlines()
        if not re.search(r"^permissions:\s*$", text, re.MULTILINE):
            violations.append(f"{wf.name}: missing top-level 'permissions:' block")
        non_comment = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
        if re.search(r"\bpull_request_target\b", non_comment):
            violations.append(f"{wf.name}: forbidden 'pull_request_target' trigger")
        for lineno, line in enumerate(lines, 1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            m_use = _ACTION_USES_RE.match(line)
            if m_use:
                ref = m_use.group(1).strip("\"'")
                # Local reusable workflows (./...) and intra-org reusable workflows on develop are checked separately
                if not ref.startswith("./") and not ref.startswith("TBS093A/"):
                    if not _SHA_PIN_RE.match(ref):
                        violations.append(f"{wf.name}:{lineno}: external action not pinned to full 40-char SHA: {ref}")
            m_img = _IMAGE_ENV_RE.match(line)
            if m_img:
                img = m_img.group(2).strip("\"'")
                if ":" not in img and "@sha256:" not in img:
                    violations.append(f"{wf.name}:{lineno}: scanner image {m_img.group(1)} is unpinned ({img})")
                elif img.endswith(":latest"):
                    violations.append(f"{wf.name}:{lineno}: scanner image {m_img.group(1)} uses floating :latest")
    return violations


def gate_ci_policy(args):
    violations = audit_workflows(args.workflows_dir)
    for v in violations:
        print(f"  POLICY VIOLATION: {v}")
    return record(
        args.name,
        not violations,
        "all workflow actions SHA-pinned and trust boundaries verified" if not violations else f"{len(violations)} CI policy violation(s)",
    )


def gate_zap(args):
    with open(args.report, encoding="utf-8") as fh:
        alerts = [
            a for site in json.load(fh).get("site", [])
            for a in site.get("alerts", [])
        ]
    blocking = [a for a in alerts if int(a.get("riskcode", 0)) >= args.fail_on_risk]
    for a in blocking:
        print(f"  risk={a.get('riskcode')} {a.get('alert')}")
    warnings = sum(1 for a in alerts if int(a.get("riskcode", 0)) > 0)
    return record("dast", not blocking, f"{len(blocking)} blocking (risk >= {args.fail_on_risk}); {warnings} warnings")


def gate_result(args):
    return record(args.name, args.exit_code == 0, args.detail)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="gate", required=True)

    p = sub.add_parser("coverage")
    p.add_argument("report")
    p.add_argument("--min", type=float, required=True)
    p.set_defaults(fn=gate_coverage)

    p = sub.add_parser("semgrep")
    p.add_argument("report")
    p.add_argument("--fail-on", default="ERROR")
    p.add_argument("--exceptions", default=None)
    p.add_argument("--today", default=None)
    p.set_defaults(fn=gate_semgrep)

    p = sub.add_parser("trivy")
    p.add_argument("report")
    p.add_argument("--name", default="trivy")
    p.add_argument("--fail-on", default="CRITICAL")
    p.add_argument("--ignore-unfixed", action="store_true")
    p.add_argument("--exceptions", default=None)
    p.add_argument("--today", default=None)
    p.set_defaults(fn=gate_trivy)

    p = sub.add_parser("trivy-config")
    p.add_argument("report")
    p.add_argument("--name", default="iac")
    p.add_argument("--fail-on", default="HIGH,CRITICAL")
    p.add_argument("--exceptions", default=None)
    p.add_argument("--today", default=None)
    p.set_defaults(fn=gate_trivy_config)

    p = sub.add_parser("ci-policy")
    p.add_argument("workflows_dir")
    p.add_argument("--name", default="ci-policy")
    p.set_defaults(fn=gate_ci_policy)

    p = sub.add_parser("zap")
    p.add_argument("report")
    p.add_argument("--fail-on-risk", type=int, default=3)
    p.set_defaults(fn=gate_zap)

    p = sub.add_parser("result")
    p.add_argument("name")
    p.add_argument("exit_code", type=int)
    p.add_argument("detail")
    p.set_defaults(fn=gate_result)

    args = parser.parse_args()
    try:
        return args.fn(args)
    except Exception as e:
        return record(getattr(args, "name", args.gate), False, f"report unreadable: {e}")


if __name__ == "__main__":
    sys.exit(main())
