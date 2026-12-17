"""Unit tests for DICOM-level upgrades: DIMSE+Storage Commitment, STOW-RS, atomic study commit,
in-flight load tracking, data-residency policies, study location index, baseline scorers,
and dynamic DicomModalities rendering."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import fakeredis.aioredis
import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient, ConnectError, Response

import src.edge.forwarder as forwarder_module
import src.orchestrator.main as main_module
import src.orchestrator.scorer as scorer_module
from src.edge.destinations import (
    StorageCommitmentError,
    StowRsRejectedError,
    StowRsResponseError,
    forward_dimse_study,
    forward_stow_rs_instance,
    probe_dimse_echo,
)
from src.edge.transport import DicomSource
from src.orchestrator.baseline_scorers import LeastConnectionsScorer, RoundRobinScorer
from src.orchestrator.main import app
from src.orchestrator.weighted_scorer import WeightedScorer
from src.utils.nodes import load_nodes
from src.utils.render_orthanc_config import (
    enable_dicomweb_plugin,
    inject_dicom_modalities,
    override_dicom_aet,
)

pytestmark = pytest.mark.unit

_API_KEY = "test-api-key"
_ORCH_URL = "http://orchestrator:8000/get-best-node"
_ORCH_START = "http://orchestrator:8000/transfers/start"
_ORCH_FINISH = "http://orchestrator:8000/transfers/finish"
_ORCH_COMMIT = "http://orchestrator:8000/studies/{study_id}/commit"
_EDGE_BASE = "http://edge-orthanc:8042"
_STOW_NODE = {"base": "http://orthanc-us:8042", "ae_title": "Orthanc_US", "auth": ("u", "p")}
_STOW_REFERENCE = {
    "00081150": {"vr": "UI", "Value": ["1.2.840.10008.5.1.4.1.1.7"]},
    "00081155": {"vr": "UI", "Value": ["1.2.3.4"]},
    "00081190": {"vr": "UR"},
}
_STOW_SUCCESS = {
    "00081190": {"vr": "UR"},
    "00081199": {"vr": "SQ", "Value": [_STOW_REFERENCE]},
}


class _MemSource(DicomSource):
    def __init__(self) -> None:
        self.acknowledged: list[str] = []

    async def poll_new(self, client: AsyncClient) -> dict[str, list[str]]:
        return {}

    @asynccontextmanager
    async def open_stream(
        self, client: AsyncClient, instance_id: str
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        async def _body() -> AsyncIterator[bytes]:
            yield f"DICM_{instance_id}".encode()

        yield _body()

    async def acknowledge(self, client: AsyncClient, instance_id: str) -> None:
        self.acknowledged.append(instance_id)


@pytest.fixture
async def fake_redis():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
async def client(fake_redis, monkeypatch):
    monkeypatch.setattr(main_module, "API_KEY", _API_KEY)
    monkeypatch.setattr(main_module, "_redis", fake_redis)
    monkeypatch.setattr(main_module, "AGENT_POLICIES", {})
    monkeypatch.setattr(scorer_module, "_SCORER_INSTANCE", None)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-API-Key": _API_KEY},
    ) as c:
        yield c


# --- 1. Optional Node Registry Fields & Dynamic DicomModalities ---


def test_load_nodes_parses_optional_jurisdiction_and_dicom_fields(monkeypatch):
    monkeypatch.setenv("NODE_US_USER", "u")
    monkeypatch.setenv("NODE_US_PASS", "p")
    monkeypatch.setenv(
        "CLOUD_NODES",
        json.dumps(
            [
                {
                    "name": "us-east1",
                    "base": "https://orthanc-us:8042",
                    "ae_title": "Orthanc_US",
                    "auth_env": "NODE_US",
                    "jurisdiction": "US",
                    "dicom_host": "orthanc-us",
                    "dicom_port": 4242,
                }
            ]
        ),
    )
    cfg = load_nodes()["us-east1"]
    assert cfg["jurisdiction"] == "US"
    assert cfg["dicom_host"] == "orthanc-us"
    assert cfg["dicom_port"] == 4242


def test_inject_dicom_modalities_adds_tls_and_storage_commitment():
    rendered = json.dumps({"Name": "Orthanc_Edge"})
    nodes_json = json.dumps(
        [
            {
                "name": "us-east1",
                "base": "https://orthanc-us:8042",
                "ae_title": "Orthanc_US",
                "auth_env": "NODE_US",
                "dicom_port": 4242,
            }
        ]
    )
    out = json.loads(inject_dicom_modalities(rendered, nodes_json))
    mod = out["DicomModalities"]["us-east1"]
    assert mod == {
        "AET": "Orthanc_US",
        "Host": "orthanc-us",
        "Port": 4242,
        "UseDicomTls": True,
        "AllowStorageCommitment": True,
    }


def test_override_dicom_aet_and_enable_dicomweb_plugin(tmp_path):
    base = json.dumps({"Name": "Orthanc_Edge", "DicomAet": "Orthanc_Edge"})
    updated = json.loads(override_dicom_aet(base, "Orthanc_Edge2"))
    assert updated["Name"] == "Orthanc_Edge2"
    assert updated["DicomAet"] == "Orthanc_Edge2"

    fake_so = tmp_path / "libOrthancDicomWeb.so"
    fake_so.write_bytes(b"")
    with_plugin = json.loads(enable_dicomweb_plugin(base, candidates=(str(fake_so),)))
    assert with_plugin["Plugins"] == [str(fake_so)]
    assert with_plugin["DicomWeb"]["Enable"] is True
    assert enable_dicomweb_plugin(base, candidates=("/nonexistent/libOrthancDicomWeb.so",)) == base


# --- 2. In-Flight Ingestion Load & Baseline Scorers ---


def test_weighted_scorer_combines_jobs_and_inflight_uploads():
    scorer = WeightedScorer(w_queue=0.5, w_disk=0.15, w_rtt=0.35)
    idle = {"queue_size": 0, "inflight_uploads": 0, "disk_free_mb": 5000, "disk_total_mb": 10000}
    busy = {"queue_size": 0, "inflight_uploads": 8, "disk_free_mb": 5000, "disk_total_mb": 10000}
    assert scorer.score(idle) > scorer.score(busy)


def test_baseline_scorers_round_robin_and_least_connections():
    rr = RoundRobinScorer()
    n1 = {"node_id": "us-east1", "queue_size": 0, "inflight_uploads": 0}
    n2 = {"node_id": "eu-west1", "queue_size": 0, "inflight_uploads": 0}
    first = max([n1, n2], key=rr.score)["node_id"]
    rr.record_selection(first)
    second = max([n1, n2], key=rr.score)["node_id"]
    assert first != second

    lc = LeastConnectionsScorer()
    assert lc.score({"queue_size": 0, "inflight_uploads": 1}) > lc.score(
        {"queue_size": 0, "inflight_uploads": 5}
    )


async def test_inflight_transfer_leases_affect_routing_decision(client, fake_redis):
    us = {
        "node_id": "us-east1",
        "ae_title": "Orthanc_US",
        "base_url": "https://orthanc-us:8042",
        "queue_size": 0,
        "disk_free_mb": 9000.0,
        "disk_total_mb": 10000,
        "healthy": True,
        "ts": "2026-11-27T00:00:00+00:00",
    }
    eu = {**us, "node_id": "eu-west1", "ae_title": "Orthanc_EU"}
    await fake_redis.set("node:us-east1", json.dumps(us))
    await fake_redis.set("node:eu-west1", json.dumps(eu))
    await fake_redis.set("rtt:test-agent", json.dumps({"us-east1": 50.0, "eu-west1": 50.0}))

    # Register 2 active uploads on us-east1 -> eu-west1 should now score higher.
    for sid in ("s1", "s2"):
        r = await client.post(
            "/transfers/start",
            json={"agent_id": "test-agent", "node_id": "us-east1", "study_id": sid},
        )
        assert r.status_code == 204

    best = (await client.get("/get-best-node", params={"agent_id": "test-agent"})).json()
    assert best["node_id"] == "eu-west1"

    # Finish both transfers on us-east1 -> inflight returns to 0.
    for sid in ("s1", "s2"):
        r = await client.post(
            "/transfers/finish",
            json={"agent_id": "test-agent", "node_id": "us-east1", "study_id": sid},
        )
        assert r.status_code == 204

    nodes = {n["node_id"]: n for n in (await client.get("/nodes")).json()}
    assert nodes["us-east1"]["inflight_uploads"] == 0


# --- 3. Data-Residency Policy & Study Location Index ---


async def test_data_residency_policy_restricts_routing_by_jurisdiction(client, fake_redis):
    us = {
        "node_id": "us-east1",
        "ae_title": "Orthanc_US",
        "base_url": "https://orthanc-us:8042",
        "queue_size": 0,
        "jurisdiction": "US",
        "healthy": True,
        "ts": "2026-11-27T00:00:00+00:00",
    }
    eu = {
        **us,
        "node_id": "eu-west1",
        "ae_title": "Orthanc_EU",
        "queue_size": 50,
        "jurisdiction": "EU",
    }
    await fake_redis.set("node:us-east1", json.dumps(us))
    await fake_redis.set("node:eu-west1", json.dumps(eu))

    resp = await client.get(
        "/get-best-node",
        params={"agent_id": "eu-hospital", "jurisdiction": "EU"},
    )
    assert resp.status_code == 200
    assert resp.json()["node_id"] == "eu-west1"

    # Disallowed jurisdiction with no matching healthy node returns 503 (never leaks PHI).
    resp_none = await client.get(
        "/get-best-node",
        params={"agent_id": "eu-hospital", "jurisdiction": "CA"},
    )
    assert resp_none.status_code == 503


async def test_study_location_index_and_commit_endpoint(client, fake_redis):
    r = await client.post(
        "/studies/study-42/commit",
        json={
            "agent_id": "agent-001",
            "node_id": "us-east1",
            "transport": "dimse",
            "storage_committed": True,
            "instance_count": 120,
        },
    )
    assert r.status_code == 200
    loc = (await client.get("/studies/study-42/location")).json()
    assert loc["node_id"] == "us-east1"
    assert loc["transport"] == "dimse"
    assert loc["storage_committed"] is True
    assert loc["instance_count"] == 120

    all_studies = (await client.get("/studies")).json()
    assert any(s["study_id"] == "study-42" for s in all_studies)


async def test_dicom_rtt_heartbeat_preferred_in_auto_mode(client, fake_redis):
    us = {
        "node_id": "us-east1",
        "ae_title": "Orthanc_US",
        "base_url": "https://orthanc-us:8042",
        "queue_size": 0,
        "healthy": True,
        "ts": "2026-11-27T00:00:00+00:00",
    }
    eu = {**us, "node_id": "eu-west1", "ae_title": "Orthanc_EU"}
    await fake_redis.set("node:us-east1", json.dumps(us))
    await fake_redis.set("node:eu-west1", json.dumps(eu))

    hb = await client.post(
        "/heartbeat",
        json={
            "agent_id": "agent-001",
            "rtt_dict": {"us-east1": 50.0, "eu-west1": 50.0},
            "dicom_rtt_dict": {"us-east1": 400.0, "eu-west1": 20.0},
            "throughput_mbps_dict": {"us-east1": 5.0, "eu-west1": 45.0},
            "probe_mode": "hybrid",
        },
    )
    assert hb.status_code == 204
    best = (await client.get("/get-best-node", params={"agent_id": "agent-001"})).json()
    assert best["node_id"] == "eu-west1"
    assert best["dicom_rtt_ms"] == 20.0
    assert best["throughput_mbps"] == 45.0


@pytest.mark.parametrize(
    ("samples", "expected_mbps"),
    [
        pytest.param([(1024, 1.0)], 0.0009765625, id="small-upload"),
        pytest.param([(65536, 64.0)], 0.0009765625, id="slow-upload"),
        pytest.param([(4096, 1.0), (1024, 1.0)], 0.00302734375, id="smoothed-small-uploads"),
        pytest.param([(1048576, 1.0), (3145728, 1.0)], 1.6, id="normal-throughput"),
    ],
)
async def test_measured_throughput_keeps_heartbeats_valid(
    client, fake_redis, monkeypatch, samples, expected_mbps
):
    monkeypatch.setattr(forwarder_module, "_node_throughput_mbps", {})
    await fake_redis.set("rtt:test-agent", json.dumps({"us-east1": 10.0}))
    for bytes_sent, elapsed_s in samples:
        forwarder_module._update_throughput_ewma("us-east1", bytes_sent, elapsed_s)

    response = await client.post(
        "/heartbeat",
        json={
            "agent_id": "test-agent",
            "rtt_dict": {"us-east1": 125.0},
            "throughput_mbps_dict": forwarder_module._node_throughput_mbps,
        },
    )

    assert response.status_code == 204, response.text
    assert json.loads(await fake_redis.get("rtt:test-agent")) == {"us-east1": 125.0}
    stored_throughput = json.loads(await fake_redis.get("throughput:test-agent"))
    assert stored_throughput["us-east1"] == pytest.approx(expected_mbps, rel=1e-12)


# --- 4. Edge Transports (STOW-RS, DIMSE + Storage Commitment, Atomic Study Commit) ---


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(Response(200, content=b""), id="empty-200"),
        pytest.param(Response(202, content=b""), id="empty-202"),
        pytest.param(Response(200, text="<html>proxy error</html>"), id="invalid-json"),
        pytest.param(Response(200, content=b"null"), id="null-json"),
        pytest.param(Response(200, json=[]), id="array-json"),
        pytest.param(Response(200, json={}), id="missing-reference"),
        pytest.param(Response(200, json={"00081199": {"vr": "SQ"}}), id="empty-reference"),
        pytest.param(
            Response(200, json={"00081199": {"vr": "SQ", "Value": [{}]}}),
            id="missing-sop-identifiers",
        ),
        pytest.param(
            Response(
                200, json={"00081199": {"vr": "SQ", "Value": [_STOW_REFERENCE, _STOW_REFERENCE]}}
            ),
            id="multiple-references-for-one-instance",
        ),
    ],
)
@respx.mock
async def test_stow_rs_requires_storage_acknowledgement(response):
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(return_value=response)

    async with AsyncClient() as client:
        with pytest.raises(StowRsResponseError, match="STOW-RS"):
            await forward_stow_rs_instance(client, _MemSource(), "inst1", _STOW_NODE)


@pytest.mark.parametrize("tag", ["00081198", "0008119A", "00081199"])
@pytest.mark.parametrize(
    "sequence", [None, {"vr": "SQ", "Value": "invalid"}, {"vr": "SQ", "Value": [None]}]
)
@respx.mock
async def test_stow_rs_rejects_malformed_response_sequences(tag, sequence):
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(200, json={**_STOW_SUCCESS, tag: sequence})
    )

    async with AsyncClient() as client:
        with pytest.raises(StowRsResponseError, match="STOW-RS"):
            await forward_stow_rs_instance(client, _MemSource(), "inst1", _STOW_NODE)


@pytest.mark.parametrize("tag", ["00081198", "0008119A", "00081199"])
@pytest.mark.parametrize(
    ("field", "value"),
    [("vr", None), ("vr", "OB"), ("InlineBinary", "YQ=="), ("BulkDataURI", "https://node/bulk")],
)
@respx.mock
async def test_stow_rs_rejects_invalid_sequence_representations(tag, field, value):
    sequence = {"vr": "SQ", "Value": [_STOW_REFERENCE] if tag == "00081199" else []}
    sequence[field] = value
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(202, json={**_STOW_SUCCESS, tag: sequence})
    )

    async with AsyncClient() as client:
        with pytest.raises(StowRsResponseError):
            await forward_stow_rs_instance(client, _MemSource(), "inst1", _STOW_NODE)


@pytest.mark.parametrize("tag", ["00081150", "00081155"])
@pytest.mark.parametrize(
    ("field", "value"),
    [("vr", None), ("vr", "LO"), ("InlineBinary", "YQ=="), ("BulkDataURI", "https://node/bulk")],
)
@respx.mock
async def test_stow_rs_rejects_invalid_uid_representations(tag, field, value):
    attribute = {**_STOW_REFERENCE[tag], field: value}
    reference = {**_STOW_REFERENCE, tag: attribute}
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(202, json={"00081199": {"vr": "SQ", "Value": [reference]}})
    )

    async with AsyncClient() as client:
        with pytest.raises(StowRsResponseError):
            await forward_stow_rs_instance(client, _MemSource(), "inst1", _STOW_NODE)


@pytest.mark.parametrize("tag", ["00081150", "00081155"])
@pytest.mark.parametrize(
    "attribute",
    [
        None,
        {"vr": "UI", "Value": []},
        {"vr": "UI", "Value": [""]},
        {"vr": "UI", "Value": [123]},
        {"vr": "UI", "Value": ["unknown"]},
        {"vr": "UI", "Value": ["1..2"]},
        {"vr": "UI", "Value": ["1.02.3"]},
        {"vr": "UI", "Value": ["1.2."]},
        {"vr": "UI", "Value": ["1.2\n"]},
        {"vr": "UI", "Value": ["\u0661.\u0662"]},
        {"vr": "UI", "Value": ["2.25." + "1" * 60]},
    ],
)
@respx.mock
async def test_stow_rs_requires_sop_identifiers_in_storage_reference(tag, attribute):
    reference = {**_STOW_REFERENCE, tag: attribute}
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(200, json={"00081199": {"vr": "SQ", "Value": [reference]}})
    )

    async with AsyncClient() as client:
        with pytest.raises(StowRsResponseError, match="STOW-RS"):
            await forward_stow_rs_instance(client, _MemSource(), "inst1", _STOW_NODE)


@pytest.mark.parametrize("sop_uid", ["0.1.0", "1.2.3.4", "2.25." + "1" * 59])
@respx.mock
async def test_stow_rs_accepts_valid_uid_syntax(sop_uid):
    reference = {**_STOW_REFERENCE, "00081155": {"vr": "UI", "Value": [sop_uid]}}
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(200, json={"00081199": {"vr": "SQ", "Value": [reference]}})
    )

    async with AsyncClient() as client:
        result = await forward_stow_rs_instance(client, _MemSource(), "inst1", _STOW_NODE)

    assert result == len(b"DICM_inst1")


@pytest.mark.parametrize("tag", ["00081198", "0008119A"])
@pytest.mark.parametrize("status_code", [200, 202])
@respx.mock
async def test_stow_rs_detects_storage_failures_even_with_a_success_reference(tag, status_code):
    failure = {"00081197": {"vr": "US", "Value": [0xA900]}}
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(
            status_code, json={**_STOW_SUCCESS, tag: {"vr": "SQ", "Value": [failure]}}
        )
    )

    async with AsyncClient() as client:
        with pytest.raises(StowRsRejectedError):
            await forward_stow_rs_instance(client, _MemSource(), "inst1", _STOW_NODE)


@pytest.fixture
def stow_forwarder(monkeypatch):
    monkeypatch.setattr(forwarder_module, "ORCH_URL", _ORCH_URL)
    monkeypatch.setattr(forwarder_module, "CLOUD_NODES", {"us-east1": _STOW_NODE})
    monkeypatch.setattr(forwarder_module, "FORWARDER_TRANSPORT", "stow-rs")
    monkeypatch.setattr(forwarder_module, "REPORT_INFLIGHT", False)
    monkeypatch.setattr(forwarder_module, "_pending_ack", set())
    monkeypatch.setattr(forwarder_module, "_rejected", {})
    monkeypatch.setattr(forwarder_module, "_probe_failed", set())
    monkeypatch.setattr(forwarder_module, "_node_slots", {})


@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("invalid_body", [b"", b"<html>proxy error</html>"])
@respx.mock
async def test_stow_rs_keeps_unconfirmed_instances_and_retries_next_poll(
    stow_forwarder, monkeypatch, atomic, invalid_body
):
    monkeypatch.setattr(forwarder_module, "STUDY_ATOMIC_COMMIT", atomic)
    respx.get(_ORCH_URL).mock(return_value=Response(200, json={"node_id": "us-east1"}))
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        side_effect=[Response(202, content=invalid_body), Response(200, json=_STOW_SUCCESS)]
    )
    source = _MemSource()

    async with AsyncClient() as client:
        await forwarder_module.route_study(client, source, "study-stow", ["inst1"])
        assert source.acknowledged == []

        await forwarder_module.route_study(client, source, "study-stow", ["inst1"])
        assert source.acknowledged == ["inst1"]


@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("status_code", [200, 202])
@respx.mock
async def test_stow_rs_acknowledges_confirmed_storage_including_warnings(
    stow_forwarder, monkeypatch, atomic, status_code
):
    monkeypatch.setattr(forwarder_module, "STUDY_ATOMIC_COMMIT", atomic)
    reference = {**_STOW_REFERENCE, "00081196": {"vr": "US", "Value": [0xB000]}}
    respx.get(_ORCH_URL).mock(return_value=Response(200, json={"node_id": "us-east1"}))
    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(
            status_code,
            json={
                "00081198": {"vr": "SQ"},
                "0008119A": {"vr": "SQ", "Value": []},
                "00081199": {"vr": "SQ", "Value": [reference]},
            },
        )
    )
    source = _MemSource()

    async with AsyncClient() as client:
        await forwarder_module.route_study(client, source, "study-stow", ["inst1"])

    assert source.acknowledged == ["inst1"]


@respx.mock
@pytest.mark.asyncio
async def test_stow_rs_transport_sends_multipart_and_detects_failures():
    node_cfg = {"base": "http://orthanc-us:8042", "ae_title": "Orthanc_US", "auth": ("u", "p")}
    route = respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(200, json=_STOW_SUCCESS)
    )
    async with AsyncClient() as c:
        nbytes = await forward_stow_rs_instance(c, _MemSource(), "inst1", node_cfg)
    assert nbytes == len(b"DICM_inst1")
    assert (
        'multipart/related; type="application/dicom"'
        in route.calls[0].request.headers["content-type"]
    )

    respx.post("http://orthanc-us:8042/dicom-web/studies").mock(
        return_value=Response(
            200,
            json={
                "00081198": {"vr": "SQ", "Value": [{"00081197": {"vr": "US", "Value": [0xA900]}}]}
            },
        )
    )
    async with AsyncClient() as c:
        with pytest.raises(StowRsRejectedError):
            await forward_stow_rs_instance(c, _MemSource(), "inst1", node_cfg)


@respx.mock
@pytest.mark.asyncio
async def test_dimse_store_and_storage_commitment_succeeds_and_rejects_failures():
    respx.post(f"{_EDGE_BASE}/modalities/us-east1/store").mock(return_value=Response(200, json={}))
    respx.post(f"{_EDGE_BASE}/modalities/us-east1/storage-commitment").mock(
        return_value=Response(200, json={"ID": "tx-123"})
    )
    respx.get(f"{_EDGE_BASE}/storage-commitment/tx-123").mock(
        side_effect=[
            Response(200, json={"Status": "Pending"}),
            Response(200, json={"Status": "Success", "Success": [{"SOPInstanceUID": "1.2"}]}),
        ]
    )
    async with AsyncClient() as c:
        committed = await forward_dimse_study(
            c, _EDGE_BASE, ("u", "p"), "us-east1", ["i1", "i2"], sc_poll_interval_s=0.01
        )
    assert committed is True

    respx.get(f"{_EDGE_BASE}/storage-commitment/tx-123").mock(
        return_value=Response(200, json={"Status": "Failure"})
    )
    async with AsyncClient() as c:
        with pytest.raises(StorageCommitmentError):
            await forward_dimse_study(
                c, _EDGE_BASE, ("u", "p"), "us-east1", ["i1"], sc_poll_interval_s=0.01
            )


@respx.mock
@pytest.mark.asyncio
async def test_probe_dimse_echo_returns_positive_rtt():
    respx.post(f"{_EDGE_BASE}/modalities/us-east1/echo").mock(return_value=Response(200, json={}))
    async with AsyncClient() as c:
        rtt = await probe_dimse_echo(c, _EDGE_BASE, ("u", "p"), "us-east1")
    assert rtt >= 0.0


@respx.mock
@pytest.mark.asyncio
async def test_atomic_study_commit_replays_full_study_on_mid_transfer_failover(monkeypatch):
    """When STUDY_ATOMIC_COMMIT is true and us-east1 fails on slice 2 of 3, eu-west1 receives
    all 3 slices (zero split study) and edge copies are deleted only after all 3 succeed."""
    nodes = {
        "us-east1": {"base": "http://orthanc-us:8042", "ae_title": "US", "auth": ("u", "p")},
        "eu-west1": {"base": "http://orthanc-eu:8042", "ae_title": "EU", "auth": ("u", "p")},
    }
    monkeypatch.setattr(forwarder_module, "ORCH_URL", _ORCH_URL)
    monkeypatch.setattr(forwarder_module, "CLOUD_NODES", nodes)
    monkeypatch.setattr(forwarder_module, "FORWARDER_TRANSPORT", "rest")
    monkeypatch.setattr(forwarder_module, "STUDY_ATOMIC_COMMIT", True)
    monkeypatch.setattr(forwarder_module, "MAX_UPLOADS_PER_NODE", 2)
    monkeypatch.setattr(forwarder_module, "REPORT_INFLIGHT", False)

    def _pick(req: httpx.Request) -> Response:
        excl = req.url.params.get_list("exclude")
        nid = "eu-west1" if "us-east1" in excl else "us-east1"
        return Response(200, json={"node_id": nid, "score": 0.8})

    respx.get(_ORCH_URL).mock(side_effect=_pick)
    us_post = respx.post("http://orthanc-us:8042/instances").mock(
        side_effect=[Response(200, json={"ID": "ok"}), ConnectError("node died mid-study")]
    )
    eu_post = respx.post("http://orthanc-eu:8042/instances").mock(
        return_value=Response(200, json={"ID": "ok"})
    )

    source = _MemSource()
    async with AsyncClient() as c:
        await forwarder_module.route_study(c, source, "study-atomic", ["i1", "i2", "i3"])

    assert us_post.call_count == 2
    assert eu_post.call_count == 3  # Replayed i1, i2, i3 completely -> no split study
    assert source.acknowledged == ["i1", "i2", "i3"]
