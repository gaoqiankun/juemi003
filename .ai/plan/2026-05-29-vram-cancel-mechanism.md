# VRAM Cancel Mechanism — End-to-End Signal Threading

Date: 2026-05-29
Status: done
Branch: feat/vram-manager-redesign

## Progress

- M1 ✓ done (2026-05-29):`cubie/vram/cancel.py` 落地 `CancelSignal`(asyncio.Event-backed,single-shot)+ `OperationCancelled`;签名贯通 base → stage → worker adapter → AsyncGPUWorker → provider 全链路;4 个新 unit test;pytest no-CUDA 362 passed(baseline 163 远超),ruff 0 new。**Cross-module surprise**:`ProcessGPUWorker` 接受 `cancel_signal` 但因 asyncio.Event 不可跨 IPC 队列在子进程内忽略(`worker_main.py:96` 显式传 `None`)。M2/M5 子进程 cancel 需 IPC-兼容设计(multiprocessing.Event / 控制消息),将在 M2 提交时补 `.ai/decisions.md` 条目。
- **M0 ✓ done (2026-05-29,REVISE 后)**:Production mock provider parametric。新文件 `cubie/model/providers/mock_vram.py` 提供 `MOCK_VRAM_DEFAULTS_MB`(trellis2 5000/3000、step1x3d 4000/2500、hunyuan3d 3500/2000)+ `mock_vram_env_overrides`(读 `CUBIE_MOCK_<UPPER>_{WEIGHT,INFERENCE}_MB`)+ `resolve_mock_vram_mb`(kwarg > manifest hint > default 解析链)。3 个 Mock provider 加 `_PROVIDER_TYPE` 常量 + `__init__`/`from_manifest` `weight_mb`/`inference_mb` kwargs,`estimate_*` 改读 `self._weight_mb/self._inference_mb`。新增 2 个 `mock_manifest.yaml`(hunyuan3d / step1x3d)+ trellis2 校准到 5000/3000,`manifest.py:_MOCK_MANIFEST_PATHS` 注册。`factory._build_mock_provider` 走 env + manifest fallback。**Cross-module fix**(见 `.ai/decisions.md` D-VRAM-4):`ModelWorker` 加 `mock_provider_mode` 标志 + `apply_mock_provider_vram_estimates` 在 `load_estimates_from_db` 末尾按 provider_type 二次覆盖 weight/inference,解决 DB `weight_vram_mb=16000` 早于 provider 实例化导致 A4000 上 5 个 API test 永久 fail 的根因。`tests/vram/manager/constants.py` 抽 SCALED_TRELLIS2 常量、`tests/api/test_api.py` 加 `test_mock_vram_env_override_can_force_task_load_oom`(env 30000 触 OOM,plan 原写 20000 但 no-CUDA fallback 24 GiB 下不触,改 30000 保留语义)。pytest 369 passed(CUDA A4000)/ 78 passed(no-CUDA spot-check),ruff 0 new。**REVISE 历史**:首轮 Worker 顺手 format-on-save 在 4 个文件加 ~660 行 cosmetic line-wrap diff,Orchestrator 拒收并发 REVISE prompt,Worker 用 `git checkout 945b71e -- <file>` 回退后只重应用 M0 实质 delta,4 文件总 diff 从 660 → 198 行。
- **M2 ✓ done (2026-05-30)**:Engine signal map + `cancel_task` 改造。`PipelineCoordinator._cancel_signals: dict[str, CancelSignal]`(挂 coordinator,因其同时执行 GPU stage + 实现 `cancel_task`;engine 仅代理)。GPU stage 入口注册 signal(`ExecutionMixin.execute_one_stage` 的 `stage.name=="gpu"` 直跑路径 + `GPUStageMixin` lease 路径都覆盖,前者初版漏注册被 focused test 抓出后补上),terminal publish(`succeeded/failed/cancelled`)+ pipeline stop 时 `_drop_cancel_signal`。`cancel_task`:`GPU_QUEUED` 保持立即 `cancelled` 终态;`GPU_SS/GPU_SHAPE/GPU_MATERIAL`(plan 原写的 `GPU_LOADING/GPU_RUNNING` 在本 codebase **无字面状态**,Worker 正确映射到实际持久化的三个 GPU 进度状态)调 `signal.cancel()` 返回新 outcome `cancelling`;`EXPORTING/UPLOADING` 等仍 `not_cancellable`;终态 `already_terminal`。`CancelRequestResult.outcome` 是自由 `str` 无需扩枚举。**API 无改动**:`handle_cancel_task` 已把非 `already_terminal/not_cancellable` 当成功 → `cancelling` 自动 HTTP 200。stage 接口 `GPUStage.run()/run_with_inference_retry()` 加可选 `cancel_signal`,pipeline 用 `inspect.signature` 条件传参保留 custom/test stage 兼容。M2 范围内 provider 尚未真正响应 cancel(留 M3/M5),running-cancel 测试断言 signal 被设置但任务仍 SUCCEEDED。新增 3 个集成 test(queued 清理 / running 设 signal[GPU_SS,GPU_SHAPE] / failure 清理)。验证:A4000 真实 nvml `pytest tests -q` 372 passed/31 skipped,邻近套件 26 passed,ruff 0 new。**M5 IPC 建议**(Worker surface):`ProcessGPUWorker` 子进程阻塞在 `process_run_message()` 不读 request_queue,M5 cancel 宜用 per-worker `multiprocessing.Event` 而非控制消息。
- **M3 ✓ done (2026-05-30)**:Live mock provider 协作响应 cancel。`cubie/vram/manager/live/providers.py:LiveScaledProviderBase.run_batch` 删 `_ = cancel_signal`,在 run_batch 顶部 + 循环内每个 `await asyncio.sleep(0)` 前 `cancel_signal.raise_if_cancelled()`(仅 cancel_signal 非 None);`run_single` 同步无 await,不改(provider 内部 cancel 留后续)。新增 `tests/vram/test_live_provider_cancel.py`(4 test:normal with/without signal 保序、pre-cancel 在任何 run_single 前抛 `OperationCancelled`、cancel-between-images 不跑 image1,均断言 <0.1s)。code-review 报的 4 条 `[duplicate]`(providers.py:114-117 ↔ test:19-22)是 test probe 的 `run_single` override 忠实复制生产签名,intentional 正确。真实 provider 不动(OOS)。验证:A4000 `pytest tests -q` 378 passed/31 skipped,ruff 0 new,无 cross-module 影响。
- **M4 ✓ done (2026-05-30)**:Allocator inference wait 点协作 cancel。`request_inference`/`acquire_inference`/`reserve_for_task`(`InferenceLease`)/`request_weight` 全加 backward-compat `cancel_signal: CancelSignal | None = None`(默认 None 保持现行)。`_attempt_local_book_with_eviction` wait loop 三处 check:try_book 前、`await asyncio.sleep(_INFERENCE_WAIT_SECONDS)` 前、sleep 后(`_raise_if_cancelled` helper)。**关键 race 处理**:booking 在 evict await 期间成功但 cancel 已到时,先 `release_inference` 再 raise → 无 ledger 残留(AC4)。`evict_worker` await 不被 cancel 打断(清理动作),cancel 在 evict 返回后下一 check 生效。`request_weight` 接受 `cancel_signal` 但 `_ = cancel_signal` 忽略(无 wait loop,符合设计)。新增 `tests/vram/test_vram_allocator_cancel.py`(wait-loop timing / 零 ledger 残留 / lock 释放 / evict await cancel)。**validate 两轮 REVISE**:① code-review 报 `__init__.py:79/85` [duplicate],Orchestrator 误判 `InferenceLease._request_inference` 的 if/else 为冗余要求塌缩 → 引入回归(4 个 test_inference_lease_pipeline fail,因 `TrackingVRAMAllocator.request_inference` override 缺 `cancel_signal` 形参);② 正确解法:塌缩生产代码保留(始终传 `cancel_signal=self._cancel_signal`),修测试替身 `tests/inference_lease_test_utils.py:TrackingVRAMAllocator` override 补 `cancel_signal=None` 并转发 super,使其忠实于真实 `VRAMAllocator` 接口。验证:A4000 `pytest tests -q` 374 passed/31 skipped,ruff 0 new。教训见 MEMORY:测试替身 override 必须保持签名忠实。
- **M5 ✓ done (2026-05-30)**:Stage 收尾路径 + 状态机。新增 `cubie/stage/base.py:StageCancelled`(导出 `cubie.stage`,仿 `StageExecutionError`)。`GPUStage._run_batch_with_progress` 把 provider 抛的 `OperationCancelled` 转 `StageCancelled`;`run_with_inference_retry` 单独 catch 记 `stage.cancelled` 再 re-raise(slot 释放仍走原 `finally`)。**OOM retry 排除**:`pipeline/gpu_stage.py` retry_handler 两个 catch 块(first-run + retry-run)在通用 `except Exception`(OOM)**之前**先 `except (StageCancelled, OperationCancelled): raise`。**顶层归类**:`pipeline/execution.py` 在 `StageExecutionError`(→FAILED)前 catch `(StageCancelled, OperationCancelled)` → `mark_stage_cancelled` → `transition_to(CANCELLED)` + publish `cancelled`(经 M2 hook drop signal),兜底裸 `OperationCancelled` 使 allocator/lease cancel 路径也落 CANCELLED。**状态机 R1 验证**:`sequence.py:ALLOWED_TRANSITIONS` 已允许 GPU_SS/SHAPE/MATERIAL → CANCELLED,**未加 transition**。**lease**:inference lease 由 `async with lease` `__aexit__` 释放、slot 由 stage `finally` 释放,cancel catch 路径不二次释放;`reserve_for_task` 现收 `cancel_signal`。新增 parametrized 集成 test(GPU_SS/SHAPE/MATERIAL 三态 cancel → CANCELLED + 无 oom_retry + 无 succeeded + inference ledger clean + signal-map 清理,用真实 GPUStage/VRAMAllocator/InferenceLease + 协作 fake worker)。**StageCancelled-vs-propagate 决策**:选 StageCancelled + 防御性裸 OperationCancelled 双 catch。cross-module 行为变化已记 `.ai/decisions.md` D-VRAM-5。验证:A4000 `pytest tests -q` 381 passed/31 skipped,ruff 0 new。仅 2 处 Black 邻近换行(非 cosmetic 爆炸)。
- **M6 ✓ done (2026-06-01)**:Live runner 三个 cancel scenario。只动 `cubie/vram/manager/live/`(flow.py / providers.py / runner.py,零生产代码、零 cross-module)。`LiveFlowHarness.run_task` 加 optional `cancel_signal`/`progress_cb`/`images`(默认 None 向后兼容),透传给 `run_batch`,并加 `except BaseException` 在 run_batch 抛异常时释放 export mesh 再 re-raise(`finally` 仍释放 model)。`LiveScaledProviderBase.run_batch` 补每张 image 后的 cancel check(补全 M3 的 pre-batch/pre-image,使 progress hook 能在 run 中途触发 cancel)。新增并注册 `scenario_cancel_during_inference`(RESIDENT_BUSY 中 progress hook 在 gpu_material 触 cancel → provider 抛 `OperationCancelled` → lease 释放 → requester 回 RESIDENT_IDLE → CANCELLED → **同卡 peer 未被驱逐**,backend calls 无 `release-weight:trellis2`)、`scenario_cancel_during_allocator_wait`(真实 allocator `_INFERENCE_WAIT_SECONDS=0.01`,waiter 卡 `_attempt_local_book_with_eviction` wait loop 中 cancel → latency 0.005s ≤ wait+ε → 无 waiter booking 残留)、`scenario_cancel_during_load`(victim evict 进行中 cancel → evict **不被打断** → request_weight 返回后 `raise_if_cancelled` → 释放 requester allocation → CANCELLED,终态决策 `cancelled_after_weight_evict`,并保留 `VRAMInsufficientError` 分支兜底)。**终态判定**:`cancel_during_load` 定为 CANCELLED——`WeightMixin.request_weight` 接受 `cancel_signal` 但 evict await 期间不抛,scenario 在 evict/load await 返回后立即查 signal 定义 live load 语义。**Docker 实跑验证**(`scripts/run_all_vram_scenarios.sh` 三个 scenario):exit=0/0/0,容器内存峰值 613/308/85 MB,host 无 OOM;jsonl 日志 `live_assert.pass` = 27/9/12、fail=0,每场景唯一 traceback 是预期 `OperationCancelled`。`ruff check cubie/vram/manager/live` clean,`tests/vram/test_live_provider_cancel.py`+`test_vram_allocator_cancel.py` 6 passed。runner.py 增至 ~1590 行,沿用 plan 行 137 + MEMORY Pending Decisions 的拆分豁免。

## Summary

cancel 信号从 `cancel_task` API → engine signal map → stage 收尾 → allocator wait loops → mock provider 内部**全链路打通**,协作式干净中断(不泄漏 ledger、释放 inference lease、状态机收尾 CANCELLED、不出 invalid transition、不误触 OOM retry)。M0(production mock parametric)→ M1(CancelSignal 接口+签名贯通)→ M2(engine signal map + cancel_task `cancelling` outcome)→ M3(live mock provider 响应)→ M4(allocator inference wait 点协作)→ M5(stage `StageCancelled` 收尾 + 状态机)→ M7(全链路集成测试)→ M6(live runner 三 scenario 真机验证)全部 done。真实 provider 内部 cancel 落地按设计留 deploy 阶段。

## Key Decisions

- **协作式 cancel 而非强制 task.cancel()**:VRAM ledger 是显式状态,强制中断会留 dangling allocation;统一 `CancelSignal`(asyncio.Event-backed,single-shot 不可撤销)+ 各等待点 `raise_if_cancelled()`。
- **新 outcome `cancelling`**(M2):GPU_QUEUED 立即 `cancelled` 终态;GPU_SS/SHAPE/MATERIAL 设 signal 返回 `cancelling`,终态由 stage 收尾写入。`CancelRequestResult.outcome` 自由 str 无需扩枚举,API 自动 HTTP 200。
- **stage 收尾责任在 stage**(M5):provider 抛 `OperationCancelled` → stage 转 `StageCancelled` + 防御性裸 `OperationCancelled` 双 catch,retry handler 在通用 OOM except **之前**排除 cancel 不重试。
- **evict 不被 cancel 打断**(M4/M6):evict 是清理动作,cancel 在 evict 返回后下一 check 生效,避免 dangling 状态。`cancel_during_load` 终态定 CANCELLED。
- **ProcessGPUWorker 子进程 cancel** 因 asyncio.Event 不可跨 IPC 留 deploy(建议 per-worker multiprocessing.Event)。

## Changes

- 新文件:`cubie/vram/cancel.py`(CancelSignal + OperationCancelled)、`cubie/model/providers/mock_vram.py`(parametric VRAM)、2 个 mock_manifest.yaml、`cubie/stage/base.py:StageCancelled`、多个 cancel 测试文件。
- 改造:`model/base.py`、`stage/gpu_stage.py`、`task/engine`+`pipeline`(signal map / cancel_task / 收尾)、`vram/allocator/inference.py`+`__init__.py`(wait 点协作)、`vram/manager/live/{flow,providers,runner}.py`(M3+M6 live 验证)。
- 测试:cancel 相关累计 15+ case;A4000 真实 nvml 全量 385 passed/31 skipped;Docker live 三 scenario PASS。

## Notes

- 真实 provider 内部 cancel、GPU_EXPORTING cancel、SSE 断连自动 cancel、双卡 mock、runner.py 拆分均按设计 OOS,留后续 plan。
- cross-module 行为变化已记 `.ai/decisions.md`(D-VRAM-4/5)。
- M6 是本分支(`feat/vram-manager-redesign`)最后一个 milestone,完成后具备 squash-merge 收口条件。
- **M7 ✓ done (2026-05-30)**:pytest 集成测试。盘点发现 AC7 大半已被前序 milestone 满足(cancel 测试累计 15+ case ≫ AC7 要求 ≥8;baseline 381/385 passed ≫ 171)。唯一真实缺口:`cancel_task` API → provider 真响应 → CANCELLED 端到端未覆盖(此前 engine 级测试用生产 mock 不响应 → 任务 SUCCEEDED;M5 全链路用 fake worker 不经 engine)。新建 `tests/integration/test_cancel_during_inference.py`(4 case:queued + running 参数化 GPU_SS/SHAPE/MATERIAL),真实 `AsyncGen3DEngine`/`PipelineCoordinator`/`GPUStage`/`ModelWorker`/`TrackingVRAMAllocator` + 注入 `_CancelResponsiveGPUWorker`(发真实 StageProgress 到真实持久化状态,cancel 后协作抛 `OperationCancelled`),`_UnexpectedExportStage` 守卫 cancelled 不进 export。断言:outcome(cancelled/cancelling)、run_calls(0/1)、`cancelled_at_status`(证明 signal 抵达 provider 边界)、CANCELLED 终态、ledger booked==0、`_cancel_signals` 清理、无 oom_retry/succeeded。生产代码零改动。验证:A4000 `pytest tests -q` 385 passed/31 skipped,ruff 0 new。可选 allocator-wait 时机未加(engine 路径 lease 早于 GPU_QUEUED 可见,M4 已直接覆盖)。

## Goal

把 cancel 信号从 `cancel_task` API 一路打通到 **stage / allocator wait loops / mock provider 内部**,任何 GPU 阶段(GPU_LOADING / GPU_RUNNING)以及 allocator inference acquire 的等待中收到 cancel 都能干净中断:不泄漏 ledger、释放 inference lease、状态机收尾为 CANCELLED、不出 invalid transition。本地用 scaled mock provider 跑出与真实 provider 流程等价的 cancel 行为,**真实 provider 内部 cancel_signal 落地不在本 plan 范围**(deploy 阶段再做)。

## 设计原则

1. **协作式 cancel**:cancel 不是强制 task.cancel(),而是设置 `CancelSignal` + 各等待点协作检查 → 抛 `OperationCancelled` → caller catch + 清理。原因:VRAM ledger 是显式状态,强制中断会留 dangling allocation。
2. **统一 signal 接口**:不引入两种 cancel 语义(asyncio.CancelledError vs flag),用单一 `CancelSignal` 类,内部可由 asyncio.Event 实现。
3. **单次 cancel 不可撤销**:`CancelSignal.cancel()` 是单向操作,一旦设置不能 reset(避免竞态)。
4. **签名贯通,不留隐式 None**:`cancel_signal: CancelSignal | None` 显式传参;现有 `cancel_flags=None` 暂留(deprecation tag),deploy 阶段 provider 落地时再清理。
5. **stage 收尾责任在 stage**:provider 抛 `OperationCancelled`,stage 负责释放 inference lease + 转 `StageCancelled` + 不重试(retry handler 只处理 OOM)。
6. **allocator 等待点协作**:`_attempt_local_book_with_eviction` 的 `await asyncio.sleep(...)` 前后检查 signal;持锁期间不阻塞 cancel(cancel 不需要拿 allocator lock)。

## 当前现实基线

(为 milestone 提供 grounding,执行时对照)

- API `cancel_task` 仅 GPU_QUEUED 可 cancel,其他状态返回 `not_cancellable`(`cubie/task/pipeline/lifecycle.py:55`)
- 4 个 provider `run_batch(cancel_flags=None)` 全部 `_ = cancel_flags` 忽略:step1x3d / hunyuan3d / trellis2 / `vram/manager/live/providers.py`
- `BaseModelProvider.run_batch` 协议带 `cancel_flags=None` 字段(`cubie/model/base.py:76`)— 字段已存在,信号未通
- Stage `gpu_stage._run_batch_with_progress` 调 `worker.run_batch(prepared_inputs=, options=, progress_cb=)` 不传 cancel_flags(`cubie/stage/gpu_stage.py:216`)
- Allocator 主等待点:`cubie/vram/allocator/inference.py:137` `while True:` 配 `await asyncio.sleep(_INFERENCE_WAIT_SECONDS)`(line 179),`_INFERENCE_WAIT_SECONDS` / `_MIGRATION_WAIT_SECONDS` 在 `__init__.py:226`
- Weight allocator 无 wait loop,但 `evict_worker` await;`_attempt_cross_device_migration` 单次扫描无等待
- 16 个 live scenarios 无 cancel 相关
- 状态机:GPU_LOADING / GPU_RUNNING → CANCELLED transition 合法性 **执行时确认**(`cubie/task/sequence.py`)

## Milestones

### M0 — Production mock provider parametric(必做,先于 M2)

**Why**:用户 2026-05-27 反馈明确「scaled provider 必须在 A4000 上跑通真实 nvml 路径」,且「需要 OOM 时调大、正常时调小」。Live harness `GenericModel` 路径做对了,production mock 路径(`cubie/model/providers/*/{provider.py, mock_manifest.yaml}`)从未继承此设计,硬编 15000/16000 校准在 A6000 deploy 机,造成 lab A4000 上 5 个 `tests/api/test_api.py::test_*` 永久 fail,M2-M7 真实 nvml 路径无法验证。

**Scope**:
- `MockTrellis2Provider` / `MockStep1X3DProvider` / `MockHunyuan3DProvider`(3 类):构造时接受 `weight_mb: int | None = None` / `inference_mb: int | None = None` / `inference_mb_per_unit: int | None = None`(覆盖 `batch_size * 20_000 - weight` 公式),默认从 manifest 的 `inference.weight_vram_mb` / `inference_vram_mb` 读;若 manifest 也没给 → 安全默认值(weight ~5000、inference ~3000,A4000-fit)
- `from_manifest(manifest, *, stage_delay_ms=60, weight_mb=None, inference_mb=None)`:新增 kwargs,透传到构造器
- `estimate_weight_vram_mb` / `estimate_inference_vram_mb`:不再硬编,读 self._weight_mb / self._inference_mb;`options` 仍可影响(保留现有 batch_size 公式语义,但参数化基线)
- `factory._build_mock_provider`:`from_manifest(manifest, stage_delay_ms=mock_delay_ms)` 不变(默认 None → manifest 值);新增可选 env 覆盖 `CUBIE_MOCK_<UPPER>_WEIGHT_MB` / `CUBIE_MOCK_<UPPER>_INFERENCE_MB`(供运行时 OOM 场景调大,无需改 fixture)
- 3 个 `mock_manifest.yaml`:`weight_vram_mb` / `inference_vram_mb` 校准到 A4000-fit baseline(trellis2:weight 5000 / inf 3000;step1x3d:weight 4000 / inf 2500;hunyuan3d:weight 3500 / inf 2000 — 这组数字需 Worker 在 plan 报告中验证 placement_planner / OOM 场景仍有意义,可微调)
- API/integration test fixtures(`tests/api/test_api.py` 及其 fixtures):需 OOM 的 test 显式注入大 weight(>14950),需正常的 test 用默认小 weight。Worker 调研 fixture 位置后定具体注入点(env var / monkeypatch / fixture param)
- `tests/vram/manager/test_placement_planner.py` 等 14+ 处 `16_000` 硬编:抽到模块级常量(`SCALED_TRELLIS2_WEIGHT_MB = 5_000` 等),所有 placement test 引用常量;OOM-trigger 类 test 用「常量 + N」表达「故意大」的语义
- `cubie/model/store/migrations.py:64` 中的 `SET weight_vram_mb = 16000` 是 DB 修复 migration,**不动**(历史数据修复,语义不变)

**AC**:
- AC0.1:`MockTrellis2Provider(weight_mb=N).estimate_weight_vram_mb({}) == N`;`from_manifest(manifest_with_5000).estimate_weight_vram_mb({}) == 5000`;构造时 kwarg 优先于 manifest
- AC0.2:`tests/api/test_api.py` 5 个之前 fail 的 test,在 A4000(CUDA 可见,真实 nvml)下 PASS;且在 `CUDA_VISIBLE_DEVICES=` 下仍 PASS
- AC0.3:新加 OOM 场景 test:显式注入 `weight_mb=20000` → API test 期望 `task.status=failed, reason="insufficient VRAM ..."`(验证「调大触发 OOM」语义在 production mock 路径成立)
- AC0.4:全量 `uv run python -m pytest tests -q` 在 A4000 CUDA 可见下 ≥ 162 baseline 不退化(此处 baseline 应以 A4000 真实 nvml 跑出的数字为准,而非 no-CUDA 数字);`ruff` 0 new
- AC0.5:`vram-live` harness 不受影响(独立路径,不应改)

**Out of Scope**(留后续):
- 真实 provider (Trellis2Provider 等非 Mock)的 estimate 不动
- migrations.py:64 的历史 DB 修复值
- 双卡 mock(deploy 阶段)
- mock_manifest.yaml 默认值的微调若 placement_planner 测试语义破坏,Worker 可调整数字,但需 plan 报告说明

新增 `cubie/vram/cancel.py`(或 `cubie/task/cancel.py`,具体路径由 Worker 调研后决定,优先级:`vram/` 若 allocator 也用,否则 `task/`):

- `class OperationCancelled(Exception)` — cancel 中断异常
- `class CancelSignal` — 简单接口:`cancel() / is_cancelled() / raise_if_cancelled()`,内部 asyncio.Event 或 threading.Event(根据 allocator/provider 是否跨线程决定 — Worker 调研)
- 不引入 cancel reason / who-cancelled metadata,留到 deploy 阶段(YAGNI)

签名贯通:
- `cubie/model/base.py:BaseModelProvider.run_batch`:新增 `cancel_signal: CancelSignal | None = None` 形参,保留 `cancel_flags=None`(暂兼容标记 `# deprecated, see plan 2026-05-29`)
- `cubie/stage/gpu_stage.py:_run_batch_with_progress`:接受 `cancel_signal` 并转发给 `worker.run_batch(..., cancel_signal=...)`
- `worker.run_batch` 转发给 `provider.run_batch(..., cancel_signal=...)`(若 worker 是 `cubie/model/runtime/...` 或类似的代理层,Worker 调研后定位)
- 真实 provider(step1x3d / hunyuan3d / trellis2)签名加 `cancel_signal=None` 形参但仍 `_ = cancel_signal`(deploy 阶段落地,本 plan **不动 provider 内部逻辑**)

**AC1**:`cubie/vram/cancel.py` 或 `cubie/task/cancel.py` 存在,`CancelSignal` + `OperationCancelled` 可被 import;pytest 单元测试覆盖 `cancel()` / `is_cancelled()` / `raise_if_cancelled()` 三方法;签名贯通无 type error。

### M2 — Engine signal map + cancel_task pipeline 改造

- `cubie/task/engine/tasks.py` 或 `pipeline/lifecycle.py`:维护 `_cancel_signals: dict[task_id, CancelSignal]`(line 159 附近)
- 任务进入 GPU stage 时(stage 入口)注册 signal,任务终态(SUCCEEDED / FAILED / CANCELLED)时移除
- `pipeline/lifecycle.py:cancel_task`(line 45)改造:
  - GPU_QUEUED:保持现行 → CANCELLED 终态(`cancelled` outcome)
  - GPU_LOADING / GPU_RUNNING:调用 `_cancel_signals[task_id].cancel()` → 返回新 outcome `cancelling`(区别于 `cancelled`);终态由 stage 收尾时写入
  - GPU_EXPORTING:保持 `not_cancellable`(**OOS**)
  - terminal status:保持 `already_terminal`
- 新 `CancelRequestResult` outcome `cancelling`(若 enum 严格,加值)

**AC2**:cancel_task 在 GPU_LOADING / GPU_RUNNING 下返回 `cancelling`;signal map 准确(注册/移除时机);pytest 集成测试:cancel_task → signal.is_cancelled() == True。

### M3 — Live mock provider 协作响应

- `cubie/vram/manager/live/providers.py:run_batch`(line 88-106):每个 `await asyncio.sleep(0)` 之前调 `cancel_signal.raise_if_cancelled()`(若 cancel_signal 非 None)
- `run_single` 内若有迭代点,在 progress_cb 调用前后插入检查(若无迭代,只在 run_batch 顶层检查即可)
- 真实 provider **不动**(OOS)

**AC3**:scaled mock provider 在 cancel 后下一个 `await asyncio.sleep(0)` 处抛 `OperationCancelled`(< 100ms 响应),不影响未 cancel 的正常 run_batch;新 unit test 覆盖。

### M4 — Allocator 等待点协作

- `cubie/vram/allocator/inference.py:_attempt_local_book_with_eviction`(line 137 `while True:`):在 `await asyncio.sleep(self._INFERENCE_WAIT_SECONDS)` 前后检查 `cancel_signal.raise_if_cancelled()`
- Allocator API `acquire_inference` / `request_weight` 等接受 `cancel_signal: CancelSignal | None = None` 形参,默认 None 保持当前行为
- `evict_worker` await 路径:若 evict 期间 cancel,允许 evict 完成(evict 是清理动作,不应被 cancel 打断,否则留 dangling 状态);cancel 在 evict 返回后下一次 wait 检查时生效
- Stage 调用 allocator 时传 cancel_signal
- 状态机协作:allocator 抛 `OperationCancelled` 时,caller(stage)负责清理 in-flight booking(若 try_book_inference 已成功但抛出,需 release;若未成功,无需清理)

**AC4**:allocator 在 inference wait loop 中 cancel 后 ≤ `_INFERENCE_WAIT_SECONDS + ε` 抛 `OperationCancelled`;无 ledger 残留(`vram_state()` 显示 booked == 0);新单元测试。

### M5 — Stage 收尾路径 + 状态机

- `cubie/stage/gpu_stage.py:_run_batch_with_progress`(line 208):try / except `OperationCancelled`:
  - 释放 inference lease(scheduler.release / allocator.release_inference)
  - 抛新异常 `StageCancelled`(或复用现有,Worker 调研:`cubie/stage/__init__.py` 是否有合适异常)
- `cubie/task/pipeline/gpu_stage.py:retry_handler`(line 78):catch `StageCancelled` 不重试,直接 re-raise
- 顶层 pipeline:catch `StageCancelled` → `transition_to(CANCELLED)` + `publish_update`
- 验证状态机:GPU_LOADING → CANCELLED、GPU_RUNNING → CANCELLED 是否合法(`cubie/task/sequence.py`);若非法,加入合法 transitions(并在 plan 报告中标注 cross-module 行为变化,记入 `.ai/decisions.md`)

**AC5**:GPU_LOADING/RUNNING 中 cancel → 最终状态 CANCELLED,无 invalid transition log;inference/weight ledger 在 cancel 后回到无该 task 的状态;不触发 OOM retry。

### M6 — Live scenarios

`cubie/vram/manager/live/runner.py` 新增三个 scenario:

- `scenario_cancel_during_inference`:模型已 RESIDENT_BUSY,run_batch 进行中触发 cancel → 验证:provider 抛 `OperationCancelled` → stage 释放 inference lease → 模型回 RESIDENT_IDLE → 状态机 CANCELLED → 同卡 peer 模型未被驱逐(cancel ≠ OOM)→ 无 ledger drift
- `scenario_cancel_during_allocator_wait`:占满 inference budget → 第二个 task 进入 `_attempt_local_book_with_eviction` wait loop → 触发 cancel → 验证 cancel 在 ≤ `_INFERENCE_WAIT_SECONDS` 内生效 → 抛 `OperationCancelled` → 状态机 CANCELLED → 无残留 booking
- `scenario_cancel_during_load`:模型未 resident,acquire_weight 期间触发 cancel(M4 weight allocator 不带 wait,主要测 cancel 在 evict await 后下一个 check 点生效)→ 若 evict 完成则 cancel 在 evict 后生效;若 evict 失败则 cancel 在 raise VRAMInsufficient 之前/之后(行为定义见执行)→ 状态机 CANCELLED 或 FAILED(由 try/except 顺序决定,Worker 在报告中明确)

scenario 注册:更新 `runner.run(scenarios)` 调度;遵守 AGENTS.md "harness 文件粒度问题留待功能完善后再整理"(MEMORY.md Pending Decisions),本 plan 不拆 runner.py。

**AC6**:三个 scenario 在 live runner 中 PASS(Docker-isolated `.venv-gpu`);三个 scenario 的事件流(allocator events + state machine transitions + ledger snapshots)在 plan 报告中记录;无 host-global OOM 风险(继承现有 Docker 隔离)。

### M7 — pytest 集成测试

- `tests/vram/test_cancel_signal.py`:CancelSignal 单元测试(M1)
- `tests/vram/test_cancel_allocator.py`:allocator wait + evict 中 cancel(M4)
- `tests/integration/test_cancel_during_inference.py`:API cancel_task → pipeline → stage → mock provider 全链路(M5);用 mock provider(不依赖 live CUDA),覆盖三类 cancel 时机(queued / loading / running)
- 现有测试 baseline ≥ 163 pass 保持;新增至少 8 个 cancel test cases

**AC7**:`uv run python -m pytest tests -q` 全绿 ≥ 171 pass(163 baseline + ≥ 8 new);`uv run ruff check .` 0 new issues。

## Out of Scope

- 真实 provider(step1x3d / hunyuan3d / trellis2)`cancel_signal` **内部实现**:provider 各自内部 pipeline 复杂(多步推理 / 子模型链),deploy 阶段单开 plan;本 plan 只让真实 provider 签名带 `cancel_signal` 但仍 `_ = cancel_signal` 忽略(行为不变)
- GPU_EXPORTING 阶段 cancel:导出已基本无 VRAM 持有,价值低,单独 plan
- SSE 连接断开自动 cancel:这是 API 层语义,与 VRAM 机制正交
- 已 SUCCEEDED / FAILED 任务的撤销:不在 cancel 语义内
- cancel reason / who-cancelled metadata:YAGNI,deploy 阶段视需要再加
- `runner.py` 1092 行拆分:遵守 MEMORY.md Pending Decisions(留待功能完善后)
- Allocator `_attempt_cross_device_migration`(单次扫描无 wait loop)的 cancel 支持:无 wait 即无 cancel 价值,不动
- probe 失败降级 / 双卡 MIGRATE / 真实 provider 接入:独立 plan(MEMORY.md Pending Decisions 中其他三项)

## Acceptance Criteria

- AC1: CancelSignal 接口 + OperationCancelled 异常存在,签名贯通(M1)
- AC2: cancel_task 在 GPU_LOADING/RUNNING 下设置 signal 并返回 `cancelling`(M2)
- AC3: mock provider 在 cancel 后 ≤ 100ms 抛 OperationCancelled(M3)
- AC4: allocator inference wait loop 在 cancel 后 ≤ `_INFERENCE_WAIT_SECONDS + ε` 抛 OperationCancelled,无 ledger 残留(M4)
- AC5: GPU_LOADING/RUNNING 中 cancel → CANCELLED 终态,无 invalid transition,lease 释放(M5)
- AC6: 三个 live scenario PASS,Docker-isolated,无 ledger drift,同卡 peer 不被错误驱逐(M6)
- AC7: pytest ≥ 171 pass,ruff 0 new issues,baseline 不退化(M7)

## Dispatch Order

M1 → M2(可并行 M3、M4 等 M1 完成)→ M5(等 M2/M3/M4)→ M6 → M7(贯穿,各 M 完成后增量补)。每个 M 单独 Worker dispatch,完成一个 commit 一个(AGENTS.md "每个任务的 plan 文件 status: done 必须和代码在同一个 commit"——本 plan 整体 done 在 M7 完成后)。

## Risks

- **R1**:状态机可能不允许 GPU_LOADING → CANCELLED / GPU_RUNNING → CANCELLED transition(`cubie/task/sequence.py`)。M5 执行时若发现需新增合法 transition,作为 cross-module 行为变化记入 `.ai/decisions.md`(Worker 报告必须 surface)。
- **R2**:Allocator 的 `_lock` 持锁期间 await asyncio.sleep 是否会阻塞 cancel? sleep 本身可被 cancel,但需确认 sleep 抛 `OperationCancelled` 后 lock 正确释放(`async with` 保证)。M4 测试需覆盖锁释放路径。
- **R3**:scaled mock provider 当前 `run_batch` 只有 `await asyncio.sleep(0)`(一次,line 98),cancel 响应粒度受限于 batch 内迭代次数。若实际 batch 大小为 1,cancel 几乎只能在进入 run_batch 之前生效。M3 执行时需在 `run_single` 内的合适时机也插入 cancel check(对照真实 provider 的迭代点设计)。
- **R4**:engine signal map 注册/移除时机错位会留 stale signal(进而被下一个同 task_id 重用)。M2 设计需明确:注册时机 = stage 入口;移除时机 = stage 终态(包括 cancel 终态);终态后再 cancel_task → `already_terminal`。
