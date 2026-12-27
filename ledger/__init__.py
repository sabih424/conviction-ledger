"""Form 4 research, monitoring and replay."""

import os


def display_name():
    """Presentation only. A rebrand must not change source or rule identity."""
    value = os.environ.get("LEDGER_DISPLAY_NAME", "").strip()
    return value or "Conviction Ledger"
