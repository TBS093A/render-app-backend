# CI Security Gates, Runner Trust Boundaries & Release Provenance (SEC01, SEC02, SEC05)

## SEC01 — Required Security Scanners & Audited Exceptions
- **Scanners in `pre-merge.yml`:**
  - Secret scan (`gitleaks` over tracked commit files via `git archive HEAD`).
  - SAST (`Semgrep` with pinned image version; fails on `ERROR` or any scanner fatal error).
  - SCA dependencies (`Trivy fs` on `requirements.txt`) & container image (`Trivy image`).
  - IaC misconfiguration scan (`Trivy config` on `application_v2/Dockerfile`).
- **Fail-closed semantics (`ci-gate.py`):** Missing/unparseable reports and scanner execution errors
  always fail the gate — an error never evaluates as clean.
- **Exception Registry (`.security/exceptions.json`):** Every exception requires `id`, `gate`,
  `owner`, `reason`, and an ISO-8601 `expires_on` date. Expired or malformed entries fail CI.

## SEC02 — Runner Isolation & Pipeline Trust Boundaries
- **Untrusted PR boundary (`pre-merge.yml`):** Runs on ephemeral GitHub-hosted `ubuntu-latest`
  runners with minimal `permissions: { contents: read }`, `persist-credentials: false`, zero
  production secrets, and never uses `pull_request_target`.
- **Trusted promotion & release (`post-merge.yml`, `release.yml`):** Executes only on merged
  `develop` commits with explicit `$SHA`, promoting the exact tested image artifact without
  untrusted PR cache promotion.
- **Action & scanner pinning (`ci-gate.py ci-policy`):** Every external GitHub Action must be
  pinned to a full 40-character commit SHA and every scanner image must be pinned to a concrete
  version/digest (never `:latest`).

## SEC05 — Verifiable Release Provenance & SBOM
- `release.yml` generates a CycloneDX SBOM (`sbom.cdx.json`) and a structured `provenance.json`
  binding `artifact_name`, `version`, `repository`, full 40-char `commit_sha`, `digest`,
  `builder_workflow`, `issuer`, and `sbom_digest`, attaching both to the GitHub Release.
- `xgpu.security.provenance.verify_provenance()` enforces digest equality, commit SHA, trusted
  issuer allowlist, allowed release workflow, and SBOM linkage prior to installation or promotion.
- Per ADR A17, provenance verifies origin and build integrity; it complements (rather than
  replaces) SAST/SCA, code review, and runtime isolation.
