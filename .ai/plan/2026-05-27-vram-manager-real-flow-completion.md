# VRAM 显存管理器 — 本地用真实 provider 逻辑流程实跑 + 完善到符合要求

Date: 2026-05-27
Status: done
Branch: feat/vram-manager-redesign

## Goal

用**和真实 provider 完全一致的逻辑流程**在本地(单卡 RTX A4000 16GB)**实际运行**新的
`cubie/vram/manager/ResidentManager`,**定位它达不到要求的地方,把这套显存管理机制改到
完善、鲁棒、符合设计要求**;之后(deploy 阶段,另 plan)再切真实 provider 在双卡环境
鲁棒运行。

不是写 pytest 断言验证(以前代码测试全绿、跑起来一堆问题)。不是只诊断不修。
**本 plan 会修改生产代码 `cubie/vram/manager/`**,目标是把机制做对。

## 设计基准与定位(必须遵守)

新管理器是**目标设计**(见 `cubie/vram/manager/__init__.py`):GPU 显存当模型级虚拟内存,
provider 经 `vram_demand(model_id, options) -> ProviderDemand` 声明**确定性需求**,纯
`plan_placement` 在 CUDA 执行**前**规划放置/驱逐;**运行时 OOM 是 fault path,不是容量
规划器**。本 plan 让这套设计第一次走真实 provider 流程并补齐 fault path。

真实 provider 流程(今天由旧 `cubie.vram.allocator` 支撑,Explore 已确认,file:line 见报告):
`ModelWorker.load → allocator.request_weight(选卡/驱逐 idle) → start_runtime_on → correct_weight`
→每任务:`reserve_for_task(estimate_mb, weight_mb)` 拿覆盖 **gpu+export 两 stage 的
InferenceLease** → `run_batch`(ss → `empty_cache` → shape → material,**mesh 留 CUDA**)→
OOM 则 `empty_cache → evict_idle_peers_on(同卡 idle) → bump_and_retry_once → 重试 run_batch
一次` → `export_glb`(**此时才释放 CUDA 显存**)→ lease 退出 `release_inference`。

provider Protocol(`cubie/model/base.py`)真实方法:`estimate_weight_vram_mb` /
`estimate_inference_vram_mb` / `stages`(ss/shape/material)/ `run_batch(images, options,
progress_cb, cancel_flags)` / `export_glb` / `CUBIE_FAKE_OOM` 注入。

## 新管理器 vs 真实流程的已知差距(进场即知,真跑会再暴露更多)

| # | 真实流程要求 | 新管理器现状 | 要做 |
|---|---|---|---|
| G1 | weight 加载期定、inference 每任务定 | `acquire` 把 weight+inference 揉一起(RUN_IN_PLACE 已能复用 weight) | 核实窗口语义是否真等价,不等价则补 |
| G2 | OOM fault path:evict_idle_peers + bump + retry 一次 | `_execute_decision` 撞 `BackendOOMError` 只 rollback+抛,**无自愈** | 在新模型下补 OOM fault path(符合"OOM 是 fault path"哲学) |
| G3 | lease 覆盖 gpu+export,mesh 留 CUDA 到 export 才释放 | acquire/release 窗口由 caller 控,无显式 lease 对象 | 核实 caller 持窗口能否真覆盖 export;账本不在 export 窗口误报 |
| G4 | 真实引擎 async(asyncio.Lock) | 新管理器 sync(threading.Lock,单写者) | 真跑下核实并发模型是否够;接生产的 async 边界先记录(deploy 阶段处理) |
| G5 | `correct_weight` 实测修正账本(只升不降) | 用 demand hint,未见实测修正 | 真跑核实账本 drift,必要时补实测修正 |

> 这张表是**进场已知**;真跑必然暴露表外的真实问题——本 plan 的核心价值就在这里。

## Milestones

### M1 — 复刻真实流程的 scaled 替身 + 真实编排 runner(可运行,非 pytest)
- scaled provider **严格按 `cubie/model/base.py` Protocol 形状**实现(复用现有
  `tests/vram/manager/_isomorphic_providers.py` 的 `GenericModel` 真实分配机制,但补齐到
  与真实 provider 同名同签名:`estimate_weight_vram_mb`/`estimate_inference_vram_mb`/
  `stages`/`run_batch(images, options, progress_cb, cancel_flags)`/`export_glb`/`CUBIE_FAKE_OOM`),
  并放大 profile 使本地 16GB 真实可填满/溢出。
- 一个**可直接 run 的编排 runner**(非 pytest;路径 Worker 定,建议
  `cubie/vram/manager/live/run_real.py` 或 `tools/`,torch 延迟 import,经 `.venv-gpu` 跑),
  **逐行复刻 `cubie/task/pipeline/gpu_stage.py` + `worker_loop.py` 的真实编排**驱动新
  `ResidentManager`:加载期取 weight、每任务取 inference 覆盖 gpu+export、OOM 重试路径、
  release。每步打印决策 + `torch.cuda` 实测 + `nvidia-smi` + 账本 drift + 异常。
- 用真实 `cubie/vram/manager/cuda_backend.py`(非 LogicalCapacityBackend),真实 16GB 容量。

### M2 — 真跑并定位(实跑,如实记录)
- runner 在本地真跑一遍完整真实流程序列(单模型生命周期、多模型共驻/驱逐、busy 保护、
  容量拒绝、**真 OOM fault path**、选项驱动需求、export 窗口账本、真并发、external drift)。
- 产出**真实问题清单**:每条 = 触发条件 + 实测现象 + 与设计/要求的偏差 + file:line。
  G1–G5 逐条得出真跑结论,加上真跑新暴露的问题。

### M3 — 完善新管理器到符合要求(改生产代码)
- 按 M2 清单**修改 `cubie/vram/manager/`** 把机制做对、做鲁棒:至少补齐 OOM fault path
  (G2),核实并修正 G1/G3/G5;G4 async 边界若本地 sync 跑得通则记录留 deploy。
- 每修一处,runner 真跑复验该场景从"暴露问题"变"真实通过"。
- 现有 `tests/vram` 全绿(不回归);新增最小回归保护(可选,不替代真跑)。

## Acceptance Criteria

- AC1 存在严格复刻真实 provider Protocol 与调用流程的 scaled 替身,放大到本地 16GB 真实
  可填满/溢出;经真实 `CudaBackend` 真实占/放显存。
- AC2 存在可直接运行的编排 runner(非 pytest),**逐行复刻 gpu_stage/worker_loop 真实编排**
  驱动新 `ResidentManager`,本地 A4000 真跑起来,每步有 `torch.cuda`+nvidia-smi+drift 记录。
- AC3 真跑完整真实流程序列;**真 OOM(非合成 BackendOOMError)真实触发**并走新管理器的
  fault path。
- AC4 产出真实问题清单(G1–G5 真跑结论 + 新发现),每条附触发条件/实测/偏差/file:line。
- AC5 **新管理器被完善**:M2 清单的问题在 M3 修复,OOM fault path 至少补齐;runner 真跑
  复验从"暴露"变"真实通过";改动落在 `cubie/vram/manager/`。
- AC6 不回归:`uv run python -m pytest tests/vram -q` 全绿;`uv run ruff check .` 通过;
  `pyproject.toml`/`uv.lock` 零改动。
- AC7 报告含:真实流程映射(file:line)、runner 用法、真跑逐场景实测、真实问题清单、
  对新管理器的具体改动与复验结果、剩余留 deploy 的边界(真实 provider/双卡/async 接线)、
  `.ai/decisions.md` 跨模块变更、friction。

## Files

- scaled 替身 + runner:`cubie/vram/manager/live/`(建议)或 `tools/`,Worker 定;复用
  `tests/vram/manager/_isomorphic_providers.py` 机制 + `cubie/vram/manager/cuda_backend.py`。
- **生产改动**:`cubie/vram/manager/`(scheduler/backend/types 按 M2 清单)。
- 真跑日志:`.ai/tmp/live-real-run-*.log` / `.jsonl`。
- 报告:`.ai/tmp/report-vram-manager-real-flow-completion.md`。

## Out of Scope

- 接入真实 engine/stage/pipeline 生产路径、把 async 边界落到生产(deploy 阶段另 plan)。
- 真实 3D 模型(step1x3d/hunyuan3d/trellis2,本地 16GB 装不下,需 deploy 双卡)。
- 跨卡放置 / MIGRATE 真实验证(物理单卡)。
- 删除/替换旧 `cubie.vram.allocator`(切换是 deploy 阶段的事)。
- 依赖变更 / 前端。

## Notes

- 物理约束:单卡 RTX A4000 16GB,torch 仅 `.venv-gpu`,driver CUDA 13.0;GPU 执行需提权
  (`bwrap` loopback)。
- 设计基准:`cubie/vram/manager/__init__.py`(目标哲学)+ `.ai/vram-management-design.md`
  (真实流程/职责/OOM 自愈语义,注意 §9 路径表已废、§10 已知局限、§11 lease 动机)。
- 真实流程权威映射见 Explore 报告(本轮),file:line 锚点须写进 M2/报告。
- 大任务,增量推进:M1 跑通并暴露问题 → 确认 → 再 M3 改生产。每里程碑 Orchestrator 验收。

## Summary

新管理器 `ResidentManager` 在本地 A4000 16GB 经 Docker 隔离真跑全套真实
provider 流程(11 个 live scenario,全部 exit=0):M1+M2 给出 scaled 替身 +
真实编排 runner(commit dfdf3cb),M3 G2 把 runtime OOM fault path 内化进
`ResidentManager.handle_inference_oom`(commit 2534d7c),最后一轮针对性
expose 三个 scenario 把 G1/G3/G5 三条已知差距压完:G1 等价、G3 等价、
G5 by-design。本 plan 收尾。后续真实 provider 接入 / 双卡 / async 走
deploy 阶段另 plan。

## Key Decisions

- G1 weight/inference 窗口语义 — **真跑等价于真实 ModelWorker.load + 每任务
  reserve_for_task**:weight 仅 load 一次、inference 按 options 重分配、
  release 后 inference 归零。无需改 manager。
- G3 export 窗口账本 — **acquire 持窗口能真覆盖 export**:export 期间 3 次
  `refresh_probes()` 后 `device.inference_mb` 仍持 demand,不被 manager 误归
  零;release 后才回 weight-only。无需改 manager。
- G5 declared vs measured drift — **by design**:declared `ProviderDemand`
  是模型级账本唯一权威,measured 漂移由 `DeviceProbe.external_mb`(每次
  `refresh_probes()` 重算 `max(observed - reserved - ledger, 0)`)吸收,
  经 `DeviceState.capacity_mb = total - reserved - external_mb` 反映到
  `plan_placement`。旧 `correct_weight` 的角色已被 external_mb 取代,
  不再把 drift 冠名回某模型 `weight_mb`。风险面:caller 释放后 external
  自然消失;UI/报表若只看 weight+inference 会少报 caller 自身溢出,probe
  实测已可补足。runtime OOM 由 G2 fault path 兜底。

## Changes

- `cubie/vram/manager/live/runner.py` +251:新增
  `scenario_weight_inference_window_split`(runner.py:205)、
  `scenario_export_window_ledger`(runner.py:281)、
  `scenario_account_drift_real_overrun`(runner.py:353);`ALL_SCENARIOS`
  注册 (runner.py:450-461)。expose-only,未碰生产 manager。
- 验证:`uv run python -m pytest tests/vram -q` 67 passed / 31 skipped;
  `uv run ruff check .` passed;Docker 11/11 live scenarios exit=0
  (`.ai/tmp/live-run-all-summary-20260528-135133.txt`)。

## Completion Notes

- 既有局限留 deploy 处理:跨卡放置(单卡环境验证不了)、真实 3D 模型装载
  (本地 16GB 装不下)、async 接线、删除旧 `cubie.vram.allocator` 切换路径。
- 设计文档(`.ai/decisions.md` / `.ai/vram-management-design.md`)同步 G5
  by-design 表述由 plan 2026-05-26-design-docs-alignment 承接,本 commit
  不混入。
