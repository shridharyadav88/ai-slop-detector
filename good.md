# Why our p95 checkout latency dropped 38% after moving off Redis locks

By Priya Nair, 2026-11-18. I am a backend engineer with 6 years on payments infra.

We measured checkout p95 at 840ms over 14 days (n=2.1M requests) before the change.
Lock contention on the Redis cart key caused 310ms of that. I profiled with
py-spy and found 62% of worker time blocked on `SET NX EX` retries.

We deployed a Postgres advisory-lock path behind a flag on 2026-10-02 and
ramped 5% -> 50% -> 100% over 9 days. p95 fell to 520ms. One failure: at 50%
we saw deadlocks between the coupon job and the cart writer; we fixed it by
ordering lock acquisition (cart, then coupon). Trade-off: advisory locks do
not survive failover, so during a failover window two writers can proceed;
we accept that because checkout is idempotent via the dedupe key.

Method and data: bench harness at https://github.com/example/checkout-bench,
analysis notebook, plus prior art in https://arxiv.org/abs/1901.00001 and the
Postgres docs https://www.postgresql.org/docs/current/explicit-locking.html.
Raw numbers: https://doi.org/10.0000/example.2026. Full writeup of the failed
first attempt (Redis Redlock, +12% latency) is in section 4.
