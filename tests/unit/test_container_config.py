from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_host_demo_stays_loopback_only():
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    assert set(services) == {"postgres", "redis"}
    assert services["postgres"]["ports"] == ["127.0.0.1:5433:5432"]
    assert services["redis"]["ports"] == ["127.0.0.1:6380:6379"]


def test_api_overlay_is_isolated_and_uses_service_addresses():
    api = yaml.safe_load((ROOT / "compose.api.yaml").read_text())["services"]["api"]
    assert api["read_only"] and api["cap_drop"] == ["ALL"]
    assert api["security_opt"] == ["no-new-privileges:true"]
    assert api["ports"] == ["127.0.0.1:8030:8000"]
    assert not {"env_file", "volumes", "privileged"}.intersection(api)
    assert "@postgres:5432/" in api["environment"]["DATABASE_URL"]
    assert api["environment"]["REDIS_URL"] == "redis://redis:6379/0"
    for service in ("postgres", "redis"):
        assert api["depends_on"][service]["condition"] == "service_healthy"
