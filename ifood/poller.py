"""Poller opt-in para reconciliar Google Sheets sem depender do webhook público."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from ifood.config import Config
from ifood.notifier import notify_event
from ifood.sheets_client import GoogleSheetsClient, is_sheets_api_configured
from ifood.sheets_parser import parse_sheet_snapshot
from ifood.storage import SyncStorage
from ifood.sync_engine import SyncEngine

_runtime_lock = threading.Lock()
_runtime_state = {"state": "UNOBSERVED", "detail": None}


def set_poller_runtime_state(state: str, detail: str | None = None) -> None:
    with _runtime_lock:
        _runtime_state.update(state=state, detail=detail)


def get_poller_runtime_state() -> dict[str, str | None]:
    with _runtime_lock:
        return dict(_runtime_state)


MAX_RETRY_SECONDS = 900
ALERT_AFTER_FAILURES = 3


def next_retry_delay(current: float, interval: float) -> float:
    """Backoff exponencial limitado; nunca abaixo do intervalo nem acima do teto."""
    ceiling = max(interval, MAX_RETRY_SECONDS)
    return min(max(current, interval) * 2, ceiling)


def maybe_alert_failures(config: Config, storage: SyncStorage, tenant_key: str,
                         failures: int, last_success_at: str | None, error_name: str) -> bool:
    """Avisa uma única vez por episódio de falha (chave inclui o último sucesso)."""
    if failures != ALERT_AFTER_FAILURES:
        return False
    notify_event(
        config, storage, tenant_key,
        f"poller-failing:{last_success_at or 'never'}", "POLLER_FAILING",
        f"Poller do Google Sheets falhou {failures} vezes seguidas ({error_name}).",
    )
    return True


def maybe_alert_recovery(config: Config, storage: SyncStorage, tenant_key: str,
                         previous_failures: int, previous_success_at: str | None) -> bool:
    """Avisa a recuperação só se o alerta de falha chegou a ser emitido."""
    if previous_failures < ALERT_AFTER_FAILURES:
        return False
    notify_event(
        config, storage, tenant_key,
        f"poller-recovered:{previous_success_at or 'never'}", "POLLER_RECOVERED",
        "Poller do Google Sheets voltou a funcionar normalmente.",
    )
    return True


def _iso_in(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


def poller_enabled(config: Config) -> bool:
    return (
        config.enabled
        and config.sheets_poll_seconds >= 30
        and any(is_sheets_api_configured(replace(config, sheets_spreadsheet_id=t.sheet_id))
                for t in config.tenants.values())
    )


async def run_sheets_poller(config: Config) -> None:
    """Executa uma reconciliação imediata e segue com intervalo/backoff supervisionado."""
    if not poller_enabled(config):
        set_poller_runtime_state("DISABLED")
        return

    set_poller_runtime_state("RUNNING")

    configured = [(key, replace(config, sheets_spreadsheet_id=t.sheet_id))
                  for key, t in config.tenants.items()
                  if is_sheets_api_configured(replace(config, sheets_spreadsheet_id=t.sheet_id))]
    try:
        async with asyncio.TaskGroup() as group:
            for key, tenant_config in configured:
                group.create_task(_run_tenant_poller(tenant_config, key))
    except asyncio.CancelledError:
        set_poller_runtime_state("STOPPED")
        raise
    except Exception:
        set_poller_runtime_state("FAILED", "Falha na supervisão do poller.")
        raise


async def _run_tenant_poller(config: Config, tenant_key: str) -> None:
    storage = SyncStorage(config.db_path)
    interval = config.sheets_poll_seconds
    retry_delay = interval
    previous_status = storage.get_poller_status(tenant_key)
    last_success_at: str | None = previous_status.get("last_success_at")
    failures = int(previous_status.get("consecutive_failures") or 0)

    while True:
        started = time.monotonic()
        try:
            tables = await asyncio.to_thread(GoogleSheetsClient(config).fetch_snapshot_tables)
            snapshot = parse_sheet_snapshot(
                stores_rows=tables["Lojas"],
                hours_rows=tables["Horarios"],
                catalog_rows=tables["Cardapio"],
                default_sync_mode=config.default_sync_mode,
                default_execution_mode=config.default_execution_mode,
                default_merchant_id=config.merchant_id,
                source_id=config.sheets_spreadsheet_id,
                tenant_key=tenant_key,
            )
            result = await asyncio.to_thread(
                SyncEngine(config, storage=storage).process_snapshot,
                snapshot=snapshot,
                trigger_source="SHEETS_POLLER",
                actor_id="google-sheets-poller",
                tenant_key=tenant_key,
                dry_run=False,
            )
            previous_success_at = last_success_at
            last_success_at = datetime.now(UTC).isoformat()
            await asyncio.to_thread(
                maybe_alert_recovery, config, storage, tenant_key,
                failures, previous_success_at,
            )
            failures = 0
            retry_delay = interval
            storage.update_poller_status(
                tenant_key=tenant_key,
                last_success_at=last_success_at,
                last_error=None,
                consecutive_failures=0,
                last_summary=str(result.get("summary") or "Reconciliação concluída."),
                last_attempt_at=last_success_at,
                last_duration_ms=int((time.monotonic() - started) * 1000),
                next_retry_at=_iso_in(interval),
            )
        except Exception as exc:
            failures += 1
            # Guardar a classe do erro, não a mensagem externa que pode conter
            # URLs, cabeçalhos ou detalhes de credenciais.
            retry_delay = next_retry_delay(retry_delay, interval)
            await asyncio.to_thread(
                maybe_alert_failures, config, storage, tenant_key,
                failures, last_success_at, type(exc).__name__,
            )
            storage.update_poller_status(
                tenant_key=tenant_key,
                last_success_at=last_success_at,
                last_attempt_at=datetime.now(UTC).isoformat(),
                last_duration_ms=int((time.monotonic() - started) * 1000),
                next_retry_at=_iso_in(retry_delay),
                last_error=f"Falha de reconciliação ({type(exc).__name__}).",
                consecutive_failures=failures,
                last_summary=None,
            )

        await asyncio.sleep(retry_delay)
