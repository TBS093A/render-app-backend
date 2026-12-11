"""Manifest ``ui``: a plugin's declarative dashboard section (accent, pages, widget tree)."""

from __future__ import annotations

import pytest

from xgpu.plugins import IssueCode, PluginContractError, parse_manifest, validate_manifest


def _manifest(ui: dict | None) -> dict:
    raw = {
        "schema_version": "1",
        "id": "xgpu-sample",
        "name": "Sample Plugin",
        "version": "1.0.0",
        "kind": "integration",
        "core_api_range": ">=2.0.0,<3.0.0",
        "tool_namespace": "sample",
        "scopes": ["sample:read", "sample:write"],
        "operations": [
            {"name": "sample.list", "summary": "List things", "mode": "sync", "required_scopes": ["sample:read"]},
            {
                "name": "sample.remove",
                "summary": "Remove a thing",
                "mode": "sync",
                "mutating": True,
                "required_scopes": ["sample:write"],
            },
        ],
    }
    if ui is not None:
        raw["ui"] = ui
    return raw


def _page(layout: list[dict], page_id: str = "things") -> dict:
    return {"id": page_id, "label": "Things", "icon": "fa-cube", "layout": layout}


def _ui(*pages: dict, accent: str = "#8E44D6") -> dict:
    return {"accent": accent, "icon": "fa-cubes", "sections": [{"label": "Sample", "pages": list(pages)}]}


TABLE = {
    "type": "operation_table",
    "props": {
        "operation": "sample.list",
        "items": "items",
        "columns": [{"key": "name"}],
        "row_actions": [{"operation": "sample.remove", "input": {"id": "{{row.id}}"}}],
    },
}


def test_manifest_without_ui_still_valid():
    manifest = parse_manifest(_manifest(None))
    assert manifest.ui is None
    assert validate_manifest(manifest) == []


def test_ui_is_parsed_and_its_accent_normalised():
    manifest = parse_manifest(_manifest(_ui(_page([{"type": "stack", "children": [TABLE]}]))))
    assert manifest.ui.accent == "#8e44d6"
    assert manifest.ui.operation_refs() == {"sample.list", "sample.remove"}
    assert validate_manifest(manifest) == []


def test_ui_may_only_run_operations_of_its_own_plugin():
    foreign = {"type": "operation_button", "props": {"operation": "infra.destroy_machine"}}
    manifest = parse_manifest(_manifest(_ui(_page([foreign]))))
    issues = validate_manifest(manifest)
    assert [i.code for i in issues] == [IssueCode.UNDECLARED_UI_OPERATION]
    assert "infra.destroy_machine" in issues[0].message


@pytest.mark.parametrize(
    "ui",
    [
        _ui(_page([{"type": "script", "props": {"src": "https://evil.example/x.js"}}])),  # not a dashboard widget
        _ui(_page([TABLE]), accent="purple"),  # not #rrggbb
        _ui(_page([TABLE]), _page([TABLE])),  # duplicate page id
        _ui(_page([TABLE], page_id="Bad Id")),
        {**_ui(_page([TABLE])), "html": "<b>x</b>"},  # unknown key
    ],
)
def test_invalid_ui_is_rejected(ui):
    with pytest.raises(PluginContractError):
        parse_manifest(_manifest(ui))


def test_ui_tree_is_bounded():
    node: dict = {"type": "text", "props": {"text": "leaf"}}
    for _ in range(7):
        node = {"type": "stack", "children": [node]}
    with pytest.raises(PluginContractError):
        parse_manifest(_manifest(_ui(_page([node]))))
