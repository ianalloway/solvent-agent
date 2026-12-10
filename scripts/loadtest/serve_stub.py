"""Run the real SOLVENT app under uvicorn with Stripe's API stubbed (no network, no key).

Also admits each public order in its own rate window, so the load reaches the quote
and checkout path instead of stopping at the 12-orders-a-minute intake limit.
"""

import sys
import time

import uvicorn

from solvent import server, treasury
from solvent.stripe_client import StripeClient

SECRET = "whsec_load_secret"


class LiveStub(StripeClient):
    def __init__(self):
        super().__init__()
        self.live = True
        self.webhook_secret = SECRET

    def create_checkout_session(self, job_id, amount_cents, *a, **kw):
        return {
            "id": f"cs_test_load_{job_id}",
            "url": f"https://checkout.example.invalid/{job_id}",
            "amount_cents": amount_cents,
            "simulated": False,
            "job_id": job_id,
        }


server.StripeClient = LiveStub
import solvent.agent  # noqa: E402

solvent.agent.StripeClient = LiveStub
_admit = treasury.Treasury.admit_public_job
_n = iter(range(1, 10**9))
treasury.Treasury.admit_public_job = lambda self, job_id, now=None: _admit(
    self, job_id, now=time.time() + next(_n) * 86_400
)

app = server.create_app(fresh=True)
uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning", workers=1)
