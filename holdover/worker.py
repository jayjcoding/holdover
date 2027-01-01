"""The delivery worker: a process of its own, so that trouble here never stops receiving."""

import asyncio
import logging
import signal

import httpx
from psycopg_pool import AsyncConnectionPool

from . import alerts, cleaning, config, db, delivery, outbound, push
from .vault import Vault

log = logging.getLogger("holdover.worker")

MAX_IN_FLIGHT = 40  # across all apps; each app also has its own, lower limit
IDLE_WAIT_S = 1.0  # each look costs traffic, and a free server may only send 5 GB a month
BUSY_WAIT_S = 0.5
RELEASE_EVERY_S = 5
HEARTBEAT_EVERY_S = 5
TELL_EVERY_S = 5
CLEAN_EVERY_S = 120
SHUTDOWN_GRACE_S = 20  # Render allows 30 seconds between "stop" and "killed"


class Worker:
    def __init__(self, pool: AsyncConnectionPool, vault: Vault, client: httpx.AsyncClient,
                 teller: alerts.Teller):  # fmt: skip
        self.pool, self.vault, self.client, self.teller = pool, vault, client, teller
        self.stopping = asyncio.Event()
        self.in_flight: set[asyncio.Task] = set()

    async def run(self) -> None:
        loops = [
            asyncio.create_task(self._repeat(self._dispatch, 0)),
            asyncio.create_task(self._repeat(self._release, RELEASE_EVERY_S)),
            asyncio.create_task(self._repeat(self._beat, HEARTBEAT_EVERY_S)),
            asyncio.create_task(self._repeat(self.teller.run_once, TELL_EVERY_S)),
            asyncio.create_task(self._repeat(self._clean, CLEAN_EVERY_S)),
        ]
        await self.stopping.wait()
        await asyncio.gather(*loops)
        if self.in_flight:
            log.info("Finishing %d deliveries before stopping", len(self.in_flight))
            await asyncio.wait(self.in_flight, timeout=SHUTDOWN_GRACE_S)

    async def _repeat(self, step, every_s: float) -> None:
        """Run a step until told to stop. A failed step is logged and tried again."""
        failures = 0
        while not self.stopping.is_set():
            try:
                await step()
                failures, wait = 0, every_s
            except Exception:
                failures += 1
                wait = max(every_s, min(30, 2**failures))
                log.exception("%s failed, trying again in %ss", step.__name__, wait)
            await self._pause(wait)

    async def _pause(self, seconds: float) -> None:
        if seconds > 0:
            try:
                await asyncio.wait_for(self.stopping.wait(), seconds)
            except TimeoutError:
                pass

    async def _dispatch(self) -> None:
        free = MAX_IN_FLIGHT - len(self.in_flight)
        jobs = await delivery.claim(self.pool, free) if free else []
        for job in jobs:
            task = asyncio.create_task(self._deliver(job))
            self.in_flight.add(task)
            task.add_done_callback(self.in_flight.discard)
        if self.in_flight:
            # Go round again as soon as a slot opens, or shortly in case new work arrived.
            await asyncio.wait(
                self.in_flight, timeout=BUSY_WAIT_S, return_when=asyncio.FIRST_COMPLETED
            )
        else:
            await self._pause(IDLE_WAIT_S)

    async def _deliver(self, job: delivery.Job) -> None:
        try:
            reply = await delivery.send(self.client, self.vault, job)
            await delivery.record(self.pool, job, reply)
        except Exception:
            # The lease will run out and the delivery will be tried again.
            log.exception("Could not finish delivery %s", job.delivery_id)

    async def _release(self) -> None:
        released = await delivery.release_expired(self.pool)
        if released:
            log.warning("Put back %d interrupted deliveries", released)

    async def _clean(self) -> None:
        await cleaning.clean(self.pool)

    async def _beat(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO heartbeats VALUES ('worker', now())"
                " ON CONFLICT (name) DO UPDATE SET seen_at = now()"
            )


async def main() -> None:
    settings = config.load()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs full URLs
    pool = db.make_pool(
        settings.database_url, max_size=db.WORKER_CONNECTIONS, remember_queries=True
    )
    await pool.open()
    async with outbound.client(settings.base_url, MAX_IN_FLIGHT) as client:
        vault, signer = Vault(settings.app_secret), push.Signer(settings.app_secret)
        teller = alerts.Teller(pool, vault, client, signer, settings.base_url)
        worker = Worker(pool, vault, client, teller)
        loop = asyncio.get_running_loop()
        for received in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(received, worker.stopping.set)
        log.info("Worker started")
        await worker.run()
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
