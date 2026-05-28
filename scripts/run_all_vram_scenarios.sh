#!/usr/bin/env bash
# Run each ALL_SCENARIOS entry one-by-one through the docker wrapper.
# Captures: scenario name, exit code, wall-clock, host RSS swing, container
# memory.peak (via docker stats sampled by a sidecar), runner log path.

set -uo pipefail

PROJECT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
RUN_ID=$(date +%Y%m%d-%H%M%S)
SUMMARY="${PROJECT_DIR}/.ai/tmp/live-run-all-summary-${RUN_ID}.txt"
mkdir -p "${PROJECT_DIR}/.ai/tmp"
RUN_ROOT="${PROJECT_DIR}/.ai/tmp/live-runs-${RUN_ID}"

mkdir -p "${RUN_ROOT}"
SCENARIOS=(
    single_lifecycle
    multi_model_eviction
    busy_protection
    capacity_reject
    options_export_window
    true_oom_fault_path
    concurrent_acquires
    external_drift
)
if [[ $# -gt 0 ]]; then
    SCENARIOS=("$@")
fi


echo "scenario|exit|elapsed_s|host_used_before_mb|host_used_after_mb|host_used_peak_mb|container_mem_peak_mb|log" \
    > "${SUMMARY}"

for scenario in "${SCENARIOS[@]}"; do
    name="cubie-vram-live-${scenario}-$$"
    log_dir="${RUN_ROOT}/${scenario}"
    mkdir -p "${log_dir}"

    host_before=$(free -m | awk '/^内存：|^Mem:/ {print $3}')
    start_ts=$(date +%s)

    # Background sampler: poll docker stats every 1 s and record max memory.
    sampler_log="${log_dir}/container-mem-samples.txt"
    : > "${sampler_log}"
    (
        while true; do
            mem=$(docker stats --no-stream --format '{{.MemUsage}}' "${name}" 2>/dev/null | awk -F'/' '{print $1}' | tr -d ' ')
            if [[ -n "${mem}" ]]; then
                echo "${mem}" >> "${sampler_log}"
            else
                # container not running yet or already gone; sleep less aggressively
                sleep 0.5
                continue
            fi
            sleep 1
        done
    ) &
    sampler_pid=$!

    # Sample host used RSS in parallel
    host_sampler_log="${log_dir}/host-mem-samples.txt"
    : > "${host_sampler_log}"
    (
        while true; do
            free -m | awk '/^内存：|^Mem:/ {print $3}' >> "${host_sampler_log}"
            sleep 1
        done
    ) &
    host_sampler_pid=$!

    echo "=== [$(date +%H:%M:%S)] Starting scenario: ${scenario} ===" \
        | tee -a "${log_dir}/runner.log"

    CUBIE_LIVE_NAME="${name}" \
        "${PROJECT_DIR}/scripts/run_vram_live_in_docker.sh" \
            --scenario "${scenario}" \
            --log-dir "/work/.ai/tmp/live-runs-${RUN_ID}/${scenario}" \
            >> "${log_dir}/runner.log" 2>&1
    exit_code=$?

    kill "${sampler_pid}" 2>/dev/null || true
    kill "${host_sampler_pid}" 2>/dev/null || true
    wait "${sampler_pid}" 2>/dev/null || true
    wait "${host_sampler_pid}" 2>/dev/null || true

    end_ts=$(date +%s)
    elapsed=$((end_ts - start_ts))
    host_after=$(free -m | awk '/^内存：|^Mem:/ {print $3}')
    host_peak=$(sort -n "${host_sampler_log}" | tail -1)
    host_peak=${host_peak:-0}

    # Reduce container samples (already textual MiB / GiB) to numeric MiB max.
    container_peak=$(uv run python -c "
import sys, re
peak = 0
with open(sys.argv[1]) as f:
    for line in f:
        line = line.strip()
        m = re.match(r'([0-9.]+)([KMGT]?iB)', line)
        if not m:
            continue
        val = float(m.group(1))
        unit = m.group(2)
        mb = {'KiB': val/1024, 'MiB': val, 'GiB': val*1024, 'TiB': val*1024*1024}.get(unit, 0)
        if mb > peak:
            peak = mb
print(int(peak))
" "${sampler_log}" 2>/dev/null)
    container_peak=${container_peak:-0}

    echo "${scenario}|${exit_code}|${elapsed}|${host_before}|${host_after}|${host_peak}|${container_peak}|${log_dir}/runner.log" \
        | tee -a "${SUMMARY}"

    # Give kernel a moment to reclaim before next scenario.
    sleep 2
done

echo
echo "=== Summary: ${SUMMARY} ==="
cat "${SUMMARY}"
