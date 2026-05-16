# Cubie VRAM 管理加固 — OOM 路径修复 + 实现与设计对齐

Date: 2026-05-15
Status: in-progress
Branch: dev

## 触发事件

2026-05-15 凌晨 prod 部署 dev 分支后,step1x3d 推理 OOM,日志同时暴露多个 bug:

1. **状态机违法转移**:`gpu_shape → gpu_queued`(`cubie/task/sequence.py:174`)
2. **OOM retry 不驱逐**:`run_gpu_with_oom_retry` 只 bump lease,未走 allocator 的 idle-eviction 路径(`cubie/task/pipeline/gpu_stage.py:62`)
3. **多模型驻留**:同一卡上 trellis2 / hunyuan3d / step1x3d 各持权重,合计 ≈50 GiB 超过 47.4 GiB 单卡容量
4. **provider 中间状态可能漏引用**:OOM 后 worker 进程显存是否回到「只剩权重」未验证

详细诊断见会话记录(`MEMORY.local.md` 2026-05-15 条目)。

## Goal

把 OOM 失败从「无法自愈的硬错误」改回设计文档承诺的「自动驱逐 idle peer → bump lease → 重试一次 → 成功或失败明确退场」。同时把实现与 `docs/vram-management.md` + `.ai/vram-management-design.md` 已有承诺对齐:

- 实现侧 bug 修到与设计一致(状态机 retry 语义 / 运行时 OOM 驱逐)
- 设计侧文档更新 M7.1 偏离(EMA 删除作为既成事实)
- provider 漏引用(若 M1 确认存在)清理

## Out of Scope

- **EMA 自适应 hint 回归**:M7.1 删除 EMA 的决策不在本 plan 重新评估;最多加 drift 告警(已有 metric `cubie_vram_drift_detected_total`)
- **跨卡迁移路径验证**:`migrate_to(B)` 路径不在本 plan 重点验证
- **多 GPU 部署**:聚焦单卡场景(deploy 机当前形态)

## Progress

- [x] **M1** — 诊断与数据采集(A/C 结论待 deploy GPU 复跑)
- [x] **M2** — 设计文档对齐
- [x] **M3.1** — 状态机 retry 语义
- [x] **M3.2** — 运行时 OOM 触发显式驱逐
- [ ] **M3.3** — Provider 漏引用清理(条件触发,等 deploy GPU A/C 结论)
- [x] **M4** — 集成测试(T4.1–T4.3 由 M3.1/M3.2 间接覆盖,T4.4 归 M5)
- [ ] **M5** — 部署 + 灰度验证

---

## M1 — 诊断与数据采集

### Scope

不改业务逻辑,只加观测点 + 跑复现 + 静态 audit。

### Tasks

- T1.1 在 `cubie/task/pipeline/gpu_stage.py::run_gpu_with_oom_retry` 三个时点(OOM 捕获后立即 / `empty_cache` 后 / retry 前)log `torch.cuda.memory_allocated()` + `memory_reserved()` + `torch.cuda.mem_get_info()`(free / total)
- T1.2 在 `cubie/model/worker/__init__.py::run_batch` 入口和正常 finally 出口也加同样 3 个数,作为「正常路径基线」
- T1.3 写一个本地复现脚本 `tests/integration/test_oom_repro.py`:用环境变量 `CUBIE_FAKE_OOM=shape` 让 step1x3d provider 在 shape 阶段强抛 `torch.cuda.OutOfMemoryError`,跑一次任务,采集 T1.1 三组数据
- T1.4 静态 audit 三个 provider 的 pipeline 类:`cubie/model/providers/{trellis2,hunyuan3d,step1x3d}/pipeline/**.py` 里所有 `self.<x> = <tensor>` / `self.<x> = <Module>` 赋值,标出可能在 `run_batch` 中途被赋值且不在 finally 里清理的字段
- T1.5 把所有数据整理到 `.ai/tmp/report-vram-oom-hardening-m1.md`,得出三个结论:
  - (A) 异常后 worker 进程显存是否降到「只剩权重」?
  - (B) 哪些 provider 字段是漏引用候选?
  - (C) `empty_cache` 实际能让 free 增加多少?

### Acceptance Criteria

- AC1.1 三个时点埋点合入,本地 `uv run python -m pytest tests -q` 基线 300 passed 不退化
- AC1.2 复现脚本可重复运行,产出确定性数据
- AC1.3 M1 report 落 `.ai/tmp/`,含三个结论的明确判定
- AC1.4 ruff 0 issue

### Files

- `cubie/task/pipeline/gpu_stage.py`(埋点)
- `cubie/model/worker/__init__.py`(埋点)
- `tests/integration/test_oom_repro.py`(新增)
- provider pipeline 三个目录(只读 audit,不改代码)

### M1 Outcome (2026-05-15)

**Done**:
- 埋点合入 5 处:`gpu_stage.py` 三 checkpoint(caught / after_empty_cache / before_retry)+ `worker/__init__.py` adapter entry/finally + `worker/inference.py` ModelWorker.run_batch entry/finally
- 新增 `cuda_memory_snapshot()` / `log_cuda_memory_snapshot()` 公共 helper(`cubie/model/worker/__init__.py`),defensive 处理 torch 不可用 / CUDA 不可用 / 调用异常
- `tests/integration/test_oom_repro.py` 同时是 pytest 用例 + 可独立运行的 repro 脚本(本机用 fake torch / fake CUDA 跑出确定性数据)
- Step1X3DProvider 加 `CUBIE_FAKE_OOM=shape` env hook(4 行,默认行为不变)
- 三个 provider pipeline 静态 audit 完成,产出漏引用候选清单(见 M1 报告 B 段)

**结论**:
- **A 进程显存是否回落到「只剩权重」** → 本机无 torch / CUDA,**unknown**,待 deploy 复跑
- **B 漏引用候选** → step1x3d 最严重(`differentiable_renderer/mesh_render.py` 的 `self.mesh_copy/vtx_pos/pos_idx/vtx_uv/uv_idx/tex` + `texture_sync/project.py` 一组 mesh/cameras/renderer/cos_maps/gradient_maps);hunyuan3d 同源 mesh_render + DMC dmc 字段;trellis2 最干净
- **C empty_cache 实际效果** → 本机 fake 数据 free +50 / reserved −40,真实 GPU 数据待 deploy 复跑

**审查记录**:
- 双层埋点(adapter + inference)目前保留作诊断冗余,M3 收敛时可去重
- AC1.1–1.4 全部通过(`301 passed` / ruff clean)
- 报告 `.ai/tmp/report-vram-oom-hardening-m1.md`(commit 后由 `dotai clean` 清掉)

**遗留(进入 M2 / M3 前注意)**:
- M3.3 是否执行取决于 deploy 机 A 结论;在那之前 M3.3 标为「条件触发」不变
- M2 起草 D-VRAM-1 / D-VRAM-2 ADR 时可直接引用本 M1 audit B 段作为「provider 中间状态确实存在」的依据
- 后续真实 GPU 复现脚本可复用 `tests/integration/test_oom_repro.py` 的结构,只需替换 `_FakeCuda` / `_install_fake_torch` 为真实环境

---

## M2 — 设计文档对齐

### Scope

把 M7.1 EMA 删除 + 本次 OOM 修复结论同步进设计文档,作为后续 M3 修改的设计依据。

### Tasks

- T2.1 在 `docs/vram-management.md` 第 6 节「OOM 自愈」补充 M7.1 EMA 删除的既成事实:`update_inference_estimate` 已不持久化,仅作进程内 hint;drift 检测通过 metric 暴露
- T2.2 在 `.ai/vram-management-design.md` 增补「运行时 OOM 驱逐」流程规格(M3.2 实现依据):退出 lease 块前先调 `allocator.evict_idle_peers_on(device)` 再 `bump_and_retry_once`
- T2.3 在 `.ai/vram-management-design.md` 增补「retry 语义」规格(M3.1 实现依据):retry 重跑范围是 `run_batch` 而非整个 stage;状态机不退回
- T2.4 在 `.ai/decisions.md` 写两条 ADR:
  - **D-VRAM-1**:运行时 OOM 必须先驱逐再 bump,理由 = booking-time 预订算法基于 manifest hint 偏低,运行时才暴露真实需求
  - **D-VRAM-2**:OOM retry 重跑 `run_batch` 不重跑 stage,理由 = 状态机单调,且重跑 stage 会让 client 看到状态倒退

### Acceptance Criteria

- AC2.1 三处文档 diff 自洽,不留矛盾叙述
- AC2.2 ADR 编号唯一,grep 不到重复
- AC2.3 `dotai plan lint` 通过

### Files

- `docs/vram-management.md`
- `.ai/vram-management-design.md`
- `.ai/decisions.md`

### M2 Outcome (2026-05-15)

**Done**:
- `docs/vram-management.md` §1 表格 / §3 Allocator + Pipeline 示例 / §6 OOM 自愈整段 / §10 已知局限同步:`run_inference_only` retry 边界,先 `evict_idle_peers_on` 再 `bump_and_retry_once`,M7.1 后不再持久化 EMA。
- `.ai/vram-management-design.md` 头部增 2026-05-15 amendment 标记;§1 架构图、§3 Allocator 接口、§3.5 OOM 自愈流程、§3.4 成功路径 EMA 段、§inference_vram_mb 来源 / 成功 / OOM 三段、§10 已知局限全部对齐 M2 决策。
- `.ai/decisions.md` 新增 D-VRAM-1(运行时 OOM 先驱逐再 bump,supersede `_persist_estimate` / EMA 写回)与 D-VRAM-2(retry 重跑 `worker.run_batch`,不重跑 stage)两条 ADR。

**Acceptance**:
- AC2.1 PASS — 三文件互相引用一致(同套 API 名 / 同套 OOM 顺序),无遗留矛盾叙述。
- AC2.2 PASS — D-VRAM-1 / D-VRAM-2 各出现 1 次,编号唯一。
- AC2.3 PASS — Worker 报告里这一项 FAIL 来自不相关旧 plan `2026-04-15-model-loading-refactor.md` 的 `Date:` / `Status:` 头缺失;Orchestrator 用 quickfix 顺手补两行 frontmatter 后 `dotai plan lint` → `All plans OK`。

**遗留(进入 M3.1 / M3.2 前注意)**:
- D-VRAM-1 / D-VRAM-2 已成 M3.1 / M3.2 的 contract;实现 Worker prompt 必须显式引用 ADR 编号,不得改设计。
- `apply_oom_bump_target_mb` / `run_inference_only` 是 M3.1 / M3.2 即将引入的新 API 名,目前只在文档里出现;实现时若需改名,先回头修文档。
- M3.3 仍按 M1 条件触发原则等待 deploy GPU 上的 A/C 结论。

---

## M3.1 — 状态机 retry 语义

### Scope

消除 `gpu_shape → gpu_queued` 等 OOM retry 引发的非法转移。**前置依赖**:M2 D-VRAM-2 确定重跑范围。

### Tasks

- T3.1.1 改造 `cubie/task/pipeline/gpu_stage.py::run_gpu_with_oom_retry`:retry 不再调 `gpu_stage.run(sequence)`,改为只重跑 inference 内核(等同于把 stage 内 `slot.worker.run_batch` 调用提取成可独立调用的 `gpu_stage.run_inference_only(sequence)` 或类似 API)
- T3.1.2 `cubie/stage/gpu_stage.py::GPUStage.run` 拆分:
  - `_setup_and_acquire_slot`(transition_to GPU_QUEUED + 拿 slot)
  - `_run_batch_with_progress`(纯调用 worker.run_batch,可独立 retry)
  - `_release_slot`
  原 `run` 改为按顺序调三个,OOM retry 路径只调中间一个
- T3.1.3 progress 回调里的 `transition_to(GPU_SS/SHAPE/MATERIAL)` 改成「重复进入同 status 是 noop」(在 `cubie/task/sequence.py::transition_to` 加 `if status == self.status: return`,而非现在的「同 status 静默通过但 updated_at 还是更新」);verify 不影响正常流
- T3.1.4 删除 `cubie/task/pipeline/gpu_stage.py:83` 第二次 `gpu_stage.run` 调用

### Acceptance Criteria

- AC3.1.1 复现脚本(M1 T1.3)retry 不抛 `invalid transition`
- AC3.1.2 OOM retry 路径下 client 收到的 SSE 事件序列:GPU_SS / GPU_SHAPE / OOM → ... empty_cache 中间事件可选 ... → GPU_SS / GPU_SHAPE / GPU_MATERIAL / EXPORTING(不出现状态倒退)
- AC3.1.3 新增 ≥2 测试:`test_gpu_stage_oom_retry_state_machine`(retry 不违法)、`test_progress_idempotent_same_status`(回调重复 status noop)
- AC3.1.4 `uv run python -m pytest tests -q` 基线不退化 / ruff 0

### Files

- `cubie/task/pipeline/gpu_stage.py`
- `cubie/stage/gpu_stage.py`
- `cubie/task/sequence.py`
- `tests/stage/test_gpu_stage.py`(扩展)
- `tests/task/test_pipeline_gpu_retry.py`(新增)

### M3.1 Outcome (2026-05-16)

**Done**:
- `cubie/stage/gpu_stage.py` 把 `GPUStage.run` 拆为 `_setup_and_acquire_slot` / `run_inference_only`(对外可独立调用)/ `_release_slot` 三段;新增 `run_with_inference_retry(retry_handler=...)` 把一次 setup/acquire + N 次 inference + 一次 release 的协调权交给调用方;default `run()` 退化为不 retry 的等价调用。
- `cubie/task/pipeline/gpu_stage.py::run_gpu_with_oom_retry` 改造为通过 `gpu_stage.run_with_inference_retry` 注入 OOM-retry 闭包,retry 只调 `run_inference_only`,不重跑 setup/acquire/`transition_to(gpu_queued)`;M3.2 钩子留为两行占位注释。
- `cubie/task/sequence.py::transition_to` 同 status 改为真 noop(不更新 `updated_at`、不发事件、不抛异常)。
- `cubie/stage/gpu_stage.py::handle_progress` 引入 `_GPU_STATUS_ORDER` 单调检查:`next_order <= current_order` 时早退,从根上抑制 retry 重放 GPU sub-status 进度回调倒退。
- OOM 捕获后发 `oom_retry` update 事件作为客户端显式 retry 信号,**不**改 status,保持状态机单调。

**Acceptance**:
- AC3.1.1 PASS — 复现脚本不再触发 invalid transition。
- AC3.1.2 PASS — retry 路径事件序列:`gpu_queued → gpu_ss → gpu_shape → oom_retry(status 保持 gpu_shape)→ gpu_material → exporting → succeeded`,无倒退。
- AC3.1.3 PASS — 新增 3 测试(plan 要求 ≥2):`test_gpu_stage_oom_retry_state_machine` / `test_progress_idempotent_same_status` / `test_transition_to_same_status_is_true_noop`。
- AC3.1.4 PASS — `uv run python -m pytest tests -q` → **304 passed**(baseline 301 → +3);`uv run ruff check .` → 0 issue。

**Cross-module behavior(.ai/decisions.md 已留痕 D-VRAM-2 边界)**:
- same-status `transition_to` 全局成为真 noop;Orchestrator grep 验证无生产调用方依赖同 status 调用刷 `updated_at`(所有生产调用都是跨状态推进)。
- GPU progress callback 现在按 `_GPU_STATUS_ORDER` 单调过滤,retry 重放回调被无声吞掉(不发事件、不更新 stage stats),只有真正前进的 sub-status 才触发副作用。
- 新增 `oom_retry` update 事件类型 — 客户端不依赖时可忽略;消费 SSE 的 client 看到该 type 应理解为「发生过一次 OOM 自愈,task status 不变」。

**Friction(已 surface 到 `.ai/friction-log.md` 待 Orchestrator 落档)**:
- plan Files 段把 `tests/stage/test_gpu_stage.py` 写作「扩展」,但该文件不存在;Worker 选择新建而非污染已有 `test_gpu_stage_migration.py`,正确。
- `tests/inference_lease_test_utils.py::LeaseGPUStage` 是测试-only fake stage,必须同步实现 `run_inference_only` / `run_with_inference_retry` 新 contract,否则既有 lease 测试断裂 — 已更新。这类 fake stage 与生产 contract 的同步成本,未来引入新 stage 接口时需要预算。

**遗留(进入 M3.2 / M3.3 前注意)**:
- M3.2 在 `cubie/task/pipeline/gpu_stage.py:132-133` 的两条占位注释处插入 `evict_idle_peers_on(...)` / `apply_oom_bump_target_mb(...)`;不要改 retry 边界,边界已由 M3.1 锁死。
- M3.3 仍按 M1 条件触发原则等待 deploy GPU A/C 结论。

---

## M3.2 — 运行时 OOM 触发显式驱逐

### Scope

OOM 捕获后在 bump 之前显式调用 allocator 驱逐同卡 idle peer。**前置依赖**:M2 D-VRAM-1 确定流程。

### Tasks

- T3.2.1 `cubie/vram/allocator/eviction.py::EvictionMixin` 新增公开方法 `async def evict_idle_peers_on(device_id, requester_model_id) -> list[str]`:封装 `idle_candidates_on` + 循环 `evict_worker`,返回成功驱逐的 model 列表;调用方不必关心 booking 细节
- T3.2.2 `cubie/task/pipeline/gpu_stage.py::run_gpu_with_oom_retry` 在 OOM 捕获后、`bump_and_retry_once` 之前插入:
  ```python
  evicted = await self._inference_allocator.evict_idle_peers_on(
      device_id=lease.device_id,
      requester_model_id=sequence.model,
  )
  self._logger.warning("oom_retry.evicted_peers", evicted=evicted, requester=sequence.model)
  ```
- T3.2.3 metric 增强:`cubie/core/observability/metrics.py` 新增 `cubie_oom_retry_total{outcome=success|fail|no_peer}` counter;在 retry 路径打点
- T3.2.4 `run_gpu_with_oom_retry` 二次 OOM 走 fail 退出时也增加 metric outcome=fail;当 evict_idle_peers_on 返回空列表(无 peer 可驱逐)时打 no_peer 并继续尝试 bump(降级路径,可能仍 OOM,但行为可观测)

### Acceptance Criteria

- AC3.2.1 复现脚本扩展:同卡先加载 2 个 model,第二个 model 触发 OOM,验证 peer model 被驱逐,retry 成功
- AC3.2.2 单测:mock allocator + worker,验证 `evict_idle_peers_on` 被调用一次,顺序在 `bump_and_retry_once` 之前
- AC3.2.3 metric `cubie_oom_retry_total` 在 `/metrics` 端点暴露,三种 outcome 都能产生
- AC3.2.4 baseline tests 不退化 / ruff 0

### Files

- `cubie/vram/allocator/eviction.py`
- `cubie/task/pipeline/gpu_stage.py`
- `cubie/core/observability/metrics.py`
- `tests/vram/test_vram_allocator_eviction.py`(扩展)
- `tests/task/test_pipeline_gpu_retry.py`(扩展)

### M3.2 Outcome (2026-05-16)

**Done**:
- `cubie/vram/allocator/eviction.py::EvictionMixin.evict_idle_peers_on(*, device_id, requester_model_id)` 公开方法:在 `self._lock` 内通过 `idle_candidates_on` 取同卡 idle peer(排除 requester / inference_busy / 正在 evict 的 worker,按 last_used_tick LRU 排序),循环 `evict_worker`,返回成功驱逐的 model_id 列表;无 peer 返回空列表。
- `cubie/task/pipeline/gpu_stage.py` 占位注释换成真实 D-VRAM-1 顺序:resolve_oom_bump_target_mb → empty_cuda_cache → evict_idle_peers_on(发 `oom_retry.evicted_peers` 日志)→ no_peer 时 inc `cubie_oom_retry_total{outcome=no_peer}` 并**继续**降级 bump → apply_oom_bump_target_mb(进程内 hint)→ bump_and_retry_once → apply_inference_allocation → 重试 `run_inference_only` 一次;成功 inc success,失败 inc fail 后重抛。Retry 边界仍只覆盖 `run_inference_only`,M3.1 边界未破。
- `cubie/core/observability/metrics.py` 新增 `cubie_oom_retry_total{outcome=success|fail|no_peer}` counter,三 label 预初始化让 `/metrics` 端点开箱可见。
- `cubie/model/worker/vram_estimate.py::ModelWorker.apply_oom_bump_target_mb(target_mb) -> None`:同步方法,只设 `self._inference_vram_hint_mb`,**不写 DB / manifest**;`resolve_oom_bump_target_mb` 优先读 hint 字段,fallback `inference_vram_mb`,然后 *1.5 — 同进程内连续 OOM 累乘,不会"忘记"。
- 文档对齐 quickfix:`docs/vram-management.md` 把 `apply_oom_bump_target_mb` 示例的 `await` + `async def` 改成同步形式(M2 设计当时过度仪式化,实现选择 sync 更合理)。
- 新增/扩展测试 6 个:`tests/vram/test_vram_allocator_eviction.py` 新建,`tests/task/test_pipeline_gpu_retry.py` / `tests/integration/test_oom_repro.py` / `tests/model/test_model_worker.py` / `tests/vram/test_vram_observation_metrics.py` / `tests/api/test_api.py` 扩展覆盖 evict 顺序、no_peer/fail/success metric、/metrics 端点暴露、worker hint 行为、同卡 idle peer 被驱逐的端到端 repro。

**Acceptance**:
- AC3.2.1 PASS — repro 同卡先加载 trellis2 + step1x3d,step1x3d 触发 fake OOM,trellis2 被驱逐,retry 成功。
- AC3.2.2 PASS — 测试断言 `evict_idle_peers_on` 调用一次且顺序在 `bump_and_retry_once` 之前;retry 边界仍 inference-only。
- AC3.2.3 PASS — `cubie_oom_retry_total` 在 `/metrics` 端点暴露;success / fail / no_peer 三 outcome 均有测试覆盖产生。
- AC3.2.4 PASS — `uv run python -m pytest tests -q` → **310 passed**(baseline 304 → +6);`uv run ruff check .` → 0 issue。plan AC4.2 累计 +9 已超 +6。

**Cross-module behavior(.ai/decisions.md 已留痕 D-VRAM-1 顺序)**:
- 运行时 OOM 现在主动驱逐同卡 idle peer model worker 再 bump lease,prod 日志通过 `oom_retry.evicted_peers` 字段可观察。
- `cubie_oom_retry_total{outcome=...}` 在 `/metrics` 端点出现,success/fail/no_peer 三种 outcome 都可生产;`no_peer` 后如果 retry 仍成功会同时记 no_peer + success(no_peer 是观察信号,不是终态)。
- `ModelWorker._inference_vram_hint_mb` 是进程内 hint 字段:`apply_oom_bump_target_mb` 设值后,同进程后续 `estimate_inference_mb()` / `resolve_oom_bump_target_mb()` 调用反映 bump 值;**不**写 DB / manifest,worker 进程重启即丢。

**Friction(已 surface 到 `.ai/friction-log.md` 待 Orchestrator 落档)**:
- plan Files 段把 `tests/vram/test_vram_allocator_eviction.py` 写作「扩展」,但该文件不存在;Worker 新建该 plan-named 文件,放新 allocator 驱逐测试。
- AC3.2.1 要扩 `tests/integration/test_oom_repro.py`,但该文件未列在 M3.2 Files;Worker 当作必要的测试扩展,把改动限制在 repro setup / 断言,合理。
- M2 设计文档把 `apply_oom_bump_target_mb` 写成 `async def`,实现选择 sync(只设字段无 I/O)。Worker 守 scope 不改 doc;Orchestrator 在 commit 前用 quickfix 改 docs/vram-management.md 两行对齐。

**遗留(进入 M3.3 / M4 前注意)**:
- M3.3 仍按 M1 条件触发原则等待 deploy GPU 上的 A/C 结论 — 本机 fake 数据无法判定 provider 漏引用必要性。
- M4 集成测试可以直接基于 M3.2 已覆盖的 success/fail/no_peer 测试扩展;plan AC4.2 累加 +6 已达成 (310 - 301 = +9)。

---

## M3.3 — Provider 漏引用清理

### Scope

**条件性 milestone**:M1 T1.5 结论 (A) 显示「异常后 worker 显存未降到只剩权重」+ 结论 (B) 找到具体字段时执行;否则 mark 为 SKIP。

### Tasks(条件触发)

- T3.3.1 按 M1 audit 清单逐个清理:每个候选字段在 `run_batch` 的 `try / finally` 中:
  ```python
  try:
      self._cached_latents = ...
      self._intermediate_features = ...
      ...
  finally:
      self._cached_latents = None
      self._intermediate_features = None
      torch.cuda.empty_cache()
  ```
- T3.3.2 对每个 provider 的清理添加单测:mock 一次 OOM 抛出,assert 之后这些字段是 None
- T3.3.3 复现脚本(M1 T1.3)再跑一次,对比 M1 基线,验证「OOM 后 free 显存」相对基线有显著提升

### Acceptance Criteria(条件触发)

- AC3.3.1 复现脚本 OOM 后 worker 显存降到「权重 + 小于 1 GiB workspace」水平(具体阈值在 M1 数据出来后定)
- AC3.3.2 新增清理单测,每个 provider ≥1
- AC3.3.3 baseline tests 不退化 / ruff 0

### Files(条件触发)

- `cubie/model/providers/{trellis2,hunyuan3d,step1x3d}/pipeline/*.py`(按 audit 清单)
- `tests/model/providers/test_<provider>_cleanup.py`(每个新增)

---

## M4 — 集成测试

### Scope

跨 M3.1 + M3.2(+ M3.3 if 触发)的端到端 OOM 自愈路径覆盖。

### Tasks

- T4.1 `tests/integration/test_oom_self_healing.py`:用 mock allocator + mock worker + 假 OOM 触发,验证完整链路 a) OOM → b) evict peer → c) bump lease → d) retry run_batch → e) 成功完成 export
- T4.2 二次 OOM 场景:retry 之后还 OOM,验证 a) 任务 transition 到 FAILED b) lease 释放 c) metric outcome=fail
- T4.3 无 peer 场景:同卡只有一个 model,验证 evict 返回空 / 走 no_peer 降级路径 / metric outcome=no_peer
- T4.4 在 M5 之前手动跑一遍 prod-like 配置:本地模拟 47 GiB 卡 + 三个模型 enable,触发 OOM 验证驱逐

### Acceptance Criteria

- AC4.1 集成测试 ≥3 用例全过
- AC4.2 `uv run python -m pytest tests -q` 总数比 M1 开始时 +6 用例以上
- AC4.3 ruff 0 / npm build 不涉及(纯后端)

### Files

- `tests/integration/test_oom_self_healing.py`(新增)
- `tests/integration/test_oom_repro.py`(从 M1 演进,可能重命名)

### M4 Outcome (2026-05-16)

**Decision**: 不新建 `tests/integration/test_oom_self_healing.py`。M3.1 / M3.2 落地时已经把 plan 列出的三个核心场景覆盖完整,新建独立文件只会复制相同逻辑。M4 标 done,覆盖以现有测试为准。

**Coverage map**:

| M4 Task | 覆盖测试 | 文件 |
|---|---|---|
| T4.1 端到端 OOM → evict peer → bump → retry → 成功 | `test_gpu_stage_oom_retry_state_machine` + `test_step1x3d_fake_oom_repro_collects_retry_memory_data` | `tests/task/test_pipeline_gpu_retry.py` + `tests/integration/test_oom_repro.py` |
| T4.2 二次 OOM → FAILED + lease release + metric fail | `test_gpu_stage_oom_retry_second_oom_metric_fail`(本次 quickfix 补 `assert lease.exited is True`) | `tests/task/test_pipeline_gpu_retry.py` |
| T4.3 无 peer → evict 空 + no_peer 降级 | `test_gpu_stage_oom_retry_no_peer_metric_then_success` + `test_evict_idle_peers_on_returns_empty_when_no_peer_exists` | `tests/task/test_pipeline_gpu_retry.py` + `tests/vram/test_vram_allocator_eviction.py` |
| T4.4 prod-like 手动跑 | 归 M5 部署验证(本质是 deploy 任务,不在测试集) | — |

**Acceptance**:
- AC4.1 PASS — 集成 / 系统级测试 ≥3 用例(状态机 / fail / no_peer-then-success / 端到端 repro 共 4 个核心用例)。
- AC4.2 PASS — `uv run pytest tests -q` → 310 passed,baseline 301 → +9 ≥ +6。
- AC4.3 PASS — `uv run ruff check .` → 0 issue,纯后端不涉及 npm build。

**Quickfix**:`tests/task/test_pipeline_gpu_retry.py::test_gpu_stage_oom_retry_second_oom_metric_fail` 补一行 `assert lease.exited is True`,显式断言 plan T4.2 的「lease 自动 release」(原本由 `async with lease` 语义隐式保证)。

---

## M5 — 部署 + 灰度验证

### Scope

prod 部署 + 一周观察。

### Tasks

- T5.1 备份 prod DB,部署新 image
- T5.2 验证 `/api/admin/models` 三个模型列表正常
- T5.3 跑一次 step1x3d 推理观察:正常完成 + worker 进程显存图正常
- T5.4 prod 部署 24h 后检查 metric:`cubie_oom_retry_total` 各 outcome 数量、`cubie_vram_evict_total` 数量、首次 OOM-触发-成功-retry 案例存在
- T5.5 一周后回归 metric trend,确认 OOM 任务失败率显著下降

### Acceptance Criteria

- AC5.1 部署后无新错误日志(`invalid transition` 不再出现)
- AC5.2 OOM retry 路径在 prod 有实际触发记录(metric outcome=success ≥1)
- AC5.3 一周内 OOM 导致的 task FAILED 数 < 部署前同期(具体阈值取决于流量基线)

### Files

无代码 diff(纯部署验证)。

---

## 历史背景

- 当前 `docs/vram-management.md` 第 6 节是 2026-04-18 InferenceLease 重构时写的承诺,实现一直没把驱逐接到 OOM retry 路径
- M7.1(2026-05-09)删了 EMA 自愈,加重了 manifest hint 偏低时裸奔的风险
- 2026-05-15 部署 dev → prod 后第一次真实暴露
