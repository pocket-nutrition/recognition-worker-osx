import asyncio
import logging
import signal

from worker.client import ServerClient
from worker.config import Settings
from worker.pipeline import Steps, process
from worker.stub import build_steps

log = logging.getLogger("worker")

MAX_BACKOFF_S = 60


async def run(settings: Settings, client: ServerClient, stop: asyncio.Event, steps: Steps | None = None) -> None:
    """Pull and process jobs one at a time until `stop` is set."""
    steps = steps or build_steps(settings)
    backoff = 1.0
    blocked: str | None = None
    while not stop.is_set():
        # Take a job only when it can be processed: one claimed while the models are down would just fail.
        reason = await steps.unready()
        if reason != blocked:
            if reason:
                log.warning("not claiming jobs: %s", reason)
            else:
                log.info("models ready, claiming jobs")
            blocked = reason
        if reason:
            try:
                await asyncio.wait_for(stop.wait(), settings.ready_retry_s)
            except asyncio.TimeoutError:
                pass
            continue
        try:
            job = await client.claim()
            backoff = 1.0
        except Exception as exc:
            log.warning("claim failed (%s), retrying in %.0fs", type(exc).__name__, backoff)
            try:
                await asyncio.wait_for(stop.wait(), backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, MAX_BACKOFF_S)
            continue
        if job is not None:
            log.info("processing ticket %s", job.ticket_id)
            await process(job, client, settings, steps)


async def amain() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()
    steps = build_steps(settings)  # a bad stub config stops here, before any job is claimed
    log.info("worker started in %s mode", settings.mode)
    client = ServerClient(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await run(settings, client, stop, steps)
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(amain())
