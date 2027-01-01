# Run the gateway in Docker

The base Compose file still runs only PostgreSQL and Redis. The optional
overlay runs the local mock on loopback port 8030 and uses the same database
and volumes as the existing demo. It uses development credentials. Use a fresh
local database or back up existing data before upgrading. Stop a running API
before applying migrations. Do not use the demo overlay for production.

From PowerShell in the repository root with Docker Desktop running Linux containers:

```powershell
$stack = @("compose", "-f", "docker-compose.yml", "-f", "compose.api.yaml")
docker @stack config --quiet
docker @stack build api
docker @stack up -d --wait postgres redis
docker @stack run --rm --no-deps api python -m alembic upgrade head
docker @stack up -d --wait api
Invoke-RestMethod http://127.0.0.1:8030/health/ready
```

Stop if any command fails. For logs use `docker @stack logs api`. Run
`docker @stack down` to stop this demo and retain its named volumes.
The API uses internal service addresses. The overlay does not load your host
.env into the API. For a local chat key use the README seed command on the host
with the demo database and default development pepper. Change the demo client
base URL to http://127.0.0.1:8030. The image omits development scripts.

## Deployment checklist

Build the runtime with `docker build -t llm-gateway:local .`. The image runs
one worker as UID 10001 with an internal port of 8000. Inject configuration
through your deployment platform, including ENVIRONMENT=production,
ALLOW_PROVIDER_OVERRIDE=false, a private API_KEY_PEPPER, DATABASE_URL,
REDIS_URL and real provider credentials. Keep secrets out of build arguments
and images. Use a trusted TLS ingress and restrict network access to data stores.

Run `python -m alembic upgrade head` once as a separate release job using
the same image and database. Coordinate backups and migration compatibility
before rolling out workers. Check /health/live for process health and
/health/ready for dependency readiness. Readiness cannot confirm upstream
credentials or schema compatibility. Run an authenticated smoke request before
directing traffic. Keep the previous image available for rollback.

For a disposable Docker host, `bash scripts/check_container.sh` builds the
image, migrates the demo database, checks the schema and verifies the runtime
user and health endpoints. It leaves the stack running for inspection.
