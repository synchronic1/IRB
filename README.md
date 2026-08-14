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

# 3. Start the bus
irb run --config irb.yaml

# 4. Inject a task (in another terminal)
irb inject --task "Solve this logic puzzle: ..."

# 5. Check status
irb status
```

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

## License

MIT
