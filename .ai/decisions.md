# 关键决策日志

> 记录影响调试和开发判断的重要行为变更，按时间倒序。
> AI Coder 完成任务后，若有影响其他模块行为的变更，在此追加一条。

---

## 2026-05-30

- **D-VRAM-5 — GPU 阶段协作式 cancel 收尾:cancellation 成为独立终态 CANCELLED(区别于 FAILED)**(plan: `2026-05-29-vram-cancel-mechanism.md` M5):
  GPU_SS/GPU_SHAPE/GPU_MATERIAL 执行中收到 cancel 后的完整收尾路径落地。新增
  `cubie/stage/base.py:StageCancelled`(邻接 `StageExecutionError`,由 `cubie.stage` 导出)。
  `GPUStage._run_batch_with_progress` 把 provider/worker 抛的 `OperationCancelled`
  转为 `StageCancelled`;`run_with_inference_retry` 单独 catch `StageCancelled` 记
  `stage.cancelled`(区别于 `stage.failed`)再 re-raise,slot 释放仍走原有 `finally`。
  **OOM retry 排除**:`cubie/task/pipeline/gpu_stage.py` 的 retry_handler 两个 catch 块
  (first-run + retry-run)在通用 `except Exception`(OOM 分类/重试)**之前**先
  `except (StageCancelled, OperationCancelled): raise`,使 cancel 不被误当 OOM 重试
  (不产生 `oom_retry` event/metric)。**顶层归类**:`cubie/task/pipeline/execution.py`
  在 `StageExecutionError`(→FAILED)之前 catch `(StageCancelled, OperationCancelled)`
  → `mark_stage_cancelled` → `transition_to(CANCELLED)` + publish `cancelled` 事件
  (经 M2 publish 钩子 drop `_cancel_signals` 条目)。也兜底 catch 裸 `OperationCancelled`,
  使不经 `_run_batch_with_progress` 的 allocator/lease cancel 路径同样落 CANCELLED 而非
  FALLBACK FAILED。**状态机**:`cubie/task/sequence.py` 的 `ALLOWED_TRANSITIONS` 经验证
  已允许 GPU_SS/GPU_SHAPE/GPU_MATERIAL → CANCELLED,**未新增 transition**。
  **lease 释放**:inference lease 由 `pipeline/gpu_stage.py` 的 `async with lease`
  `__aexit__` 释放,scheduler slot 由 stage `finally` 释放,cancel catch 路径**不**手动
  二次释放(避免 double release);`reserve_for_task` 现接收 `cancel_signal` 使 lease
  获取阶段亦可 cancel。weight allocation 属模型常驻态(非 task-specific),cancel 不释放。
  影响:调试时 GPU 阶段 cancel 的任务终态为 `cancelled` 且 inference ledger 干净,
  日志为 `task.processing_cancelled` / `stage.cancelled`;真实 provider 内部仍未响应
  cancel(`_ = cancel_signal`,deploy 阶段单开 plan)。

## 2026-05-29

- **D-VRAM-4 — Mock 模式下 weight VRAM hint 由 `ModelWorker.apply_mock_provider_vram_estimates` 覆盖 DB 值**(plan: `2026-05-29-vram-cancel-mechanism.md` M0):
  生产 mock provider 路径下,`ModelStore` 的 `model_definitions` 行历史 manifest
  `weight_vram_mb=16000`(校准在 A6000 deploy 机)会被 `ModelWorker.load_estimates_from_db`
  读出,早于 provider 实例化,导致 A4000(14950 MiB free)上 API test 永久
  `insufficient VRAM`。修法:在 `ModelWorker` 引入 `mock_provider_mode: bool` 标志
  (由 `cubie.api.app_components.build_app_components` 注入 `config.is_mock_provider`),
  `load_estimates_from_db` 末尾若 mock 模式则调 `apply_mock_provider_vram_estimates`,
  按 `provider_type` 从 `cubie/model/providers/mock_vram.py` 的 scaled defaults
  (trellis2 5000/3000、step1x3d 4000/2500、hunyuan3d 3500/2000)+ `CUBIE_MOCK_<UPPER>_{WEIGHT,INFERENCE}_MB`
  env 覆盖,二次设置 `self.weight_vram_mb` / `self.inference_vram_mb`。
  影响:运行时 OOM 场景由 env 触发(无需改 fixture / DB);real 模式路径不受影响
  (mock_provider_mode=False 时短路)。`cubie/model/store/migrations.py:64` 的历史
  `SET weight_vram_mb = 16000` 修复 migration **不动**(语义是 DB 数据修复)。

## 2026-05-26

- **D-VRAM-3 — OOM 自愈不覆盖「请求者自身膨胀」型 OOM(观察,非新决策)**(plan: `2026-05-15-vram-oom-hardening.md` M5):
  M5 部署后真实 OOM 暴露 D-VRAM-1 驱逐策略的结构性边界:`evict_idle_peers_on`
  只驱逐**同卡 peer**,`empty_cache` 只归还 **cached** 块。当 OOM 由请求者**自己
  进程的 allocated(活引用)** 膨胀导致时(实测 step1x3d 单进程占 46.98 GiB / 45.04
  allocated,权重仅 17.6 GiB),无 peer 可驱逐 + cache 几乎为空 → 自愈链全失效,
  二次 OOM `fail`。这不是 M3.1/M3.2 的退化(retry 引擎正确触发、无 invalid
  transition),而是设计前提(压力来自 peer)不成立的场景。
  影响:M3.3(provider 漏引用清理)从「条件触发」转为**待 deploy `--query-compute-apps`
  数据判定 A(漏引用)vs B(真实峰值)** 后决定;调试时按 `cubie_oom_retry_total`
  outcome + 进程占用明细区分(见 `.ai/troubleshooting.md` §显存 OOM)。

- **跨卡放置缺口(观察,待立项)**(plan 同上 M5,Out of Scope):
  deploy 机为 2× RTX A6000(各 ~47.4 GiB),实测所有模型挤 GPU0、GPU1 闲置;
  GPU0 OOM 时 GPU1 还有 ~47 GiB 空。`request_weight` 设计上「不传 device_id 自选
  最优设备」,实际未把负载铺到 GPU1。根因(只暴露 device0 / 放置策略 prefer
  device0 / 其他)**调查中**,可能另开 plan。记此条供后续调试与排障引用,
  当前不预设解决方案。

## 2026-05-15

- **D-VRAM-1 — 运行时 OOM 必须先驱逐再 bump lease**（plan: `2026-05-15-vram-oom-hardening.md` M2/M3.2）：
  决策：`worker.run_batch()` 在 lease 块内抛 OOM 后，Pipeline 必须先调用
  `allocator.evict_idle_peers_on(device_id=lease.allocation.device_id, requester_model_id=sequence.model)`，
  再调用 `lease.bump_and_retry_once(bump_target)`。候选只限同卡 idle peer，排除 requester、
  inference busy 和正在 evict 的 worker；无 peer 时记录可观测结果后仍允许走 bump 降级路径。
  理由：booking-time 预订算法基于 manifest inference hint，hint 偏低时初始 booking
  可能通过，真实需求只能在 runtime kernel allocation 期间暴露。只 bump lease 会让账本
  数字变大，但不一定释放同卡物理显存；先驱逐 idle peer 才能把 retry 变成可自愈路径。
  影响：M3.2 新增 allocator 公开驱逐方法，并在 OOM retry 路径记录 evicted / no_peer / fail
  等观测信号。M7.1 后不恢复 EMA 写回，manifest hint 漂移继续通过
  `cubie_vram_drift_detected_total` 暴露；本条 supersede 早期 `_persist_estimate` / EMA
  写回相关表述。

- **D-VRAM-2 — OOM retry 重跑 `run_batch`，不重跑整个 GPU stage**（plan: `2026-05-15-vram-oom-hardening.md` M2/M3.1）：
  决策：OOM 自愈 retry 的边界是推理执行段 `worker.run_batch()`；不得重新执行整个
  GPU stage 的 setup、slot acquire 或 `transition_to(gpu_queued)` 等前置状态动作。
  理由：任务状态机必须单调。生产触发的 `gpu_shape → gpu_queued` 违法转移来自 retry
  重跑整个 stage；即使状态机放宽，客户端也会看到进度从后续 GPU sub-status 倒退到排队态。
  实现依据：M3.1 应把 GPU stage 拆出可独立 retry 的 run_batch 执行段，进度回调重复进入
  当前 status 时做 noop，retry 成功后继续走后续 GPU sub-status 和 export。

## 2026-05-08

- **M6.1 — Admin manifest API 落地(plan: `2026-05-06-model-manifest.md` M6.1)**:
  新增 `POST /api/admin/models/manifest`(YAML/JSON 双支持入参)+ `GET /api/admin/providers/{type}/manifest`。上传时全验证(schema / manifest_version strict / target traversal / extends 父存在 + 父无 extends / provider_type 注册 / components ⊇ provider declared)→ 通过则写 `model_definitions.manifest_json` + `download_status="downloading"` + 走 `WeightManager.download_from_manifest()` 后台下载。新通道 `download_from_manifest`(downloader.py +286)走 fetcher dispatcher,component 维度 fetch + dep_ref 走 dep_instances + extract: true 解归档。
  跨模块行为变化:
  - `WeightManager` 新公共方法:`download_from_manifest(manifest, model_id)` / `validate_manifest_sources(manifest)` / `get_provider_class(provider_type)`(G9 dispatch helper)
  - `model_definitions` 行通过新通道创建时,既写老字段(`weight_source` / `model_path` 等 BC 列)也写 `manifest_json`,与 M5 builtin row backfill 行为一致
  - `dep_ref` component 在 manifest 下载期间会创建/复用 `dep_instances` 行 + 写 `model_dep_requirements` 分配,与老 `download` 路径行为对齐(runtime dep 解析仍走 `resolve_dep_paths`)
  - 顺修 race:`report_progress` sleep 后未检查 `stop_event` 可覆盖 `done` 状态(`update_download_done` 后再写一帧 progress 把状态打回 `downloading`,快速下载场景)— 加 sleep 后二次 `stop_event.is_set()` 检查,2 行
  老接口 `POST /api/admin/models`(weightSource 单字段)/ `PATCH /api/admin/models/{id}` 完全不动,M7 删。新增 `tests/api/test_admin_models_manifest.py` 13 用例 + 真实 curl `extends: trellis2` E2E 验证通过(`download_status: done` + 3 个 dep 全 done)。
  AC:`uv run python -m pytest tests -q` → 293 passed(基线 280 + 13 新);`uv run ruff check .` → All checks passed!
  Friction:`persist_model_manifest_json` 用了 `model_store.require_db()` + `_lock` 私有属性(BC tax,M7 / store 重构时统一加 public method)。

## 2026-05-06

- **已知未修 bug:request_inference 在 mid-load worker 存在时误报 VRAMInsufficient**:`_attempt_local_book_with_eviction` 的 wait loop 不区分"device 上没有 worker"与"device 上有 mid-load worker"。后者(weight_allocated=False 但 _weight_allocation 已写入)被 `idle_candidates_on` 过滤,wait loop 在 `_MIGRATION_WAIT_SECONDS` 内等不到 mid-load 完成 → raise。生产现象:并发提交两个大模型任务时,后到的 inference 请求会被误报"insufficient VRAM"(其实只要等前者加载完就能驱逐)。修法待定(预计 ~60 行 diff:Worker.is_loading property + inference wait loop 区分对待 + 状态组合测试)。

- **Allocator 直接驱逐(`evict_worker`)现在通知 registry**(plan: `2026-05-06-stage-u-fix-allocator-eviction-registry-sync.md`):`VRAMAllocator` 加 `add_eviction_listener` API,`ModelRegistry.on_external_eviction` 注册为 listener — `evict_worker` 成功后 reset registry entry 到 `not_loaded`,清 `entry.worker`。`wait_ready` 在 ready 分支补防御 guard:见 `entry.worker.weight_allocated == False` 视为 stale,reset entry + re-trigger load + 继续 poll。修 pre-existing 架构 bug(自 `c204aac` 引入,与 cleanup batch K-T 无关)— trellis2 idle 被 evict 后再次提交触发 `RuntimeError("model not loaded")` 的症状。**注意**:这是补丁式修复 — 当前仍存两条 unload 代码路径(`registry.unload` vs `allocator.evict_worker`),只是终态一致。统一 unload 入口需重构 allocator 锁结构,作为后续架构清债任务。

## 2026-04-24

- **ModelScheduler 超 `max_loaded_models` cap 时自动 LRU evict，原 silent-return bug 修复**（plan: `2026-04-24-scheduler-cap-evict.md`）：
  现象：部署机 `max_loaded_models=2`，加载前两个模型正常；admin 面板点加载第三个模型（如 Step1X-3D）无反应、docker 日志无痕迹。
  根因：`engine/model_scheduler.py::_load_or_queue` 在 `len(loaded_models) >= cap` 时直接 `return`，任何入口（`request_load`、`on_task_queued`、`_startup_scan_queued_models`、`on_model_loaded` 重扫）在达到 cap 时均静默丢弃加载请求。原设计（plan `2026-03-23-scheduler-startup-scan.md`、`2026-03-24-model-scheduler-on-model-loaded-rescan.md`）语义是"超 cap 走驱逐链"，驱逐这一步从未实现。
  决策：超 cap 改为 LRU evict — 候选集筛选 `state == "ready"` 且 `worker.inference_busy == False` 且非目标模型；按 `ModelScheduler._last_used` tick 升序取首个（tick 相同 model_name 字典序稳定），`await ModelRegistry.unload(candidate)` 后继续加载目标。无候选（全部 ready 模型都在推理）→ raise `SchedulerCapReachedError`。
  异常传播：`request_load` 路径透传 `SchedulerCapReachedError`，由 `api/server.py::load_model` 捕获 → 返回 HTTP 409 + detail；`_startup_scan_queued_models` 路径就地 swallow + warning 日志（任务留 DB queued，下次事件重试），不影响服务启动。
  Cap 驱逐 vs VRAM 驱逐职责分工：
  - **Cap 驱逐（本 plan）**：`ModelScheduler` 负责，按全局 cap 计数判定，候选筛选用 `ModelRegistry.get_worker(name).inference_busy`，锁策略与 `_load_or_queue` 保持一致（不持 `self._lock`）
  - **VRAM 驱逐（既有，`engine/vram_allocator.py`）**：`_evict_worker` / `_idle_candidates_on` 按 device 维度显存不足触发，独立执行路径
  - 两者互不干扰，但都复用 `ModelScheduler.get_last_used_tick()` 作为 LRU 排序依据
  `_RegistryProtocol` 扩展：新增 `get_worker(name)` 和 async `unload(name)` 协议方法（实际 `ModelRegistry` 原本就有这两个方法，仅补充协议声明让 scheduler 可调用）。
  测试覆盖：6 项验收（evict 正向 / busy 跳过 / 无候选报错 / disabled 路径 / on_model_loaded 重扫不误 evict self / API 409 传播）。老测试 `test_scheduler_does_not_evict_when_slots_are_full` 原本 lock in 了要被修复的 bug 行为，已重命名 `test_scheduler_on_task_queued_evicts_lru_at_cap` 并翻转断言。
  影响文件：`engine/model_scheduler.py` / `api/server.py` / `tests/test_model_scheduler.py` / `tests/test_api.py`。全量 `220 passed`，ruff 无新增。

## 2026-04-19

- **TaskStore claim 路径 SELECT+UPDATE 原子化进单一 asyncio.Lock 临界区**（plan: `2026-04-18-taskstore-cursor-leak-fix.md`）：
  现象：生产观测到 `claim_next_queued_task` 抛 `sqlite3.OperationalError: database is locked`，5ms 间隔连续失败，busy_timeout=5000 不生效；task 卡 QUEUED，UI 进度 0%。
  根因：`storage/task_store_queries.py` 原实现 SELECT cursor 在 lock 外执行后未关闭，接着在同 connection 同张 `tasks` 表上 UPDATE，触发 **SQLITE_LOCKED**（非 SQLITE_BUSY）—— `busy_timeout` PRAGMA 不作用于 SQLITE_LOCKED，立即失败。
  决策：所有 storage 层 cursor 统一改 `async with db.execute(...) as cursor` 上下文管理（`task_store_queries.py` / `task_store_mutations.py` / `task_store_analytics.py`）；`claim_next_queued_task` 把 SELECT + UPDATE + commit 整体放进 `asyncio.Lock` 临界区，消除同 connection 上的 statement 交叠。
  取舍：牺牲同一 `TaskStore` 连接内 claim 的"SELECT 并行度"。这是无损取舍 —— aiosqlite 单 connection 本来就是 sqlite3 线程池串行执行，并行 SELECT 是伪并行；换来 SQLITE_LOCKED 绝迹。
  触发加剧因素：最近 VRAM 重构（commit `c204aac` / `01029b3`）新增 `_persist_estimate` 在每次 inference 后写 `model_store`（EMA 更新），6 个 store 共享同一 DB 文件下写入频率↑，暴露了本来潜伏的 cursor leak。
  验证：新增 `tests/test_task_store.py:287` 并发回归（120 task × 2 worker claim + 240 次 `model_store.update_model` 并发），无异常、claim 唯一、末态 queued=0；全量 `214 passed`。
  影响文件：`storage/task_store_queries.py` / `task_store_mutations.py` / `task_store_analytics.py` / `tests/test_task_store.py`。其他 store（`model_store.py` / `dep_store.py` / `settings_store.py` / `api_key_store.py`）cursor 用法未纳入本次范围，留待后续观察。

## 2026-04-18

- **Inference allocation 生命周期从 ModelWorker 搬到 pipeline（设计中，代码待改）**：
  现象：生产观测到 gpu stage 结束 → export stage 启动的 ~1s 窗口内，admin 面板
  从 "推理 5.5 GB / 外部 0" 突变为 "推理 0 / 外部 4 GB"，直到 export 完才恢复。
  根因：`engine/model_worker.py` 的 `run_inference` 在 `finally` 里提前 release
  inference allocation，但 `run_batch` 返回的 mesh 仍是 CUDA tensor，export stage
  才 `.cpu()` 转换释放显存 —— 中间 ~1s 显存被占着但账本写 0，差值被 dashboard
  归为 "外部占用"。
  决策：inference allocation 是 **per-task 资源**（不是 per-run_batch 执行资源），
  生命周期覆盖 gpu + export 两个 GPU-bound stage。引入 `InferenceLease` context
  manager + `VRAMAllocator.reserve_for_task`，由 pipeline 协调层持有；
  ModelWorker 退出 allocation 管理职责，只保留 run_batch / 估算 / OOM bump
  target / 迁移物理执行。
  替代方案：mesh 同步 `.cpu()` 后再 release（已被 commit `c61a17a` 回滚，
  会触发 SIGBUS） · 忽略面板显示（与用户语义要求不符） · 延长 release 时机
  但留在 ModelWorker 内（反向耦合）—— 均否决。
  影响：`engine/vram_allocator.py`（加 Lease）、`engine/model_worker.py`（剥离
  allocation）、pipeline 协调层（接 lease + OOM 重试搬家）、`stages/gpu/scheduler.py`
  （删 `configure_inference_admission` 死代码）。weight allocation、`_do_migration`
  核心逻辑、Model Scheduler、前端面板均不动。
  （plan: `.ai/plan/2026-04-18-inference-lease-lifecycle.md` · 设计更新:
  `.ai/vram-management-design.md` §1、§2、§3.4–3.6、§11）

- **SSE 进度上报修复：pipeline stage_cb + heartbeat 可解析事件**（commit `d903d56`）：
  `model/trellis2/pipeline/pipelines/trellis2_image_to_3d.py` `run()` 加 `stage_cb`
  参数，四个 pipeline_type 分支（512/1024/1024_cascade/1536_cascade）均在
  sparse_structure / shape_slat / tex_slat 完成后触发回调。
  `model/trellis2/provider.py:_run_single` 移除前后包裹的 emit_stage，改用
  `stage_cb=emit_stage` 传入。
  `api/server.py` SSE heartbeat 从 `": heartbeat\n\n"` 改为 `"event: heartbeat\ndata: {}\n\n"`，
  并加 `X-Accel-Buffering: no` 响应头防 nginx 缓冲。
  `web/src/app/gen3d-provider/use-task-realtime.ts` 在 `applyEventPayload` 之前
  guard 掉 heartbeat 事件 —— 否则 `applyTaskSnapshot` 在 payload 缺 progress 时
  会 fallback 到 `defaultProgressForStatus(status)`，每次心跳都把进度回退到该
  状态默认值（gpu_material 90% → 82%）。clear watchdog 放在 guard 之前。
  生产验证：进度从"5% → 直接 100%"变成"5% → 25% → 60% → 90% → 95% → 100%"，
  SSE 不再因 watchdog 超时回退到 polling。
  （plan: `.ai/plan/2026-04-18-fix-progress-reporting.md`）

## 2026-04-13

- **GPUSlotScheduler 支持 shutdown，reload/unload 不再挂死 in-flight 请求**：`stages/gpu/scheduler.py` 新增 `SchedulerShutdownError` + `GPUSlotScheduler.shutdown()`；`acquire()` 改为 `asyncio.wait({queue.get, shutdown_event}, FIRST_COMPLETED)` 模式，shutdown 触发时立刻抛错，异常路径释放 `inference_allocation_id` 防止账本漏账。竞态保护：`_restore_slot_from_task` 在 shutdown 赢但 get 也拿到 device_id 时把 device 回填队列，避免 slot 永久消失。`release()` 在 shutdown 后 early return 不回填 queue。（plan: 2026-04-12-gpu-inflight-hang-fix.md）

- **ModelRegistry 新增 `"unloading"` 中间态消除 Phase 3 evict 的 TOCTOU**：`engine/model_registry.py` 的 `unload()` 开头立即 `entry.state = "unloading"`，`get_runtime()` 的既有 `state != "ready"` 判定自动拒绝即将死亡的 runtime。Phase 5 `reload()` 在 `await self.unload()` 之前先调 `old_runtime.scheduler.shutdown()`（`getattr + callable` 兜底），唤醒旧 scheduler 上所有 waiting tasks。（plan: 2026-04-12-gpu-inflight-hang-fix.md）

- **`ProcessGPUWorker.stop()` 统一 fail pending run_batch futures**：`stages/gpu/worker.py` 抽出 `_fail_pending(reason)` helper，`stop()` 在清 `_pending` 前对所有未完成 future `set_exception(ModelProviderExecutionError("gpu_run", "worker stopped"))`。`_fail_startup_and_pending` 同样复用。之前 `stop()` 只 `_pending.clear()` 不 cancel futures，导致 caller 的 `await future` 永久阻塞，现修复。（plan: 2026-04-12-gpu-inflight-hang-fix.md）

- **GPUStage retry 合并 `SchedulerShutdownError` 和 `ExternalVRAMOccupationTimeoutError`**：`stages/gpu/stage.py` `GPUStage.run` 的 retry 循环现在捕获两类异常，两者共享同一个 `migration_attempted` single-shot 守卫，加起来最多重试 1 次。`SchedulerShutdownError` 分支调 `wait_ready` 拿新 runtime（迁移已由其他 task 触发，本 task 只需等结果），不主动调 `reload`。（plan: 2026-04-12-gpu-inflight-hang-fix.md）

## 2026-04-12

- **GPU 模型支持跨卡迁移（Phase 5）**：`engine/vram_allocator.py` 新增 `ExternalVRAMOccupationTimeoutError(VRAMAllocatorError)` 子类，Phase 4c 的外部占用超时路径改抛这个子类。`stages/gpu/stage.py` 的 `GPUStage.run` 在 `scheduler.acquire()` 处包一层 `while True` + `migration_attempted` single-shot retry：捕获该子类后调 `ModelRegistry.reload(model, exclude_device_ids=(old_device,))`，刷新 runtime 后重试一次；第二次同类超时直接抛错（避免全集群不够时死循环）。非该子类的 `VRAMAllocatorError` 不触发迁移，沿用既有抛错语义。（plan: 2026-04-12-gpu-device-migration.md）

- **新增 `ModelRegistry.reload(model_name, *, exclude_device_ids)` API**：`engine/model_registry.py` 串行化同模型的并发 reload（`self._lock` 临界区 + `_ModelEntry.excluded_device_ids` 标记 + `wait_ready` 锁外等待），避免多个请求竞相 unload/load。内部复用 `unload` + 新建 entry + `_load_runtime` 路径；迁移失败自然走 `_load_runtime` 的 except 分支进入 `state="error"`，触发 `model_unloaded_listener` → `vram_allocator.release` 释放账本。`runtime_loader` 签名新增 `exclude_device_ids: Iterable[str] | None` 参数，`_call_runtime_loader` 用 `while True` 逐个 pop 不支持的 kwarg 做 TypeError 兼容降级（与现有 `device_id` 兼容 pattern 同构）。（plan: 2026-04-12-gpu-device-migration.md）

- **`VRAMAllocator.acquire_inference` 外部占用超时失败语义**：wait loop 新增 `_track_external_occupation_wait` 辅助方法，仅在 `effective_free < booked_free`（即 NVML probe 汇报低于账本）期间累积等待时间，超过 `external_vram_wait_timeout_seconds`（默认 30s）→ `raise VRAMAllocatorError("external VRAM occupation timeout ...")`。之前行为是永久 wait；现在上游调用者（`GPUSlotScheduler`、`stages/gpu/worker.py` 等）会收到该异常 propagation。内部争抢（同卡推理互相排队）不计时，由 Phase 3 的 evict 兜底；probe 为 None 时 `effective_free == booked_free`，永不触发 timeout 路径，降级到 Phase 3 行为。（plan: 2026-04-11-gpu-device-assignment.md）

- **新增持久化动态配置 `external_vram_wait_timeout_seconds`**：`storage/settings_store.py` 增加 `EXTERNAL_VRAM_WAIT_TIMEOUT_SECONDS_KEY`；`api/server.py` 在 startup 从 SettingsStore 读取并注入 allocator，GET `/api/admin/settings` 暴露 `externalVramWaitTimeoutSeconds` 字段，PATCH 校验 > 0 并 live apply 到 allocator，无需重启生效；同时把 `vram_allocator` 加入 `AppContainer` 便于 endpoint 访问。（plan: 2026-04-11-gpu-device-assignment.md）

- **GPU 显存分配器启用 NVML 实时探针感知外部占用**：非 mock 模式的 `api/server.py` 在 `VRAMAllocator` 创建后注入 `engine/vram_probe.probe_device_free_mb`（基于 `pynvml` / NVML 驱动接口），allocator 的 `_effective_free_mb()` 现在以 `min(booked_free, nvml_actual_free)` 作为 `reserve()` 和 `_try_acquire_inference()` 的准入上限，能感知外部进程占用的显存而不再只看自己的账本。probe 采用懒加载 + init 失败永久缓存 + 线程锁保护，任何异常路径都降级到 booked_free，不会打断 allocator 决策。新增依赖 `nvidia-ml-py>=13.595.45`（用户显式授权），mock 模式完全跳过 probe 接入以保持纯内存行为。（plan: 2026-04-11-gpu-device-assignment.md）

- **同卡推理显存不足时启用 LRU 空闲模型卸载**：`api/server.py` 在 `ModelScheduler` 创建后注入 `vram_allocator.set_evict_callback(...)`，回调仅在同设备 `ready` 且无推理占用的模型里按 `ModelScheduler.get_last_used_tick()` 选择最久未使用项，调用 `ModelRegistry.unload()` 释放权重显存；卸载失败会记录 `vram_allocator.evict_failed` 并返回 False，回退到等待路径。（plan: 2026-04-11-gpu-device-assignment.md）

## 2026-04-11

- **模型加载改为按显存分配单卡启动 worker**：新增 `engine/vram_allocator.py`（`DeviceBudget` + `VRAMAllocator`）并接入 `api/server.py` 的 `runtime_loader`，加载时按 `weight_vram_mb` 选择单个 GPU，再把该 `device_id` 传给 `build_model_runtime(..., device_ids=(assigned_device,))`，不再为每个模型在所有 GPU 上各起一个 worker；卸载/加载失败会回收分配，避免后续模型被错误占用。（plan: 2026-04-11-gpu-device-assignment.md）

- **模型显存声明拆分为常驻权重与推理临时占用**：`storage/model_store.py` schema 增加 `weight_vram_mb` 与 `inference_vram_mb`（含迁移与 API 写入字段），`model/*/provider.py` 与 `model/base.py` 增加 `estimate_weight_vram_mb()` / `estimate_inference_vram_mb()`，`estimate_vram_mb()` 保持兼容输出总量；`engine/model_scheduler.py` 在估算可加载上限时优先使用 `weight_vram_mb`。（plan: 2026-04-11-gpu-device-assignment.md）

## 2026-03-30

- **模型运行时改为强依赖 dep_cache 就绪状态**：`api/server.py` 的 `build_model_runtime()` 在加载模型前会按 `model_dep_requirements -> dep_cache` 解析 `dep_paths`，任何依赖 `download_status != done`、`resolved_path` 为空或路径不存在都会直接抛 `ModelProviderConfigurationError`，避免运行时隐式联网或加载半成品依赖。（plan: 2026-03-30-weight-dep-b3.md）

- **离线兜底仅在 GPU 子进程启用**：`stages/gpu/worker.py` 在 `_build_process_provider()` 内设置 `HF_HUB_OFFLINE=1` 与 `TRANSFORMERS_OFFLINE=1`，主进程保持不设置，避免影响 `WeightManager` 与迁移脚本的依赖补齐流程。（plan: 2026-03-30-weight-dep-b3.md）

## 2026-03-26

- **GPU 子进程回传结果统一 CPU 化，避免 CUDA IPC 依赖**：`model/trellis2/provider.py` 在 `GenerationResult` 返回前递归将 tensor-like 值 `detach().cpu()`；`stages/gpu/worker.py` 新增 `_sanitize_generation_results_for_ipc()` 作为跨 provider 传输层兜底，确保 `multiprocessing.Queue` 不再裸传 CUDA tensor，规避容器内 `pidfd_getfd` 限制导致的 `rebuild_cuda_tensor/_new_shared_cuda` 失败。（plan: 2026-03-26-cuda-tensor-ipc-fix.md）

- **real + ProcessGPUWorker 模式主进程改为 metadata-only provider**：`api/server.py` 的 `build_provider()` 在 real 模式不再调用 `from_pretrained()`，改为构造各 provider 的 `metadata_only()` 实例；真实权重加载仅发生在 `stages/gpu/worker.py` 子进程 `_build_process_provider()`。主进程仍保留 `export_glb()`、`stages`、`estimate_vram_mb()` 能力，避免重复占用 GPU 显存。（plan: 2026-03-26-process-worker-main-process-metadata-provider.md）

- **HunYuan3D pipeline checkpoint 加载去外部目录依赖**：`model/hunyuan3d/pipeline/{shape,texture}.py` 改为在仓库内实现 checkpoint 解析与加载回退（`config.yaml + model(.variant).{safetensors|ckpt}`），不再依赖外部目录代码或 `model_index.json`；provider 调用方式保持不变。（plan: 2026-03-26-hunyuan3d-checkpoint-loading-no-external.md）

- **HunYuan3D pipeline 加载回退到上游 hy3dgen 语义**：`model/hunyuan3d/pipeline/{shape,texture}.py` 不再走 `diffusers.DiffusionPipeline.from_pretrained`（依赖 `model_index.json`），改为委托 `Hunyuan3D-2/hy3dgen/*/pipelines.py` 的 `from_pretrained`，恢复 `config.yaml + model(.fp16).safetensors/.ckpt` 的 checkpoint 加载路径。（plan: 2026-03-26-hunyuan3d-checkpoint-loading-fix.md）

- **Step1X-3D texture pipeline 恢复硬依赖 pytorch3d**：在 `docker/trellis2/Dockerfile` 显式安装 `pytorch3d` wheel，并回退 `model/step1x3d/provider.py` 的缺依赖降级逻辑，恢复 texture pipeline 原始加载语义（`ModuleNotFoundError` 仅在模块导入阶段被忽略，加载阶段失败仍报配置错误）。（plan: 2026-03-26-step1x3d-pytorch3d-docker-explicit-install.md）

## 2026-03-25

- **HunYuan3D real provider 改为仓库内 pipeline**：`model/hunyuan3d/provider.py` 不再运行时 import 外部 `hy3dgen`，统一切换为 `model/hunyuan3d/pipeline/{shape,texture}.py` 的自维护入口类；mock provider 与 BaseModelProvider 接口保持不变。（plan: 2026-03-25-hunyuan3d-pipeline-internalization.md）

## 2026-03-24

- **`wait_ready` 改为轮询**：模型未加载时不再立即 raise，改为轮询等待调度器触发加载。相关文件：`engine/model_registry.py`。（plan: 2026-03-24-model-registry-wait-ready-polling.md）

- **`on_model_loaded` 后补扫 pending 模型**：模型加载完成后自动触发一次 `_startup_scan_queued_models()`，避免"加载请求丢失"窗口。相关文件：`engine/model_scheduler.py`。（plan: 2026-03-24-model-scheduler-on-model-loaded-rescan.md）

## 2026-03-23

- **调度器启动扫描**：服务启动时自动扫描 QUEUED 任务并触发模型预热，不再需要手动触发。相关文件：`engine/model_scheduler.py`。（plan: 2026-03-23-scheduler-startup-scan.md）

- **模型路径从 DB 读取**：模型文件路径改为从 `model_definitions` 表读取，不再依赖 config.py 硬编码。相关文件：`storage/model_store.py`、`engine/model_registry.py`。（plan: 2026-03-23-model-path-from-db.md）
