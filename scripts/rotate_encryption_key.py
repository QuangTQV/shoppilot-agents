"""Re-encrypt all encrypted columns with SHOPPILOT_ENCRYPTION_KEY.

Procedure: generate a new Fernet key; set SHOPPILOT_ENCRYPTION_KEY=<new> and
SHOPPILOT_ENCRYPTION_KEYS_PREVIOUS=<old>; restart api/worker (they now read both); run this script; then remove the
old key from SHOPPILOT_ENCRYPTION_KEYS_PREVIOUS and restart again.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "apps" / "api")]

from app.db.rotation import rotate_all  # noqa: E402
from app.db.session import session_factory  # noqa: E402


async def main() -> None:
    async with session_factory()() as db:
        counts = await rotate_all(db)
    for table, n in counts.items():
        print(f"{table}: {n} rows re-encrypted")


if __name__ == "__main__":
    asyncio.run(main())
