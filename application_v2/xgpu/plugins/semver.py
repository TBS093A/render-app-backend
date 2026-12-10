"""Dependency-free Semantic Versioning and version-range value objects.

Used by the plugin contract (PLG01) to validate plugin versions, core API compatibility ranges
and inter-plugin dependency constraints without adding third-party parsing dependencies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)

_CLAUSE_RE = re.compile(r"^(>=|<=|!=|==|>|<|\^|~)\s*(.+)$")


def _prerelease_key(prerelease: str) -> tuple[tuple[int, int | str], ...]:
    parts: list[tuple[int, int | str]] = []
    for ident in prerelease.split("."):
        if ident.isdigit():
            parts.append((0, int(ident)))
        else:
            parts.append((1, ident))
    return tuple(parts)


@dataclass(frozen=True)
class SemVer:
    """Immutable SemVer 2.0.0 value object."""

    major: int
    minor: int
    patch: int
    prerelease: str | None = None
    build: str | None = None

    @classmethod
    def parse(cls, raw: str) -> SemVer:
        text = raw.strip()
        match = _SEMVER_RE.match(text)
        if not match:
            raise ValueError(f"Invalid semantic version: {raw!r}")
        major, minor, patch, pre, build = match.groups()
        return cls(int(major), int(minor), int(patch), pre, build)

    def _cmp_key(self) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
        # SemVer 2.0.0: a pre-release version has lower precedence than a normal version;
        # build metadata is ignored when determining version precedence.
        if self.prerelease is None:
            return (self.major, self.minor, self.patch, 1, ())
        return (self.major, self.minor, self.patch, 0, _prerelease_key(self.prerelease))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() == other._cmp_key()

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() < other._cmp_key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() <= other._cmp_key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() > other._cmp_key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() >= other._cmp_key()

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            base = f"{base}-{self.prerelease}"
        if self.build:
            base = f"{base}+{self.build}"
        return base


@dataclass(frozen=True)
class VersionClause:
    """Single comparator clause inside a :class:`VersionRange`."""

    operator: str
    version: SemVer

    @classmethod
    def parse(cls, raw: str) -> VersionClause:
        text = raw.strip()
        match = _CLAUSE_RE.match(text)
        if not match:
            raise ValueError(f"Invalid version constraint clause: {raw!r}")
        op, ver_str = match.groups()
        return cls(operator=op, version=SemVer.parse(ver_str))

    def matches(self, candidate: SemVer) -> bool:
        v = self.version
        op = self.operator
        if op == "==":
            return candidate == v
        if op == "!=":
            return candidate != v
        if op == ">":
            return candidate > v
        if op == ">=":
            return candidate >= v
        if op == "<":
            return candidate < v
        if op == "<=":
            return candidate <= v
        if op == "^":
            if candidate < v:
                return False
            if v.major > 0:
                upper = SemVer(v.major + 1, 0, 0)
            elif v.minor > 0:
                upper = SemVer(0, v.minor + 1, 0)
            else:
                upper = SemVer(0, 0, v.patch + 1)
            return candidate < upper
        if op == "~":
            if candidate < v:
                return False
            upper = SemVer(v.major, v.minor + 1, 0)
            return candidate < upper
        raise ValueError(f"Unsupported version operator: {op!r}")

    def __str__(self) -> str:
        return f"{self.operator}{self.version}"


@dataclass(frozen=True)
class VersionRange:
    """Comma-separated conjunctive (AND) SemVer range, e.g. ``>=2.0.0,<3.0.0`` or ``^1.0.0``."""

    raw: str
    clauses: tuple[VersionClause, ...]

    @classmethod
    def parse(cls, raw: str) -> VersionRange:
        text = raw.strip()
        if not text:
            raise ValueError("Version range cannot be empty")
        parts = [part.strip() for part in text.split(",")]
        if any(not part for part in parts):
            raise ValueError(f"Empty clause in version range: {raw!r}")
        clauses = tuple(VersionClause.parse(part) for part in parts)
        return cls(raw=text, clauses=clauses)

    def matches(self, version: SemVer | str) -> bool:
        candidate = version if isinstance(version, SemVer) else SemVer.parse(version)
        return all(clause.matches(candidate) for clause in self.clauses)

    def __str__(self) -> str:
        return self.raw
