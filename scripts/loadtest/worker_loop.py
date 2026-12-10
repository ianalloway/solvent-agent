"""The real worker loop, polling fast, with the same Stripe stub as serve_stub.py."""

import solvent.agent
from solvent.stripe_client import StripeClient
from solvent.worker import run_worker


class LiveStub(StripeClient):
    def __init__(self):
        super().__init__()
        self.live = True
        self.webhook_secret = "whsec_load_secret"


solvent.agent.StripeClient = LiveStub
run_worker(poll_interval=0.2)
