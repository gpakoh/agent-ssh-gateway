#!/usr/bin/env bash
# Prove the glibc executor can install the manylinux torch CPU wheel that
# the Alpine executors cannot (torch has no musllinux builds). Runs with
# network access; the offline auth/toolchain smoke stays separate.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "::error::glibc torch probe requires an immutable image ID" >&2
  exit 2
fi
image_id="$1"
if [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "::error::glibc torch probe requires an immutable local sha256 image ID" >&2
  exit 2
fi

docker run --rm --entrypoint /bin/sh "$image_id" -ec '
  set -eu
  uv venv /tmp/torch-probe
  uv pip install --python /tmp/torch-probe/bin/python3 "torch==2.14.1+cpu" \
    --index https://download.pytorch.org/whl/cpu --link-mode copy
  /tmp/torch-probe/bin/python3 -c "import torch; assert torch.__version__.startswith(\"2.14.1+cpu\"), torch.__version__"
'
echo "glibc torch probe OK"
