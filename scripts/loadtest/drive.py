"""Load test: concurrent orders, signed webhooks and status polls against one SOLVENT home.

Starts the real app under uvicorn (serve_stub.py: Stripe's API stubbed, no key or
network) and the real worker loop (worker_loop.py) in separate processes, then
drives them from many threads. About 40% of payments are delivered three times at
once, as Stripe retries can, and 20% also send a second event type. Afterwards it
audits the database: every paid job booked exactly once at its price, no revenue
on unpaid jobs, running totals without drift, and no 5xx responses.

    python scripts/loadtest/drive.py [ORDERS] [--lift-caps]

--lift-caps raises the hourly payment cap and the budgets so every paid job can
complete; without it the shop's default spend policy applies (at most 60 vendor
payments an hour, so about 20 jobs: later paid jobs fail their spend).
Exits non-zero if the audit finds a problem.
"""

import collections
import hashlib
import hmac
import json
import os
import random
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

HERE = Path(__file__).parent
SECRET = "whsec_load_secret"
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
ORDERS = int(ARGS[0]) if ARGS else 200
LIFT_CAPS = "--lift-caps" in sys.argv
THREADS = 32


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def sign(payload: bytes) -> str:
    ts = int(time.time())
    return (
        f"t={ts},v1="
        + hmac.new(SECRET.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    )


def event(evt_id, typ, order):
    return json.dumps(
        {
            "id": evt_id,
            "type": typ,
            "data": {
                "object": {
                    "id": order["session_id"],
                    "payment_status": "paid",
                    "payment_intent": f"pi_{order['job_id']}",
                    "amount_total": order["amount_cents"],
                    "currency": "usd",
                    "customer_email": "b@example.com",
                    "metadata": {"job_id": order["job_id"]},
                    "client_reference_id": order["job_id"],
                }
            },
        }
    ).encode()


home = Path(tempfile.mkdtemp(prefix="solvent-load-"))
REPO = HERE.parents[1]
env = {
    **os.environ,
    "SOLVENT_HOME": str(home),
    "SOLVENT_DASHBOARD_TOKEN": "d" * 32,
    "SOLVENT_DELIVERY_SECRET": "load-delivery-secret-" * 2,
    "STRIPE_WEBHOOK_SECRET": SECRET,
    "PYTHONPATH": str(REPO),
}
for k in ("NVIDIA_API_KEY", "STRIPE_API_KEY"):
    env.pop(k, None)
if LIFT_CAPS:
    (home / ".solvent").mkdir(parents=True, exist_ok=True)
    (home / ".solvent" / "spend_policy.json").write_text(
        json.dumps(
            {
                "max_txns_per_hour": 100_000,
                "daily_budget_cents": 10**8,
                "per_vendor_daily_cents": 10**8,
            }
        )
    )
port = free_port()
srv_log = open(home / "server.log", "w")
wrk_log = open(home / "worker.log", "w")
srv = subprocess.Popen(
    [sys.executable, str(HERE / "serve_stub.py"), str(port)],
    env=env,
    stdout=srv_log,
    stderr=subprocess.STDOUT,
)
base = f"http://127.0.0.1:{port}"
for _ in range(200):
    try:
        if httpx.get(base + "/health", timeout=1).status_code == 200:
            break
    except Exception:
        time.sleep(0.1)
wrk = subprocess.Popen(
    [sys.executable, str(HERE / "worker_loop.py")],
    env=env,
    stdout=wrk_log,
    stderr=subprocess.STDOUT,
)

lat = collections.defaultdict(list)
codes = collections.Counter()
lock = threading.Lock()
client = httpx.Client(base_url=base, timeout=60, limits=httpx.Limits(max_connections=THREADS))


def call(kind, method, url, **kw):
    t0 = time.perf_counter()
    r = client.request(method, url, **kw)
    dt = time.perf_counter() - t0
    with lock:
        lat[kind].append(dt)
        codes[(kind, r.status_code)] += 1
    return r


def place(n):
    r = call(
        "order",
        "POST",
        "/jobs",
        json={
            "topic": f"Load test market {n} outlook",
            "budget_cents": random.choice([4900, 9900]),
            "customer_email": f"load{n}@example.com",
        },
    )
    return r.json() if r.status_code == 200 and r.json().get("stage") == "invoice" else None


start = time.perf_counter()
with ThreadPoolExecutor(THREADS) as pool:
    orders = [o for o in pool.map(place, range(ORDERS)) if o]
t_orders = time.perf_counter() - start

rng = random.Random(7)
to_pay = orders[: int(len(orders) * 0.8)]  # 20% stay unpaid
deliveries = []
for o in to_pay:
    payload = event(f"evt_{o['job_id']}", "checkout.session.completed", o)
    copies = 3 if rng.random() < 0.4 else 1  # Stripe retries: same event, concurrently
    deliveries += [payload] * copies
    if rng.random() < 0.2:  # a second event type for the same payment
        deliveries.append(
            event(f"evt2_{o['job_id']}", "checkout.session.async_payment_succeeded", o)
        )
rng.shuffle(deliveries)


def deliver(payload):
    call(
        "webhook",
        "POST",
        "/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": sign(payload)},
    )
    j = rng.choice(orders)["job_id"]
    call("status", "GET", f"/jobs/{j}")


start = time.perf_counter()
with ThreadPoolExecutor(THREADS) as pool:
    list(pool.map(deliver, deliveries))
t_hooks = time.perf_counter() - start

db = home / "data" / "solvent.db"
paid_ids = {o["job_id"] for o in to_pay}
deadline = time.time() + 180
while time.time() < deadline:
    with sqlite3.connect(db, timeout=30) as c:
        done = {r[0] for r in c.execute("SELECT id FROM jobs WHERE status = 'completed'")}
    if paid_ids <= done:
        break
    time.sleep(1)
srv.terminate()
wrk.terminate()
srv.wait(10)
wrk.wait(10)

with sqlite3.connect(db) as c:
    rev = collections.defaultdict(list)
    for job, amount in c.execute("SELECT job_id, amount_cents FROM ledger WHERE kind = 'revenue'"):
        rev[job].append(amount)
    status = dict(c.execute("SELECT id, status FROM jobs"))
price = {o["job_id"]: o["amount_cents"] for o in orders}
sys.path.insert(0, str(REPO))
from solvent.treasury import Treasury  # noqa: E402

drift = Treasury(db).ledger_totals_drift()


def pct(xs, q):
    return sorted(xs)[min(len(xs) - 1, int(q * len(xs)))] * 1000


print(
    f"orders placed {len(orders)}/{ORDERS} in {t_orders:.1f}s; webhook deliveries {len(deliveries)} "
    f"(for {len(to_pay)} payments) in {t_hooks:.1f}s"
)
for kind in ("order", "webhook", "status"):
    xs = lat[kind]
    print(
        f"  {kind:8} n={len(xs):4}  p50 {pct(xs, 0.5):7.1f} ms  p95 {pct(xs, 0.95):7.1f} ms  max {max(xs) * 1000:7.1f} ms"
    )
print("  status codes:", dict(sorted(codes.items())))
print("AUDIT")
print("  5xx responses:", sum(v for (k, c), v in codes.items() if c >= 500))
print(
    "  paid jobs completed:",
    sum(status.get(j) == "completed" for j in paid_ids),
    "/",
    len(paid_ids),
)
print("  jobs with >1 revenue row:", sum(len(v) > 1 for v in rev.values()))
print("  revenue not equal to price:", sum(v != [price[j]] for j, v in rev.items() if j in price))
print("  unpaid jobs with revenue:", sum(j not in paid_ids for j in rev))
print("  ledger totals drift:", drift)
print(
    "  server log errors:",
    sum("Traceback" in line or "locked" in line for line in open(home / "server.log")),
    " worker log errors:",
    sum("Traceback" in line or "locked" in line for line in open(home / "worker.log")),
)

problems = (
    sum(v for (k, c), v in codes.items() if c >= 500)
    + sum(len(v) > 1 for v in rev.values())
    + sum(v != [price[j]] for j, v in rev.items() if j in price)
    + sum(j not in paid_ids for j in rev)
    + len(drift)
)
print("home:", home)
sys.exit(1 if problems else 0)
