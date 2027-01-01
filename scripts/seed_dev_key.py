import asyncio

from sqlalchemy import select

from app.core.config import settings
from app.core.security import generate_api_key
from app.db.session import AsyncSessionLocal
from app.models.api_key import ApiKey
from app.models.tenant import Tenant


async def main() -> None:
    if not settings.is_local_environment:
        raise RuntimeError(
            "Development key creation is disabled outside local environments"
        )
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(Tenant).where(Tenant.name == "default-dev-tenant")
        )
        tenant = result.scalar_one_or_none()

        if tenant is None:
            tenant = Tenant(
                name="default-dev-tenant",
                rpm_limit=60,
                tpm_limit=100_000,
                monthly_budget_microdollars=50_000_000,
            )
            session.add(tenant)
            await session.flush()

        generated = generate_api_key(settings.api_key_pepper.get_secret_value())
        api_key = ApiKey(
            tenant_id=tenant.id,
            name="local-dev-key",
            key_prefix=generated.key_prefix,
            key_hash=generated.key_hash,
        )
        session.add(api_key)
        await session.commit()

        print(f"Tenant ID : {tenant.id}")
        print(f"Key Prefix: {generated.key_prefix}")
        print(f"API Key   : {generated.plaintext_key}")


if __name__ == "__main__":
    asyncio.run(main())
