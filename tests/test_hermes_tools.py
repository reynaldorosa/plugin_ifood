"""Testes das ferramentas Hermes Agent (`__init__.py` e `ifood/hermes_tools.py`)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

from ifood.hermes_tools import (
    tool_list_proposals,
    tool_sync_from_sheet,
    tool_sync_status,
)


class _FakeHermesContext:
    def __init__(self) -> None:
        self.tools: list[dict[str, Any]] = []

    def register_tool(
        self, *, name: str, toolset: str, schema: dict[str, Any], handler: Any
    ) -> None:
        self.tools.append(
            {"name": name, "toolset": toolset, "schema": schema, "handler": handler}
        )


def test_plugin_root_register_exposes_sync_tools() -> None:
    plugin_init = Path(__file__).resolve().parent.parent / "__init__.py"
    spec = importlib.util.spec_from_file_location("ifood_loja_root", plugin_init)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ctx = _FakeHermesContext()
    mod.register(ctx)
    assert {t["name"] for t in ctx.tools} == {
        "ifood_sync_status",
        "ifood_sync_from_sheet",
        "ifood_list_proposals",
        "ifood_confirm_proposal",
        "ifood_reject_proposal",
        "ifood_import_anota_ai_menu",
        "ifood_delete_catalog_item",
        "ifood_create_catalog_item",
        "ifood_update_catalog_item",
        "ifood_update_store_settings",
    }
    assert all(t["toolset"] == "ifood_loja" for t in ctx.tools)


def test_hermes_tools_enforce_default_deny_and_create_review_proposals(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("IFOOD_LOJA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("IFOOD_LOJA_ENABLED", "false")
    monkeypatch.delenv("IFOOD_LOJA_AGENT_OPERATOR_ID", raising=False)
    monkeypatch.delenv("IFOOD_LOJA_OPERATORS", raising=False)

    res_401 = json.loads(tool_sync_status())
    assert res_401["ok"] is False
    assert res_401["status_code"] == 401

    monkeypatch.setenv("IFOOD_LOJA_AGENT_OPERATOR_ID", "hermes-op")
    res_403 = json.loads(tool_sync_status())
    assert res_403["ok"] is False
    assert res_403["status_code"] == 403

    monkeypatch.setenv("IFOOD_LOJA_ENABLED", "true")
    monkeypatch.setenv("IFOOD_LOJA_OPERATORS", "hermes-op")

    sync_res = json.loads(
        tool_sync_from_sheet(
            stores_rows=[
                {
                    "store_key": "loja-99",
                    "channel": "99FOOD",
                    "execution_mode": "API_FIRST",
                    "sync_mode": "REVIEW",
                    "portal_url": "https://merchant.99app.com",
                    "prep_time_minutes": 30,
                }
            ]
        )
    )
    assert sync_res["ok"] is True
    assert sync_res["data"]["results"][0]["outcome"] == "UNSUPPORTED"

    listed = json.loads(tool_list_proposals(status="PENDING"))
    assert listed["ok"] is True
    assert listed["data"] == []


def test_manifest_and_multi_tenant_schemas_match_tools() -> None:
    import inspect

    from ifood.hermes_tools import TOOL_SPECS

    manifest = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text(encoding="utf-8")
    provided = {line.strip()[2:] for line in manifest.split("provides_tools:", 1)[1].split("permissions:", 1)[0].splitlines() if line.strip().startswith("- ")}
    assert provided == {spec["name"] for spec in TOOL_SPECS}
    for spec in TOOL_SPECS:
        if "tenant_key" in inspect.signature(spec["handler"]).parameters:
            assert spec["schema"]["parameters"]["properties"]["tenant_key"] == {"type": "string"}


def test_update_catalog_item_handles_short_row_and_reports_spreadsheet_updated(tmp_path: Path, monkeypatch) -> None:
    from ifood import hermes_tools

    monkeypatch.setenv("IFOOD_LOJA_ENABLED", "true")
    monkeypatch.setenv("IFOOD_LOJA_OPERATORS", "hermes-bot")
    monkeypatch.setenv("IFOOD_LOJA_AGENT_OPERATOR_ID", "hermes-bot")
    monkeypatch.setenv("IFOOD_LOJA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("IFOOD_LOJA_SHEETS_ID", "sheet-1")
    monkeypatch.setenv("IFOOD_LOJA_GOOGLE_ACCESS_TOKEN", "tok")

    updates_made: list[tuple[str, list]] = []

    class _FakeSheets:
        def __init__(self, _cfg):
            pass

        def fetch_snapshot_tables(self):
            return {
                "Lojas": [["store_key", "channel", "merchant_id", "store_name", "execution_mode", "sync_mode", "enabled"],
                          ["loja-1", "IFOOD", "m-1", "Padaria", "API_ONLY", "REVIEW", "SIM"]],
                "Horarios": [["store_key", "day_of_week", "start_time", "end_time", "enabled"]],
                # Linha mais curta que o cabeçalho (célula description omitida no fim pela API do Sheets)
                "Cardapio": [["store_key", "item_id", "item_name", "price_brl", "available", "description"],
                             ["loja-1", "pao-1", "Pão", "10.00", "SIM"]],
            }

        def update_cells(self, *, sheet_name: str, updates: list) -> None:
            updates_made.append((sheet_name, updates))

    outcomes = ["NO_CHANGES", "NO_CHANGES", "PENDING_REVIEW"]
    processed_item_ids: list[list[str]] = []

    class _FakeEngine:
        def __init__(self, _cfg, storage=None):
            pass

        def process_snapshot(self, **kwargs):
            assert updates_made == []  # never write the reference sheet before the channel result
            snapshot = kwargs["snapshot"]
            processed_item_ids.append([item.item_id for item in snapshot.stores["loja-1"].catalog_items])
            return {"results": [{"domain": "CATALOG", "outcome": outcomes.pop(0)}]}

    monkeypatch.setattr(hermes_tools, "GoogleSheetsClient", _FakeSheets)
    monkeypatch.setattr(hermes_tools, "SyncEngine", _FakeEngine)

    # 1) Atualiza célula omitida no fim da linha sem levantar IndexError
    res1 = json.loads(hermes_tools.tool_update_catalog_item(
        store_key="loja-1", item_id="pao-1", description="Sem glúten",
    ))
    assert res1["ok"] is True, res1
    assert res1["spreadsheet_updated"] is True
    assert updates_made == [("Cardapio", [(2, 6, "Sem glúten")])]

    # 2) Valor já idêntico na planilha => spreadsheet_updated=False
    updates_made.clear()
    res2 = json.loads(hermes_tools.tool_update_catalog_item(
        store_key="loja-1", item_id="pao-1", price_cents=1000,
    ))
    assert res2["ok"] is True
    assert res2["spreadsheet_updated"] is False
    assert updates_made == []

    # A review proposal does not write the sheet while channel approval is pending.
    updates_made.clear()
    res3 = json.loads(hermes_tools.tool_update_catalog_item(
        store_key="loja-1", item_id="pao-1", description="A confirmar",
    ))
    assert res3["ok"] is True
    assert res3["spreadsheet_updated"] is False
    assert updates_made == []
    assert processed_item_ids == [["pao-1"], ["pao-1"], ["pao-1"]]
