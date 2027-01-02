# Gateway release checklist

Use a disposable staging environment. Record the candidate commit, image
digest, migration revision and previous working image before changing traffic.

## Verify the candidate

1. Check out the candidate in a clean workspace. Run the following commands
   and stop at the first failure.

   ```powershell
   git rev-parse HEAD
   uv sync --locked
   uv run --locked ruff check app tests scripts/benchmark_gateway.py
   uv run --locked python -m pytest -q -W error::RuntimeWarning
   ```

2. Require passing Gateway CI on both Python versions and Container smoke
   for the candidate. The latter builds the image, checks migrations and
   probes health. Its cleanup deletes Compose volumes, so reserve that
   workflow for isolated runners.
3. Follow the [container demo](containers.md) and the [mock request](../README.md#3-send-a-mock-chat-request)
   with port 8030 for the overlay. Expect a mock echo, one attempt and
   no fallback on a fresh stack. Keep the bearer key out of screenshots.
4. Reproduce the [benchmark](benchmarks/README.md). Reject a run with
   failed requests or mismatched usage counts. Record latency alongside
   concurrency and the test environment.

## Before routing real traffic

- Apply the [production settings](production-settings.md). Verify a database
  backup can be restored. Run Alembic upgrade once against staging and check
  that the previous image can still read and write the migrated schema.
- Check /health/live and /health/ready. With a dedicated staging key and
  approved spend limit, send a real chat request without a provider override.
  Confirm the expected provider, request ID and corresponding SQL usage row.
- Exercise upstream failure in staging with a controlled dependency.
  Verify fallback headers, circuit recovery and tenant isolation.
  Compare error rate, p95 latency and spend against agreed service limits
  under representative load before expanding traffic.

## Rollback

Stop rollout on readiness failures, incorrect routing, missing usage records
or breached service limits. Drain the candidate and restore the previous
image and compatible configuration if schema compatibility was verified.
Otherwise keep writes paused and follow the tested database recovery plan.
Preserve Redis accounting and operation claims. Recheck readiness, one
chat request and its usage row before reopening traffic.
