# Setup Guide — Local Test Environment

This guide takes you from a **fresh clone** to a live 6-container Diomede
environment, then through sending real DICOM studies, simulating WAN latency,
watching a failover, and running the test suite.

Follow the steps in order — each one builds on the previous. By the end you can:

- Run every code snippet against live Orthanc instances
- Watch routing decisions happen in real time
- Kill a node mid-transfer to verify failover
- Inject realistic WAN latency with `tc netem`

---

## Topology

| Container | Role | Host ports (REST · DICOM) |
|---|---|---|
| `orthanc-us` | Cloud PACS node (GCP us-east1) | 8042 · 4242 |
| `orthanc-eu` | Cloud PACS node (GCP eu-west1) | 8043 · 4243 |
| `orthanc-asia` | Cloud PACS node (GCP asia-northeast1) | 8044 · 4244 |
| `orthanc-af` | Cloud PACS node (GCP af-south1) | 8045 · 4245 |
| `orchestrator` | FastAPI Orchestrator | 8000 |
| `redis` | Redis node registry (AOF persistence) | internal only |
| `telemetry-daemon` | Telemetry Daemon | internal only |
| `agent-001` | Edge Orthanc + Forwarder Daemon (co-located) | 8046 · 4246 |

The orchestrator side runs as three containers on the same host, so Docker can
restart each process on its own:

- `redis` — node registry; keys have a **30 s TTL** (an expired key means a
  dead node). AOF persistence on the `redis-data` volume, reachable only on the
  internal `diomede-net` network (no port published to the host).
- `telemetry-daemon` — `daemon.py`, the async Telemetry Daemon; polls all four
  cloud Orthanc nodes **every 10 s** and writes JSON heartbeats to Redis.
- `orchestrator` — `main.py` (via `uvicorn`), the FastAPI Orchestrator; reads Redis
  and serves `GET /get-best-node`, `POST /heartbeat`, `GET /nodes` over HTTPS.

The **edge agent** is a single container running two co-located processes:

- **Edge Orthanc** — standard Orthanc PACS; legacy scanners (or the simulator
  scripts) send DICOM C-STORE here on port 4246.
- **Forwarder Daemon** (`forwarder.py`) — polls Orthanc's `/changes` every 5 s on
  `localhost:8042`, downloads new instances, queries the Orchestrator, forwards to
  the winning cloud node, and deletes the local copy. It also probes each cloud
  node's RTT **once per hour** and reports it via `POST /heartbeat`.

Both processes in a container share one network namespace, so they talk to their
co-located Orthanc on `localhost` with zero network hops — mirroring the
production VMs.

---

## Step 1 — Prerequisites

- Docker Desktop ≥ 4.x (macOS/Windows) **or** Docker Engine + Compose plugin (Linux).
  `docker compose version` should print `v2.x`.
- Python 3.12+ on your host.
- `git`, `bash`, and `openssl` (already present on macOS/Linux).

## Step 2 — Clone the repository

```bash
git clone https://github.com/KathiraveluLab/Diomede.git
cd Diomede
```

## Step 3 — Create the Python environment

Unit tests, linting, and the simulator scripts run from your host, so set up a
virtual environment and install the package in editable mode.

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -e ".[orchestrator,edge,scripts,test,dev]"
```

The `-e` (editable) flag installs the package so Python imports resolve directly
from your working directory — edits to source files take effect immediately
without reinstalling. The groups after the dot pull in optional dependencies:

- `orchestrator` — fastapi, uvicorn, redis, httpx, pydantic
- `edge` — httpx
- `scripts` — httpx, pydicom, pynetdicom, python-dotenv (for the simulator scripts)
- `test` — pytest, fakeredis, respx, pytest-cov, and friends
- `dev` — ruff, mypy, pre-commit
- `load` — locust (add `,load` if you plan to run the load tests in Step 11)

## Step 4 — Configure `.env`

The Orthanc nodes and the orchestrator read their secrets from `.env`. Copy the
template and set real values **before starting any container** — Docker Compose
interpolates these variables at startup.

```bash
cp .env.example .env
```

Open `.env` and replace every `CHANGE_IN_PRODUCTION` with a strong value:

```ini
ORTHANC_USER=orthanc
ORTHANC_PASSWORD=your-strong-password-here
ORCHESTRATOR_API_KEY=your-strong-api-key-here
```

- **`ORTHANC_PASSWORD`** — the templates in `config/orthanc/*.template.json`
  substitute `${ORTHANC_USER}` / `${ORTHANC_PASSWORD}` at container startup, so
  every Orthanc node shares the same credentials from this one file.
- **`ORCHESTRATOR_API_KEY`** — required by both the Orchestrator (enforced on every
  endpoint) and the Forwarder (sent as `X-API-Key`). Both services fail fast at
  startup if it is missing.

- **`STUDY_AFFINITY_TTL_S`** (optional, default `3600`) — how long the
  Orchestrator keeps a study pinned to its node after the last routing request
  for that study (see *Study affinity* in `docs/architecture.md`).
- **`FORWARDER_WAIT_FOR_STABLE_STUDY`** (optional, default `false`) — set to `true`
  to route a study only after Edge Orthanc marks it stable (no new instance for
  Orthanc's `StableAge`, 60 s by default).
- **`FORWARDER_MAX_UPLOADS_PER_NODE`** (optional, default `4`) — how many files the
  Forwarder uploads to one cloud node at the same time. Studies are routed side by
  side, while the instances of one study still go one after another. Must be at
  least 1; the Forwarder refuses to start otherwise.
- **`RTT_TTL_S`** (optional, default `10800`) — how long an edge agent's RTT
  measurements are kept without a new heartbeat. Keep it above `PROBE_INTERVAL_S`.
- **`W_QUEUE`, `W_DISK`, `W_RTT`** (optional, defaults `0.5`, `0.15`, `0.35`) —
  scoring weights for the Orchestrator. Must be finite, non-negative numbers; the
  Orchestrator refuses to start otherwise.
- **`MIN_FREE_MB`** (optional, default `0`; `.env.example` sets `500`) — a node
  with a storage quota and less free space than this is reported unhealthy by the
  Telemetry Daemon, on top of the built-in rule that a node with under 2% of its
  quota free is unhealthy. `0` turns the extra check off. Must be a finite,
  non-negative number; the daemon refuses to start otherwise.

- **`CLOUD_NODES`** (optional): the cloud nodes as a JSON list. When it is not
  set, the Telemetry Daemon, Orchestrator and Forwarder read `config/nodes.json`,
  which lists the four compose nodes. See [Changing the cloud nodes](#changing-the-cloud-nodes).

`.env` is gitignored and must never be committed.

### Changing the cloud nodes

Each entry in `config/nodes.json` looks like this:

```json
{
  "name": "us-east1",
  "base": "https://orthanc-us:8042",
  "ae_title": "Orthanc_US",
  "auth_env": "NODE_US"
}
```

`auth_env` is the prefix of the variables in `.env` that hold the node's login,
here `NODE_US_USER` and `NODE_US_PASS`, so the list itself has no passwords. After
changing the list, run `docker compose up -d --force-recreate telemetry-daemon
orchestrator agent-001`; a plain `restart` does not pick up a new `CLOUD_NODES`. A
missing login or a bad list stops them at startup with an error that says what to fix.

`docker-compose.yml` still names the node containers from `REGIONn_HOST` and serves
Orthanc on `ORTHANC_HTTPS_PORT`, both from `.env`. The `base` URLs in the list are not
built from those values, so if you change `REGION1_HOST` or `ORTHANC_HTTPS_PORT`, change
the matching `base` in `config/nodes.json` too. Nothing warns you when they differ; the
daemon and forwarder just can't reach the node.

A new node also needs its own service in `docker-compose.yml` and its own
`config/orthanc/<name>.template.json`. Run `scripts/gen_certs.sh` to get its certificate:
it signs one for the host of every node in the list. It also replaces the CA and all the
other certificates, so run `docker compose up -d --force-recreate` for the whole stack
afterwards and copy the new certificates to any node outside it. If it fails, the
existing certificates stay as they were.

To remove a node, also remove its service and its `depends_on` entries, since
`gen_certs.sh` no longer signs a certificate for it. Keep the list in `.env` or
`config/nodes.json` for the compose stack: a `CLOUD_NODES` set only in your shell reaches
`gen_certs.sh` but not the containers. IPv6 addresses aren't supported in the list yet.

`REGION*_NAME`, `REGION*_AET` and `NODE_*_BASE` no longer do anything. If your `.env`
changed them, move those values to the list; the services log a warning until they
are removed. `src/benchmark/success_rate.py` and `failover_time.py` only measure the
four compose nodes.

## Step 5 — Generate TLS certificates

Every REST and DICOM link runs over TLS, so the certs must exist before the
containers start (Orthanc won't come up without them).

```bash
bash scripts/gen_certs.sh
```

This creates a self-signed CA and per-service certificates under `certs/`:

```
certs/
├── ca.key                     # CA private key — never commit or share
├── ca.pem                     # CA public cert — distributed to every client for verification
├── orchestrator/              # server.crt + server.key (Uvicorn TLS)
├── orthanc-us/  … orthanc-af/ # server.crt, server.key, combined.pem, ca.pem per node
├── agent-001/                # same layout as a regional node
└── diomede-client/            # client.crt + client.key (clientAuth, used by the simulator)
```

`certs/` is gitignored — **re-run `gen_certs.sh` on every fresh clone**.

<details>
<summary>Inspect a certificate (optional)</summary>

```bash
openssl x509 -in certs/ca.pem -text -noout                  # the CA
openssl x509 -in certs/orchestrator/server.crt -text -noout # a server cert
openssl x509 -in certs/diomede-client/client.crt -text -noout
```
</details>

## Step 6 — Start the stack

The four regional nodes use the pre-built `orthancteam/orthanc:26.4.2` image from
Docker Hub; the orchestrator and edge agent build from local `Dockerfile`s.

```bash
# Pull the Orthanc image once
docker pull orthancteam/orthanc:26.4.2

# Start the 4 regional nodes first and let them become healthy
docker compose up -d orthanc-us orthanc-eu orthanc-asia orthanc-af
docker compose ps          # wait for all four to show Up (healthy)

# Build and start the orchestrator + edge agent
docker compose up -d --build orchestrator agent-001
```

The telemetry daemon waits (`depends_on: service_healthy`) for Redis and the four
nodes, the orchestrator waits for Redis, and the edge agent waits for the
orchestrator and for the telemetry daemon to start — so starting them in this order
avoids startup races, and starting the edge agent also starts the daemon.

## Step 7 — Verify it's running

```bash
docker compose ps          # all 8 containers should be Up (healthy or running)
```

Check that the Telemetry Daemon has populated Redis (one JSON heartbeat per node):

```bash
for node in us-east1 eu-west1 asia-northeast1 af-south1; do
  echo "=========== $node ==========="
  docker compose exec redis redis-cli GET node:$node | python3 -m json.tool
done
```

Hit the orchestrator endpoints (all require the `X-API-Key` header; `-k` skips
verification of the self-signed cert):

```bash
# Best node for routing
curl -k -H "X-API-Key: your-api-key-here" \
  "https://localhost:8000/get-best-node?agent_id=agent-001"

# Best node for one study: the first call pins the study, later calls return the
# same node while it stays healthy ("rerouted": true if the study had to move)
curl -k -H "X-API-Key: your-api-key-here"   "https://localhost:8000/get-best-node?agent_id=agent-001&study_id=<orthanc-study-id>"

# All registered nodes and their current telemetry
curl -k -H "X-API-Key: your-api-key-here" "https://localhost:8000/nodes"

# Post a manual heartbeat (inject RTT measurements for a node)
curl -k \
  -H "X-API-Key: your-api-key-here" \
  -H "Content-Type: application/json" \
  -d '{"agent_id": "agent-001", "rtt_dict": {"us-east1": 10000, "eu-west1": 10000, "asia-northeast1": 10000, "af-south1": 1000}}' \
  "https://localhost:8000/heartbeat"
```

The forwarder also reports observed upload throughput in MB/s alongside its RTT
measurements. Rates below 0.01 MB/s retain their precision so small or slow uploads
do not cause the orchestrator to reject a heartbeat and miss fresh RTT data.

With `SCORER=round_robin`, each successful routing request counts the destination
actually returned, including an existing study pin. Repeated requests keep that
study on its node while leaving other nodes available for the next selection.
Failed routing requests do not advance the round-robin cursor.
Overlapping round-robin decisions are serialized within each orchestrator process
while affinity is resolved; other scoring strategies do not use this lock.

## Step 8 — Send a test DICOM

Two simulator scripts model the two ingestion paths. Both read credentials from
`.env`.

**8a. Native DICOM (DIMSE-TLS)** — sends over a DICOM association on port 4242,
exercising the full DICOM protocol stack:

```bash
python -m src.simulator.send_dicom_native --host 127.0.0.1 --port 4242 --called-aet Orthanc_US
# → C-STORE success → Orthanc_US at 127.0.0.1:4242
```

**8b. REST** — posts raw DICOM bytes via `POST /instances` over HTTPS:

```bash
python -m src.simulator.send_dicom_rest --base-url https://127.0.0.1:8042
# → REST send success → https://127.0.0.1:8042 (HTTP 200)
```

**8c. End-to-end through the edge agent** — the real routing path. Send a study to
the edge, then confirm it landed on a cloud node and was deleted from the edge:

```bash
python -m src.simulator.send_dicom_rest --base-url https://localhost:8046   # send to edge

curl -k -u orthanc:your-password https://localhost:8042/instances           # arrived on a cloud node
curl -k -u orthanc:your-password https://localhost:8046/instances           # [] — edge copy deleted
```

With `FORWARDER_TRANSPORT=stow-rs`, a successful HTTP status alone does not allow
deleting the edge copy. The destination must return a DICOM JSON storage report
with one stored SOP reference, valid SOP UIDs, and no entries in either failure sequence. A `202`
response with a confirmed storage warning is accepted. Empty or malformed reports
leave the instance on the edge for retry on the next poll; explicit storage failures
retain the existing one-hour rejection retry interval.

**8d. Real DICOM file** — the simulator scripts only generate synthetic 8×8 images,
so to send a real study use the verifier. It uploads the file to the edge, waits
for the forwarder to route it, downloads it back from whichever cloud node won, and
diffs every header tag and pixel against the original (exit `0` = lossless).

Files without pixel data, including Grayscale Softcopy Presentation States, still
undergo the metadata audit. Missing, added, or altered header tags make verification
fail with exit `1`, even when pixel comparison is skipped.

```bash
python -m src.utils.verify_pipeline --local-path data/sample_dicom/IM_0001
```

To check non-pixel objects against the running stack, run:

```bash
python -m pytest tests/integration/test_verify_pipeline.py -v -m integration
```

Both cases generate synthetic DICOM files (one without PixelData and one GSPS),
invoke the real verifier CLI, and require exit `0` with no metadata drift after
Edge Orthanc storage, forwarding, and cloud Orthanc retrieval. Transport and
comparison are not mocked. A failure includes the verifier's tag-drift output;
review any Orthanc changes before treating them as harmless. These cases also run
in the Integration Tests workflow. A skipped test is not evidence of a successful
round trip: the stack must be running with the generated CA certificate available.

`data/sample_dicom/IM_0001` is a real anonymized MR slice (Philips Ingenia, 480×480,
~460 KB) included in the repo. Drop in any other anonymized DICOM from
[Orthanc's sample datasets](https://orthanc.uclouvain.be/downloads/sample-datasets/)
or [Rubo Medical](https://www.rubomedical.com/dicom_files/) — `*.dcm` is gitignored,
so downloads stay local. Never commit real patient data.

## Step 9 — Inject simulated WAN latency

Adds three WAN metrics per node (latency, jitter, packet loss) modeled on real
Alaska → GCP paths, so routing decisions reflect geographic distance.

| Node | Latency | Jitter | Packet Loss | Path |
|---|---|---|---|---|
| `orthanc-us` | 85 ms | 8 ms | 0.08% | Alaska → US-East (South Carolina) |
| `orthanc-eu` | 165 ms | 17 ms | 0.12% | Alaska → EU-West (Belgium) |
| `orthanc-asia` | 115 ms | 11 ms | 0.08% | Alaska → Asia-Northeast (Tokyo) |
| `orthanc-af` | 300 ms | 35 ms | 0.75% | Alaska → Africa-South (Johannesburg) |

```bash
bash scripts/inject_latency.sh           # apply (NET_ADMIN is already set in compose)
bash scripts/inject_latency.sh --reset   # remove all rules
docker exec orthanc-us tc qdisc show dev eth0   # inspect active rules
```

> `tc netem` delays **outbound** packets, so it captures the download half of the
> RTT from the edge agent's perspective. Rules are **not persistent** — re-run the
> script after any `docker compose up` or container restart.

## Step 10 — Watch a failover

1. Ask for the best node: `curl -k -H "X-API-Key: ..." "https://localhost:8000/get-best-node?agent_id=agent-001"`.
2. Stop that node: `docker compose stop orthanc-<region>`.
3. Wait ~10–30 s (one poll cycle up to the 30 s TTL), then ask again — a **different**
   node is now returned. The stopped node has been excluded from routing.
4. Restart it (`docker compose start orthanc-<region>`) and it rejoins within a poll cycle.

## Step 11 — Run the tests

**Unit tests** — mocked, no Docker:

```bash
python -m pytest tests/unit/ -v -m unit --cov=src --cov-fail-under=80
```

**Lint + type checks:**

```bash
ruff check src/
ruff format --check src/

# mypy runs from the repo root, as CI does. Run from inside a service dir, the
# modules lose their `src.<package>` names, so the `src.` and relative imports
# resolve to Any and report errors that CI does not.
for src_dir in src/orchestrator src/edge src/simulator; do
  mypy "$src_dir"
done
```

**Integration tests** — require the full stack (Steps 6–7) to be healthy:

```bash
pytest tests/integration/ -v -m integration
```

**Pre-commit hooks** (ruff, mypy, hadolint, check-yaml/json, trailing-whitespace):

```bash
pre-commit install          # registers hooks once per clone; they run on every commit
pre-commit run --all-files  # run all hooks manually
```

**Load tests (optional)** — need the `load` extra (`pip install -e ".[load]"`):

```bash
locust --config tests/load/locust.conf RoutingUser --users 100 --run-time 1m
```

See [`tests/load/README.md`](../tests/load/README.md) for the full load-test options.

## Step 12 — Developing new code

- **Host code** (`src/simulator`, tests, the scorer under unit test) — the editable
  install means changes are live; just re-run pytest/ruff/mypy.
- **Containerized code** (`src/orchestrator`, `src/edge`) — the images **bake in**
  `src/` at build time, so after editing that code rebuild and restart:

  ```bash
  docker compose up -d --build orchestrator agent-001
  ```

- **Config/template changes** (`config/orthanc/*.template.json`, `config/*/start.sh`,
  `.env`) — restart the affected container so it re-reads them:
  `docker compose restart <service>`.

See [Contributing](../CONTRIBUTING.md) for the branch/PR workflow and scoring-weight
tuning, and [architecture.md](architecture.md) for how routing and dead-node
detection work internally.

---

## Troubleshooting

Start with `docker compose ps` to list all 8 containers and their state. The
`STATUS` column shows `Up (health: starting)`, `Up (healthy)`, `Up (unhealthy)`,
or `Exited`:

- **`Up (health: starting)`** — the service URL isn't responding yet; wait and re-check.
- **`Exited`** — the process crashed; check logs immediately.
- **`Up (unhealthy)`** — the process runs but its health check is failing.
- **Missing from the list** — it failed before Docker could track it; check its logs.

**Get logs:**

```bash
docker compose logs <service>            # all output (most useful after a startup failure)
docker compose logs -f <service>         # follow in real time
docker compose logs --tail=50 <service>  # last 50 lines
```

Service names: `orthanc-us`, `orthanc-eu`, `orthanc-asia`, `orthanc-af`,
`redis`, `telemetry-daemon`, `orchestrator`, `agent-001`.

**Inspect health-check output** (`docker compose logs` only shows the main process —
Orthanc or Uvicorn — not the individual health probes):

```bash
docker inspect --format='{{json .State.Health}}' <service> | python3 -m json.tool
```

The `Log` array lists the last five health-check attempts with exit codes and output.

**Common failures:**

| Symptom | Likely cause | Fix |
|---|---|---|
| `orchestrator` exits immediately | `ORCHESTRATOR_API_KEY` missing from `.env` | Add it to `.env`, restart |
| `orchestrator` unhealthy | Redis or Uvicorn not ready within the healthcheck window | `docker compose logs orchestrator`, then `docker compose restart orchestrator` |
| `agent-001` unhealthy | `orchestrator` not healthy yet (`depends_on` blocks it) | Wait for the orchestrator to become healthy first |
| Regional node unhealthy | Missing certs or template substitution failed | `docker compose logs orthanc-<region>`; confirm `certs/` exists (Step 5) |
| TLS errors from host `curl` | Verifying a self-signed cert | Use `-k`, or pass `--cacert certs/ca.pem` |
