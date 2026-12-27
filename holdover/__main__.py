"""Runs the web and worker processes side by side in one container.

If the worker dies it is started again and receiving carries on. If the web process dies we
stop, so that the host restarts everything.
"""

import logging
import signal
import subprocess
import sys
import time

from . import config, db

log = logging.getLogger("holdover")
STABLE_AFTER_S = 60


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = config.load()
    for name in db.migrate(settings.database_url):
        log.info("Applied %s", name)

    web = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "holdover.web:app", "--host", "0.0.0.0",
            "--port", str(settings.port), "--proxy-headers", "--forwarded-allow-ips", "*",
            "--no-access-log",  # paths contain secret keys
            "--timeout-graceful-shutdown", "20",
        ]
    )  # fmt: skip
    worker, started, crashes = _start_worker(), time.monotonic(), 0
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    while not stopping and web.poll() is None:
        if worker.poll() is not None:
            crashes = 1 if time.monotonic() - started > STABLE_AFTER_S else crashes + 1
            wait = min(30, 2 ** (crashes - 1))
            log.error("The worker stopped (code %s). Restarting in %ss", worker.returncode, wait)
            time.sleep(wait)
            worker, started = _start_worker(), time.monotonic()
        time.sleep(0.5)

    for process in (worker, web):
        if process.poll() is None:
            process.terminate()
    for process in (worker, web):
        try:
            process.wait(timeout=25)
        except subprocess.TimeoutExpired:
            process.kill()
    return 0 if stopping else 1


def _start_worker() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "holdover.worker"])


if __name__ == "__main__":
    sys.exit(main())
