"""Regression for an HTTP probe disconnect during a real telemetry profile."""

import asyncio
import os
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("permanent", [False, True])
def test_probe_disconnect_retries_are_bounded_and_reported(
    isolated_database, monkeypatch, permanent
):
    binary = os.environ.get("AEGIS_SIMULATOR_BINARY")
    if not binary:
        pytest.skip("Set Linux simulator binary for real sustained-profile smoke test")
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from check_sustained_pipeline import profile

    original_get = httpx.AsyncClient.get
    failures = 0
    startup_or_other_transport_failures = 0

    async def disconnect(self, url, *args, **kwargs):
        nonlocal failures, startup_or_other_transport_failures
        if str(url).endswith("/latest") and (permanent or failures == 0):
            failures += 1
            raise httpx.RemoteProtocolError("synthetic_probe_disconnect")
        try:
            return await original_get(self, url, *args, **kwargs)
        except httpx.TransportError:
            startup_or_other_transport_failures += 1
            raise

    monkeypatch.setattr(httpx.AsyncClient, "get", disconnect)
    values = {
        "AEGIS_DATABASE_URL": isolated_database.render_as_string(hide_password=False),
        "AEGIS_SPACECRAFT_TOKEN": "synthetic-sustained-harness-token-00000000",
    }
    if permanent:
        with pytest.raises(httpx.RemoteProtocolError, match="synthetic"):
            asyncio.run(profile(Path(binary), values, 10, 20))
        assert failures == 2
    else:
        report = asyncio.run(profile(Path(binary), values, 10, 20))
        assert report["generated"] == report["persisted"] == 20
        assert report["missing_generated_ids"] == 0
        assert failures == 1
        assert report["harness_counters"]["http_transport_failures"] == (
            startup_or_other_transport_failures + failures
        )
        assert report["harness_counters"]["http_request_retries"] >= 1
