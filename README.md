# Inference Ring Bus (IRB)

A continuously running AI runtime where tasks circulate through model/plugin stations arranged in a **ring topology**. Tasks only exit (off-ramp) when a checkpoint validator confirms readiness. The core logic is **RSI** (Recursive Self-Improvement).

## Concept

The bus is always on — no session state. Tasks are injected by users and circulate indefinitely through stations (LLMs, tools, validators) until they pass checkpoint validation or a human requests a snapshot/offload.

### Key Principles

1. **Always-on runtime** — OS-like process loop with no start/end session
2. **Ring topology** — stations arranged in a directed cycle
3. **Task circulation** — tasks loop until validation passes
4. **Checkpoint off-ramp** — validation station gates output; failures re-enter ring
5. **RSI** — dedicated station mutates task scaffolding and re-inserts for validation
6. **Plug-in models/tools** — any LLM or tool library attaches as a station
7. **Self-contained** — single Docker image, minimal external dependencies

## Quick Start

```bash
# 1. Install dependencies
pip install -e ".[dev,metrics]"

# 2. Copy example config
cp irb.yaml.example irb.yaml
# Edit irb.yaml to point to your LLM endpoints (Ollama, OpenAI, NVIDIA NIM, etc.)

# 3. Start the bus (also serves the dashboard and API on :9090)
irb run --config irb.yaml

# 4. Inject a task (in another terminal) — this reaches the running bus
irb inject "Solve this logic puzzle: ..."
irb inject --file spec.md                 # or circulate a Markdown spec
cat spec.md | irb inject                  # or pipe it

# 5. Check live status, list tasks, or verify station models
irb status
irb tasks
irb models
```

Then open <http://localhost:9090> for the dashboard, where you can also drop a
file onto the inject box.

## Choosing a model provider

There is no separate provider setting. A station points at any
OpenAI-compatible base URL with `endpoint` and names a model that URL serves
with `model`. The provider is whatever sits behind the endpoint — LiteLLM,
Ollama, vLLM, NVIDIA NIM, or OpenAI itself.

```yaml
model_a:
  type: llm
  endpoint: http://192.168.1.214:4000/v1   # a LiteLLM proxy
  model: muse-glimmer                      # as listed by GET /v1/models
  api_key_env: LITELLM_API_KEY             # only if the proxy needs a key
  system_prompt: |
    Refine the text you are given. Return only the improved text.
```

LiteLLM also accepts a provider-prefixed alias (`openai/muse-glimmer`); both
forms resolve to the same model. Run `irb models` to list what each configured
endpoint actually serves and flag stations pointing at a model that is not
there.

### The payload is consumed, the system prompt is not

An LLM station sends `task.payload.content` as the user message and then
**overwrites the payload with the model's reply**. Injected text therefore only
survives its first pass through the ring; on the next lap the model receives
its own previous output. That is what makes convergence work — the ring
refines an artifact until it stops changing.

Anything that must persist across laps belongs in `system_prompt`. Without one,
a task like "What is 2+2?" is answered once and then the ring refines the
answer, having lost the question.

## Control plane

`irb run` serves an HTTP control plane so a long-lived bus can actually be
reached. `irb inject`, `irb status`, `irb tasks`, and `irb snapshot` are thin
clients over it — point them elsewhere with `--url`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Dashboard: ring topology, live tasks, inject form |
| GET | `/healthz` | Liveness probe |
| GET | `/api/status` | Queue depth, in-flight count, uptime, task counts |
| GET | `/api/tasks` | Recent tasks, newest first |
| GET | `/api/tasks/{id}` | One task with full checkpoint history |
| POST | `/api/inject` | `{"content": "...", "station": null}` → task id |
| POST | `/api/tasks/{id}/snapshot` | Pull a task out for human review |
| GET | `/api/stations` | The ring, with each station's role and override rules |
| GET | `/api/stations/{name}/models` | What that station's endpoint serves |
| POST | `/api/stations/{name}` | `{"model": "..."}` — retarget the station live |
| GET | `/llms.txt` | Agent operating instructions, generated from the live ring |
| GET | `/api/spec` | The same contract as JSON |
| GET | `/.well-known/ai-plugin.json` | Discovery manifest |
| GET | `/metrics` | Prometheus text exposition |

## Rings

One runtime hosts several rings. The ring in `irb.yaml` is `default`; rings
created at runtime are listed as cards in the dashboard and persisted to
`data/rings.json`, so they stay reusable across restarts until decommissioned.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/rings` | Every ring, with station counts and task totals |
| POST | `/api/rings` | Create a ring from `{name, stations, ring_order}` |
| GET | `/api/rings/{id}` | One ring with its station index |
| DELETE | `/api/rings/{id}` | Decommission it (not the default ring) |
| GET | `/api/station-types` | The schema the "add a process" form is built from |

Every ring-scoped route works under a ring prefix, so `/api/rings/{id}/api/inject`
and `/api/inject` are the same operation — the unprefixed form targets `default`.

### Adding a process to a ring

The `+` on the ring topology adds a station to a live ring. Tasks already in
flight keep their `next_station` and rejoin the new order on their next hop.

```bash
curl -X POST http://bus:9090/api/rings/spec-refiner/api/stations -d '{
  "name": "trim_step",
  "spec": {"type": "tool", "script": "/opt/irb/steps/trim.py", "function": "run"},
  "position": 1
}'
```

A `tool` station takes either a `script` path to a `.py` file or an importable
`module`, plus the `function` to call with the `RingTask`. Other types are
`llm`, `judge`, `input_validation`, `output_validation`, `convergence`, and
`rsi`; `GET /api/station-types` describes the fields each one needs.

`DELETE /api/rings/{id}/api/stations/{name}` removes one, refusing to leave
fewer than two.

## Watching a task

Click a task in the dashboard to select it; the trace card below replays the
runtime's own narration of that task as a terminal:

```
07:57:15.354 t0 model_a            PASS 13489ms llm_response_generated (openai/muse-glimmer)
07:57:15.354 t0 judge            → enter JudgeStation
07:57:28.523 t0 judge              PASS 13168ms score=0.90 Judge scores passed: {...}
07:57:28.523 t0 convergence_guard  FAIL 0ms insufficient_turns (0 < 2)
07:57:28.523 t0 convergence_guard  ↻ retry routed back to input_guard
07:57:28.523 t1 input_guard        PASS 0ms input_validated
07:57:28.523 t1 ■ off-ramp convergence
```

This is separate from checkpoint history, which only records verdicts. A trace
also captures station entries, per-station timings, which model actually ran,
and routing decisions — so a slow lap shows you where the time went.

`GET /api/tasks/{id}/trace?since=<seq>` returns the events; `since` is the last
sequence number you saw, so polling never re-reads or skips one. Sequence
numbers are monotonic and survive eviction: the window keeps the most recent
`bus.trace_limit` events per task (default 200, `0` disables) and reports how
many were `dropped`.

## Where output is saved

When a task off-ramps it is written as a document, Markdown by default, one
file per task:

```
data/output/<ring>/<YYYYMMDD-HHMMSS>-<task-id8>.md
```

YAML frontmatter carries the provenance (task id, ring, turns, checkpoint
count, final and best score, and any metadata you injected); the body is the
task's final output; a checkpoint table is appended. Fetch it over HTTP with
`GET /api/tasks/{id}/output`, or follow the link in the task detail dialog.

Configure it under `off_ramp` in `irb.yaml`:

```yaml
off_ramp:
  output_dir: data/output        # null disables document output
  output_format: md              # md | txt | json
  output_per_ring: true          # false flattens rings into one directory
  file_sink: data/off_ramped.jsonl      # the append-only machine log
  human_review_queue: data/human_review.jsonl
```

A single task can name its own destination and format at injection:

```bash
curl -X POST http://bus:9090/api/inject -d '{
  "content": "# Spec ...",
  "metadata": {"output_path": "/srv/specs/url-shortener.md"}
}'
```

`output_format` in metadata works the same way. The JSONL log keeps its record
either way and records the document path alongside it, so the machine-readable
history and the readable artifact stay in step. A failed write is reported in
the record rather than costing the task its history.

## Why a task leaves the ring

| Reason | Trigger |
|---|---|
| `convergence` | The payload stopped changing for `convergence_threshold` checks |
| `stagnation` | The best score has not improved across `stagnation_limit` scored checkpoints |
| `max_turns` | The task completed `max_turns` laps |
| `human_review` | A station returned HUMAN_REVIEW |

Stagnation exists because a task the judge keeps failing would otherwise
circulate forever: the FAIL path did not advance `turn_count`, so `max_turns`
never applied. Both are fixed — a FAIL that returns to the entry station now
counts as a lap, and a task whose score stops improving off-ramps. Set
`stagnation_limit: 0` to disable, and `stagnation_epsilon` for how much a score
must rise to count as progress.

## Agent interface

Point an agent at `/llms.txt`. It is generated from the running bus, not
written by hand, so the station names, models, and override rules it reads are
the ones actually in effect. `/api/spec` is the same contract as JSON.

### Choosing a station's model from the dashboard

Click any station in the ring index. The dashboard asks that station's endpoint
what it serves, shows the current model selected, and applies your choice
immediately:

```
GET  /api/stations/model_a/models
  → {"station": "model_a", "current": "openai/muse-glimmer",
     "models": ["claw", "local", "muse", "muse-glimmer", "triage", ...],
     "allowed_models": null}

POST /api/stations/model_a  {"model": "muse"}
  → {"station": "model_a", "model": "muse", "previous": "openai/muse-glimmer",
     "scope": "runtime only; irb.yaml is restored on restart"}
```

This changes the station's default for every following task. It is held in
memory only, so `irb.yaml` remains the source of truth on boot. To change the
model for a single task instead, use `overrides` below.

### Choosing the model per injection

`irb.yaml` sets each station's default model. A caller can retarget the
inference at any individual checkpoint for one task, without touching config:

```bash
curl -X POST http://bus:9090/api/inject -H 'Content-Type: application/json' -d '{
  "content": "# Spec: URL shortener\n- 7-char base62 codes",
  "metadata": {"source": "agent", "ticket": "IRB-42"},
  "overrides": {
    "model_a": {"model": "muse", "system_prompt": "Refine this spec. Return only the spec."},
    "judge":   {"model": "triage", "threshold": 0.5}
  }
}'
```

The resulting checkpoint records which model actually ran
(`llm_response_generated (muse)`).

What each station accepts is declared in `/api/stations`:

| Station type | Overridable |
|---|---|
| `llm` | `model`, `temperature`, `max_tokens`, `system_prompt` |
| `judge` | `model`, `criteria`, `threshold`, `max_tokens` |
| guards, convergence | nothing — they run no inference |

`endpoint` and credentials are deliberately not overridable: a caller may
choose among models the server already reaches, not point it somewhere new.
Restrict the choice further per station with `allowed_models`:

```yaml
model_a:
  type: llm
  endpoint: http://192.168.1.214:4000/v1
  model: muse-glimmer
  allowed_models: [muse, muse-glimmer]   # per-task override must be one of these
```

Overrides are validated at injection, so a bad station or model is a `400`
with specific reasons rather than a failure several stations into the ring:

```json
{"error": "invalid overrides", "problems": [
  "'model_a.endpoint' is not overridable; allowed: model, temperature, max_tokens, system_prompt",
  "unknown station 'ghost'; ring has input_guard, model_a, judge, convergence_guard, output_guard"
]}
```

### Model wait policy

The ring awaits each model and judge response before advancing the task. The
default inference timeout is 600 seconds (10 minutes), leaving room for long
generation and hidden reasoning. This is a safety ceiling, not a target
latency. A legacy `timeout` below 600 is raised to 600 at station creation so
an older `irb.yaml` cannot bring back the former 45/60-second cutoff; tool
station timeouts remain independent.

Disable it with `server.enabled: false`; the bus then runs unreachable, which
is only useful for embedding `RingBus` directly.

## Docker

```bash
docker build -t irb .
docker run -d \
  -v $(pwd)/irb.yaml:/app/irb.yaml:ro \
  -v irb-data:/app/data \
  -p 9090:9090 \
  -e NVIDIA_API_KEY=$NVIDIA_API_KEY \
  irb
```

Or use docker-compose:

```bash
docker-compose up -d
```

## Architecture

```
User Task → RingBus → Station 1 → Checkpoint → Station 2 → ... → Off-Ramp
                        ↑_________________________________________|
```

- **RingBus**: Continuous `step()` loop; tasks circulate until validated
- **Stations**: Plugin modules (LLM, Judge, Tool, Guard, RSI)
- **Checkpoints**: Append-only validation log per task
- **Off-Ramp**: Tasks exit when `OutputGuard` + `ConvergenceGuard` both pass

## Built-in Stations

| Station | Type | Purpose |
|---------|------|---------|
| `LLMStation` | llm | OpenAI-compatible inference (local/API) |
| `JudgeStation` | judge | LLM-as-a-judge scoring |
| `ToolStation` | tool | Python function execution |
| `InputGuardStation` | input_validation | Inbound task validation |
| `OutputGuardStation` | output_validation | Pre-off-ramp validation |
| `ConvergenceGuardStation` | convergence | Detect stable output (hash comparison) |
| `RSIStation` | rsi | Recursive self-improvement mutations |
| `DeadLetterStation` | dead_letter | Failed task handling |

## Configuration

See [`irb.yaml.example`](irb.yaml.example) for a full configuration reference.

## Development

```bash
# Run tests
pytest

# Lint
ruff check .
mypy irb/

# Type check
mypy irb/
```

## Roadmap

- [x] Python PoC (Phase 1)
- [ ] Rust production runtime (Phase 2)
- [ ] WASM plugin sandbox
- [ ] Distributed ring (Raft consensus)
- [ ] Web dashboard

## Deployment

### Production Deployment — CT 220 (heurchain-p002)

IRB is deployed as a systemd service on **CT 220** (`192.168.1.220`) in the Proxmox cluster:

| Setting | Value |
|---------|-------|
| **Host** | `192.168.1.220` (heurchain-p002) |
| **Install path** | `/opt/irb` |
| **Config** | `/opt/irb/irb.yaml` |
| **Python** | 3.12 venv at `/opt/irb/venv` |
| **Service** | `irb.service` (systemd) |
| **LLM backend** | LiteLLM proxy on CT 214 (`192.168.1.214:4000`) |
| **Metrics** | Prometheus on port `9090` |
| **Logs** | `journalctl -u irb -f` |

```bash
# On CT 220
systemctl status irb        # Check service status
systemctl restart irb       # Restart the bus
journalctl -u irb -f        # Follow logs
```

### Quick Deploy Script

```bash
# From Proxmox host (pver730xd)
pct exec 220 -- bash -c "cd /opt/irb && git pull && /opt/irb/venv/bin/pip install -e . && systemctl restart irb"
```

## Infrastructure & CI/CD

### Git Hosting — Gitea (CT 203)

The project uses a **self-hosted Gitea** instance on **CT 203** (`192.168.1.203`) as the central git server for the LAN, with GitHub (`synchronic1/IRB`) as the public mirror.

| Service | Endpoint | Notes |
|---------|----------|-------|
| **Gitea Web UI** | `http://192.168.1.203:3000` | Admin: `synchronic1` / `TempPass123!` |
| **Gitea HTTP** | `http://192.168.1.203:3000/synchronic1/IRB.git` | Push/pull via HTTP |
| **Gitea SSH** | `ssh://git@192.168.1.203:2222/synchronic1/IRB.git` | Push/pull via SSH (port 2222) |
| **Git Daemon** | `git://192.168.1.203:9418/irb.git` | Anonymous read-only clone |
| **GitHub Mirror** | `https://github.com/synchronic1/IRB` | Public mirror |

### Git Remotes (Local)

```bash
# View remotes
git remote -v

# Push to GitHub
git push origin main

# Push to Gitea (triggers CI/CD)
git push cluster main

# Anonymous clone from LAN
git clone git://192.168.1.203/irb.git
```

### Gitea Actions CI/CD

A **Gitea Actions runner** (`cluster-runner-01`) is registered and executes CI pipelines on every push.

**Workflow**: `.gitea/workflows/ci.yml`
- **Test job**: Installs Python 3.12 deps, runs `pytest`, lint checks (`ruff`, `mypy`)
- **Build job**: Builds Docker image (`docker build -t irb:latest`)

**Runner logs**: `docker logs -f gitea-runner` on CT 203

### CI/CD Hook (Legacy)

A `post-receive` hook is also installed on the bare repo at `/opt/git/irb.git` for deployments that bypass Gitea Actions:
- Checks out code to `/opt/irb-deploy`
- Runs `pytest`
- Restarts `irb.service` (if active)
- **Log**: `tail -f /var/log/irb-ci.log`

## Roadmap

- [x] Python PoC (Phase 1)
- [x] Deployed to CT 220 with systemd + LiteLLM backend
- [x] Gitea self-hosted git + CI/CD (CT 203)
- [x] GitHub mirror (`synchronic1/IRB`)
- [ ] Rust production runtime (Phase 2)
- [ ] WASM plugin sandbox
- [ ] Distributed ring (Raft consensus)
- [ ] Web dashboard

## License

MIT
