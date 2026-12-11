"""Declarative dashboard contribution of a plugin (manifest ``ui``, contract v1 extension).

A plugin adds its own section to the XGPU dashboard: navigation entries, an accent colour and pages
laid out as a tree of nodes. The tree is data, never code (ADR A01: no plugin code runs in core or
in the user's browser): every node ``type`` names one of the dashboard's own components, and every
operation a node can run must be declared by the same manifest, so a page can never reach outside
its plugin's typed operations (and their scopes, approvals and audit trail).

    "ui": {
      "accent": "#8e44d6",
      "icon": "fa-server",
      "sections": [{"label": "Infrastructure", "pages": [{
        "id": "machines", "label": "Machines", "icon": "fa-server",
        "layout": [{"type": "operation_table", "props": {"operation": "infra.list_machines",
                    "items": "items", "columns": [{"key": "name"}, {"key": "site"}]}}]
      }]}]
    }
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Components of the dashboard a node may name. Keep in sync with the frontend widget registry
# (xgpu-frontend src/components/dashboard/plugins/widgets).
UiWidget = Literal[
    "stack",  # children one under another
    "grid",  # children side by side (props.columns: 1..4)
    "text",  # props.text: plain paragraph
    "markdown",  # props.text: a small safe subset (headings, lists, code, links)
    "callout",  # props.tone + props.text
    "stat",  # one value of a sync operation's output (props.operation, props.path)
    "operation_table",  # rows of a sync operation's output, with optional row actions
    "operation_result",  # a sync operation's output as key/value rows
    "operation_form",  # the input form of an operation, inline
    "operation_button",  # a button opening an operation's form in a dialog
    "operation_history",  # recent runs of this plugin's operations
]

# Props that name operations: they must be declared by the same manifest.
_OPERATION_PROPS = ("operation",)
_OPERATION_LIST_PROPS = ("row_actions", "actions", "operations")

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_ICON_RE = re.compile(r"^fa-[a-z0-9-]{1,40}$")
_PAGE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")

MAX_DEPTH = 6
MAX_NODES = 200
MAX_PROPS_BYTES = 8192


class UiNode(BaseModel):
    """One element of a page: a dashboard component, its props and its children."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: UiWidget
    props: dict[str, Any] = Field(default_factory=dict)
    children: tuple[UiNode, ...] = ()

    @field_validator("props")
    @classmethod
    def _small_props(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(repr(value)) > MAX_PROPS_BYTES:
            raise ValueError(f"props of a ui node exceed {MAX_PROPS_BYTES} bytes")
        return value

    def walk(self, depth: int = 1):
        yield self, depth
        for child in self.children:
            yield from child.walk(depth + 1)

    def operation_refs(self) -> list[str]:
        refs = [self.props[key] for key in _OPERATION_PROPS if isinstance(self.props.get(key), str)]
        for key in _OPERATION_LIST_PROPS:
            for entry in self.props.get(key) or ():
                if isinstance(entry, str):
                    refs.append(entry)
                elif isinstance(entry, dict) and isinstance(entry.get("operation"), str):
                    refs.append(entry["operation"])
        return refs


class UiPage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    label: str = Field(min_length=2, max_length=40)
    icon: str = "fa-puzzle-piece"
    lead: str = Field(default="", max_length=200)
    layout: tuple[UiNode, ...] = Field(min_length=1, max_length=20)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _PAGE_ID_RE.match(value):
            raise ValueError(f"Invalid ui page id {value!r}: expected ^[a-z][a-z0-9-]{{1,31}}$")
        return value

    @field_validator("icon")
    @classmethod
    def _validate_icon(cls, value: str) -> str:
        if not _ICON_RE.match(value):
            raise ValueError(f"Invalid icon {value!r}: a Font Awesome name such as 'fa-server'")
        return value


class UiSection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = Field(min_length=2, max_length=40)
    pages: tuple[UiPage, ...] = Field(min_length=1, max_length=12)


class PluginUi(BaseModel):
    """The plugin's part of the dashboard: accent colour, icon and its sections of pages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    accent: str
    icon: str = "fa-puzzle-piece"
    sections: tuple[UiSection, ...] = Field(min_length=1, max_length=3)

    @field_validator("accent")
    @classmethod
    def _validate_accent(cls, value: str) -> str:
        if not _HEX_RE.match(value):
            raise ValueError(f"Invalid accent {value!r}: expected a #rrggbb colour")
        return value.lower()

    @field_validator("icon")
    @classmethod
    def _validate_icon(cls, value: str) -> str:
        if not _ICON_RE.match(value):
            raise ValueError(f"Invalid icon {value!r}: a Font Awesome name such as 'fa-server'")
        return value

    @model_validator(mode="after")
    def _bounded_tree(self) -> PluginUi:
        page_ids = [page.id for section in self.sections for page in section.pages]
        duplicates = sorted({pid for pid in page_ids if page_ids.count(pid) > 1})
        if duplicates:
            raise ValueError(f"Duplicate ui page ids: {', '.join(duplicates)}")
        count = len(self.nodes())
        if count > MAX_NODES:
            raise ValueError(f"ui declares {count} nodes, at most {MAX_NODES}")
        deepest = max((depth for page in self.pages() for root in page.layout for _, depth in root.walk()), default=0)
        if deepest > MAX_DEPTH:
            raise ValueError(f"ui nodes nest {deepest} levels deep, at most {MAX_DEPTH}")
        return self

    def pages(self) -> list[UiPage]:
        return [page for section in self.sections for page in section.pages]

    def nodes(self) -> list[UiNode]:
        return [node for page in self.pages() for root in page.layout for node, _ in root.walk()]

    def operation_refs(self) -> set[str]:
        return {ref for node in self.nodes() for ref in node.operation_refs()}


UiNode.model_rebuild()
