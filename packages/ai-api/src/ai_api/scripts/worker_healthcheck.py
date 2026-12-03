"""Docker healthcheck of the stream worker (it has no HTTP server).

The worker publishes a process heartbeat to Redis every minute with a 3-minute
TTL (``process_heartbeat.run_heartbeat``, the same data behind
``GET /admin/processes``). This exits 0 when a heartbeat for this container's
hostname exists, 1 otherwise (stopped or hung event loop, Redis unreachable).
"""

from __future__ import annotations

import socket
import sys

import redis

from ..config import settings
from ..process_heartbeat import HEARTBEAT_PREFIX


def main() -> int:
    client = redis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        db=settings.redis_db,
        password=settings.redis_password,
        socket_timeout=5,
        socket_connect_timeout=5,
    )
    try:
        pattern = f"{HEARTBEAT_PREFIX}worker:{socket.gethostname()}:*"
        alive = next(iter(client.scan_iter(match=pattern, count=100)), None) is not None
    except Exception as e:  # unhealthy for any failure: Docker only needs the exit code
        print(f"worker healthcheck failed: {e}", file=sys.stderr)
        return 1
    if not alive:
        print("no worker heartbeat in Redis", file=sys.stderr)
    return 0 if alive else 1


if __name__ == "__main__":
    sys.exit(main())
