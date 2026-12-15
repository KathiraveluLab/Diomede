"""Round-robin routing must account for the node actually returned after affinity."""

import asyncio
import json

import fakeredis.aioredis
import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

import src.orchestrator.main as main_module
import src.orchestrator.scorer as scorer_module

pytestmark = pytest.mark.unit


@pytest.fixture
async def fake_redis():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    for node_id in ("us-east1", "eu-west1"):
        await redis.set(
            f"node:{node_id}",
            json.dumps(
                {
                    "node_id": node_id,
                    "ae_title": "TEST",
                    "base_url": f"https://{node_id}:8042",
                    "healthy": True,
                    "ts": "2026-12-15T00:00:00+00:00",
                }
            ),
        )
    yield redis
    await redis.aclose()


@pytest.fixture
async def client(fake_redis, monkeypatch):
    monkeypatch.setenv("SCORER", "round_robin")
    monkeypatch.setattr(scorer_module, "_SCORER_INSTANCE", None)
    monkeypatch.setattr(main_module, "_redis", fake_redis)
    monkeypatch.setattr(main_module, "API_KEY", "test-key")
    monkeypatch.setattr(main_module, "AGENT_POLICIES", {})
    async with AsyncClient(
        transport=ASGITransport(app=main_module.app),
        base_url="http://test",
        headers={"X-API-Key": "test-key"},
    ) as http_client:
        yield http_client


async def _destination(client, **params):
    response = await client.get("/get-best-node", params={"agent_id": "test-agent", **params})
    assert response.status_code == 200, response.text
    return response.json()["node_id"]


async def test_round_robin_rotates_without_study_affinity(client):
    destinations = [await _destination(client) for _ in range(4)]

    assert destinations == ["us-east1", "eu-west1", "us-east1", "eu-west1"]


async def test_repeated_studies_count_the_pinned_destination(client):
    destinations = [
        await _destination(client, study_id=study_id)
        for study_id in ("study-1", "study-1", "study-2", "study-2", "study-3")
    ]

    assert destinations == ["us-east1", "us-east1", "eu-west1", "eu-west1", "us-east1"]


async def test_existing_pin_counts_the_returned_node(client, fake_redis):
    await fake_redis.set("study:existing", "eu-west1")

    assert await _destination(client, study_id="existing") == "eu-west1"
    assert await _destination(client, study_id="new-study") == "us-east1"


async def test_competing_pin_counts_the_first_writers_destination(client, fake_redis, monkeypatch):
    original_set = fake_redis.set

    async def another_agent_wins(name, value, **kwargs):
        if name == "study:contested" and kwargs.get("nx"):
            await original_set(name, "eu-west1")
        return await original_set(name, value, **kwargs)

    monkeypatch.setattr(fake_redis, "set", another_agent_wins)

    assert await _destination(client, study_id="contested") == "eu-west1"
    assert await _destination(client) == "us-east1"


async def test_failed_pin_read_does_not_advance_round_robin(client, fake_redis, monkeypatch):
    original_get = fake_redis.get

    async def fail_pin_read(name):
        if name == "study:unavailable":
            raise RedisConnectionError("Redis disconnected during pin lookup")
        return await original_get(name)

    monkeypatch.setattr(fake_redis, "get", fail_pin_read)
    response = await client.get(
        "/get-best-node", params={"agent_id": "test-agent", "study_id": "unavailable"}
    )

    assert response.status_code == 503
    assert await _destination(client) == "us-east1"


async def test_overlapping_study_requests_keep_round_robin_rotation(
    client, fake_redis, monkeypatch
):
    first_lookup_started = asyncio.Event()
    release_first_lookup = asyncio.Event()
    original_get = fake_redis.get
    original_mget = fake_redis.mget

    async def delayed_first_pin_read(name):
        if name == "study:parallel-1":
            first_lookup_started.set()
            await release_first_lookup.wait()
        return await original_get(name)

    async def release_after_second_rtt(*args, **kwargs):
        result = await original_mget(*args, **kwargs)
        if args[0] == "rtt:second-agent":
            release_first_lookup.set()
        return result

    monkeypatch.setattr(fake_redis, "get", delayed_first_pin_read)
    monkeypatch.setattr(fake_redis, "mget", release_after_second_rtt)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(_destination(client, study_id="parallel-1"))
        await first_lookup_started.wait()
        second = tasks.create_task(
            _destination(client, agent_id="second-agent", study_id="parallel-2")
        )

    assert [first.result(), second.result()] == ["us-east1", "eu-west1"]
