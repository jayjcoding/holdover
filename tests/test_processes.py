"""The real thing: web and worker as separate processes, over real HTTP."""

import os
import re
import signal
import socket
import subprocess
import sys
import time

import httpx
import psycopg
import pytest


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_for(check, seconds, what):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    pytest.fail(f"Waited {seconds}s for {what}")


@pytest.fixture
def service(database_url):
    port = free_port()
    env = os.environ | {
        "DATABASE_URL": database_url,
        "APP_SECRET": "test-secret",
        "PORT": str(port),
        "BASE_URL": f"http://127.0.0.1:{port}",
    }
    process = subprocess.Popen([sys.executable, "-m", "holdover"], env=env)
    base = f"http://127.0.0.1:{port}"

    def healthy():
        try:
            return httpx.get(f"{base}/healthz").status_code == 200
        except httpx.HTTPError:
            return False

    try:
        wait_for(healthy, 15, "the service to start")
        yield process, base
    finally:
        process.terminate()
        process.wait(timeout=30)


def worker_pid(supervisor):
    listing = subprocess.run(
        ["ps", "-axww", "-o", "pid=", "-o", "ppid=", "-o", "command="],
        capture_output=True,
        text=True,
    )
    for line in listing.stdout.splitlines():
        pid, parent, command = line.split(None, 2)
        if int(parent) == supervisor.pid and "holdover.worker" in command:
            return int(pid)
    pytest.fail("No worker process found")


def test_killing_the_worker_mid_delivery_loses_nothing(service, database_url):
    supervisor, base = service
    with (
        httpx.Client(base_url=base, follow_redirects=True) as browser,
        psycopg.connect(database_url, autocommit=True) as conn,
    ):
        page = browser.post("/start").text
        assert "Nothing has arrived yet" in page
        ledger = int(re.findall(r"/try/apps/(\d+)", browser.get("/try").text)[1])
        browser.post(f"/try/apps/{ledger}", data={"mode": "slow"})
        # A shorter timeout means a shorter lease, so less waiting for it to run out.
        conn.execute("UPDATE destinations SET timeout_s = 2")
        assert "100 sent, 100 stored" in (
            browser.post("/try/send", data={"kind": "stripe", "count": 100}, timeout=30).text
        )

        def number(query):
            return conn.execute(query, (ledger,)).fetchone()[0]

        in_flight = (
            "SELECT count(*) FROM deliveries WHERE destination_id = %s AND state = 'sending'"
        )
        wait_for(lambda: number(in_flight) == 5, 5, "Ledger to have requests in flight")
        os.kill(worker_pid(supervisor), signal.SIGKILL)
        # Its leases would run out by themselves. End them now to save the wait; the restarted
        # worker still has to notice and put the work back.
        conn.execute("UPDATE deliveries SET lease_until = now() WHERE state = 'sending'")

        # Storefront is healthy, so neither the crash nor slow Ledger may hold it up for long.
        others = (
            "SELECT count(*) FROM deliveries d JOIN destinations a ON a.id = d.destination_id"
            " WHERE d.state <> 'delivered' AND a.id <> %s"
            " AND a.workspace_id = (SELECT workspace_id FROM destinations WHERE id = %s)"
        )
        wait_for(
            lambda: conn.execute(others, (ledger, ledger)).fetchone()[0] == 0,
            45,
            "Storefront to get everything",
        )

        # Ledger recovers. Bring its waits forward instead of sitting through them.
        browser.post(f"/try/apps/{ledger}", data={"mode": "works"})

        def ledger_done():
            conn.execute(
                "UPDATE deliveries SET next_attempt_at = now()"
                " WHERE destination_id = %s AND state = 'pending'",
                (ledger,),
            )
            return (
                number(
                    "SELECT count(*) FROM deliveries WHERE destination_id = %s"
                    " AND state = 'delivered'"
                )
                == 100
            )

        wait_for(ledger_done, 45, "Ledger to get everything")
        assert (
            number(
                "SELECT count(*) FROM attempts a JOIN deliveries d ON d.id = a.delivery_id"
                " WHERE d.destination_id = %s AND a.outcome = 'interrupted'"
            )
            >= 5
        )
        assert "Everything got through" in browser.get("/").text


def test_stops_cleanly(service):
    supervisor, _ = service
    supervisor.terminate()
    assert supervisor.wait(timeout=15) == 0


def test_a_real_outage_heals_itself(service, database_url):
    _, base = service
    with httpx.Client(base_url=base, follow_redirects=True, timeout=30) as browser:
        browser.post("/start")
        storefront = re.findall(r"/try/apps/(\d+)", browser.get("/try").text)[0]
        browser.post(f"/try/apps/{storefront}", data={"mode": "fails"})
        browser.post("/try/send", data={"kind": "shopify", "count": 40})
        wait_for(lambda: "Storefront is down" in browser.get("/").text, 10, "it to be noticed")

        def ledger_has_everything():
            return ">40 arrived<" in browser.get("/now", headers={"hx-request": "true"}).text

        wait_for(ledger_has_everything, 10, "Ledger to get everything meanwhile")
        browser.post(f"/try/apps/{storefront}", data={"mode": "works"})
        browser.post(f"/apps/{storefront}/check")
        wait_for(
            lambda: "Everything got through" in browser.get("/").text, 15, "the backlog to go out"
        )
