"""Screenshot helpers that mask form values and explicitly tagged sensitive DOM."""

from __future__ import annotations

from pathlib import Path
from typing import Any

_MASK_SELECTOR = (
    'input, textarea, select, [contenteditable="true"], '
    '[data-sensitive], [data-private], [data-pii], '
    '[autocomplete="email"], [autocomplete="tel"], '
    '[autocomplete="cc-number"], [autocomplete="cc-csc"], '
    '[data-testid*="customer" i], [data-testid*="email" i], '
    '[data-testid*="phone" i], [data-testid*="address" i], '
    '[class*="customer" i], [class*="email" i], [class*="phone" i], '
    '[class*="address" i], [id*="customer" i], [id*="email" i], '
    '[id*="phone" i], [id*="address" i]'
)


def save_redacted_screenshot(page: Any, path: str | Path, *, full_page: bool = True) -> str:
    """Save a screenshot while covering editable values and explicitly sensitive nodes.

    Portal pages may still render personal data as ordinary text. This is defense in
    depth; callers should capture only the relevant catalog/settings page.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=str(target),
        full_page=full_page,
        animations="disabled",
        caret="hide",
        mask=[page.locator(_MASK_SELECTOR)],
        mask_color="#111111",
    )
    return str(target)
