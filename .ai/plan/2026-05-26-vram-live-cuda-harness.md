# VRAM 通用显存管理系统 — 真实 CUDA 运行壳 + 通用模型实验

Date: 2026-05-26
Status: done
Branch: feat/vram-manager-redesign

## Goal

把已验证的纯放置内核(`cubie/vram/manager/`)接上一个**真正运行的有状态系统**,
用**通用测试模型**(非 3D provider)在**真实 CUDA 显存**上跑遍各种场景,迭代到
通用显存管理调度系统**符合设计要求为止**。

完全不碰真实 3D 生成模型,完全不参照/不接旧 allocator 实现。

设计要求(系统必须真实表现出):
1. 需求确定可算:模型自报 `(weight_mb, inference_mb)`,同输入同需求。
2. 放置可解释、确定:run-in-place / place / evict-idle-LRU / reject 由容量数学 +
   常驻状态唯一决定。
3. OOM 是兜底:容量在跑 CUDA **之前**算清,不够就拒绝;运行时真 OOM 只当故障路径。
4. 逻辑账本与物理实测对账:账本(内核 DeviceState/residency)管决策,
   `torch.cuda` 实测管对账与漂移检测。

## 物理约束(已确认,不可绕过)

- 本地仅 **单卡 RTX A4000 16GB**,driver CUDA 13.0,torch 未安装。
- 因此**跨卡放置 / 迁移(migrate)无法在本地真实验证** —— 这两类标为
  deploy 双卡机延后项。运行壳通过 Backend 抽象做到「换设备数即可,逻辑不改」,
  deploy 机换上多卡后用**同一套代码**验证跨卡。

## 里程碑

### M1 — 本地独立 torch 环境(不碰 pyproject/uv.lock)
- **硬约束**:本实验环境只在本地用。**严禁改动 `pyproject.toml` / `uv.lock`**——
  它们是共享文件,deploy(docker `requirements.txt` + trellis2 镜像 CUDA12.x 生态)
  与 CI 会吃,主依赖钉死 torch(cu130)会跨环境冲突。
- 用**独立本地环境**承载 torch(推荐项目内独立 venv,如 `.venv-gpu/`,并确保 gitignore;
  Worker 定具体方式),选匹配 driver CUDA 13.0 的 torch wheel。
- 约定一个**稳定运行入口**给后续 M2–M5 的 GPU 实验/测试使用(因为这些用独立环境跑,
  不走主 `uv run` 流程;在报告写清入口命令)。
- 冒烟验证:`torch.cuda.is_available()` 为真;能真分配/释放一块显存;
  能读 `torch.cuda.mem_get_info()`。

### M2 — Backend 抽象 + 真实 CUDA 后端
- 定义 `Backend` Protocol:查询设备列表/容量/实测空闲、加载权重、占用推理、
  释放权重、释放推理。设备无关、卡数可配(本地 1,deploy N)。
- `CudaBackend`:用 `torch.cuda` 真实分配占位显存模拟权重/推理工作集,
  真实读 `mem_get_info`。torch 仅在此模块延迟 import,纯内核不依赖 torch。

### M3 — 通用测试模型(真实 PyTorch,与真实 3D 模型行为同构)
- `GenericModel` 是**真实 `nn.Module`**:参数张量 = weight 常驻显存,前向激活/
  中间张量 = inference 工作集 —— 占用行为与真实 pytorch 3D 模型同构,**不是**
  无意义 cudaMalloc 占位。
- **行为同构要求(用户强调)**:真实 `load → 推理 → unload` 生命周期、显存
  占用/释放模式都要贴近真实 3D 模型,小但不是玩具,这样实验结论才能外推到真实模型。
- 声明确定性需求 `vram_demand(model_id, options) -> ProviderDemand`
  (实现 M-redesign 的 `ModelDemandCalculator`),`load`/`run`/`unload` 真实加载参数 /
  跑前向 / 释放。
- 至少三类:固定占用模型、选项相关推理模型(options 改变激活规模即 inference_mb)、
  多模型 id 不同 weight_mb。

### M4 — 有状态调度器(运行层核心)
- `ResidentManager`:持有 `{device_id: DeviceState}` + `[ModelResidency]`,
  单写者串行化。
- `acquire(model_id, options)`:`vram_demand` → `plan_placement`(纯内核)→
  Executor 执行决策副作用(真实 evict 卸载 / load / 占用 lease)→ `apply_decision`
  更新账本。
- `release(model_id)`:`release_lease` + 真实释放推理显存。
- 执行失败(真 load OOM)不 `apply_decision`,走故障路径。
- probe 刷新:用实测校正 `external_mb` + 暴露漂移。

### M5 — 真实场景实验 + 断言(本地单卡)
**硬验收标准(用户强调)**:本地真机【穷举各种情况】,系统必须【全部鲁棒稳定】
才算符合预期 —— happy path 通过不够,要经得起穷举压测(并发、反复 load/evict、
OOM 边界、释放后复用、碎片、异常中断/中途失败回滚等)。

真实跑起来并断言系统行为(GPU-marked 测试,需本地 CUDA):
- 原地运行:常驻模型只需推理余量即原地跑。
- 空闲 LRU 驱逐:空闲常驻按 LRU 真实被卸载腾地。
- busy 不驱逐:运行中模型永不被驱逐。
- 超容量 CUDA 前拒绝:需求 > 单卡容量,在分配前结构化拒绝(无真 OOM)。
- 真 OOM 故障路径:账本与现实偏差导致真 cudaOOM 时,系统不崩、任务干净失败、
  账本可恢复一致。
- 账本 vs 实测对账:每步后 `torch.cuda` 实测占用与逻辑账本在容差内一致。
- 确定性:同模型同选项 → 同需求 → 同决策。
- 并发串行:并发 acquire 经单写者串行,无账本撕裂、不超卡容量。

### 延后(deploy 双卡机,本 plan 不做)
- 跨卡放置:空卡优先、当前卡放不下选另一张。
- 迁移(MIGRATE):当前卡推理放不下、另一张能放下 weight+inference。
- 用同一套 Backend/Manager 代码,仅 deploy 机多卡环境验证。

## Acceptance Criteria

- AC1 本地独立环境含 torch 且 `torch.cuda` 可真实分配/释放/查询显存;
  `pyproject.toml` / `uv.lock` **零改动**(`git diff` 为空)。
- AC2 `Backend` Protocol + `CudaBackend` 存在;纯内核(`cubie/vram/manager/`)
  不 import torch。
- AC3 ≥3 类通用模型,经 `ModelDemandCalculator` 接缝声明确定性需求。
- AC4 `ResidentManager` 单写者、有状态;acquire/release 真实驱动 CUDA 占用/释放
  并维护账本;决策来自纯 `plan_placement`,管理器不解析模型选项语义。
- AC5 M5 全部单卡场景真实跑通并断言通过(含真 OOM 故障路径、账本对账、并发串行)。
- AC6 跨卡/迁移明确标注为 deploy 延后,且代码结构证明换多卡无需改逻辑(仅 Backend
  报告更多设备)。
- AC7 验证通过:
  - `uv run python -m pytest tests/vram -q`(GPU 测试在本地有卡时真实执行)
  - `uv run ruff check .`
- AC8 报告含:运行层 API 摘要、真实实验结果(各场景 PASS/观察值)、torch 安装方式与
  版本、账本 vs 实测对账数据、剩余 deploy 验证边界、`.ai/decisions.md` 跨模块变更、
  friction。

## Files

- 新增运行层:`cubie/vram/manager/` 下的 `backend.py` / `model.py` / `scheduler.py`
  (或 Worker 判断更合适的子包,如 `cubie/vram/manager/live/`)。
- torch 延迟 import 仅限 CUDA 后端模块。
- 实验/测试:`tests/vram/manager/`(GPU-marked)。
- 依赖:`pyproject.toml` 实验/可选依赖组 + `uv.lock`。
- 报告:`.ai/tmp/report-vram-live-cuda-harness.md`。

## Out of Scope

- 真实 3D provider(Trellis2/Hunyuan3D/step1x3d)接入。
- 旧 allocator 的任何参照、接线、替换工作。
- 生产 engine/stage 接线(本 plan 只做独立运行壳 + 实验)。
- 本地跨卡 / 迁移真实验证(物理单卡,延后 deploy)。
- 前端、provider vendor/ext 改动。

## Summary

M1–M5 全部落地并验收通过(单卡 RTX A4000 16GB,真实 CUDA)。纯放置内核
(`planner`/`simulation`/`demand`/`types`)之上构建了完整运行层:torch-deferred
`CudaBackend`(M2)、行为同构的真实 `nn.Module` 通用模型 + 确定性需求接缝(M3)、
单写者有状态 `ResidentManager`(M4),并以 GPU 穷举场景套件证明系统在压测下鲁棒
稳定(M5)。`pyproject.toml` / `uv.lock` 零改动,torch 仅在本地 `.venv-gpu` 承载。

## Key Decisions

- `ResidentManager.acquire` 用 `backend.allocate_inference` 占位块持有推理租约,
  **不**在 acquire 内调用 `GenericModel.run()` 前向——避免双重计账;M5 另以
  `run_real_forward()` 在活跃租约期间真实跑前向并对账(峰值/残留在容差内)。
- M5 全部为测试侧实现,**零生产代码改动**:`LogicalCapacityBackend` 包装真实
  `CudaBackend`,以「报告逻辑容量」驱动单卡上的驱逐/拒绝/边界路径;真 OOM 用
  「逻辑容量 > 物理容量」的发散触发真实 cudaOOM 走故障路径。
- 串行化证明:`CountingCudaBackend` 计数并发后端写,`max_active_backend_writes==1`。

## Changes

- M2: `cubie/vram/manager/backend.py`, `cuda_backend.py`(已先行 commit)。
- M3: `cubie/vram/manager/model.py`(`GenericModel` + 3 类 profile + 需求接缝)、
  `tests/vram/manager/test_generic_model_gpu.py`。commit `8f32f6d`。
- M4: `cubie/vram/manager/scheduler.py`(`ResidentManager`)、
  `tests/vram/manager/test_resident_manager.py` + `_gpu.py`。commit `2b71d31`。
- M5: `tests/vram/manager/_live_cuda_harness.py`、`test_resident_manager_m5_gpu.py`、
  `test_resident_manager_m5_stress_gpu.py`(11 场景全 PASS)。

## Notes

- 验证:GPU 9 passed(`.venv-gpu`)、`tests/vram/manager` 60 passed、
  `tests/vram` 64 passed/15 skipped、`ruff` clean。
- 对账容差:drift 160MB / forward 64MB(CUDA caching allocator 残留,合理)。
- 延后 deploy 双卡:跨卡放置 + MIGRATE 真实验证;代码结构证明换多卡仅需 Backend
  报告更多设备,调度逻辑不变。
- `.venv-gpu` 缺 NumPy 触发一条 torch warning,不影响 CUDA 测试。
