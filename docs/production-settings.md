# Production startup checklist

Set ENVIRONMENT=production explicitly. The default is development. Only
development, dev, local and test (case insensitive) skip deployment checks.
Use the same environment for Alembic and the API. Keep the development
Compose stack on your workstation.

## Before switching traffic

- Inject secrets at runtime. Keep them out of source control, image layers,
  command history and logs. Never dump the settings object or environment.
- Set API_KEY_PEPPER to a randomly generated secret of at least 32 characters.
  Keep it consistent across workers. Changing the pepper invalidates existing
  API key hashes. Plan key replacement before rotating it.
- Set ALLOW_PROVIDER_OVERRIDE=false.
- Use a postgresql+asyncpg DATABASE_URL with a host, database, username and
  password. Replace the sample password. Percent-encode reserved characters
  in credentials. Use an authenticated REDIS_URL with redis or rediss and
  a numeric database path such as /0. Omit Redis query strings and fragments.
  Configure encrypted connections for remote databases and Redis separately.
- Configure a real provider with its model. Set OLLAMA_ENABLED=false when
  using cloud providers alone. For OpenAI, Gemini and Anthropic use HTTPS
  base URLs. Ollama and OTLP may also use HTTP on localhost, 127.0.0.1 or
  ::1. Omit credentials, query strings and fragments from these endpoints.
- Run migrations once, start a single instance and check /health/ready.
  Verify a chat request with a provisioned tenant key before scaling out.
  Provider registration alone cannot verify upstream access.

## Troubleshooting

An unsafe configuration error lists the variables to correct. Restart the
process after changing them. The API refuses to start with no configured
providers. The development key script, mock provider, Swagger UI, ReDoc and
OpenAPI endpoint are unavailable outside local modes. Provision tenant keys
through a separate controlled process. Keep administrative and monitoring
endpoints behind appropriate network access controls.
