"""Testes do executor Playwright de fallback (SSRF, bloqueio login/CAPTCHA, leitura, proposta e escrita com read-back)."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs

import pytest

from dashboard import plugin_api
from ifood import hermes_tools
from ifood.config import Config, TenantConfig
from ifood.models import ChangeDomain, SheetStoreConfig, StoreChannel, SyncOutcome
from ifood.playwright_executor import (
    PlaywrightStoreExecutor,
    validate_cdp_url,
    validate_portal_url,
)
from ifood.portal_selectors import get_portal_selectors
from ifood.sheets_parser import parse_sheet_snapshot
from ifood.storage import SyncStorage
from ifood.sync_engine import (
    SyncEngine,
    build_portal_session_overview,
)

MERCHANT_1 = "550e8400-e29b-41d4-a716-446655440000"
MERCHANT_OTHER = "99999999-e29b-41d4-a716-446655440099"


class _MockPortalHandler(BaseHTTPRequestHandler):
    state: ClassVar[dict[str, Any]] = {
        "merchant_id": MERCHANT_1,
        "store_name": "Padaria Centro",
        "prep_time_minutes": "20",
        "store_status": "OPEN",
        "item_name": "Pão de Queijo",
        "price_brl": "29.90",
        "available": True,
        "ignore_writes": False,
        "omit_price_field": False,
        "second_item": False,
        "duplicate_price_field": False,
        "dom_version": 1,
        "delay_after_save": False,
        "item_exists": True,
        "created_item": None,
    }

    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        if self.path.startswith("/login"):
            body = (
                b"<html><title>Partner Login</title>"
                b"<body><form><input type='password'/></form></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/captcha"):
            body = (
                b"<html><title>Just a moment...</title>"
                b"<body>cf-turnstile verify you are human</body></html>"
            )
            self.send_response(403)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/portal"):
            if self.state.get("timeout_after_save"):
                self.state["timeout_after_save"] = False
                self.close_connection = True
                return
            checked = "checked" if self.state["available"] else ""
            price_input_html = (
                ""
                if self.state.get("omit_price_field")
                else f'<input data-hermes-field="price_brl" value="{self.state["price_brl"]}" />'
            )
            if self.state.get("duplicate_price_field"):
                price_input_html += f'<input data-hermes-field="price_brl" value="{self.state["price_brl"]}" />'
            second_html = ""
            if self.state.get("second_item"):
                second_checked = "checked" if self.state.get("second_available", True) else ""
                second_html = f'''
                <div data-hermes-item-id="item-2">
                  <span data-hermes-field="item_name">Empada</span>
                  <input data-hermes-field="price_brl" value="{self.state.get('second_price_brl', '12.00')}" />
                  <input type="checkbox" data-hermes-field="available" {second_checked} />
                  <button data-hermes-action="save-item"
                          onclick="fetch('/save?item=2&price=' + this.parentElement.querySelector('[data-hermes-field=price_brl]').value + '&avail=' + (this.parentElement.querySelector('[data-hermes-field=available]').checked ? '1' : '0'))">Salvar Item</button>
                </div>'''
            item_html = f'''
                <div data-hermes-item-id="item-1">
                  <span data-hermes-field="item_name">{self.state['item_name']}</span>
                  {price_input_html}
                  <textarea data-hermes-field="description">{self.state.get('description', '')}</textarea>
                  <input type="checkbox" data-hermes-field="available" {checked} />
                  <button data-hermes-action="save-item"
                          onclick="fetch('/save?price=' + (this.parentElement.querySelector('[data-hermes-field=price_brl]') ? this.parentElement.querySelector('[data-hermes-field=price_brl]').value : '') + '&description=' + encodeURIComponent(this.parentElement.querySelector('[data-hermes-field=description]').value) + '&avail=' + (this.parentElement.querySelector('[data-hermes-field=available]').checked ? '1' : '0'))">Salvar Item</button>
                  <button data-hermes-action="delete-item" onclick="fetch('/delete?item=1')">Excluir</button>
                </div>''' if self.state.get("item_exists", True) else ""
            created = self.state.get("created_item")
            created_html = ""
            if created:
                created_checked = "checked" if created["available"] else ""
                created_html = f'''<div data-hermes-item-id="{created['item_id']}" data-external-id="portal-{created['item_id']}">
                  <span data-hermes-field="item_name">{created['name']}</span>
                  <input data-hermes-field="price_brl" value="{created['price']}" />
                  <textarea data-hermes-field="description">{created['description']}</textarea>
                  <input type="checkbox" data-hermes-field="available" {created_checked} />
                  <button data-hermes-action="save-item">Salvar</button>
                </div>'''
            html = f"""
            <html>
              <head><title>Portal Parceiro Mock</title><meta name="dom-version" content="{self.state.get('dom_version', 1)}" /></head>
              <body>
                <div data-hermes-merchant-id="{self.state['merchant_id']}"
                     data-hermes-store-name="{self.state['store_name']}"></div>
                <button data-hermes-action="create-item">Novo item</button>
                <input data-hermes-field="create_item_id" />
                <input data-hermes-field="create_category_id" />
                <input data-hermes-field="create_item_name" />
                <textarea data-hermes-field="create_description"></textarea>
                <input data-hermes-field="create_price_brl" />
                <input type="checkbox" data-hermes-field="create_available" />
                <button data-hermes-action="save-new-item"
                  onclick="fetch('/create?item=' + encodeURIComponent(document.querySelector('[data-hermes-field=create_item_id]').value) + '&category=' + encodeURIComponent(document.querySelector('[data-hermes-field=create_category_id]').value) + '&name=' + encodeURIComponent(document.querySelector('[data-hermes-field=create_item_name]').value) + '&description=' + encodeURIComponent(document.querySelector('[data-hermes-field=create_description]').value) + '&price=' + encodeURIComponent(document.querySelector('[data-hermes-field=create_price_brl]').value) + '&available=' + (document.querySelector('[data-hermes-field=create_available]').checked ? '1' : '0'))">Salvar novo item</button>
                <input data-hermes-field="prep_time_minutes" value="{self.state['prep_time_minutes']}" />
                <button data-hermes-action="save-prep-time"
                        onclick="fetch('{('/timeout-save' if self.state.get('timeout_on_save') else '/save')}?prep=' + document.querySelector('[data-hermes-field=prep_time_minutes]').value)">Salvar Preparo</button>
                <select data-hermes-field="store_status">
                  <option value="OPEN" {'selected' if self.state['store_status'] == 'OPEN' else ''}>Aberta</option>
                  <option value="PAUSE" {'selected' if self.state['store_status'] == 'PAUSE' else ''}>Pausada</option>
                </select>
                <input data-hermes-field="pause_reason" value="{self.state.get('pause_reason', '')}" />
                <button data-hermes-action="save-status"
                        onclick="fetch('/save?status=' + document.querySelector('[data-hermes-field=store_status]').value + '&reason=' + encodeURIComponent(document.querySelector('[data-hermes-field=pause_reason]').value))">Salvar Status</button>

                {item_html}
                {created_html}
                {second_html}
              </body>
            </html>
            """
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
            return

        if self.path.startswith("/delete"):
            if not self.state.get("ignore_writes"):
                self.state["item_exists"] = False
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return

        if self.path.startswith("/create"):
            qs = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            self.state["created_item"] = {
                "item_id": qs["item"][0], "category_id": qs["category"][0],
                "name": qs["name"][0], "description": qs["description"][0],
                "price": qs["price"][0], "available": qs["available"][0] == "1",
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return

        if self.path.startswith("/save"):
            if not self.state.get("ignore_writes"):
                qs = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                if "prep" in qs:
                    self.state["prep_time_minutes"] = qs["prep"][0]
                if "status" in qs:
                    self.state["store_status"] = qs["status"][0]
                if "reason" in qs:
                    self.state["pause_reason"] = qs["reason"][0]
                if "price" in qs and qs["price"][0]:
                    self.state["second_price_brl" if qs.get("item") == ["2"] else "price_brl"] = qs["price"][0]
                if "avail" in qs:
                    self.state["second_available" if qs.get("item") == ["2"] else "available"] = qs["avail"][0] == "1"
                if "description" in qs:
                    self.state["description"] = qs["description"][0]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))
            return

        if self.path.startswith("/timeout-save"):
            self.state["prep_time_minutes"] = "35"
            self.state["timeout_after_save"] = True
            self.close_connection = True
            return

        self.send_response(404)
        self.end_headers()


@pytest.fixture()
def mock_portal():
    _MockPortalHandler.state.update(
        {
            "merchant_id": MERCHANT_1,
            "store_name": "Padaria Centro",
            "prep_time_minutes": "20",
            "store_status": "OPEN",
            "pause_reason": "",
            "item_name": "Pão de Queijo",
            "description": "Pão de queijo com cebola",
            "price_brl": "29.90",
            "available": True,
            "ignore_writes": False,
            "omit_price_field": False,
            "second_item": False,
            "second_price_brl": "12.00",
            "second_available": True,
            "duplicate_price_field": False,
            "dom_version": 1,
            "delay_after_save": False,
            "timeout_on_save": False,
            "timeout_after_save": False,
            "item_exists": True,
            "created_item": None,
        }
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockPortalHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def _make_playwright_config(
    tmp_path: Path,
    *,
    validated_domains: frozenset[str] = frozenset({"CATALOG", "PREP_TIME"}),
    write_capabilities: frozenset[str] = frozenset({"catalog_price", "prep_time"}),
    tenants: dict[str, TenantConfig] | None = None,
) -> Config:
    return Config(
        True,
        frozenset({"operator"}),
        MERCHANT_1,
        "https://merchant-api.ifood.com.br",
        "",
        data_dir=str(tmp_path),
        allowed_portal_domains=("127.0.0.1",),
        allow_http_for_tests=True,
        playwright_headless=True,
        playwright_user_data_dir="",
        validated_portal_domains=validated_domains,
        write_capabilities=write_capabilities,
        tenants=tenants or {},
    )


def test_portal_and_cdp_allowlists_prevent_ssrf() -> None:
    cfg = Config(True, frozenset({"op"}), "", "https://merchant-api.ifood.com.br", "")
    assert (
        validate_portal_url("https://portal.ifood.com.br/store", cfg)
        == "https://portal.ifood.com.br/store"
    )
    with pytest.raises(ValueError, match="Esquema"):
        validate_portal_url("http://portal.ifood.com.br/store", cfg)
    with pytest.raises(ValueError, match="allowlist"):
        validate_portal_url("https://evil.example.com", cfg)
    assert validate_cdp_url("http://127.0.0.1:9222") == "http://127.0.0.1:9222"
    with pytest.raises(ValueError, match="loopback"):
        validate_cdp_url("http://10.0.0.5:9222")


def test_playwright_executor_fails_closed_without_validated_identity(tmp_path: Path) -> None:
    cfg = Config(
        True,
        frozenset({"op"}),
        "",
        "https://merchant-api.ifood.com.br",
        "",
        data_dir=str(tmp_path),
        allowed_portal_domains=("127.0.0.1",),
        allow_http_for_tests=True,
    )
    executor = PlaywrightStoreExecutor(cfg)
    store_99 = SheetStoreConfig(
        store_key="loja-99",
        channel=StoreChannel.FOOD99,
        portal_url="http://127.0.0.1:5089/portal",
    )
    result_99 = executor.execute_domain_update(
        store=store_99,
        domain=ChangeDomain.PREP_TIME,
        proposed_payload={"prep_time_minutes": 35},
    )
    assert result_99["outcome"] == SyncOutcome.UNSUPPORTED.value
    assert "validação específica" in result_99["message"]

    store_ifood = SheetStoreConfig(
        store_key="loja-a",
        channel=StoreChannel.IFOOD,
        merchant_id=MERCHANT_1,
        portal_url="http://127.0.0.1:5089/portal",
    )
    result_ifood = executor.execute_domain_update(
        store=store_ifood,
        domain=ChangeDomain.PREP_TIME,
        proposed_payload={"prep_time_minutes": 35},
    )
    assert result_ifood["outcome"] == SyncOutcome.UNSUPPORTED.value
    assert "validação específica" in result_ifood["message"]
    assert _MockPortalHandler.state["prep_time_minutes"] == "20"


def test_playwright_read_generates_pending_proposal_with_current_and_audit(
    tmp_path: Path, mock_portal: str
) -> None:
    """1. leitura gera proposta: mock com cardápio, backend PLAYWRIGHT ⇒ proposta PENDING criada,
    current preenchido, auditoria PENDING_REVIEW.
    """
    cfg = _make_playwright_config(tmp_path)
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)

    snapshot = parse_sheet_snapshot(
        stores_rows=[
            {
                "store_key": "padaria-centro",
                "channel": "IFOOD",
                "merchant_id": MERCHANT_1,
                "store_name": "Padaria Centro",
                "execution_mode": "PLAYWRIGHT_ONLY",
                "portal_url": f"{mock_portal}/portal",
            }
        ],
        catalog_rows=[
            {
                "store_key": "padaria-centro",
                "item_id": "item-1",
                "item_name": "Pão de Queijo",
                "price_brl": "32,50",
                "available": True,
            }
        ],
        tenant_key="padaria-a",
    )

    result = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="TEST",
        actor_id="sheets",
        tenant_key="padaria-a",
        write_back=False,
    )
    assert len(result["results"]) == 1
    item_res = result["results"][0]
    assert item_res["backend_used"] == "PLAYWRIGHT"
    assert item_res["outcome"] == SyncOutcome.PENDING_REVIEW.value
    assert item_res["proposal_id"] is not None

    proposal = storage.get_proposal(item_res["proposal_id"], tenant_key="padaria-a")
    assert proposal is not None
    assert proposal["status"] == "PENDING"
    assert proposal["backend_planned"] == "PLAYWRIGHT"
    assert proposal["current"] == [
        {
            "item_id": "item-1",
            "item_name": "Pão de Queijo",
            "description": None,
            "price_cents": 2990,
            "original_price_cents": None,
            "available": True,
        }
    ]
    assert proposal["proposed"][0]["price_cents"] == 3250

    audits = storage.list_audit_events("padaria-a")
    assert len(audits) == 1
    assert audits[0]["outcome"] == SyncOutcome.PENDING_REVIEW.value
    assert audits[0]["backend_used"] == "PLAYWRIGHT"

    overview_sessions = build_portal_session_overview(cfg, storage, tenant_key="padaria-a")
    assert overview_sessions["padaria-a"]["IFOOD"]["state"] == "OK"
    assert overview_sessions["padaria-a"]["IFOOD"]["last_error"] is None


def test_playwright_portal_with_login_returns_login_required_without_proposal(
    tmp_path: Path, mock_portal: str
) -> None:
    """2. portal com login ⇒ LOGIN_REQUIRED, nenhuma proposta criada, nada gravado."""
    cfg = _make_playwright_config(tmp_path)
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)

    snapshot = parse_sheet_snapshot(
        stores_rows=[
            {
                "store_key": "padaria-centro",
                "channel": "IFOOD",
                "merchant_id": MERCHANT_1,
                "store_name": "Padaria Centro",
                "execution_mode": "PLAYWRIGHT_ONLY",
                "portal_url": f"{mock_portal}/login",
            }
        ],
        catalog_rows=[
            {
                "store_key": "padaria-centro",
                "item_id": "item-1",
                "item_name": "Pão de Queijo",
                "price_brl": "32,50",
                "available": True,
            }
        ],
        tenant_key="padaria-a",
    )

    result = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="TEST",
        actor_id="sheets",
        tenant_key="padaria-a",
        write_back=False,
    )
    assert len(result["results"]) == 1
    item_res = result["results"][0]
    assert item_res["outcome"] == SyncOutcome.LOGIN_REQUIRED.value
    assert item_res["proposal_id"] is None
    assert storage.list_proposals("padaria-a") == []
    assert storage.list_snapshots("padaria-a") == []

    overview_sessions = build_portal_session_overview(cfg, storage, tenant_key="padaria-a")
    assert overview_sessions["padaria-a"]["IFOOD"]["state"] == "LOGIN_REQUIRED"
    assert overview_sessions["padaria-a"]["IFOOD"]["last_error"]


def test_playwright_page_missing_field_blocks_guardrail_with_explicit_reason(
    tmp_path: Path, mock_portal: str
) -> None:
    """3. página sem o campo ⇒ observado=False, BLOCKED_GUARDRAIL com motivo explícito."""
    _MockPortalHandler.state["omit_price_field"] = True
    cfg = _make_playwright_config(tmp_path)
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)

    executor = PlaywrightStoreExecutor(cfg)
    store_cfg = SheetStoreConfig(
        tenant_key="padaria-a",
        store_key="padaria-centro",
        channel=StoreChannel.IFOOD,
        merchant_id=MERCHANT_1,
        store_name="Padaria Centro",
        portal_url=f"{mock_portal}/portal",
    )
    direct_read = executor.read_domain_state(
        store=store_cfg,
        domain=ChangeDomain.CATALOG,
        desired_payload=[{"item_id": "item-1", "price_cents": 3250, "available": True}],
    )
    assert direct_read["observed"] is False
    assert "Campo de preço" in direct_read["reason"]
    assert "item-1" in direct_read["reason"]

    snapshot = parse_sheet_snapshot(
        stores_rows=[
            {
                "store_key": "padaria-centro",
                "channel": "IFOOD",
                "merchant_id": MERCHANT_1,
                "store_name": "Padaria Centro",
                "execution_mode": "PLAYWRIGHT_ONLY",
                "portal_url": f"{mock_portal}/portal",
            }
        ],
        catalog_rows=[
            {
                "store_key": "padaria-centro",
                "item_id": "item-1",
                "item_name": "Pão de Queijo",
                "price_brl": "32,50",
                "available": True,
            }
        ],
        tenant_key="padaria-a",
    )
    result = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="TEST",
        actor_id="sheets",
        tenant_key="padaria-a",
        write_back=False,
    )
    item_res = result["results"][0]
    assert item_res["outcome"] == SyncOutcome.BLOCKED_GUARDRAIL.value
    assert item_res["proposal_id"] is None
    assert "Campo de preço" in item_res["message"]
    assert "item-1" in item_res["message"]
    assert storage.list_proposals("padaria-a") == []

    audits = storage.list_audit_events("padaria-a")
    assert len(audits) == 1
    assert audits[0]["outcome"] == SyncOutcome.BLOCKED_GUARDRAIL.value
    assert "Campo de preço" in audits[0]["summary"]


def test_playwright_divergent_store_identity_returns_explicit_error_without_proposal(
    tmp_path: Path, mock_portal: str
) -> None:
    """4. identidade divergente (mock de outra loja) ⇒ erro explícito, sem proposta."""
    _MockPortalHandler.state["merchant_id"] = MERCHANT_OTHER
    cfg = _make_playwright_config(tmp_path)
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)

    snapshot = parse_sheet_snapshot(
        stores_rows=[
            {
                "store_key": "padaria-centro",
                "channel": "IFOOD",
                "merchant_id": MERCHANT_1,
                "store_name": "Padaria Centro",
                "execution_mode": "PLAYWRIGHT_ONLY",
                "portal_url": f"{mock_portal}/portal",
            }
        ],
        catalog_rows=[
            {
                "store_key": "padaria-centro",
                "item_id": "item-1",
                "item_name": "Pão de Queijo",
                "price_brl": "32,50",
                "available": True,
            }
        ],
        tenant_key="padaria-a",
    )
    result = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="TEST",
        actor_id="sheets",
        tenant_key="padaria-a",
        write_back=False,
    )
    item_res = result["results"][0]
    assert item_res["proposal_id"] is None
    assert "Identidade da loja divergente" in item_res["message"]
    assert MERCHANT_1 in item_res["message"]
    assert MERCHANT_OTHER in item_res["message"]
    assert storage.list_proposals("padaria-a") == []


def test_playwright_write_confirmed_updates_mock_and_verifies_readback(
    tmp_path: Path, mock_portal: str
) -> None:
    """5. escrita confirmada: proposta aprovada + mock que grava ⇒ CONFIRMED e releitura igual ao proposto."""
    cfg = _make_playwright_config(tmp_path)
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)

    snapshot = parse_sheet_snapshot(
        stores_rows=[
            {
                "store_key": "padaria-centro",
                "channel": "IFOOD",
                "merchant_id": MERCHANT_1,
                "store_name": "Padaria Centro",
                "execution_mode": "PLAYWRIGHT_ONLY",
                "portal_url": f"{mock_portal}/portal",
            }
        ],
        catalog_rows=[
            {
                "store_key": "padaria-centro",
                "item_id": "item-1",
                "item_name": "Pão de Queijo",
                "price_brl": "34,90",
                "available": True,
            }
        ],
        tenant_key="padaria-a",
    )
    planned = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="TEST",
        actor_id="sheets",
        tenant_key="padaria-a",
        write_back=False,
    )
    proposal_id = planned["results"][0]["proposal_id"]
    assert proposal_id is not None

    confirmed = engine.confirm_proposal(
        proposal_id=proposal_id,
        actor_id="operator",
        tenant_key="padaria-a",
        write_back=False,
    )
    assert confirmed["execution"]["outcome"] == SyncOutcome.CONFIRMED.value
    assert confirmed["proposal"]["status"] == "APPLIED"
    assert confirmed["execution"]["observed"][0]["price_cents"] == 3490
    assert _MockPortalHandler.state["price_brl"] == "34.90"


def test_auto_apply_availability_from_sheet_with_readback(tmp_path: Path, mock_portal: str) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path), default_sync_mode="AUTO_APPLY",
        write_capabilities=frozenset({"catalog_availability"}),
        tenants={"padaria-a": TenantConfig(
            "padaria-a", stores={"padaria-centro": {
                "merchant_id": MERCHANT_1, "channel": "IFOOD",
                "write_capabilities": ["catalog_availability"],
            }}
        )},
    )
    storage = SyncStorage(cfg.db_path)
    snapshot = parse_sheet_snapshot(
        stores_rows=[{"store_key": "padaria-centro", "merchant_id": MERCHANT_1,
                      "store_name": "Padaria Centro", "execution_mode": "PLAYWRIGHT_ONLY",
                      "portal_url": f"{mock_portal}/portal"}],
        catalog_rows=[{"store_key": "padaria-centro", "item_id": "item-1",
                       "item_name": "Pão de Queijo", "price_brl": "29,90", "available": False}],
        tenant_key="padaria-a", default_sync_mode="AUTO_APPLY",
    )
    result = SyncEngine(cfg, storage=storage).process_snapshot(
        snapshot=snapshot, trigger_source="SHEETS_POLLER", actor_id="google-sheets-poller",
        tenant_key="padaria-a", write_back=False,
    )
    assert result["results"][0]["outcome"] == "CONFIRMED"
    assert _MockPortalHandler.state["available"] is False
    proposal = storage.get_proposal(result["results"][0]["proposal_id"], tenant_key="padaria-a")
    assert proposal["status"] == "APPLIED"


def test_playwright_catalog_batch_reads_back_each_item(tmp_path: Path, mock_portal: str) -> None:
    _MockPortalHandler.state["second_item"] = True
    cfg = replace(_make_playwright_config(tmp_path),
                  write_capabilities=frozenset({"catalog_price", "catalog_availability"}))
    engine = SyncEngine(cfg, storage=SyncStorage(cfg.db_path))
    snapshot = parse_sheet_snapshot(
        stores_rows=[{"store_key": "padaria-centro", "merchant_id": MERCHANT_1,
                      "store_name": "Padaria Centro", "execution_mode": "PLAYWRIGHT_ONLY",
                      "portal_url": f"{mock_portal}/portal"}],
        catalog_rows=[
            {"store_key": "padaria-centro", "item_id": "item-1", "item_name": "Pão de Queijo",
             "price_brl": "29,90", "available": False},
            {"store_key": "padaria-centro", "item_id": "item-2", "item_name": "Empada",
             "price_brl": "13,00", "available": True},
        ], tenant_key="padaria-a",
    )
    planned = engine.process_snapshot(snapshot=snapshot, trigger_source="TEST",
                                      actor_id="sheets", tenant_key="padaria-a", write_back=False)
    confirmed = engine.confirm_proposal(proposal_id=planned["results"][0]["proposal_id"],
                                        actor_id="operator", tenant_key="padaria-a", write_back=False)
    assert confirmed["execution"]["outcome"] == "CONFIRMED"
    assert len(confirmed["execution"]["item_results"]) == 2
    observed_ids = [row["item_id"] for row in confirmed["execution"]["observed"]]
    assert observed_ids == ["item-1", "item-2"]
    assert confirmed["execution"]["observed"][0]["available"] is False
    assert confirmed["execution"]["observed"][1]["price_cents"] == 1300
    assert _MockPortalHandler.state["available"] is False
    assert _MockPortalHandler.state["second_price_brl"] == "13.00"


def test_playwright_updates_catalog_description_with_readback(tmp_path: Path, mock_portal: str) -> None:
    cfg = replace(_make_playwright_config(tmp_path),
                  write_capabilities=frozenset({"catalog_description"}))
    engine = SyncEngine(cfg, storage=SyncStorage(cfg.db_path))
    snapshot = parse_sheet_snapshot(
        stores_rows=[{"store_key": "padaria-centro", "merchant_id": MERCHANT_1,
                      "store_name": "Padaria Centro", "execution_mode": "PLAYWRIGHT_ONLY",
                      "portal_url": f"{mock_portal}/portal"}],
        catalog_rows=[{"store_key": "padaria-centro", "item_id": "item-1",
                       "item_name": "Pão de Queijo",
                       "description": "Pão de queijo sem cebola"}],
        tenant_key="padaria-a",
    )
    planned = engine.process_snapshot(snapshot=snapshot, trigger_source="HERMES_DIRECT_COMMAND",
                                      actor_id="operator", tenant_key="padaria-a", write_back=False)
    assert planned["results"][0]["backend_used"] == "PLAYWRIGHT"
    confirmed = engine.confirm_proposal(proposal_id=planned["results"][0]["proposal_id"],
                                        actor_id="operator", tenant_key="padaria-a", write_back=False)
    assert confirmed["execution"]["outcome"] == "CONFIRMED"
    assert confirmed["execution"]["observed"][0]["description"] == "Pão de queijo sem cebola"
    assert _MockPortalHandler.state["description"] == "Pão de queijo sem cebola"


def test_playwright_delete_catalog_item_requires_review_and_reads_back_absence(
    tmp_path: Path, mock_portal: str,
) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path),
        write_capabilities=frozenset({"catalog_delete"}),
        default_sync_mode="AUTO_APPLY",
        tenants={"padaria-a": TenantConfig("padaria-a", stores={
            "padaria-centro": {
                "channel": "IFOOD", "merchant_id": MERCHANT_1,
                "write_capabilities": ["catalog_delete"],
            },
        })},
    )
    engine = SyncEngine(cfg, storage=SyncStorage(cfg.db_path))
    snapshot = parse_sheet_snapshot(
        stores_rows=[{
            "store_key": "padaria-centro", "merchant_id": MERCHANT_1,
            "store_name": "Padaria Centro", "execution_mode": "PLAYWRIGHT_ONLY",
            "portal_url": f"{mock_portal}/portal", "sync_mode": "AUTO_APPLY",
        }],
        catalog_rows=[{
            "store_key": "padaria-centro", "item_id": "item-1",
            "item_name": "Pão de Queijo", "price_brl": "29,90", "available": True,
        }],
        tenant_key="padaria-a",
    )
    state = snapshot.stores["padaria-centro"]
    state.catalog_items = [state.catalog_items[0].model_copy(update={"operation": "DELETE"})]
    planned = engine.process_snapshot(
        snapshot=snapshot, trigger_source="HERMES_DIRECT_COMMAND",
        actor_id="operator", tenant_key="padaria-a", write_back=False,
    )
    assert planned["results"][0]["outcome"] == "PENDING_REVIEW"
    assert _MockPortalHandler.state["item_exists"] is True
    confirmed = engine.confirm_proposal(
        proposal_id=planned["results"][0]["proposal_id"], actor_id="operator",
        tenant_key="padaria-a", write_back=False,
    )
    assert confirmed["execution"]["outcome"] == "CONFIRMED"
    assert confirmed["execution"]["observed"] == []
    assert _MockPortalHandler.state["item_exists"] is False


def test_playwright_create_catalog_item_reads_back_and_returns_external_id(
    tmp_path: Path, mock_portal: str,
) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path),
        write_capabilities=frozenset({"catalog_create"}),
    )
    engine = SyncEngine(cfg, storage=SyncStorage(cfg.db_path))
    snapshot = parse_sheet_snapshot(
        stores_rows=[{
            "store_key": "padaria-centro", "merchant_id": MERCHANT_1,
            "store_name": "Padaria Centro", "execution_mode": "PLAYWRIGHT_ONLY",
            "portal_url": f"{mock_portal}/portal",
        }],
        catalog_rows=[{
            "store_key": "padaria-centro", "item_id": "new-item",
            "item_name": "TESTE SYNC", "description": "Produto de teste",
            "price_brl": "999,00", "available": False,
        }],
        tenant_key="padaria-a",
    )
    state = snapshot.stores["padaria-centro"]
    state.catalog_items = [state.catalog_items[0].model_copy(update={
        "operation": "CREATE", "category_id": "cat-1", "product_id": "product-1",
        "external_code": "teste-sync",
    })]
    planned = engine.process_snapshot(
        snapshot=snapshot, trigger_source="HERMES_DIRECT_COMMAND",
        actor_id="operator", tenant_key="padaria-a", write_back=False,
    )
    assert planned["results"][0]["outcome"] == "PENDING_REVIEW"
    confirmed = engine.confirm_proposal(
        proposal_id=planned["results"][0]["proposal_id"], actor_id="operator",
        tenant_key="padaria-a", write_back=False,
    )
    assert confirmed["execution"]["outcome"] == "CONFIRMED"
    assert confirmed["execution"]["created_item_id"] == "portal-new-item"
    assert confirmed["execution"]["observed"][0]["price_cents"] == 99900
    assert _MockPortalHandler.state["created_item"]["available"] is False


@pytest.mark.parametrize(("sync_mode", "expected_outcome", "expected_description"), [
    ("REVIEW", "PENDING_REVIEW", "Pão de queijo sem cebola"),
    ("AUTO_APPLY", "CONFIRMED", "Pão de queijo sem cebola"),
])
def test_hermes_direct_description_command_updates_sheet_and_portal(
    tmp_path: Path, mock_portal: str, monkeypatch: pytest.MonkeyPatch,
    sync_mode: str, expected_outcome: str, expected_description: str,
) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path),
        default_sync_mode=sync_mode,
        sheets_spreadsheet_id="sheet-1",
        google_access_token="token-for-test",
        tenants={"padaria-a": TenantConfig("padaria-a", sheet_id="sheet-1", stores={
            "padaria-centro": {"channel": "IFOOD", "merchant_id": MERCHANT_1,
                               "write_capabilities": ["catalog_description"]},
        })},
        write_capabilities=frozenset({"catalog_description"}),
    )

    class FakeSheets:
        rows: ClassVar[dict[str, list[list[Any]]]] = {
            "Lojas": [["store_key", "merchant_id", "store_name", "execution_mode", "sync_mode", "portal_url"],
                      ["padaria-centro", MERCHANT_1, "Padaria Centro", "PLAYWRIGHT_ONLY", sync_mode, f"{mock_portal}/portal"]],
            "Horarios": [],
            "Cardapio": [["store_key", "item_id", "item_name", "description"],
                         ["padaria-centro", "item-1", "Pão de Queijo", "Pão de queijo com cebola"]],
        }
        updates: ClassVar[list[tuple[str, int, int, Any]]] = []
        events: ClassVar[list[str]] = []

        def __init__(self, _config: Config) -> None:
            pass

        def fetch_snapshot_tables(self) -> dict[str, list[list[Any]]]:
            return self.rows

        def update_cell(self, *, sheet_name: str, row: int, column: int, value: Any) -> None:
            self.updates.append((sheet_name, row, column, value))
            self.events.append("sheet_update")
            if len(self.rows[sheet_name][row - 1]) < column:
                self.rows[sheet_name][row - 1].extend(
                    [""] * (column - len(self.rows[sheet_name][row - 1]))
                )
            self.rows[sheet_name][row - 1][column - 1] = value

        def update_cells(self, *, sheet_name: str, updates: list[tuple[int, int, Any]]) -> None:
            for row, column, value in updates:
                self.update_cell(sheet_name=sheet_name, row=row, column=column, value=value)

    monkeypatch.setattr(hermes_tools, "_authorize_agent", lambda: (cfg, "operator"))
    monkeypatch.setattr(hermes_tools, "GoogleSheetsClient", FakeSheets)
    original_process_snapshot = SyncEngine.process_snapshot

    def record_process(self, **kwargs):
        FakeSheets.events.append("sync")
        return original_process_snapshot(self, **kwargs)

    monkeypatch.setattr(SyncEngine, "process_snapshot", record_process)
    result = json.loads(hermes_tools.tool_update_catalog_description(
        store_key="padaria-centro", item_id="item-1",
        description="Pão de queijo sem cebola", tenant_key="padaria-a",
    ))
    assert result["ok"] is True, result
    assert result["result"]["outcome"] == expected_outcome
    if sync_mode == "REVIEW":
        assert result["spreadsheet_updated"] is False
        assert FakeSheets.updates == []
        assert FakeSheets.events == ["sync"]
        confirmed = json.loads(hermes_tools.tool_confirm_proposal(
            proposal_id=result["result"]["proposal_id"], tenant_key="padaria-a",
        ))
        assert confirmed["ok"] is True, confirmed
        assert confirmed["data"]["execution"]["outcome"] == "CONFIRMED"
        assert confirmed["data"]["spreadsheet_updated"] is True, confirmed["data"].get("spreadsheet_writeback_warning")
        assert FakeSheets.events == ["sync", "sheet_update", "sheet_update"]
    else:
        assert result["spreadsheet_updated"] is True
        assert FakeSheets.events == ["sync", "sheet_update"]
    expected_updates = (
        [("Cardapio", 1, 5, "ifood_item_id"),
         ("Cardapio", 2, 4, "Pão de queijo sem cebola")]
        if sync_mode == "REVIEW"
        else [("Cardapio", 2, 4, "Pão de queijo sem cebola")]
    )
    assert FakeSheets.updates == expected_updates
    assert _MockPortalHandler.state["description"] == expected_description
    if sync_mode == "AUTO_APPLY":
        events = SyncStorage(cfg.db_path).list_audit_events("padaria-a", limit=20)
        evidence = next(event["details"].get("evidence") for event in events
                        if isinstance(event.get("details"), dict)
                        and event["details"].get("evidence"))
        item_evidence = evidence["item-1"]
        assert set(item_evidence) == {"path", "after"}
        assert Path(item_evidence["path"]).is_file()
        assert Path(item_evidence["after"]["path"]).is_file()


@pytest.mark.parametrize(("sync_mode", "expected_outcome", "expected_prep"), [
    ("REVIEW", "PENDING_REVIEW", "20"),
    ("AUTO_APPLY", "CONFIRMED", "35"),
])
def test_hermes_direct_store_command_obeys_sync_policy(
    tmp_path: Path, mock_portal: str, monkeypatch: pytest.MonkeyPatch,
    sync_mode: str, expected_outcome: str, expected_prep: str,
) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path), default_sync_mode=sync_mode,
        sheets_spreadsheet_id="sheet-1", google_access_token="token-for-test",
        write_capabilities=frozenset({"prep_time"}),
        tenants={"padaria-a": TenantConfig("padaria-a", sheet_id="sheet-1", stores={
            "padaria-centro": {"channel": "IFOOD", "merchant_id": MERCHANT_1,
                               "write_capabilities": ["prep_time"]},
        })},
    )

    class FakeSheets:
        rows: ClassVar[dict[str, list[list[Any]]]] = {
            "Lojas": [["store_key", "merchant_id", "store_name", "execution_mode", "sync_mode", "portal_url", "prep_time_minutes"],
                      ["padaria-centro", MERCHANT_1, "Padaria Centro", "PLAYWRIGHT_ONLY", sync_mode, f"{mock_portal}/portal", "20"]],
            "Horarios": [], "Cardapio": [],
        }
        updates: ClassVar[list[tuple[str, int, int, Any]]] = []

        def __init__(self, _config: Config) -> None:
            pass

        def fetch_snapshot_tables(self) -> dict[str, list[list[Any]]]:
            return self.rows

        def update_cells(self, *, sheet_name: str, updates: list[tuple[int, int, Any]]) -> None:
            for row, column, value in updates:
                self.updates.append((sheet_name, row, column, value))
                self.rows[sheet_name][row - 1][column - 1] = value

    monkeypatch.setattr(hermes_tools, "_authorize_agent", lambda: (cfg, "operator"))
    monkeypatch.setattr(hermes_tools, "GoogleSheetsClient", FakeSheets)
    result = json.loads(hermes_tools.tool_update_store_settings(
        store_key="padaria-centro", prep_time_minutes=35, tenant_key="padaria-a",
    ))
    assert result["ok"] is True, result
    assert result["spreadsheet_updated"] is True
    assert result["results"][0]["outcome"] == expected_outcome
    assert FakeSheets.updates == [("Lojas", 2, 7, 35)]
    assert _MockPortalHandler.state["prep_time_minutes"] == expected_prep


def test_hermes_direct_catalog_price_and_availability_updates_sheet_and_portal(
    tmp_path: Path, mock_portal: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path), default_sync_mode="AUTO_APPLY",
        sheets_spreadsheet_id="sheet-1", google_access_token="token-for-test",
        write_capabilities=frozenset({"catalog_price", "catalog_availability"}),
        tenants={"padaria-a": TenantConfig("padaria-a", sheet_id="sheet-1", stores={
            "padaria-centro": {"channel": "IFOOD", "merchant_id": MERCHANT_1,
                               "write_capabilities": ["catalog_price", "catalog_availability"]},
        })},
    )

    class FakeSheets:
        rows: ClassVar[dict[str, list[list[Any]]]] = {
            "Lojas": [["store_key", "merchant_id", "store_name", "execution_mode", "sync_mode", "portal_url"],
                      ["padaria-centro", MERCHANT_1, "Padaria Centro", "PLAYWRIGHT_ONLY", "AUTO_APPLY", f"{mock_portal}/portal"]],
            "Horarios": [],
            "Cardapio": [["store_key", "item_id", "item_name", "price_brl", "available", "description"],
                         ["padaria-centro", "item-1", "Pão de Queijo", "29.90", "SIM", "Pão de queijo com cebola"]],
        }
        updates: ClassVar[list[tuple[str, int, int, Any]]] = []

        def __init__(self, _config: Config) -> None:
            pass

        def fetch_snapshot_tables(self) -> dict[str, list[list[Any]]]:
            return self.rows

        def update_cells(self, *, sheet_name: str, updates: list[tuple[int, int, Any]]) -> None:
            for row, column, value in updates:
                self.updates.append((sheet_name, row, column, value))
                self.rows[sheet_name][row - 1][column - 1] = value

    monkeypatch.setattr(hermes_tools, "_authorize_agent", lambda: (cfg, "operator"))
    monkeypatch.setattr(hermes_tools, "GoogleSheetsClient", FakeSheets)
    result = json.loads(hermes_tools.tool_update_catalog_item(
        store_key="padaria-centro", item_id="item-1", price_cents=3150,
        available=False, tenant_key="padaria-a",
    ))
    assert result["ok"] is True, result
    assert result["spreadsheet_updated"] is True
    assert result["result"]["outcome"] == "CONFIRMED"
    assert FakeSheets.updates == [("Cardapio", 2, 4, "31.50"), ("Cardapio", 2, 5, "NAO")]
    assert _MockPortalHandler.state["price_brl"] == "31.50"
    assert _MockPortalHandler.state["available"] is False


def test_hermes_direct_pause_updates_sheet_and_portal(
    tmp_path: Path, mock_portal: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path), default_sync_mode="AUTO_APPLY",
        sheets_spreadsheet_id="sheet-1", google_access_token="token-for-test",
        write_capabilities=frozenset({"store_pause"}),
        validated_portal_domains=frozenset({"STORE_STATUS"}),
        tenants={"padaria-a": TenantConfig("padaria-a", sheet_id="sheet-1", stores={
            "padaria-centro": {"channel": "IFOOD", "merchant_id": MERCHANT_1,
                               "write_capabilities": ["store_pause"]},
        })},
    )

    class FakeSheets:
        rows: ClassVar[dict[str, list[list[Any]]]] = {
            "Lojas": [["store_key", "merchant_id", "store_name", "execution_mode", "sync_mode", "portal_url", "status_action", "pause_reason", "pause_start_iso", "pause_end_iso"],
                      ["padaria-centro", MERCHANT_1, "Padaria Centro", "PLAYWRIGHT_ONLY", "AUTO_APPLY", f"{mock_portal}/portal", "", "", "", ""]],
            "Horarios": [], "Cardapio": [],
        }
        updates: ClassVar[list[tuple[str, int, int, Any]]] = []

        def __init__(self, _config: Config) -> None:
            pass

        def fetch_snapshot_tables(self) -> dict[str, list[list[Any]]]:
            return self.rows

        def update_cells(self, *, sheet_name: str, updates: list[tuple[int, int, Any]]) -> None:
            for row, column, value in updates:
                self.updates.append((sheet_name, row, column, value))
                self.rows[sheet_name][row - 1][column - 1] = value

    monkeypatch.setattr(hermes_tools, "_authorize_agent", lambda: (cfg, "operator"))
    monkeypatch.setattr(hermes_tools, "GoogleSheetsClient", FakeSheets)
    result = json.loads(hermes_tools.tool_update_store_settings(
        store_key="padaria-centro", status_action="PAUSE", pause_reason="Sem estoque",
        pause_start_iso="2026-12-01T12:00:00+00:00", pause_end_iso="2026-12-01T13:00:00+00:00",
        tenant_key="padaria-a",
    ))
    assert result["ok"] is True, result
    assert result["results"][0]["outcome"] == "CONFIRMED"
    assert FakeSheets.updates == [
        ("Lojas", 2, 7, "PAUSE"), ("Lojas", 2, 8, "Sem estoque"),
        ("Lojas", 2, 9, "2026-12-01T12:00:00+00:00"),
        ("Lojas", 2, 10, "2026-12-01T13:00:00+00:00"),
    ]
    assert _MockPortalHandler.state["store_status"] == "PAUSE"
    assert _MockPortalHandler.state["pause_reason"] == "Sem estoque"


def test_99food_mock_uses_own_channel_and_store_capability(tmp_path: Path, mock_portal: str) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path), default_sync_mode="AUTO_APPLY",
        write_capabilities=frozenset({"catalog_availability"}),
        tenants={"padaria-a": TenantConfig("padaria-a", stores={
            "padaria-centro": {"merchant_id": MERCHANT_1, "channel": "99FOOD",
                               "write_capabilities": ["catalog_availability"]},
        })},
    )
    snapshot = parse_sheet_snapshot(
        stores_rows=[{"store_key": "padaria-centro", "channel": "99FOOD",
                      "merchant_id": MERCHANT_1, "store_name": "Padaria Centro",
                      "execution_mode": "PLAYWRIGHT_ONLY", "portal_url": f"{mock_portal}/portal"}],
        catalog_rows=[{"store_key": "padaria-centro", "item_id": "item-1",
                       "item_name": "Pão de Queijo", "price_brl": "29,90", "available": False}],
        tenant_key="padaria-a", default_sync_mode="AUTO_APPLY",
    )
    result = SyncEngine(cfg).process_snapshot(
        snapshot=snapshot, trigger_source="SHEETS_POLLER", actor_id="poller",
        tenant_key="padaria-a", write_back=False,
    )
    assert result["results"][0]["outcome"] == "CONFIRMED"
    assert _MockPortalHandler.state["available"] is False


def test_external_selectors_require_version_and_homologation(tmp_path: Path) -> None:
    path = tmp_path / "selectors.json"
    path.write_text(json.dumps({"version": 1, "channels": {
        "99FOOD": {"channel": "99FOOD", "validated_real_portal": False,
                   "notes": "captura ainda sem homologação", "merchant_id_selector": "[data-store-id]"},
    }}), encoding="utf-8")
    selectors = get_portal_selectors("99FOOD", str(path))
    assert selectors.validated_real_portal is False
    assert selectors.merchant_id_selector == "[data-store-id]"
    path.write_text(json.dumps({"version": 2, "channels": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="version=1"):
        get_portal_selectors("99FOOD", str(path))


def test_real_portal_doctor_gate_is_checked_without_storage(tmp_path: Path) -> None:
    from ifood.portal_doctor import approve_selectors_file

    selectors_path = tmp_path / "selectors.json"
    selectors_path.write_text(json.dumps({"version": 1, "channels": {"IFOOD": {
        "channel": "IFOOD", "validated_real_portal": False, "notes": "",
        "merchant_id_selector": "[data-merchant-id]", "merchant_id_attr": "data-merchant-id",
        "prep_time_input": "[name=prep]", "prep_time_save_button": "[data-testid=save-prep]",
    }}}, ensure_ascii=False), encoding="utf-8")
    approve_selectors_file(selectors_path, "IFOOD", "PREP_TIME", "operator", {
        "passed": True, "identity_match": True, "dom_signature": "dom-hash",
    })
    cfg = replace(
        _make_playwright_config(tmp_path),
        portal_selectors_file=str(selectors_path),
        allowed_portal_domains=("portal.ifood.com.br",),
        allow_http_for_tests=False,
    )
    executor = PlaywrightStoreExecutor(cfg, storage=None)
    store = SheetStoreConfig(
        store_key="loja", channel=StoreChannel.IFOOD, merchant_id=MERCHANT_1,
        portal_url="https://portal.ifood.com.br/operacao",
    )
    assert executor.storage is None
    assert executor._doctor_approval_error(
        store=store, domain=ChangeDomain.PREP_TIME,
        validated_url=store.portal_url,
    ) is None
    approval_path = tmp_path / "ifood_prep_time_doctor_approval.json"
    approval_path.unlink()
    assert executor._doctor_approval_error(
        store=store, domain=ChangeDomain.PREP_TIME,
        validated_url=store.portal_url,
    ) is not None


def test_anota_ai_mock_uses_own_channel_and_store_capability(tmp_path: Path, mock_portal: str) -> None:
    cfg = replace(
        _make_playwright_config(tmp_path), default_sync_mode="AUTO_APPLY",
        write_capabilities=frozenset({"catalog_availability"}),
        tenants={"padaria-a": TenantConfig("padaria-a", stores={
            "padaria-centro": {"merchant_id": MERCHANT_1, "channel": "ANOTA_AI",
                               "write_capabilities": ["catalog_availability"]},
        })},
    )
    assert validate_portal_url("https://admin.anota.ai/loja", Config(True, frozenset(), "", "https://merchant-api.ifood.com.br", "")) == "https://admin.anota.ai/loja"
    assert validate_portal_url("https://app.anota.ai/loja", Config(True, frozenset(), "", "https://merchant-api.ifood.com.br", "")) == "https://app.anota.ai/loja"
    snapshot = parse_sheet_snapshot(
        stores_rows=[{"store_key": "padaria-centro", "channel": "ANOTA_AI",
                      "merchant_id": MERCHANT_1, "store_name": "Padaria Centro",
                      "execution_mode": "PLAYWRIGHT_ONLY", "portal_url": f"{mock_portal}/portal"}],
        catalog_rows=[{"store_key": "padaria-centro", "item_id": "item-1",
                       "item_name": "Pão de Queijo", "price_brl": "29,90", "available": False}],
        tenant_key="padaria-a", default_sync_mode="AUTO_APPLY",
    )
    result = SyncEngine(cfg).process_snapshot(
        snapshot=snapshot, trigger_source="SHEETS_POLLER", actor_id="poller",
        tenant_key="padaria-a", write_back=False,
    )
    assert result["results"][0]["outcome"] == "CONFIRMED"
    assert _MockPortalHandler.state["available"] is False


def test_browser_profile_isolated_by_tenant_store_and_channel(tmp_path: Path) -> None:
    cfg = replace(_make_playwright_config(tmp_path),
                  playwright_user_data_dir=str(tmp_path / "profiles"))
    executor = PlaywrightStoreExecutor(cfg)
    first = SheetStoreConfig(tenant_key="padaria-a", store_key="store",
                             channel=StoreChannel.IFOOD)
    other_channel = first.model_copy(update={"channel": StoreChannel.FOOD99})
    anota_channel = first.model_copy(update={"channel": StoreChannel.ANOTA_AI})
    other_tenant = first.model_copy(update={"tenant_key": "padaria-b"})
    assert len({
        executor._profile_dir(first),
        executor._profile_dir(other_channel),
        executor._profile_dir(anota_channel),
        executor._profile_dir(other_tenant),
    }) == 4


def test_playwright_write_divergent_marks_uncertain_and_locks_further_attempts(
    tmp_path: Path, mock_portal: str
) -> None:
    """6. escrita divergente: mock que ignora a gravação ⇒ UNCERTAIN, item travado para nova tentativa."""
    cfg = _make_playwright_config(tmp_path)
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)

    snapshot = parse_sheet_snapshot(
        stores_rows=[
            {
                "store_key": "padaria-centro",
                "channel": "IFOOD",
                "merchant_id": MERCHANT_1,
                "store_name": "Padaria Centro",
                "execution_mode": "PLAYWRIGHT_ONLY",
                "portal_url": f"{mock_portal}/portal",
            }
        ],
        catalog_rows=[
            {
                "store_key": "padaria-centro",
                "item_id": "item-1",
                "item_name": "Pão de Queijo",
                "price_brl": "34,90",
                "available": True,
            }
        ],
        tenant_key="padaria-a",
    )
    planned = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="TEST",
        actor_id="sheets",
        tenant_key="padaria-a",
        write_back=False,
    )
    proposal_id = planned["results"][0]["proposal_id"]
    assert proposal_id is not None

    # Configura o mock para ignorar a gravação (simulando portal que não persistiu a alteração)
    _MockPortalHandler.state["ignore_writes"] = True

    confirmed = engine.confirm_proposal(
        proposal_id=proposal_id,
        actor_id="operator",
        tenant_key="padaria-a",
        write_back=False,
    )
    assert confirmed["execution"]["outcome"] == SyncOutcome.UNCERTAIN.value
    assert confirmed["proposal"]["status"] == "UNCERTAIN"
    assert _MockPortalHandler.state["price_brl"] == "29.90"

    # Nova tentativa de sincronização para a mesma loja/domínio fica travada em UNCERTAIN até reconciliação
    repeated = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="POLL",
        actor_id="poller",
        tenant_key="padaria-a",
        write_back=False,
    )
    assert repeated["results"][0]["outcome"] == SyncOutcome.UNCERTAIN.value


def test_playwright_timeout_after_send_is_uncertain_and_blocks_retry(
    tmp_path: Path, mock_portal: str,
) -> None:
    _MockPortalHandler.state["timeout_on_save"] = True
    cfg = _make_playwright_config(tmp_path)
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)
    snapshot = parse_sheet_snapshot(
        stores_rows=[{"store_key": "timeout-store", "merchant_id": MERCHANT_1,
                      "store_name": "Padaria Centro", "execution_mode": "PLAYWRIGHT_ONLY",
                      "portal_url": f"{mock_portal}/portal"}],
        catalog_rows=[],
        tenant_key="padaria-timeout",
    )
    snapshot.stores["timeout-store"].store.prep_time_minutes = 35
    planned = engine.process_snapshot(snapshot=snapshot, trigger_source="TEST",
                                      actor_id="operator", tenant_key="padaria-timeout",
                                      write_back=False)
    proposal_id = planned["results"][0]["proposal_id"]
    confirmed = engine.confirm_proposal(proposal_id=proposal_id, actor_id="operator",
                                        tenant_key="padaria-timeout", write_back=False)
    assert confirmed["execution"]["outcome"] == SyncOutcome.UNCERTAIN.value
    assert _MockPortalHandler.state["prep_time_minutes"] == "35"
    assert storage.get_proposal(proposal_id, tenant_key="padaria-timeout")["status"] == "UNCERTAIN"
    repeated = engine.process_snapshot(snapshot=snapshot, trigger_source="TEST",
                                       actor_id="operator", tenant_key="padaria-timeout",
                                       write_back=False)
    assert repeated["results"][0]["outcome"] == SyncOutcome.UNCERTAIN.value
    assert repeated["results"][0]["proposal_id"] == proposal_id


def test_playwright_dry_run_fills_without_saving(tmp_path: Path, mock_portal: str) -> None:
    cfg = replace(_make_playwright_config(tmp_path), playwright_dry_run_required=True)
    storage = SyncStorage(cfg.db_path)
    store = SheetStoreConfig(store_key="dry", merchant_id=MERCHANT_1,
                             portal_url=f"{mock_portal}/portal")
    from ifood.write_policy import approved_execution
    with approved_execution(execution_id="dry-run", merchant_id=MERCHANT_1,
                            channel="IFOOD", domain=ChangeDomain.PREP_TIME,
                            payload={"prep_time_minutes": 35}, actor_id="operator"):
        result = PlaywrightStoreExecutor(cfg, storage=storage).execute_domain_update(
            store=store, domain=ChangeDomain.PREP_TIME,
            proposed_payload={"prep_time_minutes": 35},
        )
    assert result["outcome"] == "DRY_RUN_PENDING_APPROVAL", result
    assert _MockPortalHandler.state["prep_time_minutes"] == "20"
    assert Path(result["observed"]["screenshot"]).exists()


def test_playwright_catalog_ambiguous_selector_blocks(tmp_path: Path, mock_portal: str) -> None:
    _MockPortalHandler.state["duplicate_price_field"] = True
    cfg = _make_playwright_config(tmp_path)
    store = SheetStoreConfig(store_key="ambiguous", merchant_id=MERCHANT_1,
                             portal_url=f"{mock_portal}/portal")
    result = PlaywrightStoreExecutor(cfg).read_domain_state(
        store=store, domain=ChangeDomain.CATALOG,
        desired_payload=[{"item_id": "item-1", "price_cents": 3490, "available": True}],
    )
    assert result["observed"] is False
    assert "ambíguo" in result["reason"] or "ausente" in result["reason"]


def test_playwright_read_kill_switch_blocks_navigation(tmp_path: Path):
    cfg = replace(_make_playwright_config(tmp_path),
                  playwright_kill_switch_domains=frozenset({"CATALOG"}))
    store = SheetStoreConfig(store_key="kill-read", merchant_id=MERCHANT_1,
                             portal_url="http://127.0.0.1:5089/portal")
    result = PlaywrightStoreExecutor(cfg).read_domain_state(
        store=store, domain=ChangeDomain.CATALOG, desired_payload=[])
    assert result["outcome"] == SyncOutcome.BLOCKED_GUARDRAIL.value


def test_opening_hours_dry_run_supported(tmp_path: Path):
    cfg = replace(_make_playwright_config(tmp_path), playwright_dry_run_required=True)

    class Locator:
        def __init__(self):
            self.value = ""

        def fill(self, value):
            self.value = value

    class Page:
        def __init__(self):
            self.loc = Locator()

        def locator(self, _selector):
            return self.loc

    page = Page()
    executor = PlaywrightStoreExecutor(cfg)
    prepared = executor._dry_run_fill(
        page=page, domain=ChangeDomain.OPENING_HOURS, current_observed=[],
        proposed_payload=[{"dayOfWeek": "MONDAY", "start": "09:00:00", "duration": 540}],
        selectors=get_portal_selectors("IFOOD", mock_portal=True),
    )
    assert prepared == ["opening_hours"]
    assert "MONDAY" in page.loc.value


def test_playwright_kill_switch_blocks_before_navigation(tmp_path: Path) -> None:
    cfg = replace(_make_playwright_config(tmp_path),
                 playwright_kill_switch_channels=frozenset({"IFOOD"}))
    store = SheetStoreConfig(store_key="kill", merchant_id=MERCHANT_1,
                             portal_url="https://portal.ifood.com.br")
    result = PlaywrightStoreExecutor(cfg).execute_domain_update(
        store=store, domain=ChangeDomain.PREP_TIME,
        proposed_payload={"prep_time_minutes": 30},
    )
    assert result["outcome"] == SyncOutcome.BLOCKED_GUARDRAIL.value


def test_playwright_rate_limit_blocks_second_attempt(tmp_path: Path, mock_portal: str) -> None:
    cfg = replace(_make_playwright_config(tmp_path), max_auto_writes_per_minute=1)
    storage = SyncStorage(cfg.db_path)
    store = SheetStoreConfig(store_key="rate", merchant_id=MERCHANT_1,
                             portal_url=f"{mock_portal}/portal")
    storage.claim_auto_write_budget("default", "rate", 1, 1)
    result = PlaywrightStoreExecutor(cfg, storage=storage).execute_domain_update(
        store=store, domain=ChangeDomain.PREP_TIME,
        proposed_payload={"prep_time_minutes": 30},
    )
    assert result["outcome"] == SyncOutcome.BLOCKED_GUARDRAIL.value
    assert _MockPortalHandler.state["prep_time_minutes"] == "20"


def test_single_bakery_playwright_overview_exposes_sessions(
    tmp_path: Path, mock_portal: str
) -> None:
    """A single-bakery installation still exposes channel session state."""
    cfg = _make_playwright_config(tmp_path, tenants={
        "padaria-a": TenantConfig(tenant_key="padaria-a", sheet_id="sheet-a"),
    })
    storage = SyncStorage(cfg.db_path)
    engine = SyncEngine(cfg, storage=storage)

    snapshot = parse_sheet_snapshot(
        stores_rows=[
            {
                "store_key": "padaria-centro",
                "channel": "IFOOD",
                "merchant_id": MERCHANT_1,
                "store_name": "Padaria Centro",
                "execution_mode": "PLAYWRIGHT_ONLY",
                "portal_url": f"{mock_portal}/portal",
            }
        ],
        catalog_rows=[
            {
                "store_key": "padaria-centro",
                "item_id": "item-1",
                "item_name": "Pão de Queijo",
                "price_brl": "34,90",
                "available": True,
            }
        ],
        tenant_key="padaria-a",
    )
    planned = engine.process_snapshot(
        snapshot=snapshot,
        trigger_source="TEST",
        actor_id="sheets",
        tenant_key="padaria-a",
        write_back=False,
    )
    proposal_id = planned["results"][0]["proposal_id"]
    assert proposal_id is not None

    overview = asyncio.run(plugin_api.sync_overview(tenant_key="padaria-a", cfg=cfg))
    assert overview["portal_sessions"]["padaria-a"]["IFOOD"]["state"] == "OK"
    assert overview["portal_sessions"]["padaria-a"]["99FOOD"]["state"] == "NÃO CONFIGURADO"
