#!/usr/bin/env bash
# provision_kev_local.sh — provision the local Kev /v1/systemone service runtime.
#
# Installs the Kev source + serve extras into ~/.local/share/kev (uv project
# venv) and writes ~/.local/bin/kev-serve, invoked by systemd/kev-local.service.
# Defaults to Kev-0.8B CPU (Kev-4B requires 4GB+ GPU or 32GB RAM; CPU-only
# node-f/7.4GB uses Kev-0.8B). Idempotent; never prints secrets.
#
# Usage: provision_kev_local.sh
# Env: KEV_DIR, KEV_REPO, KEV_RUN, KEV_DEVICE, KEV_PORT, UV_BIN
set -euo pipefail

KEV_DIR="${KEV_DIR:-$HOME/.local/share/kev}"
KEV_REPO="${KEV_REPO:-https://github.com/jaredpalmer/kev.git}"
KEV_RUN="${KEV_RUN:-jaredpalmer/kev-0.8b}"
KEV_DEVICE="${KEV_DEVICE:-cpu}"
KEV_PORT="${KEV_PORT:-8009}"

# CPU-only provisioning: avoid the multi-GB CUDA wheel from PyPI. Use a plain
# venv + pip with the PyTorch CPU index (CPU-only node-f has no GPU), then install
# the runtime deps and the local kev package without letting pip pull CUDA torch.
mkdir -p "$(dirname "$KEV_DIR")" "$HOME/.local/bin"
if [ ! -d "$KEV_DIR/.git" ]; then
  git clone --depth 1 "$KEV_REPO" "$KEV_DIR"
else
  git -C "$KEV_DIR" fetch --depth 1 origin HEAD
  git -C "$KEV_DIR" checkout --quiet FETCH_HEAD
fi

cd "$KEV_DIR"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import torch' >/dev/null 2>&1; then
  .venv/bin/pip install --no-cache-dir --retries 8 --timeout 120 \
    --index-url https://download.pytorch.org/whl/cpu torch==2.8.0
fi
.venv/bin/pip install --no-cache-dir --retries 8 --timeout 120 \
  'accelerate>=1.15.0' 'datasets>=3.0' 'numpy>=2.5.3' 'peft>=0.21' \
  'pydantic>=2.9' 'scikit-learn>=1.9.1' 'transformers>=5.17,<6' \
  'fastapi>=0.115' 'typesafe-sdk>=0.6.0' 'uvicorn>=0.30'
.venv/bin/pip install --no-cache-dir --no-deps -e .

cat > "$HOME/.local/bin/kev-serve" <<EOF
#!/usr/bin/env bash
set -euo pipefail
cd "$KEV_DIR"
exec "$KEV_DIR/.venv/bin/python" -m kev.serve \\
  --run "\${KEV_RUN:-$KEV_RUN}" \\
  --host 127.0.0.1 \\
  --port "\${KEV_PORT:-$KEV_PORT}" \\
  --device "\${KEV_DEVICE:-$KEV_DEVICE}"
EOF
chmod 0755 "$HOME/.local/bin/kev-serve"

echo "kev-serve installed: $HOME/.local/bin/kev-serve (run=${KEV_RUN} device=${KEV_DEVICE} dir=${KEV_DIR})"
