# Benchmark Competitor Setup

Optional local setups for comparing Memboard against Graphiti, Mem0, and Letta Code using the same
isolated agent and evaluation harness (`--systems graphiti,mem0,letta`).

## Directory layout

Store competitor virtual environments and cached embedding models outside the repository (default:
`$TMPDIR/memboard-benchmarks/competitors`, override with `MEMBOARD_BENCH_DIR`):

```sh
C="${MEMBOARD_BENCH_DIR:-/tmp/memboard-benchmarks/competitors}"
R="<repo>/benchmarks/competitors"

uv venv --python 3.12 "$C/graphiti/.venv"
uv pip install --python "$C/graphiti/.venv/bin/python" -r "$R/requirements-graphiti.txt"

uv venv --python 3.12 "$C/mem0/.venv"
uv pip install --python "$C/mem0/.venv/bin/python" -r "$R/requirements-mem0.txt"

npm install --prefix "$C/letta" @letta-ai/letta-code@0.34.23

# Pre-download local ONNX embeddings (after this, servers run offline for embeddings):
FASTEMBED_CACHE_PATH="$C/models/fastembed" HF_HOME="$C/models/hf" \
  "$C/mem0/.venv/bin/python" -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2')"

# Optional wrapper command that injects ANTHROPIC_API_KEY into the child process environment:
echo "<your-secret-wrapper> --" > "$C/key-command.txt"
```

Telemetry is disabled for all competitor servers (`GRAPHITI_TELEMETRY_ENABLED=false`,
`MEM0_TELEMETRY=False`, `LETTA_CODE_TELEM=0`, `DO_NOT_TRACK=1`, `HF_HUB_OFFLINE=1`).
