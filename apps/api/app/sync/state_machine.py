"""Normalised order state machine.

unpaid -> to_ship -> shipped -> delivered -> completed
unpaid | to_ship -> cancelled
delivered | completed -> return_requested -> returned -> refunded

Because we apply the *latest* platform state (fetch-latest), we may observe a jump over intermediate
states we never saw (e.g. unpaid -> shipped). A jump is accepted when the target is *reachable* in the
graph (ADR-0005); anything else is rejected and flagged.
"""

from __future__ import annotations

from functools import cache

EDGES: dict[str, frozenset[str]] = {
    "unpaid": frozenset({"to_ship", "cancelled"}),
    "to_ship": frozenset({"shipped", "cancelled"}),
    "shipped": frozenset({"delivered"}),
    "delivered": frozenset({"completed", "return_requested"}),
    "completed": frozenset({"return_requested"}),
    "return_requested": frozenset({"returned"}),
    "returned": frozenset({"refunded"}),
    "cancelled": frozenset(),
    "refunded": frozenset(),
}

# Statuses in which stock is (or was, until a restore) reserved for the order.
RESERVING = frozenset({"to_ship", "shipped", "delivered", "completed", "return_requested", "returned", "refunded"})
RETURNED_STOCK = frozenset({"returned", "refunded"})


def is_direct(src: str, dst: str) -> bool:
    return dst in EDGES.get(src, frozenset())


@cache
def reachable(src: str, dst: str) -> bool:
    if src == dst:
        return True
    seen: set[str] = set()
    stack = [src]
    while stack:
        node = stack.pop()
        for nxt in EDGES.get(node, frozenset()):
            if nxt == dst:
                return True
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return False


def path(src: str, dst: str) -> list[str]:
    """Shortest path src..dst inclusive (BFS), or [] if unreachable."""
    if src == dst:
        return [src]
    prev: dict[str, str] = {}
    queue = [src]
    while queue:
        node = queue.pop(0)
        for nxt in sorted(EDGES.get(node, frozenset())):
            if nxt in prev or nxt == src:
                continue
            prev[nxt] = node
            if nxt == dst:
                out = [dst]
                while out[-1] != src:
                    out.append(prev[out[-1]])
                return list(reversed(out))
            queue.append(nxt)
    return []
