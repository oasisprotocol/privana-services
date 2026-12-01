"""The swap rows every stage reads and moves on. A swap is at one step, and
only that stage's worker moves it, so nothing locks. Every write is found by
its owner, so a restart sends nothing twice and loses nothing."""

import asyncio
import logging
import time
from typing import Awaitable, Callable, Optional

from hexbytes import HexBytes
from web3 import Web3

from src.core.abi import load_abi
from src.core.config import load_settings
from src.core.db import db_write, get_db
from src.core.validation import scrub_urls
from src.models.swap import SwapStatus, SwapStep, SwapVenue
from src.services.swap.failure import log_swap_failure
from src.services.user_queue import users_with_inflight_work

logger = logging.getLogger(__name__)

# The most swaps a stage handles in one round, oldest first: the target
# load is 100 concurrent swaps.
ROUND_LIMIT = 100
_ACCOUNTING = Web3().eth.contract(abi=load_abi("Accounting"))


def owner(swap_id: str, kind: str) -> str:
    """The batcher or lane owner of a swap's `kind` of write."""
    return f"swap:{swap_id}:{kind}"


def input_transfer_call(swap: dict) -> dict:
    """`Accounting.transferBalance` of the user's signed input to the LP."""
    settings = load_settings()
    data = _ACCOUNTING.encode_abi("transferBalance", args=[
        Web3.to_checksum_address(settings.liquidity_provider_address), HexBytes(swap["from_token_id"]),
        int(swap["from_amount"]), int(swap["input_nonce"]), HexBytes(swap["input_signature"]),
    ])
    return {"to": settings.accounting_contract_address, "data": data, "value": 0}


def claim(venue: SwapVenue, step: SwapStep, limit: int) -> None:
    """Move up to `limit` of the oldest scheduled swaps of `venue` to `step`.
    A user's swaps and earn deposits spend one transfer nonce, so a swap is
    taken only when it is its user's oldest and nothing of theirs is in
    flight."""
    if limit <= 0:
        return
    users = users_with_inflight_work()
    # Every scheduled swap: blocked users' swaps could fill any limit.
    rows = get_db().execute(
        "SELECT * FROM swaps WHERE status = ? ORDER BY created_at, rowid", (SwapStatus.SCHEDULED.value,),
    ).fetchall()
    for swap in map(dict, rows):
        user = swap["user_address"].lower()
        if user in users:
            continue
        users.add(user)
        if swap["venue"] != venue.value:
            continue
        advance(swap, step, SwapStatus.EXECUTING)
        limit -= 1
        if not limit:
            return


def swaps_at(*steps: SwapStep, limit: int = ROUND_LIMIT) -> list[dict]:
    """The oldest swaps at `steps`; every one of them when `limit` is -1."""
    placeholders = ", ".join("?" * len(steps))
    return [dict(row) for row in get_db().execute(
        f"SELECT * FROM swaps WHERE status IN (?, ?) AND step IN ({placeholders}) ORDER BY created_at LIMIT ?",
        (SwapStatus.EXECUTING.value, SwapStatus.REFUNDING.value, *(s.value for s in steps), limit),
    )]


async def handle_each(swaps: list[dict], handle: Callable[[dict], Awaitable[None]]) -> None:
    """Handle the swaps concurrently, so a chain whose RPC hangs holds only
    its own swaps for the round."""
    async def one(swap: dict) -> None:
        try:
            await handle(swap)
        except Exception as exc:
            # An RPC or API error: the next round tries again.
            logger.warning("swap %s at %s not handled this round: %s", swap["id"], swap["step"],
                           scrub_urls(repr(exc)))

    await asyncio.gather(*(one(swap) for swap in swaps))


def waited(swap: dict, seconds: int) -> bool:
    return int(time.time()) - swap["updated_at"] >= seconds


def still_at(swap: dict) -> bool:
    """Whether the swap is still where `swap` was read: check it after an
    await and before a write that cannot be taken back."""
    row = get_db().execute("SELECT status, step FROM swaps WHERE id = ?", (swap["id"],)).fetchone()
    if (row["status"], row["step"]) == (swap["status"], swap["step"]):
        return True
    logger.warning("swap %s moved to %s %s while handled at %s %s", swap["id"], row["status"], row["step"],
                   swap["status"], swap["step"])
    return False


def advance(swap: dict, step: SwapStep, status: Optional[SwapStatus] = None, **fields) -> bool:
    status = status or SwapStatus(swap["status"])
    if not _update(swap, status=status.value, step=step.value, **fields):
        return False
    logger.info("swap %s %s %s -> %s %s", swap["id"], swap["status"], swap["step"], status.value, step.value)
    return True


def finish(swap: dict, status: SwapStatus, **fields) -> bool:
    """Completed or refunded: the step stays the last one it was at."""
    if not _update(swap, status=status.value, **fields):
        return False
    logger.info("swap %s %s at %s", swap["id"], status.value, swap["step"])
    return True


def record(swap: dict, **fields) -> bool:
    """Save `fields` without moving the swap, keeping `updated_at`, which its
    deadlines count from. Written only while the swap is still where `swap`
    was read. Returns whether it wrote."""
    assignments = ", ".join(f"{key} = ?" for key in fields)
    return bool(db_write(
        get_db(), f"UPDATE swaps SET {assignments} WHERE id = ? AND status = ? AND step IS ?",
        (*fields.values(), swap["id"], swap["status"], swap["step"]),
    ).rowcount)


def note(swap: dict, reason: str) -> bool:
    """Record why the swap waits where it is, keeping `updated_at`, which its
    deadlines count from. Returns whether the reason is new."""
    if swap["error"] == reason:
        return False
    db_write(get_db(), "UPDATE swaps SET error = ? WHERE id = ?", (reason, swap["id"]))
    return True


def fail(swap: dict, outcome: SwapStep, error: str, exc: Optional[BaseException] = None) -> bool:
    """Fail the swap for good. PARKED when the user's funds may have moved and
    a person has to settle it; NO_FUNDS_MOVED only when they provably did not."""
    stored = f"{error}; manual recovery required" if outcome == SwapStep.PARKED else error
    if not _update(swap, status=SwapStatus.FAILED.value, step=outcome.value, error=stored):
        return False
    log_swap_failure(swap["id"], f"failed ({outcome.value}) at {swap['step'] or swap['status']}: {error}", exc)
    return True


def _update(swap: dict, **fields) -> bool:
    """Write `fields` only while the swap is still where `swap` was read, so a
    stale handler never undoes another's move. Returns whether it wrote."""
    fields["updated_at"] = int(time.time())
    assignments = ", ".join(f"{key} = ?" for key in fields)
    moved = db_write(
        get_db(), f"UPDATE swaps SET {assignments} WHERE id = ? AND status = ? AND step IS ?",
        (*fields.values(), swap["id"], swap["status"], swap["step"]),
    ).rowcount
    if not moved:
        still_at(swap)
    return bool(moved)
