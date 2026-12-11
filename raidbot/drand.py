"""Public randomness from drand (https://drand.love), used to pick raffle winners.

drand is run by a group of independent organisations (the League of Entropy) and
publishes a new random number every 3 seconds on its "quicknet" chain. Nobody can
know a number before its time, so the bot announces which round it will use first,
then waits for it. Anyone can look the number up afterwards and check the draw.
"""

import asyncio
import logging
import time

import httpx

log = logging.getLogger(__name__)

CHAIN = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"  # quicknet
GENESIS = 1692803367
PERIOD = 3
MIRRORS = ("https://api.drand.sh", "https://api2.drand.sh", "https://api3.drand.sh",
           "https://drand.cloudflare.com")


class DrandError(Exception):
    pass


def round_at(t: float) -> int:
    """The latest drand round published at time t."""
    return int((t - GENESIS) // PERIOD) + 1


def round_time(rnd: int) -> float:
    return GENESIS + (rnd - 1) * PERIOD


def future_round(now: float | None = None, ahead: float = 15) -> int:
    """A round that comes out at least `ahead` seconds from now: it doesn't exist yet."""
    return round_at((now or time.time()) + ahead) + 1


def round_url(rnd: int, base: str = MIRRORS[0]) -> str:
    return f"{base}/{CHAIN}/public/{rnd}"


async def fetch_round(rnd: int, wait_up_to: float = 90) -> str:
    """The random number of round `rnd` as hex, once it's out. Raises DrandError if no mirror has it."""
    deadline = time.time() + max(0.0, round_time(rnd) - time.time()) + wait_up_to
    await asyncio.sleep(max(0.0, round_time(rnd) - time.time() + 1))
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            for base in MIRRORS:
                try:
                    r = await client.get(round_url(rnd, base))
                    if r.status_code == 200:
                        data = r.json()
                        if int(data.get("round", 0)) == rnd and data.get("randomness"):
                            return str(data["randomness"])
                except (httpx.HTTPError, ValueError) as e:
                    log.info("drand mirror %s failed: %s", base, e)
            if time.time() > deadline:
                raise DrandError(f"drand round {rnd} could not be fetched")
            await asyncio.sleep(3)
