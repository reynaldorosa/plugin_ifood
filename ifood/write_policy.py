"""Runtime guard for write adapters; only SyncEngine may open a scoped permit."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from ifood.models import ChangeDomain, StoreChannel, canonical_digest

_active_permit: ContextVar[dict[str, Any] | None] = ContextVar("ifood_write_permit", default=None)


@contextmanager
def approved_execution(
    *, execution_id: str, merchant_id: str, channel: str,
    domain: ChangeDomain, payload: Any, actor_id: str,
    budget_reserved: bool = False,
) -> Iterator[None]:
    if not execution_id or not actor_id or channel not in {
        StoreChannel.IFOOD.value,
        StoreChannel.FOOD99.value,
        StoreChannel.ANOTA_AI.value,
    }:
        raise PermissionError("Contexto de aprovação incompleto para escrita.")
    token = _active_permit.set({
        "execution_id": execution_id,
        "merchant_id": merchant_id,
        "channel": channel,
        "domain": domain.value,
        "payload_hash": canonical_digest(payload),
        "payload": payload,
        "actor_id": actor_id,
        "budget_reserved": budget_reserved,
    })
    try:
        yield
    finally:
        _active_permit.reset(token)


def require_approved_write(
    *, capability: str, merchant_id: str, payload: Any = None
) -> None:
    permit = _active_permit.get()
    if permit is None or permit["merchant_id"] != merchant_id:
        raise PermissionError("Escrita bloqueada fora de execução aprovada e vinculada ao merchant.")
    domain = permit["domain"]
    allowed = {
        "store_pause": "STORE_STATUS",
        "store_open": "STORE_STATUS",
        "catalog_price": "CATALOG",
        "catalog_availability": "CATALOG",
        "catalog_description": "CATALOG",
        "catalog_create": "CATALOG",
        "catalog_delete": "CATALOG",
        "prep_time": "PREP_TIME",
        "opening_hours": "OPENING_HOURS",
    }
    if allowed.get(capability) != domain:
        raise PermissionError("A capacidade de escrita não corresponde à proposta aprovada.")
    if payload is not None:
        approved = permit["payload"]
        if capability in {"catalog_create", "catalog_delete"} and isinstance(payload, dict) and isinstance(approved, list):
            target_id = str(payload.get("item_id") or "")
            approved_item = next(
                (row for row in approved if isinstance(row, dict) and str(row.get("item_id") or "") == target_id),
                None,
            )
            if approved_item is None or any(
                approved_item.get(key) != value for key, value in payload.items()
            ):
                raise PermissionError("Operação de catálogo difere da proposta aprovada.")
            return
        if capability in {"catalog_price", "catalog_availability", "catalog_description"} and isinstance(payload, dict) and isinstance(approved, list):
            target_id = str(payload.get("item_id") or "")
            approved_item = next(
                (row for row in approved if isinstance(row, dict) and str(row.get("item_id") or "") == target_id),
                None,
            )
            if approved_item is None:
                raise PermissionError("Item de catálogo não consta na proposta aprovada.")
            if capability == "catalog_price":
                if (
                    payload.get("price_cents") != approved_item.get("price_cents")
                    and approved_item.get("price_cents") is not None
                ):
                    raise PermissionError("Os valores de escrita diferem dos valores aprovados.")
                if (
                    payload.get("original_price_cents") != approved_item.get("original_price_cents")
                ):
                    raise PermissionError("Os valores de escrita diferem dos valores aprovados.")
            elif capability == "catalog_availability":
                if payload.get("available") != approved_item.get("available"):
                    raise PermissionError("Os valores de escrita diferem dos valores aprovados.")
            elif capability == "catalog_description":
                if payload.get("description") != approved_item.get("description"):
                    raise PermissionError("Os valores de escrita diferem dos valores aprovados.")
            return
        if capability == "store_pause":
            approved = {
                "status_action": "PAUSE",
                "pause_reason": approved.get("pause_reason") or "Pausa via Sheets",
                "pause_start_iso": approved.get("pause_start_iso"),
                "pause_end_iso": approved.get("pause_end_iso"),
            }
        elif capability == "store_open":
            approved = {"status_action": "OPEN"}
        if canonical_digest(payload) != canonical_digest(approved):
            raise PermissionError("Os valores de escrita diferem dos valores aprovados.")


def write_budget_reserved() -> bool:
    permit = _active_permit.get()
    return bool(permit and permit.get("budget_reserved"))

