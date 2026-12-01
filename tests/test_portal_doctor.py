import json

import pytest

from ifood.portal_doctor import validate_selectors, validate_selectors_file
from ifood.portal_selectors import PortalChannelSelectors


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
    with pytest.raises(ValueError, match="relatório de doctor"):
        validate_selectors_file(path)


def test_approval_file_requires_live_doctor_evidence(tmp_path):
    from ifood.portal_doctor import approve_selectors_file

    path = tmp_path / "selectors.json"
    path.write_text(json.dumps({"version": 1, "channels": {"IFOOD": {
        "channel": "IFOOD", "validated_real_portal": False, "notes": "",
        "merchant_id_selector": "[data-id]", "merchant_id_attr": "data-id",
        "prep_time_input": "[name=prep]", "prep_time_save_button": "[data-testid=save]",
    }}}), encoding="utf-8")
    with pytest.raises(ValueError, match="hash do DOM"):
        approve_selectors_file(path, "IFOOD", "PREP_TIME", "operator", {"passed": True})
