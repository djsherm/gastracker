from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_compose_has_isolated_services_and_health_checks():
    compose = (ROOT / "compose.yaml").read_text()

    for service in ("web:", "ingest:", "worker:", "migrate:"):
        assert service in compose
    assert compose.count("healthcheck:") == 3


def test_compose_ingest_is_loopback_only():
    compose = (ROOT / "compose.yaml").read_text()

    assert "127.0.0.1:${INGEST_HOST_PORT:-8765}:8765" in compose
    assert "- inbox-data:/data/inbox" in compose


def test_compose_database_volumes_are_separated():
    compose = (ROOT / "compose.yaml").read_text()

    assert "- gas-data:/data/gas" in compose
    assert "- inbox-data:/data/inbox" in compose
    web_section = compose.split("  ingest:", 1)[0]
    assert "inbox-data:" not in web_section
