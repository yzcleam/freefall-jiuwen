#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

mkdir -p third_party

if [ ! -d third_party/freefall/.git ]; then
  git clone --depth 1 https://github.com/walidboulanouar/freefall.git third_party/freefall
fi

if [ ! -d third_party/openjiuwen-computer-use/.git ]; then
  git clone --depth 1 -b develop https://github.com/openJiuwen-ai/computer-use.git third_party/openjiuwen-computer-use
fi

uv venv .venv --python 3.12
uv pip install --python .venv/bin/python setuptools wheel pytest pytest-asyncio jsonschema regex
uv pip install --python .venv/bin/python -e third_party/freefall
# Install openJiuwen SDK with --no-deps --no-build-isolation to coexist cleanly with freefall's pillow==13.0.0 pin.
uv pip install --python .venv/bin/python --no-deps --no-build-isolation -e third_party/openjiuwen-computer-use
uv pip install --python .venv/bin/python --no-deps -e .

echo ""
echo "Bootstrap complete. Run checks with:"
echo "  .venv/bin/freefall-jiuwen doctor"
echo "  .venv/bin/pytest -v"
echo ""
echo "For real desktop control, also build openJiuwen's native platform driver:"
echo "  (cd third_party/openjiuwen-computer-use && ../../.venv/bin/computer-use-build && ../../.venv/bin/computer-use-permissions)"
