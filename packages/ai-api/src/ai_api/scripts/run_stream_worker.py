#!/usr/bin/env python3
"""
Redis Streams worker entry point.

Runs eight tasks side by side in one process:

- the chat consumer (``streams/consumer.py``) — per-user sequential processing
  of chat messages, concurrent across users
- the PDF consumer (``streams/pdf_consumer.py``) — knowledge-base uploads and
  chat PDF attachments, at most ``KB_MAX_CONCURRENT_PROCESSING`` at a time
- the broadcast consumer (``streams/broadcast_consumer.py``) — operator
  broadcasts from ``POST /admin/broadcasts``, paced per platform; only one
  worker process sends at a time (Redis lease)
- the scheduler (``streams/scheduler.py``) — fires due scheduled tasks
  (``SELECT … FOR UPDATE SKIP LOCKED``): reminders straight to the sender,
  agent tasks onto the chats' own streams
- the scheduled sender (``streams/scheduled_sender.py``) — sends the ready
  scheduled messages: a paced Baileys lane and a Telegram/Cloud lane
- the scheduled-send scheduler (``streams/scheduled_send_scheduler.py``) —
  fires and prepares the operator's scheduled sends (``/admin/scheduled-sends``),
  each run delivered as a queued broadcast
- the group-topics loop (``streams/group_topics.py``) — summarises finished
  group conversations into searchable topics when ``group_topics_enabled``
- the process heartbeat (``process_heartbeat.py``) — what this worker loaded,
  for ``GET /admin/processes`` and the per-process values in ``/admin/settings``

If any task stops, the worker exits non-zero so the process supervisor
(Docker ``restart: unless-stopped``) restarts it with every task healthy.

It runs ``init_db()`` first, like the API, so tables a worker task needs (the
group-topics ones) exist even when the worker starts before the API.
"""

import asyncio
import sys

from redis.asyncio import Redis

from ..config import settings
from ..database import init_db
from ..instrument import setup_instrumentation
from ..logger import logger
from ..monitoring import capture_exception, init_sentry
from ..process_heartbeat import run_heartbeat
from ..streams.broadcast_consumer import run_broadcast_consumer
from ..streams.consumer import run_stream_consumer
from ..streams.group_topics import run_group_topics_loop
from ..streams.pdf_consumer import run_pdf_consumer
from ..streams.scheduled_send_scheduler import run_scheduled_send_scheduler
from ..streams.scheduled_sender import run_scheduled_sender
from ..streams.scheduler import run_scheduler

#: init_db() tries before giving up, and the pause between them. The API runs
#: init_db() at the same moment on a fresh deploy, and two concurrent
#: CREATE EXTENSION / CREATE TABLE can make one of them fail once; Postgres may
#: also still be starting.
INIT_DB_ATTEMPTS = 3
INIT_DB_RETRY_SECONDS = 3.0


async def _init_db() -> None:
    """Run init_db() (idempotent), retrying a lost race with the API."""
    for attempt in range(1, INIT_DB_ATTEMPTS + 1):
        try:
            await asyncio.to_thread(init_db)
            return
        except Exception:
            if attempt == INIT_DB_ATTEMPTS:
                raise
            logger.warning(
                f"init_db failed (attempt {attempt}/{INIT_DB_ATTEMPTS}), retrying",
                exc_info=True,
            )
            await asyncio.sleep(INIT_DB_RETRY_SECONDS)


async def main() -> int:
    """Start every consumer; return an exit code once any one stops."""
    # This is the process that actually runs the Pydantic AI agent, so it is the
    # one that emits the token-usage and cost metrics.
    setup_instrumentation("ai-api-worker")
    init_sentry("worker")

    # Load the bot plugin (no-op when BOT is empty) before touching the DB or
    # starting any consumer: it adds tools, settings and worker tasks.
    from ..plugins import load_plugin, supervise, worker_startups, worker_tasks

    load_plugin()

    await _init_db()

    redis = Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        db=settings.redis_db,
        password=settings.redis_password,
        decode_responses=False,
    )

    tasks = {
        asyncio.create_task(run_stream_consumer(redis), name="chat-consumer"),
        asyncio.create_task(run_pdf_consumer(redis), name="pdf-consumer"),
        asyncio.create_task(run_broadcast_consumer(redis), name="broadcast-consumer"),
        asyncio.create_task(run_scheduler(redis), name="scheduler"),
        asyncio.create_task(run_scheduled_sender(), name="scheduled-sender"),
        asyncio.create_task(run_scheduled_send_scheduler(), name="scheduled-send-scheduler"),
        asyncio.create_task(run_group_topics_loop(redis), name="group-topics"),
        # What this process loaded, for GET /admin/processes (never raises).
        asyncio.create_task(run_heartbeat(redis, "worker"), name="heartbeat"),
    }

    # Plugin worker startup hooks run once, with the shared Redis client.
    for startup in worker_startups():
        await startup(redis)

    # Plugin worker tasks: a critical one joins FIRST_COMPLETED (its crash stops
    # the worker); a non-critical one is restarted with backoff and reported.
    for name, factory, enabled, critical in worker_tasks():
        if not enabled():
            continue
        if critical:
            tasks.add(asyncio.create_task(factory(redis), name=name))
        else:
            tasks.add(asyncio.create_task(supervise(lambda f=factory: f(redis)), name=name))
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception()
            if exc:
                capture_exception(exc)
                logger.error(f"Worker task {task.get_name()} crashed, shutting down", exc_info=exc)
            else:
                logger.error(f"Worker task {task.get_name()} exited unexpectedly, shutting down")
        return 1
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await redis.aclose()
        logger.info("Redis connection closed")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
