# VRAM Manager Redesign — Generic Allocation + Scheduling Kernel

Date: 2026-05-26
Status: done
Branch: feat/vram-manager-redesign

## Goal

Implement a new generic backend VRAM management, allocation, and model scheduling module that treats Cubie GPU memory as a model-level virtual memory system. Do **not** patch the existing hint/EMA/OOM-retry behavior as the primary solution.

The new module must be logically accurate and deterministic:

- Providers declare deterministic VRAM demand for a model/task: weight residency + inference working set.
- The manager maps logical allocations onto physical GPU devices before CUDA execution.
- Allocation decisions must be explainable: admit, reject, place, evict idle residency, or migrate.
- Runtime OOM is a fault path only, not the capacity planning mechanism.

This task is the **new kernel design and implementation step**. It may integrate through a narrow adapter seam, but it must not attempt a risky full production migration in the same step.

## Core Model

The module should model four concepts:

1. **Provider demand**
   - `weight_mb`: model resident footprint.
   - `inference_mb`: per-task working set, derived from task options.
   - Deterministic and provider-owned; scheduler/allocator must not parse model-specific options such as mesh face count.
2. **Device state**
   - Physical GPU budget: total, reserved/system, external, active weight allocations, active inference leases.
3. **Residency**
   - Model residency state: unloaded/loading/resident idle/resident busy/evicting.
   - Idle resident models may be evicted; busy/loading/evicting/current requester may not.
4. **Placement decision**
   - A pure decision result describing target device, evictions, migration, or rejection reason.
   - Decision must not perform physical load/unload itself.

## Design Rules

- Keep weight and inference as separate resources. Do not collapse the design into one opaque `required_vram_mb`.
- Keep allocator/resource logic independent of model-specific options.
- First version should prefer correctness and simple deterministic policy over clever optimization.
- Policy baseline:
  - Existing resident model: use current device if inference fits.
  - If current device cannot fit: choose another device that fits `weight + inference`, with required evictions if possible.
  - New/unloaded model: choose a device that fits `weight + inference`, with required evictions if possible.
  - Eviction candidates are idle resident models only, ordered by LRU.
  - If no valid placement exists, reject before CUDA execution with a structured reason.
- No dependency upgrades.
- No frontend changes.
- Do not modify `Hunyuan3D-2/`, provider `vendor/`, or external third-party code.

## Acceptance Criteria

- AC1 New generic module exists under an appropriate backend package path (for example `cubie/vram/manager/`) and is independent of current pipeline execution details.
- AC2 Public dataclasses/types cover at least: provider demand, device state, residency state, allocation/lease request, placement decision, rejection reason.
- AC3 Placement algorithm is deterministic and side-effect free: given state + request, it returns a decision without mutating physical workers or invoking provider code.
- AC4 Algorithm separately accounts for weight residency and inference working set; tests prove it does not collapse them into one ambiguous total.
- AC5 Tests cover these required scenarios:
  - Empty two-GPU system places a large model on a GPU that can fit `weight + inference`.
  - GPU0 has idle resident model, GPU1 empty, new large model chooses GPU1 without unnecessary eviction.
  - GPU0 has idle resident model, GPU1 unavailable/insufficient, large model evicts idle residency on GPU0 if that makes the request fit.
  - Busy resident model is never evicted.
  - Existing resident model runs in place when inference fits.
  - Existing resident model migrates or rejects when current device cannot fit but another device can/cannot fit.
  - Request larger than any physical GPU rejects before CUDA.
  - LRU eviction order is stable and deterministic.
- AC6 Provider-facing demand protocol or adapter seam is defined so providers can compute `weight_mb` and `inference_mb(options)` deterministically without allocator knowing option semantics.
- AC7 Current legacy VRAM code is not ripped out in this step. Any integration is narrow and backwards-compatible, or explicitly reported as pending.
- AC8 Verification passes:
  - `uv run python -m pytest <new/changed tests> -q`
  - `uv run ruff check .`
- AC9 Worker report includes:
  - exact new module API summary,
  - how this kernel maps to the OS-like virtual memory design,
  - remaining integration steps needed to replace legacy path,
  - any cross-module behavior changes for `.ai/decisions.md`,
  - friction for `.ai/friction-log.md`.

## Files

- Expected new backend code: `cubie/vram/manager/` or a similarly scoped backend package.
- Expected tests: focused Python tests under `tests/vram/`.
- May add narrow protocol/type references in existing backend modules only if needed for compile/import sanity.
- Do not modify frontend files.
- Do not modify provider vendor/ext code.
- Report: `.ai/tmp/report-vram-manager-redesign.md`.

## Out of Scope

- Full replacement of the existing production pipeline in this step.
- Deploy-machine real GLB validation in this step; it becomes required for the follow-up integration step.
- Reintroducing old EMA/DB write-back behavior.
- Triton/Ray/vLLM/Kubernetes integration.
- Complex hardware profile YAML schema. First version is code-level deterministic demand + placement kernel.

---

## Revision (2026-05-26) — deterministic demand contract + simulation harness

The first kernel pass has a reasonable placement core, but the public demand
contract is still too weak for the intended design. The manager must make this
rule explicit and independently testable:

`model_id + user-adjustable options -> deterministic ProviderDemand(weight_mb, inference_mb)`

Provider/model adapters own this calculation. The placement kernel consumes the
result only; it must never parse model-specific options such as mesh face count,
downsample face count, resolution, or quality settings.

### Revision scope

- `cubie/vram/manager/`
- `tests/vram/manager/`
- `.ai/tmp/report-vram-manager-redesign.md`
- No legacy allocator production wiring in this step.
- No frontend, vendor/provider pipeline, or docs changes.

### Revision changes

1. **Make deterministic demand calculation a first-class public API.**
   - Add or reshape the provider-facing seam so one public entry point clearly
     represents demand calculation from `model_id` + opaque user options to
     `ProviderDemand`.
   - Acceptable shape: a protocol method such as
     `vram_demand(model_id, options) -> ProviderDemand`, or an equivalent API
     with the same semantics.
   - Preserve the split output: `weight_mb` and `inference_mb` remain separate.
2. **Keep placement generic and option-agnostic.**
   - `plan_placement()` consumes only device state, residency state, and a
     demand-derived allocation request.
   - Scheduler/allocator logic must not inspect provider-specific option keys.
3. **Add an independent simulation test harness.**
   - Use fake model demand calculators; do not require CUDA or real 3D models.
   - Include at least:
     - a fixed-footprint model,
     - an option-dependent inference model where options change `inference_mb`,
     - multiple model ids with different `weight_mb`.
4. **Prove scheduler behavior through simulated workloads.**
   - Same model + same options produce identical demand and identical placement.
   - Changing options changes `inference_mb` through the model demand function,
     not through scheduler logic.
   - Existing resident model needs only inference room to run in place.
   - New/unloaded model needs `weight_mb + inference_mb`.
   - Idle residency may be evicted by deterministic LRU order.
   - Busy/loading/evicting/requester residency is never evicted.
   - Resident model migrates when current GPU cannot fit inference but another
     GPU can fit `weight_mb + inference_mb`.
   - Requests larger than any physical GPU reject before CUDA.
   - A sequence of simulated decisions can be applied to fake state without any
     device exceeding capacity.
   - Rejected decisions do not mutate fake state.
5. **Keep policy simple.**
   - Do not add a separate "small model co-card" policy.
   - Co-residency is allowed only because capacity math and residency state allow it.
   - Selection remains deterministic: capacity, protected residency, idle LRU,
     stable tiebreaks.

### Revision acceptance

- RV1 Public demand API clearly exposes deterministic
  `model_id + options -> ProviderDemand(weight_mb, inference_mb)`.
- RV2 Placement kernel remains option-agnostic; tests demonstrate option parsing
  happens only inside fake demand providers.
- RV3 Simulation tests cover fixed demand, option-dependent demand, multi-model
  demand, repeated deterministic decisions, and multi-step fake workload state.
- RV4 Existing required placement scenarios still pass.
- RV5 No legacy allocator production behavior is changed.
- RV6 Verification passes:
  - `uv run python -m pytest tests/vram/manager -q`
  - `uv run python -m pytest tests/vram -q`
  - `uv run ruff check .`
- RV7 Report updated with the exact public demand API, simulation approach,
  verification results, remaining integration boundary, cross-module behavior
  changes, and friction.

---

## Summary

新增独立的通用 VRAM 分配 + 模型调度内核 `cubie/vram/manager/`,把 Cubie 显存
建模为模型级虚拟内存系统:provider/模型适配器通过单一接缝声明确定性需求
(`model_id + options -> ProviderDemand(weight_mb, inference_mb)`),纯放置内核把
逻辑分配映射到物理设备。运行时 OOM 退化为故障路径,不再是容量规划手段。本步只做
内核与仿真验证,**不触碰**遗留 allocator。

## Key Decisions

- **需求计算是一等公共 API**:`ModelDemandCalculator.vram_demand()` + 模块入口
  `resolve_demand()`。选项语义(面数/分辨率等)只在 provider 需求函数内部解析,
  调度器永不解析。
- **weight 与 inference 始终分开**,不塌缩成单一 `required_vram_mb`;
  `AllocationRequest` 结构上无 options 字段,内核无法读取选项。
- **放置策略求简**:原地运行 > 选可容纳设备 > 按 LRU 驱逐空闲常驻 > CUDA 前结构化
  拒绝。只有 `RESIDENT_IDLE` 可驱逐;busy/loading/evicting/请求者本身受保护。
  无"小模型同卡"特例,共卡仅由容量数学与常驻状态决定。
- **仿真为纯 reducer**(`apply_decision` / `release_lease`),CUDA-free,决策本身无副作用;
  被拒决策为 no-op。

## Changes

- 新增 `cubie/vram/manager/{__init__,types,demand,planner,simulation}.py`
- 新增 `tests/vram/manager/{test_placement_planner,test_resource_separation,test_demand_seam,test_simulation_workload}.py`
- 遗留 `cubie/vram/allocator/`、`helpers.py`、`probe.py` 未改。

## Notes

- 验证:`tests/vram/manager` 34 passed;`tests/vram` 53 passed;`ruff check .` 干净。
- 已知小点(后续有状态 manager 时处理):`apply_decision` 在 MIGRATE 时未释放旧设备
  推理租约——当前安全(被重新请求的模型处于 idle、无活跃租约)。
- 剩余集成(留待后续步骤):各 provider 实现真实 `ModelDemandCalculator`、围绕内核构建
  有状态 manager(从 `cubie/vram/probe.py` 取活 `DeviceState`)、在 engine/stage 边界插入
  窄适配接缝。
