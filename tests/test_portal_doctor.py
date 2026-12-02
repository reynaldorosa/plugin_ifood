import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ifood.evidence import save_redacted_screenshot
from ifood.portal_doctor import (
    _selector_config_digest,
    approve_selectors_file,
    discover_candidates,
    inspect_page,
    structural_signature,
    validate_selector_consistency,
    validate_selectors,
    validate_selectors_file,
)
from ifood.portal_selectors import PortalChannelSelectors, get_portal_selectors


def test_doctor_requires_identity_and_domain_fields():
    selectors = PortalChannelSelectors(channel="IFOOD", validated_real_portal=False, notes="")
    errors = validate_selectors(selectors, "PREP_TIME")
    assert "merchant_id_selector: ausente" in errors
    assert "prep_time_save_button: ausente" in errors


def test_doctor_rejects_weak_catalog_template():
    selectors = PortalChannelSelectors(
        channel="IFOOD", validated_real_portal=False, notes="",
        merchant_id_selector="[data-id]", merchant_id_attr="data-id",
        catalog_item_row_template=".item:nth-child(2)",
        catalog_price_input="[name=price]", catalog_available_input="[name=available]",
        catalog_item_save_button="[data-testid=save]",
    )
    errors = validate_selectors(selectors, "CATALOG")
    assert any("{item_id}" in error for error in errors)
    assert any("frágil" in error for error in errors)


def test_validated_channel_requires_current_doctor_approval(tmp_path):
    path = tmp_path / "selectors.json"
    path.write_text(json.dumps({"version": 1, "channels": {"IFOOD": {
        "channel": "IFOOD", "validated_real_portal": True, "notes": "ok",
        "merchant_id_selector": "[data-id]", "merchant_id_attr": "data-id",
        "prep_time_input": "[name=prep]", "prep_time_save_button": "[data-testid=save]",
    }}}), encoding="utf-8")
    with pytest.raises(ValueError, match="validated_domains"):
        validate_selectors_file(path)


def test_approval_file_requires_live_doctor_evidence(tmp_path):
    from ifood.portal_doctor import approve_selectors_file

    path = tmp_path / "selectors.json"
    path.write_text(json.dumps({"version": 1, "channels": {"IFOOD": {
        "channel": "IFOOD", "validated_real_portal": False, "notes": "",
        "merchant_id_selector": "[data-id]", "merchant_id_attr": "data-id",
        "prep_time_input": "[name=prep]", "prep_time_save_button": "[data-testid=save]",
    }}}), encoding="utf-8")
    with pytest.raises(ValueError, match="assinatura estrutural"):
        approve_selectors_file(path, "IFOOD", "PREP_TIME", "operator", {"passed": True})


def test_cross_domain_selector_consistency_rejects_save_without_field():
    selectors = PortalChannelSelectors(channel="IFOOD", validated_real_portal=False, notes="",
                                       prep_time_save_button="[data-testid=save]")
    assert "prep_time_save_button configurado sem prep_time_input" in validate_selector_consistency(selectors)


def test_structural_signature_ignores_text_and_value_changes():
    from playwright.sync_api import sync_playwright

    selectors = PortalChannelSelectors(channel="IFOOD", validated_real_portal=False, notes="",
                                       merchant_id_selector="[data-id]", prep_time_input="[name=prep]",
                                       prep_time_save_button="[data-testid=save]", merchant_id_attr="data-id")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.set_content('<div data-id="m1"></div><input name="prep" value="20"><button data-testid="save">Save</button>')
        before = structural_signature(page, selectors, "PREP_TIME")
        page.set_content('<div data-id="m1"></div><input name="prep" value="35"><button data-testid="save">Save</button><span>new order</span>')
        assert structural_signature(page, selectors, "PREP_TIME") == before
        page.set_content('<div data-id="m1"></div><input name="prep" value="35">')
        assert structural_signature(page, selectors, "PREP_TIME") != before
        browser.close()


def test_doctor_discover_works_without_any_configured_selectors():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.set_content('<input data-testid="prep" name="prep"><button role="button" aria-label="Salvar">OK</button>')
        candidates = discover_candidates(page)
        assert any(candidate["testid"] == "prep" for candidate in candidates)
        assert any(candidate["aria_label"] == "Salvar" and candidate["role"] == "button" for candidate in candidates)
        browser.close()


def test_redacted_screenshot_masks_form_values(tmp_path):
    from playwright.sync_api import sync_playwright

    target = tmp_path / "doctor.png"
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.set_content('<input value="secret-token"><div data-sensitive>private</div><p>menu</p>')
        assert save_redacted_screenshot(page, target) == str(target)
        assert target.is_file()
        browser.close()


def test_doctor_inspects_mock_http_portal_read_only():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = (
                b'<div data-merchant-id="merchant-1"></div>'
                b'<input data-testid="prep" name="prep" value="25">'
                b'<button aria-label="Salvar" role="button">Salvar</button>'
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    selectors = PortalChannelSelectors(
        channel="IFOOD", validated_real_portal=False, notes="mock",
        merchant_id_selector="[data-merchant-id]", merchant_id_attr="data-merchant-id",
        prep_time_input="[name=prep]", prep_time_save_button="[aria-label=Salvar]",
    )
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/portal")
            report = inspect_page(page, selectors, "PREP_TIME")
            assert all(check["status"] == "OK" for check in report["checks"].values())
            assert any(candidate["testid"] == "prep" for candidate in discover_candidates(page))
            assert page.locator("[name=prep]").input_value() == "25"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_doctor_approvals_remain_independent_per_domain(tmp_path):
    path = tmp_path / "selectors.json"
    selectors = {
        "channel": "IFOOD", "validated_real_portal": False, "notes": "",
        "merchant_id_selector": "[data-id]", "merchant_id_attr": "data-id",
        "prep_time_input": "[name=prep]", "prep_time_save_button": "[data-testid=save-prep]",
        "store_status_input": "[name=status]", "store_status_save_button": "[data-testid=save-status]",
    }
    path.write_text(json.dumps({"version": 1, "channels": {"IFOOD": selectors}}), encoding="utf-8")
    report = {"passed": True, "identity_match": True, "dom_signature": "dom-signature"}
    approve_selectors_file(path, "IFOOD", "PREP_TIME", "operator", report)
    first_digest = _selector_config_digest(path, "IFOOD")
    approve_selectors_file(path, "IFOOD", "STORE_STATUS", "operator", report)
    assert _selector_config_digest(path, "IFOOD") == first_digest
    assert (tmp_path / "ifood_prep_time_doctor_approval.json").is_file()
    assert (tmp_path / "ifood_store_status_doctor_approval.json").is_file()
    validated = validate_selectors_file(path)["IFOOD"]
    assert validated.validated_real_portal is True
    assert get_portal_selectors("IFOOD", str(path)).prep_time_input == "[name=prep]"


def test_structural_signature_normalizes_catalog_item_id():
    class _Locator:
        def __init__(self, payload):
            self._payload = payload

        def evaluate_all(self, _script):
            return [dict(item) for item in self._payload]

    class _Page:
        def __init__(self, item_id: str):
            self._item_id = item_id

        def locator(self, selector: str):
            if self._item_id in selector:
                return _Locator([{"tag": "DIV", "type": None, "role": "row",
                                  "name": f"row-{self._item_id}", "testid": f"item-{self._item_id}",
                                  "aria": f"Produto {self._item_id}"}])
            return _Locator([{"tag": "INPUT", "type": "text", "role": None, "name": "price", "testid": None, "aria": None}])

    selectors = PortalChannelSelectors(
        channel="IFOOD", validated_real_portal=False, notes="",
        merchant_id_selector="[data-id]", merchant_id_attr="data-id",
        catalog_item_row_template='[data-testid="item-{item_id}"]',
        catalog_price_input='[name="price"]',
        catalog_available_input='[name="available"]',
        catalog_item_save_button='[data-testid="save"]',
    )
    sig_a = structural_signature(_Page("sku-101"), selectors, "CATALOG", item_id="sku-101")
    sig_b = structural_signature(_Page("sku-202"), selectors, "CATALOG", item_id="sku-202")
    assert sig_a == sig_b
