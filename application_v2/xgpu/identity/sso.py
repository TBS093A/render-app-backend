"""SSO (OIDC/SAML) Identity Provider Adapter, Claim Mapping & SCIM Deprovisioning (Stage F1: G02).

Design invariants (per G02):
- Clean ``IdentityProviderPort`` integrating external IdPs (Keycloak / Okta / Entra / Google) so
  centralized MFA & password policies stay in the IdP rather than hand-rolled auth.
- Maps verified IdP group claims deterministically to XGPU Project roles.
- Deprovisioning a user (via SCIM or IdP group removal) immediately revokes active sessions and
  drops project memberships within the declared revocation window.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol


@dataclass(frozen=True)
class IdpClaims:
    subject: str
    email: str
    groups: tuple[str, ...]
    amr_mfa_verified: bool = True
    issuer: str = "https://idp.example.com"


@dataclass
class SsoSession:
    session_id: str
    subject: str
    email: str
    project_roles: dict[int, str]
    issued_at: datetime
    expires_at: datetime
    revoked: bool = False


class IdentityProviderPort(Protocol):
    def verify_id_token(self, raw_token: str) -> IdpClaims: ...


class SsoAuthError(PermissionError):
    """Raised when an IdP token fails verification, MFA requirement, or session revocation check."""


class SsoLifecycleService:
    """Handles OIDC login, group-claim -> project role mapping, session TTL & SCIM deprovisioning (G02)."""

    def __init__(
        self,
        *,
        idp: IdentityProviderPort,
        group_to_project_role: dict[str, tuple[int, str]],
        session_ttl_seconds: int = 3600,
        require_mfa: bool = True,
    ) -> None:
        self.idp = idp
        self.group_to_project_role = dict(group_to_project_role)
        self.session_ttl_seconds = session_ttl_seconds
        self.require_mfa = require_mfa
        self._sessions: dict[str, SsoSession] = {}
        self._deprovisioned_subjects: set[str] = set()
        self._memberships: dict[str, dict[int, str]] = {}

    def login_oidc(self, raw_id_token: str, *, now: datetime | None = None) -> SsoSession:
        ts = now or datetime.utcnow()
        claims = self.idp.verify_id_token(raw_id_token)
        if claims.subject in self._deprovisioned_subjects:
            raise SsoAuthError(f"Subject {claims.subject!r} has been deprovisioned")
        if self.require_mfa and not claims.amr_mfa_verified:
            raise SsoAuthError("Central IdP MFA verification is required")

        mapped_roles: dict[int, str] = {}
        for grp in claims.groups:
            if grp in self.group_to_project_role:
                pid, role = self.group_to_project_role[grp]
                mapped_roles[pid] = role
        self._memberships[claims.subject] = dict(mapped_roles)

        sess = SsoSession(
            session_id=f"sso-{uuid.uuid4().hex[:12]}",
            subject=claims.subject,
            email=claims.email,
            project_roles=mapped_roles,
            issued_at=ts,
            expires_at=ts + timedelta(seconds=self.session_ttl_seconds),
        )
        self._sessions[sess.session_id] = sess
        return sess

    def validate_session(self, session_id: str, *, project_id: int, now: datetime | None = None) -> SsoSession:
        ts = now or datetime.utcnow()
        sess = self._sessions.get(session_id)
        if sess is None or sess.revoked:
            raise SsoAuthError("SSO session is invalid or revoked")
        if ts >= sess.expires_at:
            sess.revoked = True
            raise SsoAuthError("SSO session expired")
        if sess.subject in self._deprovisioned_subjects:
            sess.revoked = True
            raise SsoAuthError("User was deprovisioned; access denied")
        live_roles = self._memberships.get(sess.subject, {})
        if project_id not in live_roles:
            raise SsoAuthError(f"Subject {sess.subject!r} no longer has membership in project {project_id}")
        return sess

    def scim_deprovision_user(self, subject: str) -> dict[str, Any]:
        """Deprovision a team member and immediately revoke all active SSO sessions (G02)."""
        self._deprovisioned_subjects.add(subject)
        self._memberships.pop(subject, None)
        revoked_count = 0
        for sess in self._sessions.values():
            if sess.subject == subject and not sess.revoked:
                sess.revoked = True
                revoked_count += 1
        return {"subject": subject, "deprovisioned": True, "revoked_sessions": revoked_count}
