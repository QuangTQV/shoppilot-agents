"""verify-audit-chain: walk audit_logs and report the first break in the hash chain (exit 1 if broken)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "apps" / "api")]

from app.audit.service import verify_chain  # noqa: E402
from app.db.session import session_factory  # noqa: E402


async def main() -> int:
    async with session_factory()() as db:
        r = await verify_chain(db)
    if r.ok:
        print(f"audit chain OK ({r.checked} rows)")
        return 0
    print(f"audit chain BROKEN at id={r.first_break_id}: {r.reason} (verified {r.checked} rows before it)")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
