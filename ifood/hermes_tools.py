"""Ferramentas registradas no Hermes Agent para sincronizar Google Sheets → iFood/99Food."""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import replace
from typing import Any

from ifood.anota_ai import (
    AnotaAiMenuClient,
    AnotaAiReadOnlyClient,
    anota_ai_items_to_sheet_rows,
    is_anota_ai_configured,
)
from ifood.client import has_ifood_api_credentials
from ifood.config import Config
from ifood.models import ChangeDomain, SheetCatalogItem, SyncMode
from ifood.sheets_client import GoogleSheetsClient, is_sheets_api_configured
from ifood.sheets_parser import parse_sheet_snapshot
from ifood.storage import SyncStorage
from ifood.sync_engine import (
    SyncEngine,
    build_portal_session_overview,
    resolve_hermes_agent_actor,
)


def _authorize_agent() -> tuple[Config, str] | tuple[None, dict[str, Any]]:
    actor = resolve_hermes_agent_actor()
    if not actor:
        return None, {
            "ok": False,
            "status_code": 401,
            "error": "IFOOD_LOJA_AGENT_OPERATOR_ID não configurado.",
        }
    cfg = Config.from_env()
    if not cfg.enabled or actor not in cfg.operator_ids:
        return None, {
            "ok": False,
            "status_code": 403,
            "error": "Plugin bloqueado ou agente sem autorização de operador.",
        }
    return cfg, actor


def tool_sync_status(tenant_key: str = "default") -> str:
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    storage = SyncStorage(cfg.db_path)
    pending = storage.list_proposals(tenant_key, status="PENDING")
    blocked = storage.list_proposals(tenant_key, status="BLOCKED")
    portal_sessions = build_portal_session_overview(cfg, storage)
    return json.dumps(
        {
            "ok": True,
            "tenant_key": tenant_key,
            "enabled": cfg.enabled,
            "sheets_api_configured": is_sheets_api_configured(cfg),
            "webhook_configured": bool(cfg.sheets_webhook_secret),
            "ifood_api_configured": has_ifood_api_credentials(cfg),
            "anota_ai_configured": is_anota_ai_configured(cfg),
            "playwright_configured": bool(cfg.playwright_cdp_url or cfg.playwright_user_data_dir),
            "portal_sessions": portal_sessions,
            "pending_proposals": len(pending),
            "blocked_proposals": len(blocked),
            "recent_audit": storage.list_audit_events(tenant_key, limit=10),
        },
        ensure_ascii=False,
    )


def tool_sync_from_sheet(
    stores_rows: list[Any] | None = None,
    hours_rows: list[Any] | None = None,
    catalog_rows: list[Any] | None = None,
    dry_run: bool = False,
    tenant_key: str = "default",
) -> str:
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    actor = str(auth_or_err)
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)
    source_id = "inline" if stores_rows is not None else cfg.sheets_spreadsheet_id

    if stores_rows is None:
        if not is_sheets_api_configured(cfg):
            return json.dumps(
                {
                    "ok": False,
                    "status_code": 400,
                    "error": "Planilha Google Sheets não configurada e nenhum snapshot foi fornecido.",
                },
                ensure_ascii=False,
            )
        tables = GoogleSheetsClient(cfg).fetch_snapshot_tables()
        stores_rows = tables["Lojas"]
        hours_rows = tables["Horarios"]
        catalog_rows = tables["Cardapio"]

    snapshot = parse_sheet_snapshot(
        stores_rows=stores_rows,
        hours_rows=hours_rows or [],
        catalog_rows=catalog_rows or [],
        default_sync_mode=cfg.default_sync_mode,
        default_execution_mode=cfg.default_execution_mode,
        default_merchant_id=cfg.merchant_id,
        source_id=source_id,
        tenant_key=tenant_key,
    )
    res = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="HERMES_TOOL",
        actor_id=actor,
        tenant_key=tenant_key,
        dry_run=dry_run,
    )
    return json.dumps({"ok": True, "data": res}, ensure_ascii=False)


def tool_list_proposals(
    status: str | None = None, tenant_key: str = "default"
) -> str:
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    storage = SyncStorage(cfg.db_path)
    return json.dumps(
        {"ok": True, "data": storage.list_proposals(tenant_key, status=status)},
        ensure_ascii=False,
    )


def tool_confirm_proposal(
    proposal_id: str,
    override_guardrail: bool = False,
    tenant_key: str = "default",
) -> str:
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    engine = SyncEngine(cfg)
    try:
        storage = SyncStorage(cfg.db_path)
        proposal = storage.get_proposal(proposal_id, tenant_key=tenant_key)
        res = engine.confirm_proposal(
            proposal_id=proposal_id,
            actor_id=str(auth_or_err),
            tenant_key=tenant_key,
            override_guardrail=override_guardrail,
            write_back=False,
        )
        sheet_updated = False
        sheet_warning = None
        if (
            proposal
            and proposal.get("trigger_source") == "HERMES_DIRECT_COMMAND"
            and proposal.get("domain") == ChangeDomain.CATALOG.value
            and (res.get("execution") or {}).get("outcome") == "CONFIRMED"
        ):
            try:
                execution = res.get("execution") or {}
                created_external_id = execution.get("created_item_id")
                if (proposal["proposed"] and proposal["proposed"][0].get("operation") == "CREATE"
                        and proposal.get("channel") == "ANOTA_AI"):
                    external_code = str(proposal["proposed"][0].get("external_code") or "")
                    if not cfg.anota_ai_oauth_token or not proposal.get("merchant_id"):
                        raise ValueError("Item Anota criado, mas o OAuth/page-id não está configurado para mapear o ID externo.")
                    AnotaAiMenuClient(
                        cfg.anota_ai_oauth_token, proposal["merchant_id"],
                    ).set_external_id(item_id=str(created_external_id or ""), external_id=external_code)
                sheet_updated = _write_back_confirmed_catalog(
                    cfg, tenant_key, proposal["store_key"], proposal["proposed"],
                    channel=proposal.get("channel", ""),
                    created_external_id=created_external_id,
                )
            except Exception as exc:
                # The channel is already confirmed. Report the mirror failure without
                # making Hermes retry an operation that must not be executed twice.
                sheet_warning = f"Canal confirmado; write-back da planilha falhou ({type(exc).__name__})."
        res["spreadsheet_updated"] = sheet_updated
        if sheet_warning:
            res["spreadsheet_writeback_warning"] = sheet_warning
        return json.dumps({"ok": True, "data": res}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": _safe_error(exc)}, ensure_ascii=False)


def tool_reject_proposal(
    proposal_id: str, reason: str = "", tenant_key: str = "default"
) -> str:
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    engine = SyncEngine(cfg)
    try:
        res = engine.reject_proposal(
            proposal_id=proposal_id,
            actor_id=str(auth_or_err),
            tenant_key=tenant_key,
            reason=reason,
        )
        return json.dumps({"ok": True, "data": res}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": _safe_error(exc)}, ensure_ascii=False)


def tool_import_anota_ai_menu(store_key: str = "loja-anota-ai") -> str:
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    try:
        items = AnotaAiReadOnlyClient(cfg).export_simple_items()
        rows = anota_ai_items_to_sheet_rows(store_key, items)
        return json.dumps(
            {
                "ok": True,
                "channel": "ANOTA_AI",
                "read_only": True,
                "store_key": store_key.strip(),
                "total_items": len(items),
                "items": items,
                "cardapio_rows": rows,
            },
            ensure_ascii=False,
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": _safe_error(exc)}, ensure_ascii=False)


def _normalized_header(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    plain = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "_", plain.strip().lower()).strip("_")


def _write_back_confirmed_catalog(
    cfg: Config, tenant_key: str, store_key: str, proposed_items: list[dict[str, Any]],
    *, channel: str = "", created_external_id: str | None = None,
) -> bool:
    """Mirror confirmed Hermes catalog fields into the reference sheet after read-back."""
    tenant = cfg.get_tenant(tenant_key)
    tenant_cfg = replace(cfg, sheets_spreadsheet_id=tenant.sheet_id)
    if not is_sheets_api_configured(tenant_cfg):
        return False
    sheets = GoogleSheetsClient(tenant_cfg)
    rows = sheets.fetch_snapshot_tables()["Cardapio"]
    if not rows or not isinstance(rows[0], list):
        raise ValueError("A aba Cardapio não possui cabeçalho válido para write-back.")
    headers = [_normalized_header(cell) for cell in rows[0]]
    store_col = next((headers.index(key) for key in ("store_key", "chave_loja", "loja_key", "codigo_loja", "store") if key in headers), None)
    item_col = next((headers.index(key) for key in ("item_id", "id_item", "external_code", "sku", "codigo_item") if key in headers), None)
    if store_col is None or item_col is None:
        raise ValueError("A aba Cardapio precisa de store_key e item_id para write-back.")
    updates: list[tuple[int, int, Any]] = []
    external_header = {
        "IFOOD": "ifood_item_id",
        "99FOOD": "99_item_id",
        "ANOTA_AI": "anotaai_item_id",
    }.get(channel.upper())
    external_col = None
    if external_header:
        if external_header not in headers:
            external_col = len(headers)
            headers.append(external_header)
            updates.append((1, external_col + 1, external_header))
        else:
            external_col = headers.index(external_header)
    status_col = None
    if any(item.get("operation") in {"CREATE", "DELETE"} for item in proposed_items):
        if "status_item" not in headers:
            status_col = len(headers)
            headers.append("status_item")
            updates.append((1, status_col + 1, "status_item"))
        else:
            status_col = headers.index("status_item")
    for item in proposed_items:
        item_id = str(item.get("item_id") or "")
        matches = [(idx, row) for idx, row in enumerate(rows[1:], start=2)
                   if len(row) > max(store_col, item_col)
                   and str(row[store_col]).strip() == store_key
                   and str(row[item_col]).strip() == item_id]
        is_create = item.get("operation") == "CREATE"
        if len(matches) > 1 or (not is_create and len(matches) != 1):
            raise ValueError(f"Item {item_id} em {store_key} precisa aparecer uma vez para write-back.")
        if is_create and not matches:
            row_number = len(rows) + 1
            row = []
            desired = {
                "store_key": store_key,
                "item_id": item_id,
                "external_code": item.get("external_code") or "",
                "item_name": item.get("item_name", ""),
                "description": item.get("description") or "",
                "price_brl": f"{int(item.get('price_cents') or 0) / 100:.2f}",
                "original_price_brl": "",
                "available": "SIM" if item.get("available") else "NAO",
                "status_item": "ATIVO",
            }
            if external_col is not None:
                desired[external_header] = created_external_id or item_id
            updates.extend(
                (row_number, col + 1, desired[name])
                for col, name in enumerate(headers) if name in desired
            )
            continue
        row_number, row = matches[0]
        if is_create and external_col is not None:
            updates.append((row_number, external_col + 1, created_external_id or item_id))
            continue
        if external_col is not None and created_external_id:
            updates.append((row_number, external_col + 1, created_external_id))
        for aliases, key, value in (
            (("price_brl", "preco_brl", "preco", "price", "valor"), "price_cents", f"{int(item['price_cents']) / 100:.2f}" if item.get("price_cents") is not None else None),
            (("available", "disponivel", "ativo", "status"), "available", "NAO" if item.get("operation") == "DELETE" else "SIM" if item.get("available") is True else "NAO" if item.get("available") is False else None),
            (("description", "descricao"), "description", item.get("description")),
        ):
            if key not in item or value is None:
                continue
            column = next((headers.index(alias) for alias in aliases if alias in headers), None)
            if column is None:
                continue
            old = str(row[column]).strip() if len(row) > column else ""
            if old != str(value):
                updates.append((row_number, column + 1, value))
        if item.get("operation") == "DELETE" and status_col is not None:
            updates.append((row_number, status_col + 1, "DELETADO"))
    if updates:
        sheets.update_cells(sheet_name="Cardapio", updates=updates)
    return bool(updates)


def tool_update_catalog_item(
    store_key: str,
    item_id: str,
    price_cents: int | None = None,
    available: bool | None = None,
    description: str | None = None,
    tenant_key: str = "default",
) -> str:
    """Usa a planilha como referência, envia o comando e grava write-back após read-back confirmado."""
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    store_key, item_id = store_key.strip(), item_id.strip()
    if (not store_key or not item_id or
            (price_cents is None and available is None and description is None) or
            (price_cents is not None and (type(price_cents) is not int or price_cents < 0)) or
            (available is not None and type(available) is not bool) or
            (description is not None and len(description) > 2000)):
        return json.dumps({"ok": False, "error": "Informe loja, item e ao menos um valor válido de cardápio."}, ensure_ascii=False)
    sheet_updated = False
    try:
        tenant = cfg.get_tenant(tenant_key)
        tenant_cfg = replace(cfg, sheets_spreadsheet_id=tenant.sheet_id)
        if not is_sheets_api_configured(tenant_cfg):
            raise ValueError("Planilha Google Sheets não configurada para este tenant.")
        sheets = GoogleSheetsClient(tenant_cfg)
        tables = sheets.fetch_snapshot_tables()
        # Keep fetched reference data immutable. Build the desired command payload
        # in a copy; only persist cells after channel confirmation/read-back.
        rows = [list(row) for row in tables["Cardapio"]]
        if not rows or not isinstance(rows[0], list):
            raise ValueError("A aba Cardapio não possui cabeçalho válido.")
        headers = [_normalized_header(cell) for cell in rows[0]]

        def find_column(aliases: tuple[str, ...]) -> int:
            for alias in aliases:
                normalized = _normalized_header(alias)
                if normalized in headers:
                    return headers.index(normalized)
            raise ValueError(f"A aba Cardapio precisa da coluna {aliases[0]}.")

        store_col = find_column(("store_key", "chave_loja", "loja_key", "codigo_loja", "store"))
        item_col = find_column(("item_id", "id_item", "external_code", "sku", "codigo_item"))
        description_col = find_column(("description", "descricao")) if description is not None else None
        price_col = find_column(("price_brl", "preco_brl", "preco", "price", "valor")) if price_cents is not None else None
        available_col = find_column(("available", "disponivel", "ativo", "status")) if available is not None else None
        matches = [
            (idx, row) for idx, row in enumerate(rows[1:], start=2)
            if len(row) > max(store_col, item_col)
            and str(row[store_col]).strip() == store_key
            and str(row[item_col]).strip() == item_id
        ]
        if len(matches) != 1:
            raise ValueError(
                f"Item {item_id} em {store_key} precisa aparecer uma vez na planilha; encontrado: {len(matches)}."
            )
        sheet_row, row = matches[0]
        values: list[tuple[int, Any]] = []
        if description_col is not None:
            values.append((description_col, description.strip()))
        if price_col is not None:
            values.append((price_col, f"{price_cents / 100:.2f}"))
        if available_col is not None:
            values.append((available_col, "SIM" if available else "NAO"))
        changed = [(column, value) for column, value in values
                   if (str(row[column]).strip() if len(row) > column else "") != str(value)]
        for column, value in changed:
            if len(row) <= column:
                row.extend([""] * (column + 1 - len(row)))
            row[column] = value

        snapshot = parse_sheet_snapshot(
            stores_rows=tables["Lojas"], hours_rows=tables["Horarios"], catalog_rows=rows,
            default_sync_mode=cfg.default_sync_mode,
            default_execution_mode=cfg.default_execution_mode,
            default_merchant_id=cfg.merchant_id,
            source_id=tenant.sheet_id, tenant_key=tenant_key,
        )
        if store_key not in snapshot.stores:
            raise ValueError(f"Loja {store_key} não encontrada na aba Lojas.")
        # Um comando Hermes deve envolver somente o item solicitado. Ausência de
        # qualquer outro item nunca é interpretada como exclusão.
        target = snapshot.stores[store_key]
        target.shifts = []
        target.store.prep_time_minutes = None
        target.store.status_action = None
        target.catalog_items = [item for item in target.catalog_items if item.item_id == item_id]
        if not target.catalog_items:
            raise ValueError(f"Item {item_id} em {store_key} não foi encontrado no snapshot interpretado.")
        snapshot.stores = {store_key: target}

        engine = SyncEngine(cfg, storage=SyncStorage(cfg.db_path))
        result = engine.process_snapshot(
            snapshot=snapshot, trigger_source="HERMES_DIRECT_COMMAND",
            actor_id=str(auth_or_err), tenant_key=tenant_key, write_back=False,
            domains={ChangeDomain.CATALOG},
        )
        catalog_result = next((entry for entry in result["results"]
                               if entry.get("domain") == "CATALOG"), None)
        if catalog_result is None:
            raise ValueError("O sincronizador não gerou resultado para o item solicitado.")
        sheet_warning = None
        if changed and catalog_result.get("outcome") in {"CONFIRMED", "NO_CHANGES"}:
            try:
                sheets.update_cells(sheet_name="Cardapio", updates=[
                    (sheet_row, column + 1, value) for column, value in changed
                ])
                sheet_updated = True
            except Exception as exc:
                sheet_warning = f"Canal confirmado; write-back da planilha falhou ({type(exc).__name__})."
        return json.dumps({
            "ok": True,
            "spreadsheet_updated": sheet_updated,
            "spreadsheet_writeback_warning": sheet_warning,
            "store_key": store_key,
            "item_id": item_id,
            "result": catalog_result,
        }, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "spreadsheet_updated": sheet_updated, "error": _safe_error(exc)},
                          ensure_ascii=False)


def tool_update_catalog_description(
    store_key: str, item_id: str, description: str, tenant_key: str = "default",
) -> str:
    """Compat wrapper for callers that update only the item description."""
    return tool_update_catalog_item(
        store_key=store_key, item_id=item_id, description=description, tenant_key=tenant_key,
    )


def tool_create_catalog_item(
    store_key: str,
    item_key: str,
    category_id: str,
    item_name: str,
    price_cents: int,
    description: str = "",
    available: bool = False,
    tenant_key: str = "default",
) -> str:
    """Cria item simples em canal homologado; sempre gera proposta REVIEW antes da escrita."""
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    store_key, item_key = store_key.strip(), item_key.strip()
    category_id, item_name = category_id.strip(), item_name.strip()
    if (not store_key or not item_key or not category_id or not item_name
            or type(price_cents) is not int or price_cents <= 0
            or type(available) is not bool or len(description) > 2000):
        return json.dumps({
            "ok": False,
            "error": "Informe loja, chave idempotente, categoria, nome, preço positivo e disponibilidade válida.",
        }, ensure_ascii=False)
    try:
        tenant = cfg.get_tenant(tenant_key)
        tenant_cfg = replace(cfg, sheets_spreadsheet_id=tenant.sheet_id)
        if not is_sheets_api_configured(tenant_cfg):
            raise ValueError("Planilha Google Sheets não configurada para esta instalação.")
        tables = GoogleSheetsClient(tenant_cfg).fetch_snapshot_tables()
        snapshot = parse_sheet_snapshot(
            stores_rows=tables["Lojas"], hours_rows=tables["Horarios"],
            catalog_rows=tables["Cardapio"],
            default_sync_mode=cfg.default_sync_mode,
            default_execution_mode=cfg.default_execution_mode,
            default_merchant_id=cfg.merchant_id,
            source_id=tenant.sheet_id, tenant_key=tenant_key,
        )
        if store_key not in snapshot.stores:
            raise ValueError(f"Loja {store_key} não encontrada na aba Lojas.")
        state = snapshot.stores[store_key]
        if "catalog_create" not in cfg.write_capabilities:
            raise PermissionError("Capacidade catalog_create não foi explicitamente habilitada.")
        storage = SyncStorage(cfg.db_path)
        for existing_proposal in storage.list_proposals(tenant_key, limit=500):
            if any(
                item.get("operation") == "CREATE" and item.get("external_code") == item_key
                for item in existing_proposal.get("proposed", [])
                if isinstance(item, dict)
            ) and existing_proposal.get("status") not in {"REJECTED", "STALE"}:
                return json.dumps({
                    "ok": True, "store_key": store_key, "item_key": item_key,
                    "item_id": next(
                        item["item_id"] for item in existing_proposal["proposed"]
                        if item.get("operation") == "CREATE" and item.get("external_code") == item_key
                    ),
                    "result": {
                        "domain": ChangeDomain.CATALOG.value,
                        "outcome": existing_proposal.get("status"),
                        "proposal_id": existing_proposal.get("proposal_id"),
                        "message": "Chave idempotente já possui uma proposta ou execução registrada.",
                    },
                }, ensure_ascii=False)
        item_id = str(uuid.uuid4())
        product_id = str(uuid.uuid4())
        if any(item.item_id == item_id for item in state.catalog_items):
            raise ValueError("Esta chave idempotente já existe no cardápio ou na planilha.")
        headers = [_normalized_header(value) for value in (tables["Cardapio"][0] if tables["Cardapio"] else [])]
        ext_col = next((headers.index(key) for key in ("external_code", "item_key", "sku") if key in headers), None)
        if ext_col is not None and any(
            len(row) > ext_col and str(row[ext_col]).strip() == item_key
            for row in tables["Cardapio"][1:]
        ):
            raise ValueError("A chave idempotente já está mapeada a um produto na planilha.")
        item = SheetCatalogItem(
            tenant_key=tenant_key, store_key=store_key, item_id=item_id,
            item_name=item_name, description=description.strip(),
            price_cents=price_cents, available=available,
            category_id=category_id,
            product_id=product_id, external_code=item_key,
            operation="CREATE",
        )
        state.store.sync_mode = SyncMode.REVIEW
        state.shifts = []
        state.store.prep_time_minutes = None
        state.store.status_action = None
        state.catalog_items = [item]
        snapshot.stores = {store_key: state}
        result = SyncEngine(cfg, storage=SyncStorage(cfg.db_path)).process_snapshot(
            snapshot=snapshot, trigger_source="HERMES_DIRECT_COMMAND",
            actor_id=str(auth_or_err), tenant_key=tenant_key, write_back=False,
            domains={ChangeDomain.CATALOG},
        )
        catalog_result = next((row for row in result["results"]
                               if row.get("domain") == ChangeDomain.CATALOG.value), None)
        if catalog_result is None:
            raise ValueError("O sincronizador não gerou proposta de criação.")
        return json.dumps({
            "ok": True, "store_key": store_key, "item_key": item_key,
            "item_id": item_id, "result": catalog_result,
        }, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": _safe_error(exc)}, ensure_ascii=False)


def tool_delete_catalog_item(
    store_key: str, item_id: str, tenant_key: str = "default",
) -> str:
    """Exclui um item somente por proposta REVIEW e executor explicitamente homologado."""
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    store_key, item_id = store_key.strip(), item_id.strip()
    if not store_key or not item_id:
        return json.dumps({"ok": False, "error": "store_key e item_id são obrigatórios."}, ensure_ascii=False)
    if "catalog_delete" not in cfg.write_capabilities:
        return json.dumps({
            "ok": False, "error": "Capacidade catalog_delete não foi explicitamente habilitada.",
        }, ensure_ascii=False)
    try:
        tenant = cfg.get_tenant(tenant_key)
        tenant_cfg = replace(cfg, sheets_spreadsheet_id=tenant.sheet_id)
        if not is_sheets_api_configured(tenant_cfg):
            raise ValueError("Planilha Google Sheets não configurada para esta instalação.")
        tables = GoogleSheetsClient(tenant_cfg).fetch_snapshot_tables()
        snapshot = parse_sheet_snapshot(
            stores_rows=tables["Lojas"], hours_rows=tables["Horarios"],
            catalog_rows=tables["Cardapio"],
            default_sync_mode=cfg.default_sync_mode,
            default_execution_mode=cfg.default_execution_mode,
            default_merchant_id=cfg.merchant_id,
            source_id=tenant.sheet_id, tenant_key=tenant_key,
        )
        if store_key not in snapshot.stores:
            raise ValueError(f"Loja {store_key} não encontrada na aba Lojas.")
        state = snapshot.stores[store_key]
        matches = [item for item in state.catalog_items if item.item_id == item_id]
        if len(matches) != 1:
            raise ValueError(f"Item {item_id} precisa aparecer uma vez na planilha; encontrado: {len(matches)}.")
        item = matches[0].model_copy(update={"operation": "DELETE"})
        state.catalog_items = [item]
        state.shifts = []
        state.store.prep_time_minutes = None
        state.store.status_action = None
        state.store.sync_mode = SyncMode.REVIEW
        snapshot.stores = {store_key: state}
        result = SyncEngine(cfg, storage=SyncStorage(cfg.db_path)).process_snapshot(
            snapshot=snapshot, trigger_source="HERMES_DIRECT_COMMAND",
            actor_id=str(auth_or_err), tenant_key=tenant_key, write_back=False,
            domains={ChangeDomain.CATALOG},
        )
        catalog_result = next((row for row in result["results"]
                               if row.get("domain") == ChangeDomain.CATALOG.value), None)
        if catalog_result is None:
            raise ValueError("O sincronizador não gerou proposta de exclusão.")
        return json.dumps({
            "ok": True, "store_key": store_key, "item_id": item_id,
            "result": catalog_result,
        }, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": _safe_error(exc)}, ensure_ascii=False)


def tool_update_store_settings(
    store_key: str,
    status_action: str | None = None,
    prep_time_minutes: int | None = None,
    pause_reason: str | None = None,
    pause_start_iso: str | None = None,
    pause_end_iso: str | None = None,
    tenant_key: str = "default",
) -> str:
    """Atualiza estado/preparo da loja na planilha e propaga via SyncEngine."""
    cfg, auth_or_err = _authorize_agent()
    if cfg is None:
        return json.dumps(auth_or_err, ensure_ascii=False)
    store_key = store_key.strip()
    status_action = status_action.strip().upper() if status_action else None
    if (not store_key or (status_action is None and prep_time_minutes is None)
            or (status_action is not None and status_action not in {"OPEN", "PAUSE"})
            or (prep_time_minutes is not None and
                (type(prep_time_minutes) is not int or not 1 <= prep_time_minutes <= 240))):
        return json.dumps({"ok": False, "error": "Informe uma loja e status OPEN/PAUSE ou preparo entre 1 e 240 minutos."}, ensure_ascii=False)
    sheet_updated = False
    try:
        tenant = cfg.get_tenant(tenant_key)
        tenant_cfg = replace(cfg, sheets_spreadsheet_id=tenant.sheet_id)
        if not is_sheets_api_configured(tenant_cfg):
            raise ValueError("Planilha Google Sheets não configurada para este tenant.")
        sheets = GoogleSheetsClient(tenant_cfg)
        tables = sheets.fetch_snapshot_tables()
        rows = tables["Lojas"]
        if not rows or not isinstance(rows[0], list):
            raise ValueError("A aba Lojas não possui cabeçalho válido.")
        headers = [_normalized_header(cell) for cell in rows[0]]

        def find_column(aliases: tuple[str, ...]) -> int:
            for alias in aliases:
                normalized = _normalized_header(alias)
                if normalized in headers:
                    return headers.index(normalized)
            raise ValueError(f"A aba Lojas precisa da coluna {aliases[0]}.")

        store_col = find_column(("store_key", "chave_loja", "loja_key", "codigo_loja", "store"))
        updates: list[tuple[int, str, Any]] = []
        requested = []
        if status_action is not None:
            requested.append(("status_action", ("status_action", "acao_status", "status_loja", "status"), status_action))
        if prep_time_minutes is not None:
            requested.append(("prep_time_minutes", ("prep_time_minutes", "tempo_preparo_min", "tempo_preparo", "prep_time"), prep_time_minutes))
        if pause_reason is not None:
            requested.append(("pause_reason", ("pause_reason", "motivo_pausa", "motivo"), pause_reason.strip()))
        if pause_start_iso is not None:
            requested.append(("pause_start_iso", ("pause_start_iso", "inicio_pausa", "pause_start"), pause_start_iso.strip()))
        if pause_end_iso is not None:
            requested.append(("pause_end_iso", ("pause_end_iso", "fim_pausa", "pause_end"), pause_end_iso.strip()))
        for field, aliases, value in requested:
            col = find_column(aliases)
            updates.append((col, field, value))

        matches = [(idx, row) for idx, row in enumerate(rows[1:], start=2)
                   if len(row) > store_col and str(row[store_col]).strip() == store_key]
        if len(matches) != 1:
            raise ValueError(f"Loja {store_key} precisa aparecer uma vez na planilha; encontrado: {len(matches)}.")
        sheet_row, row = matches[0]
        cell_updates: list[tuple[int, int, Any]] = []
        for col, field, value in updates:
            old = row[col] if len(row) > col else ""
            if str(old).strip() != str(value):
                cell_updates.append((sheet_row, col + 1, value))
                if len(row) <= col:
                    row.extend([""] * (col + 1 - len(row)))
                row[col] = value
        snapshot = parse_sheet_snapshot(
            stores_rows=rows, hours_rows=tables["Horarios"], catalog_rows=tables["Cardapio"],
            default_sync_mode=cfg.default_sync_mode,
            default_execution_mode=cfg.default_execution_mode,
            default_merchant_id=cfg.merchant_id,
            source_id=tenant.sheet_id, tenant_key=tenant_key,
        )
        if store_key not in snapshot.stores:
            raise ValueError(f"Loja {store_key} não encontrada na aba Lojas.")
        target = snapshot.stores[store_key]
        target.shifts = []
        target.catalog_items = []
        if status_action is None:
            target.store.status_action = None
        if prep_time_minutes is None:
            target.store.prep_time_minutes = None
        snapshot.stores = {store_key: target}

        if cell_updates:
            sheets.update_cells(sheet_name="Lojas", updates=cell_updates)
            sheet_updated = True
        domains = set()
        if status_action is not None:
            domains.add(ChangeDomain.STORE_STATUS)
        if prep_time_minutes is not None:
            domains.add(ChangeDomain.PREP_TIME)
        result = SyncEngine(cfg, storage=SyncStorage(cfg.db_path)).process_snapshot(
            snapshot=snapshot, trigger_source="HERMES_DIRECT_COMMAND",
            actor_id=str(auth_or_err), tenant_key=tenant_key, write_back=False,
            domains=domains,
        )
        return json.dumps({"ok": True, "spreadsheet_updated": sheet_updated,
                           "store_key": store_key, "results": result["results"]}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "spreadsheet_updated": sheet_updated,
                           "error": _safe_error(exc)}, ensure_ascii=False)


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "ifood_sync_status",
        "schema": {
            "name": "ifood_sync_status",
            "description": "Verifica prontidão (Google Sheets, iFood API, Playwright) e propostas pendentes.",
            "parameters": {"type": "object", "properties": {"tenant_key": {"type": "string"}}, "required": []},
        },
        "handler": tool_sync_status,
    },
    {
        "name": "ifood_sync_from_sheet",
        "schema": {
            "name": "ifood_sync_from_sheet",
            "description": "Lê a planilha Google Sheets (ou snapshot JSON) e sincroniza horários, cardápio, status e preparo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "stores_rows": {"type": "array"},
                    "hours_rows": {"type": "array"},
                    "catalog_rows": {"type": "array"},
                    "dry_run": {"type": "boolean"},
                    "tenant_key": {"type": "string"},
                },
                "required": [],
            },
        },
        "handler": tool_sync_from_sheet,
    },
    {
        "name": "ifood_list_proposals",
        "schema": {
            "name": "ifood_list_proposals",
            "description": "Lista propostas pendentes ou bloqueadas por guardrail vindas da planilha Google Sheets.",
            "parameters": {
                "type": "object",
                "properties": {"status": {"type": "string"}, "tenant_key": {"type": "string"}},
                "required": [],
            },
        },
        "handler": tool_list_proposals,
    },
    {
        "name": "ifood_confirm_proposal",
        "schema": {
            "name": "ifood_confirm_proposal",
            "description": "Aprova e executa uma proposta pendente via iFood API oficial ou fallback Playwright.",
            "parameters": {
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "string"},
                    "override_guardrail": {"type": "boolean"},
                    "tenant_key": {"type": "string"},
                },
                "required": ["proposal_id"],
            },
        },
        "handler": tool_confirm_proposal,
    },
    {
        "name": "ifood_reject_proposal",
        "schema": {
            "name": "ifood_reject_proposal",
            "description": "Rejeita uma proposta pendente gerada a partir da planilha Google Sheets.",
            "parameters": {
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "string"},
                    "reason": {"type": "string"},
                    "tenant_key": {"type": "string"},
                },
                "required": ["proposal_id"],
            },
        },
        "handler": tool_reject_proposal,
    },
    {
        "name": "ifood_delete_catalog_item",
        "schema": {
            "name": "ifood_delete_catalog_item",
            "description": "Propõe a exclusão de um item. Sempre exige REVIEW, catalog_delete e portal Playwright homologado; a ausência de linha nunca exclui produtos.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tenant_key": {"type": "string"},
                    "store_key": {"type": "string"},
                    "item_id": {"type": "string"},
                },
                "required": ["store_key", "item_id"],
            },
        },
        "handler": tool_delete_catalog_item,
    },
    {
        "name": "ifood_create_catalog_item",
        "schema": {
            "name": "ifood_create_catalog_item",
            "description": "Cria item simples em canal homologado. Sempre abre proposta REVIEW; exige chave idempotente, categoria existente e capacidade catalog_create aprovada.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tenant_key": {"type": "string"},
                    "store_key": {"type": "string"},
                    "item_key": {"type": "string"},
                    "category_id": {"type": "string"},
                    "item_name": {"type": "string", "maxLength": 200},
                    "price_cents": {"type": "integer", "minimum": 1},
            "description": {"type": "string", "maxLength": 2000},
                    "available": {"type": "boolean"},
                },
                "required": ["store_key", "item_key", "category_id", "item_name", "price_cents"],
            },
        },
        "handler": tool_create_catalog_item,
    },
    {
        "name": "ifood_update_catalog_item",
        "schema": {
            "name": "ifood_update_catalog_item",
            "description": "Atualiza preço, disponibilidade ou descrição de um item na planilha Cardapio e propaga a mudança pelo SyncEngine. REVIEW deixa proposta pendente; AUTO_APPLY executa respeitando capacidades e guardrails.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tenant_key": {"type": "string"},
                    "store_key": {"type": "string"},
                    "item_id": {"type": "string"},
                    "price_cents": {"type": "integer", "minimum": 0},
                    "available": {"type": "boolean"},
                    "description": {"type": "string", "maxLength": 2000},
                },
                "required": ["store_key", "item_id"],
            },
        },
        "handler": tool_update_catalog_item,
    },
    {
        "name": "ifood_update_store_settings",
        "schema": {
            "name": "ifood_update_store_settings",
            "description": "Atualiza status e/ou tempo de preparo na planilha Lojas e propaga pelo SyncEngine. REVIEW deixa proposta pendente; AUTO_APPLY executa respeitando capacidades e guardrails.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tenant_key": {"type": "string"},
                    "store_key": {"type": "string"},
                    "status_action": {"type": "string", "enum": ["OPEN", "PAUSE"]},
                    "prep_time_minutes": {"type": "integer", "minimum": 1, "maximum": 240},
                    "pause_reason": {"type": "string"},
                    "pause_start_iso": {"type": "string"},
                    "pause_end_iso": {"type": "string"},
                },
                "required": ["store_key"],
            },
        },
        "handler": tool_update_store_settings,
    },
    {
        "name": "ifood_import_anota_ai_menu",
        "schema": {
            "name": "ifood_import_anota_ai_menu",
            "description": "Importa somente-leitura o cardápio da Anota AI (simple-item/export) pronto para a aba Cardapio da planilha.",
            "parameters": {
                "type": "object",
                "properties": {
                    "store_key": {"type": "string"},
                },
                "required": [],
            },
        },
        "handler": tool_import_anota_ai_menu,
    },
]


def _safe_error(exc: Exception) -> str:
    # Mensagens de ValueError são nossas; as demais podem conter URL/segredos externos.
    return str(exc) if isinstance(exc, ValueError) else type(exc).__name__
