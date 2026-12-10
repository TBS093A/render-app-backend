# Multi-Tenant Organizations/Projects & Scoped Service Accounts (G01 + G03)

## Overview

XGPU introduces a first-class multi-tenant hierarchy (`Organization -> Project -> ProjectMember`)
paired with a unified `Principal` context (`User | PAT | ServiceAccount`) enforced centrally across
HTTP, WebSocket, and presigned transfer-refresh endpoints.

## Key Design Decisions

1. **Dedicated Tenancy Bounded Context (`xgpu/tenancy/`)**:
   - `Organization`, `Project`, `ProjectMember` (`OWNER`, `ADMIN`, `MEMBER`, `VIEWER`) are modeled
     independently of legacy `ACLGroup`.
   - Core resources (`jobs`, `datasets`, `ai_models`, `three_d_models`, `three_d_renders`,
     `inference_endpoints`, `pipelines`, `sweeps`, `servers`) carry a consistent `project_id` FK.
2. **Strict Tenant Isolation (`xgpu/authz/policy.py`)**:
   - Whenever `project_id IS NOT NULL`, non-admin access requires live membership in that exact
     project; public flags, legacy groups, or prior submission ownership never leak project data.
   - Removing a member immediately revokes their project-scoped PATs and cuts off session/WS/transfer
     access on the next request.
3. **Central `Principal` Context (`xgpu/auth/principal.py`, `xgpu/auth/deps.py`)**:
   - Automation (`ServiceAccount`) is strictly distinct from human users and can never receive
     global admin privileges (`admin:users`).
   - All PATs and ServiceAccount tokens are stored only as SHA-256 hashes, support explicit TTL,
     record `last_used_at`, and honor immediate revocation.
   - Scope checks (`require_principal(...)`) govern HTTP routes, WebSocket upgrades
     (`/jobs/{id}/events`), and transfer refreshes (`/jobs/{id}/transfer-refresh`).
