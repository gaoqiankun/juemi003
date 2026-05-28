#!/usr/bin/env bash
# Run cubie.vram.manager.live.run_real inside a pytorch CUDA container.
#
# Why: the live runner allocates several GB of host RAM (model materialize +
# .to("cpu") fall-back on eviction). Running it bare on the dev box has already
# triggered the Linux global OOM killer (constraint=CONSTRAINT_NONE) and taken
# down the agent process. This wrapper isolates it inside a cgroup-limited
# container so a runner OOM can only kill the python child, never the host agent.
#
# Usage:
#   scripts/run_vram_live_in_docker.sh [--scenario NAME ...] [extra-args]
#
# Defaults:
#   --scenario all
#   memory   = 12g (host has 16GB total; leaves headroom for the agent)
#   swap     = 12g (no extra swap beyond memory)
#   shm      = 2g  (torch DataLoader / kernel staging)
#   gpus     = all (single A4000 visible on this host)
#   image    = pytorch/pytorch:2.6.0-cuda12.4-cudnn9-devel
#
# Dependencies the runner cascade pulls (`cubie.vram.__init__` re-exports the
# legacy allocator) are pip-installed at container start into a cached pip dir
# (host: .ai/tmp/docker-pip-cache) so first launch downloads, subsequent runs
# reuse. None of this touches the project's pyproject.toml / uv.lock.
#
# Outputs land in .ai/tmp/ on the host via bind mount.

set -euo pipefail

PROJECT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
IMAGE=${CUBIE_LIVE_IMAGE:-pytorch/pytorch:2.6.0-cuda12.4-cudnn9-devel}
MEMORY=${CUBIE_LIVE_MEMORY:-12g}
MEMORY_SWAP=${CUBIE_LIVE_MEMORY_SWAP:-12g}
SHM_SIZE=${CUBIE_LIVE_SHM:-2g}
GPUS=${CUBIE_LIVE_GPUS:-all}
CONTAINER_NAME=${CUBIE_LIVE_NAME:-cubie-vram-live-$$}
PIP_CACHE_DIR_HOST="${PROJECT_DIR}/.ai/tmp/docker-pip-cache"

# Minimum pip set the live runner transitively needs (no torch — already in
# image; no Hunyuan3D / providers — live runner does not touch them).
# Newline-separated, passed via env var so inner bash can split safely without
# host-side word-splitting mangling the version specifiers' commas.
RUNTIME_PIP_DEPS=$'structlog>=24.4,<26.0\npydantic>=2.6,<3.0\npydantic-settings>=2.6,<3.0\nfastapi>=0.115,<1.0\nnvidia-ml-py>=13.595.45\nprometheus_client>=0.21,<1.0\nhttpx>=0.27,<1.0\naiofiles>=24.1,<25.0'

ARGS=("$@")
if [[ ${#ARGS[@]} -eq 0 ]]; then
    ARGS=(--scenario all)
fi

mkdir -p "${PROJECT_DIR}/.ai/tmp/live-real-outputs" "${PIP_CACHE_DIR_HOST}"
chmod 777 "${PIP_CACHE_DIR_HOST}" 2>/dev/null || true

echo "[run_vram_live_in_docker] image=${IMAGE}"
echo "[run_vram_live_in_docker] memory=${MEMORY} memory_swap=${MEMORY_SWAP} shm=${SHM_SIZE} gpus=${GPUS}"
echo "[run_vram_live_in_docker] cubie args: ${ARGS[*]}"

# Container-side launch script. Reads dep list from $RUNTIME_PIP_DEPS env (one
# requirement per line). Installs quietly (cached) then exec's the runner so
# signals reach python cleanly.
CONTAINER_CMD='set -e; \
mapfile -t deps <<< "$RUNTIME_PIP_DEPS"; \
pip install --quiet --root-user-action=ignore --disable-pip-version-check "${deps[@]}" >&2; \
exec python -m cubie.vram.manager.live.run_real "$@"'

# --rm: auto-cleanup.
# --gpus all: CUDA passthrough via nvidia-container-toolkit (verified working).
# --memory / --memory-swap: cgroup v2 cap so a runner-side OOM stays inside the
#   container and Linux kills only the python child, never the host agent.
# --shm-size: torch IPC working area.
# --pids-limit: bound process explosion under stress.
# Default network: pip needs to fetch wheels on first launch. Subsequent
#   launches hit the bind-mounted pip cache so the network is only touched once.
# --workdir + bind-mount: run as if `uv run` from project root.
# PYTHONPATH=/work: cubie is importable directly without `pip install -e .`.
exec docker run \
    --rm \
    --gpus "${GPUS}" \
    --name "${CONTAINER_NAME}" \
    --memory "${MEMORY}" \
    --memory-swap "${MEMORY_SWAP}" \
    --shm-size "${SHM_SIZE}" \
    --pids-limit 512 \
    --workdir /work \
    --volume "${PROJECT_DIR}:/work" \
    --volume "${PIP_CACHE_DIR_HOST}:/root/.cache/pip" \
    --env PYTHONPATH=/work \
    --env PYTHONUNBUFFERED=1 \
    --env RUNTIME_PIP_DEPS="${RUNTIME_PIP_DEPS}" \
    "${IMAGE}" \
    bash -c "${CONTAINER_CMD}" runner "${ARGS[@]}"
