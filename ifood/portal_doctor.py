"""Diagnóstico somente leitura dos seletores de um portal autenticado."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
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


def _selector_fields(selectors: PortalChannelSelectors, domain: str) -> tuple[str, ...]:
    names = list(DOMAIN_FIELDS[domain])
    if domain == "CATALOG":
        names.extend(
            field for field in (
                "catalog_item_name", "catalog_item_description", "catalog_original_price_input",
            ) if getattr(selectors, field)
        )
        names.extend(
            field for field in (
                "catalog_create_button", "catalog_create_item_id_input",
                "catalog_create_category_input", "catalog_create_name_input",
                "catalog_create_description_input", "catalog_create_price_input",
                "catalog_create_available_input", "catalog_create_save_button",
                "catalog_item_delete_button", "catalog_delete_confirm_button",
            ) if getattr(selectors, field)
        )
    return tuple(names)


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
        if set(entry) - (allowed | {"validated_domains"}) or entry.get("channel") != channel:
            raise ValueError(f"Campos/canal inválidos para {channel}.")
        if type(entry.get("validated_real_portal")) is not bool or not isinstance(entry.get("notes", ""), str):
            raise ValueError(f"Metadados inválidos para {channel}.")
        selector_values = {k: v for k, v in entry.items()
                           if k not in {"validated_real_portal", "validated_domains", "channel", "notes"}}
        if any(not isinstance(v, str) for v in selector_values.values()):
            raise ValueError(f"Seletores de {channel} devem ser textos.")
        selector = PortalChannelSelectors(**{
            key: value for key, value in entry.items() if key != "validated_domains"
        })
        if selector.validated_real_portal:
            approved_domains = entry.get("validated_domains", [])
            if not isinstance(approved_domains, list) or not approved_domains:
                raise ValueError(f"{channel}: validated_domains deve listar domínios homologados.")
            for approved_domain in approved_domains:
                proof = Path(path).parent / f"{channel.lower()}_{approved_domain.lower()}_doctor_approval.json"
                try:
                    approved = json.loads(proof.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise ValueError(f"{channel}/{approved_domain}: aprovação do doctor ausente.") from exc
                digest = _selector_config_digest(path, channel)
                if (approved.get("passed") is not True or approved.get("selectors_sha256") != digest
                        or not approved.get("approved_by") or not approved.get("dom_signature")
                        or approved.get("identity_match") is not True or approved.get("channel") != channel
                        or approved.get("domain") != approved_domain):
                    raise ValueError(f"{channel}/{approved_domain}: evidência de doctor desatualizada.")
        mapped[channel] = selector
        cross_errors = validate_selector_consistency(selector)
        if cross_errors:
            raise ValueError(f"{channel}: " + "; ".join(cross_errors))
    return mapped


def validate_selector_consistency(selectors: PortalChannelSelectors) -> list[str]:
    errors = []
    pairs = (("prep_time_save_button", "prep_time_input"),
             ("store_status_save_button", "store_status_input"),
             ("opening_hours_save_button", "opening_hours_input"),
             ("catalog_item_save_button", "catalog_item_row_template"))
    pairs += (("catalog_create_save_button", "catalog_create_button"),
              ("catalog_item_delete_button", "catalog_item_row_template"),
              ("catalog_delete_confirm_button", "catalog_item_delete_button"))
    for button, field in pairs:
        if getattr(selectors, button) and not getattr(selectors, field):
            errors.append(f"{button} configurado sem {field}")
    if selectors.catalog_available_input and not selectors.catalog_item_row_template:
        errors.append("catalog_available_input configurado sem catalog_item_row_template")
    return errors


def _selector_config_digest(path: str | Path, channel: str) -> str:
    """Hash only channel selectors, excluding per-domain approval metadata."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entry = dict(raw["channels"][channel])
    for key in ("validated_real_portal", "validated_domains", "notes"):
        entry.pop(key, None)
    encoded = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def approve_selectors_file(path: str | Path, channel: str, domain: str, approved_by: str,
                           report: dict) -> None:
    """Libera apenas o canal/domínio que passou doctor; altera mapa e cria prova vinculada."""
    if not report.get("passed") or not report.get("dom_signature") or report.get("identity_match") is not True:
        raise ValueError("É necessário relatório do doctor aprovado, com assinatura estrutural e identidade confirmada.")
    target = Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    entry = raw["channels"][channel]
    entry["validated_real_portal"] = True
    domains = set(entry.get("validated_domains", []))
    domains.add(domain)
    entry["validated_domains"] = sorted(domains)
    raw["channels"][channel]["notes"] = f"Homologado para {domain}; aprovação registrada pelo doctor."
    target.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    approval = {**report, "passed": True, "channel": channel, "domain": domain,
                "approved_by": approved_by, "approved_at": datetime.now(UTC).isoformat(),
                "selectors_sha256": _selector_config_digest(target, channel)}
    target.parent.joinpath(f"{channel.lower()}_{domain.lower()}_doctor_approval.json").write_text(
        json.dumps(approval, ensure_ascii=False, indent=2), encoding="utf-8")


def structural_signature(page, selectors: PortalChannelSelectors, domain: str, item_id: str = "") -> str:
    """Hash estável de tag, tipo e atributos dos controles mapeados; ignora HTML variável."""
    names = ["merchant_id_selector", *_selector_fields(selectors, domain)]
    if domain == "STORE_STATUS" and selectors.pause_reason_input:
        names.append("pause_reason_input")
    structure = []
    for name in names:
        selector = getattr(selectors, name)
        if name == "catalog_item_row_template":
            selector = selector.replace("{item_id}", item_id)
        if not selector:
            structure.append({"name": name, "count": 0})
            continue
        matches = page.locator(selector).evaluate_all(
            "els => els.map(el => ({tag: el.tagName, type: el.getAttribute('type'), role: el.getAttribute('role'), name: el.getAttribute('name'), testid: el.getAttribute('data-testid'), aria: el.getAttribute('aria-label')}))"
        )
        if item_id:
            for item in matches:
                for attr in ("name", "testid", "aria"):
                    if isinstance(item.get(attr), str):
                        item[attr] = item[attr].replace(item_id, "{item_id}")
        structure.append({"name": name, "matches": matches})
    return hashlib.sha256(json.dumps(structure, sort_keys=True).encode()).hexdigest()


def inspect_page(page, selectors: PortalChannelSelectors, domain: str, item_id: str = "") -> dict:
    """Conta elementos e descobre candidatos sem ler valores de formulários."""
    checks = {}
    check_names = ["merchant_id_selector", *_selector_fields(selectors, domain)]
    if domain == "STORE_STATUS":
        check_names.append("pause_reason_input")
    for name in check_names:
        selector = getattr(selectors, name)
        if name == "catalog_item_row_template":
            selector = selector.replace("{item_id}", item_id) if item_id else ""
        try:
            count = page.locator(selector).count() if selector else 0
            checks[name] = {"status": "OK" if count == 1 else "ausente" if count == 0 else "ambíguo", "count": count}
        except Exception as exc:
            checks[name] = {"status": "inválido", "error": type(exc).__name__}
    candidates = page.locator("[data-testid], [aria-label], [name], [role]").evaluate_all("""els => els.slice(0, 200).map(el => ({tag: el.tagName.toLowerCase(), testid: el.getAttribute('data-testid'), aria_label: el.getAttribute('aria-label'), name: el.getAttribute('name'), role: el.getAttribute('role'), type: el.getAttribute('type'), classes: el.className && typeof el.className === 'string' ? el.className : ''}))""")
    for candidate in candidates:
        classes = candidate.pop("classes", "")
        candidate["fragile_class_hint"] = bool(re.search(r"[A-Za-z0-9_-]{6,}__[A-Za-z0-9_-]{4,}|css-[a-z0-9]{5,}", classes))
    return {"checks": checks, "candidates": candidates}


def discover_candidates(page) -> list[dict[str, object]]:
    """List stable DOM attributes for a new portal without a selector map."""
    candidates = page.locator("[data-testid], [aria-label], [name], [role]").evaluate_all(
        "els => els.slice(0, 200).map(el => ({tag: el.tagName.toLowerCase(), classes: typeof el.className === 'string' ? el.className : '', "
        "testid: el.getAttribute('data-testid'), aria_label: el.getAttribute('aria-label'), "
        "name: el.getAttribute('name'), role: el.getAttribute('role'), type: el.getAttribute('type')}))"
    )
    for candidate in candidates:
        classes = candidate.pop("classes", "")
        candidate["fragile_class_hint"] = bool(
            re.search(r"[A-Za-z0-9_-]{6,}__[A-Za-z0-9_-]{4,}|css-[a-z0-9]{5,}", classes)
        )
    return candidates


def main() -> int:
    parser = argparse.ArgumentParser(description="Doctor de portal somente leitura via CDP local")
    parser.add_argument("--channel", required=True, choices=("IFOOD", "99FOOD", "ANOTA_AI"))
    parser.add_argument("--domain", required=True, choices=tuple(DOMAIN_FIELDS))
    parser.add_argument("--discover", action="store_true", help="Inspeciona candidatos sem exigir seletores mapeados")
    parser.add_argument("--selectors-file", default="")
    parser.add_argument(
        "--cdp-url",
        default=(
            os.getenv("IFOOD_LOJA_PLAYWRIGHT_CDP_URL", "").strip()
            or os.getenv("BROWSER_CDP_URL", "").strip()
        ),
        help="CDP local; padrão: IFOOD_LOJA_PLAYWRIGHT_CDP_URL ou BROWSER_CDP_URL",
    )
    parser.add_argument("--portal-url", required=True)
    parser.add_argument("--item-id", default="")
    parser.add_argument("--merchant-id", required=True)
    parser.add_argument("--operator", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--screenshot", default="", help="Arquivo PNG da página, com campos editáveis mascarados; padrão: ao lado do relatório")
    parser.add_argument("--approve-by", default="", help="Responsável que aprovou a homologação após rever o relatório")
    parser.add_argument("--approve-file", action="store_true", help="Marca no mapa o canal/domínio atual após doctor aprovado")
    args = parser.parse_args()
    if not args.cdp_url:
        parser.error("informe --cdp-url ou configure BROWSER_CDP_URL no Hermes")
    cdp = validate_cdp_url(args.cdp_url)
    if args.discover:
        selectors = PortalChannelSelectors(
            channel=args.channel, validated_real_portal=False,
            notes="Descoberta somente leitura; seletores ainda não informados.",
        )
    else:
        if not args.selectors_file:
            parser.error("--selectors-file é obrigatório fora de --discover.")
        selectors = get_portal_selectors(args.channel, args.selectors_file)
    errors = [] if args.discover else validate_selectors(selectors, args.domain)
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
                if args.discover:
                    report = {"checks": {}, "candidates": discover_candidates(page), "discover_only": True}
                    report["passed"] = False
                else:
                    report = inspect_page(page, selectors, args.domain, args.item_id)
                    report["passed"] = all(v["status"] == "OK" for v in report["checks"].values())
                    if report["checks"].get("merchant_id_selector", {}).get("status") == "OK":
                        observed_id = page.locator(selectors.merchant_id_selector).get_attribute(selectors.merchant_id_attr)
                        report["identity_match"] = observed_id == args.merchant_id
                        report["passed"] = report["passed"] and report["identity_match"]
                    report["dom_signature"] = structural_signature(page, selectors, args.domain, args.item_id)
        finally:
            screenshot_path = args.screenshot or str(Path(args.output).with_suffix(".png"))
            from ifood.evidence import save_redacted_screenshot
            if page is not None:
                report["screenshot"] = save_redacted_screenshot(page, screenshot_path)
            page.close()
            browser.close()
    selectors_file_digest = None
    if args.selectors_file and Path(args.selectors_file).is_file():
        selectors_file_digest = hashlib.sha256(Path(args.selectors_file).read_bytes()).hexdigest()
    report.update({"channel": args.channel, "domain": args.domain, "operator": args.operator, "checked_at": datetime.now(UTC).isoformat(), "selectors_sha256": selectors_file_digest})
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.approve_file:
        if not report["passed"]:
            parser.error("Não é possível aprovar: o doctor não passou.")
        if not args.approve_by.strip():
            parser.error("--approve-file exige --approve-by após revisão do responsável.")
        approve_selectors_file(args.selectors_file, args.channel, args.domain, args.approve_by, report)
    print(json.dumps({"passed": report["passed"], "output": args.output}, ensure_ascii=False))
    return 0 if args.discover or report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
