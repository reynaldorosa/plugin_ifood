"""Diagnóstico somente leitura dos seletores de um portal autenticado."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path

from ifood.playwright_executor import detect_portal_gate, validate_cdp_url
from ifood.portal_selectors import PortalChannelSelectors, get_portal_selectors

DOMAIN_FIELDS = {
    "PREP_TIME": ("prep_time_input", "prep_time_save_button"),
    "STORE_STATUS": ("store_status_input", "store_status_save_button"),
    "OPENING_HOURS": ("opening_hours_input", "opening_hours_save_button"),
    "CATALOG": ("catalog_item_row_template", "catalog_price_input", "catalog_available_input", "catalog_item_save_button"),
}


def validate_selectors(selectors: PortalChannelSelectors, domain: str) -> list[str]:
    """Valida campos necessários para o domínio sem alegar homologação do portal."""
    if domain not in DOMAIN_FIELDS:
        raise ValueError(f"Domínio inválido: {domain}")
    required = ("merchant_id_selector", "merchant_id_attr", *DOMAIN_FIELDS[domain])
    errors = [f"{name}: ausente" for name in required if not getattr(selectors, name).strip()]
    if domain == "CATALOG" and "{item_id}" not in selectors.catalog_item_row_template:
        errors.append("catalog_item_row_template: exige {item_id}")
    if domain == "CATALOG" and not (selectors.catalog_price_input or selectors.catalog_available_input):
        errors.append("CATALOG: requer seletor de preço ou disponibilidade")
    for field in fields(selectors):
        value = getattr(selectors, field.name)
        if isinstance(value, str) and ("nth-child" in value or ":nth(" in value):
            errors.append(f"{field.name}: seletor posicional frágil")
    return errors


def validate_selectors_file(path: str | Path) -> dict[str, PortalChannelSelectors]:
    """Carrega estritamente o mapa e impede declarar homologação sem doctor assinado."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("channels"), dict):
        raise ValueError("Arquivo deve conter version=1 e objeto channels.")
    mapped = {}
    for channel, entry in raw["channels"].items():
        if channel not in {"IFOOD", "99FOOD", "ANOTA_AI"} or not isinstance(entry, dict):
            raise ValueError(f"Canal inválido: {channel}")
        allowed = {f.name for f in fields(PortalChannelSelectors)}
        if set(entry) - allowed or entry.get("channel") != channel:
            raise ValueError(f"Campos/canal inválidos para {channel}.")
        if type(entry.get("validated_real_portal")) is not bool or not isinstance(entry.get("notes", ""), str):
            raise ValueError(f"Metadados inválidos para {channel}.")
        selector_values = {k: v for k, v in entry.items() if k not in {"validated_real_portal", "channel", "notes"}}
        if any(not isinstance(v, str) for v in selector_values.values()):
            raise ValueError(f"Seletores de {channel} devem ser textos.")
        selector = PortalChannelSelectors(**entry)
        if selector.validated_real_portal:
            proof = Path(path).parent / f"{channel.lower()}_doctor_approval.json"
            try:
                approved = json.loads(proof.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"{channel}: homologação requer relatório de doctor e aprovação do operador.") from exc
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            if (approved.get("passed") is not True or approved.get("selectors_sha256") != digest
                    or not approved.get("approved_by") or not approved.get("dom_sha256")
                    or approved.get("identity_match") is not True
                    or approved.get("channel") != channel or not approved.get("domain")):
                raise ValueError(f"{channel}: evidência de doctor/aprovação ausente ou desatualizada.")
        mapped[channel] = selector
    return mapped


def approve_selectors_file(path: str | Path, channel: str, domain: str, approved_by: str,
                           report: dict) -> None:
    """Libera apenas o canal/domínio que passou doctor; altera mapa e cria prova vinculada."""
    if not report.get("passed") or not report.get("dom_sha256") or report.get("identity_match") is not True:
        raise ValueError("É necessário relatório do doctor aprovado, com hash do DOM e identidade confirmada.")
    target = Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    raw["channels"][channel]["validated_real_portal"] = True
    raw["channels"][channel]["notes"] = f"Homologado para {domain}; aprovação registrada pelo doctor."
    target.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    approval = {**report, "passed": True, "channel": channel, "domain": domain,
                "approved_by": approved_by, "approved_at": datetime.now(UTC).isoformat(),
                "selectors_sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
    target.parent.joinpath(f"{channel.lower()}_doctor_approval.json").write_text(
        json.dumps(approval, ensure_ascii=False, indent=2), encoding="utf-8")


def inspect_page(page, selectors: PortalChannelSelectors, domain: str, item_id: str = "") -> dict:
    """Conta elementos e descobre candidatos sem ler valores de formulários."""
    checks = {}
    for name in ("merchant_id_selector", *DOMAIN_FIELDS[domain]):
        selector = getattr(selectors, name)
        if name == "catalog_item_row_template":
            selector = selector.replace("{item_id}", item_id) if item_id else ""
        try:
            count = page.locator(selector).count() if selector else 0
            checks[name] = {"status": "OK" if count == 1 else "ausente" if count == 0 else "ambíguo", "count": count}
        except Exception as exc:
            checks[name] = {"status": "inválido", "error": type(exc).__name__}
    candidates = page.locator("[data-testid], [aria-label], [name]").evaluate_all("""els => els.slice(0, 100).map(el => ({tag: el.tagName.toLowerCase(), testid: el.getAttribute('data-testid'), aria_label: el.getAttribute('aria-label'), name: el.getAttribute('name')}))""")
    return {"checks": checks, "candidates": candidates}


def main() -> int:
    parser = argparse.ArgumentParser(description="Doctor de portal somente leitura via CDP local")
    parser.add_argument("--channel", required=True, choices=("IFOOD", "99FOOD", "ANOTA_AI"))
    parser.add_argument("--domain", required=True, choices=tuple(DOMAIN_FIELDS))
    parser.add_argument("--selectors-file", required=True)
    parser.add_argument("--cdp-url", required=True)
    parser.add_argument("--portal-url", required=True)
    parser.add_argument("--item-id", default="")
    parser.add_argument("--merchant-id", required=True)
    parser.add_argument("--operator", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--approve-by", default="", help="Responsável que aprovou a homologação após rever o relatório")
    parser.add_argument("--approve-file", action="store_true", help="Marca no mapa o canal/domínio atual após doctor aprovado")
    args = parser.parse_args()
    cdp = validate_cdp_url(args.cdp_url)
    selectors = get_portal_selectors(args.channel, args.selectors_file)
    errors = validate_selectors(selectors, args.domain)
    if errors:
        parser.error("; ".join(errors))
    from ifood.config import Config
    from ifood.playwright_executor import validate_portal_url
    url = validate_portal_url(args.portal_url, Config.from_env())
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(cdp)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        try:
            response = page.goto(url, wait_until="domcontentloaded")
            gate, reason = detect_portal_gate(url=page.url, title=page.title(), html=page.content(), http_status=response.status if response else None)
            if gate:
                report = {"passed": False, "gate": gate.value, "reason": reason}
            else:
                report = inspect_page(page, selectors, args.domain, args.item_id)
                report["passed"] = all(v["status"] == "OK" for v in report["checks"].values())
                if report["checks"]["merchant_id_selector"]["status"] == "OK":
                    observed_id = page.locator(selectors.merchant_id_selector).get_attribute(selectors.merchant_id_attr)
                    report["identity_match"] = observed_id == args.merchant_id
                    report["passed"] = report["passed"] and report["identity_match"]
                report["dom_sha256"] = hashlib.sha256(page.content().encode()).hexdigest()
        finally:
            page.close()
            browser.close()
    report.update({"channel": args.channel, "domain": args.domain, "operator": args.operator, "checked_at": datetime.now(UTC).isoformat(), "selectors_sha256": hashlib.sha256(Path(args.selectors_file).read_bytes()).hexdigest()})
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.approve_file:
        if not report["passed"]:
            parser.error("Não é possível aprovar: o doctor não passou.")
        if not args.approve_by.strip():
            parser.error("--approve-file exige --approve-by após revisão do responsável.")
        approve_selectors_file(args.selectors_file, args.channel, args.domain, args.approve_by, report)
    print(json.dumps({"passed": report["passed"], "output": args.output}, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
