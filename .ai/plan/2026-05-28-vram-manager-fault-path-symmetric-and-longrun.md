# VRAM 管理器 — weight-load OOM 对称 fault path + 长序列账本一致性

Date: 2026-05-28
Status: in-progress
Branch: feat/vram-manager-redesign

## Goal

把新 `ResidentManager` 的 OOM fault path 补对称:**inference 阶段(G2,已落地)
+ weight-load 阶段(本 plan)**,两条路径都给一次 manager 内自愈机会,救不了再
让 caller 兜底。同时新增长序列 live scenario,证明 manager 账本在 50+ cycle
混合操作(acquire / release / OOM / evict)下不漂移、不泄漏。

## 背景与设计基准

- G2 在 commit 2534d7c 已为 **inference OOM** 内化 fault path:`handle_inference_oom()` 公开 API → caller catch torch OOM 后调,manager `empty_cache + evict_idle_peers + bump retry`
- 对称缺口:**weight-load OOM 没有自愈**(`scheduler.py:344-363`),`_execute_decision` 撞 `BackendOOMError` 只 `_rollback_execution` + 抛
- 设计哲学(`cubie/vram/manager/__init__.py`):**OOM 是 fault path 不是规划器**;一次救机会 + 失败让 caller 兜底,跟 G2 hybrid 一致
- 真实流程对照(`gpu_stage.py:50`):caller 每 task 完成后调 `model_worker.empty_cuda_cache()`,这是真实 caller-side cache 整理,**live runner 当前没复刻**,导致长序列 drift 测试假相

## 设计原则(对 weight-load OOM)

- caller 不感知 retry — weight-load 是 acquire 内部的事,fault path 直接埋进 `_execute_decision`
- 复用 G2 已有私有方法 `_empty_cache(device_id)` + `_evict_idle_peers_on_device(device_id, requester_model_id)`,不引新组件
- retry 一次,仍 OOM → 走原有 `_rollback_execution` 全回滚 → 抛 `ResidentManagerExecutionError`(caller 决定要不要从客户端重试整个任务)
- 不动 acquire 公开签名,不引新 API
- 跟 inference OOM 的 retry 用同一 hardcoded `max_retries=1`,未来转配置项另议

## Milestones

### M1 — weight-load OOM 内部 fault path(生产改动)

- 改 `cubie/vram/manager/scheduler.py` `_execute_decision`:catch `BackendOOMError`(从 `BackendError` 区分)→ 一次 `_empty_cache(target) + _evict_idle_peers_on_device(target, request.model_id) + retry load_weight + retry allocate_inference` → 仍 `BackendOOMError` 才 `_rollback_execution` + 抛
- 内部状态变更:retry 路径产生的 evict 要正确合并进 `released` 列表(rollback 时知道要恢复哪些);本次自愈成功的话 evict 是「合法的」,不需要 rollback
- 错误传播:retry 成功 — 正常返回 inference;retry 失败 — 抛 `ResidentManagerExecutionError`,`__cause__` 是第二次 OOM(便于诊断)
- ledger 一致性:retry 期间 `_models` dict / `_residencies` / `_active` 三个内部结构按现有 evict + load 模式同步,不能漏 pop
- 不影响 inference OOM 路径(`handle_inference_oom`),保持完全独立

### M2 — weight-load OOM 真跑验证(live scenario)

- `cubie/vram/manager/live/runner.py` 新增 `scenario_weight_load_oom_recovery`:
  - 故意构造场景:同卡先 acquire 一个大模型 + idle release(成为 idle peer)→ 再 acquire 第二个模型,demand 算出的容量看似够但实际 load 撞 OOM(用 cuda_backend 的真实 OOM,不用合成异常)
  - 真跑必须看到:第一次 `load_weight` raise BackendOOMError → fault path empty_cache + evict idle peer → retry load_weight 成功 → 后续 inference + release 正常完成
  - 写入断言 + 日志事件链(参照 G2 scenario_true_oom_fault_path):`weight_load_oom_caught → fault_path_evicted → retry_load_succeeded → run_batch_succeeded`
  - 注册进 `ALL_SCENARIOS`

- 同时新增「retry 也 OOM」的 catastrophic 路径覆盖:`scenario_weight_load_retry_also_oom` 或在主 scenario 末尾追加分支
  - 构造没有 idle peer 可驱逐 + caller demand 真的塞不下 → fault path 救不了 → 抛 `ResidentManagerExecutionError` → 验证 `_models / _residencies / _active` 全清干净,manager 状态可继续接其他 acquire(状态一致性 > 异常本身)

### M3 — 长序列账本一致性 scenario(live)

- `cubie/vram/manager/live/runner.py` 新增 `scenario_long_sequence_ledger_drift`:
  - 50+ cycle 混合操作:轮转 3 个 model(step1x3d / hunyuan3d / trellis2 scaled)、随机 acquire / run_batch / release / 偶发触发 inference OOM 走 G2 retry / 偶发触发 evict
  - 每个 release 后**忠实复刻 `gpu_stage.py:50` caller-side `empty_cuda_cache()`**(provider 已暴露 `_flush_cuda` 或 runner harness 显式调 `torch.cuda.empty_cache(device)`)
  - 每 10 cycle 断言:对所有 device,`abs(observed_used - (reserved + ledger_sum + external_baseline))` 在阈值内(<= ~80MB caching allocator 抖动,具体阈值实测后定);`drift_mb` 不单调累积(window 内 max-min 在带内)
  - 退出条件:所有 lease 都 release 后,`device.inference_mb == 0`,`active_model_ids == ()`,`weight_mb` 总和等于实际 resident 模型权重
  - 注册进 `ALL_SCENARIOS`

### M4 — 文档与记忆收尾

- `dotai memo` 记录三条决策:
  - max_retries 当前硬编码 1,deploy 上线后视情况转配置项(本 plan 不做)
  - cancel 机制(`cancel_flags` 流水 + cancel scenario)留作下一个 plan 与真实 provider 接入一起做
  - probe 失败降级阈值待 deploy 真撞才能定,留 deploy 阶段
- plan 文件 in-place 填 Summary / Key Decisions / Changes / Notes,Status 标 done
- 设计文档(`.ai/decisions.md` / `.ai/vram-management-design.md` §10)同步「weight-load OOM 对称 fault path 已加 + max_retries=1」由 design-docs-alignment plan 承接,**本 commit 不混入**

## Acceptance Criteria

- AC1 `_execute_decision` 撞 `BackendOOMError` 路径有一次 in-place 自愈(`_empty_cache + evict_idle_peers + retry`),仍失败才 rollback + 抛 `ResidentManagerExecutionError`(`__cause__` 是第二次 OOM)
- AC2 retry 成功路径下,`_models / _residencies / _active / DeviceState.inference_mb / DeviceState.external_mb` 五个内部结构与 happy path acquire 等价;retry 失败路径下,rollback 后五个结构状态等价于 acquire 从未进入(可立刻 acquire 同模型或其它模型)
- AC3 `scenario_weight_load_oom_recovery` 真跑成功(Docker isolated):BackendOOMError 真触发、evict 真发生、retry 真成功
- AC4 retry-also-OOM 覆盖:抛 `ResidentManagerExecutionError` 后 manager 可继续接 acquire(状态一致性,日志事件链完整)
- AC5 `scenario_long_sequence_ledger_drift` 真跑成功:50+ cycle 后 drift 不单调增、release 全部完成后账本归零、`active_model_ids == ()`
- AC6 现有 11 live scenarios 不回归:Docker 全套 13 scenarios(11 旧 + 2-3 新)全部 exit=0
- AC7 `uv run python -m pytest tests/vram -q` 全绿(基线 67 passed);`uv run ruff check .` 通过;`pyproject.toml` / `uv.lock` 零改动
- AC8 报告含:weight-load OOM 自愈代码改动 diff 摘要、3 个新 scenario 的真跑日志事件链、ledger drift 实测阈值、`.ai/decisions.md` 跨模块变更候选、friction

## Files

- 生产改动:`cubie/vram/manager/scheduler.py`(`_execute_decision` 内化 weight-load fault path)
- live scenarios:`cubie/vram/manager/live/runner.py`(+2~3 scenario,`ALL_SCENARIOS` 注册)
- 日志:`.ai/tmp/live-runs-<RUN_ID>/`
- 报告:`.ai/tmp/report-vram-manager-fault-path-symmetric-and-longrun.md`

## Out of Scope

- **cancel 机制**(`cancel_flags` 流水 + cancel scenario)— 跟真实 provider 接入耦合,deploy 阶段另开 plan
- **probe 失败降级**(`backend.memory_info` 抛 → 复用 stale probe)— 真撞才能定阈值,留 deploy
- **max_retries 转配置项** — 本轮 hardcoded 1,deploy 上线后视情况另议
- **双卡 MIGRATE 真实验证** — 物理单卡环境出不来,deploy 阶段
- **真实 provider 接入 / 删除旧 `cubie.vram.allocator`** — deploy 阶段另 plan
- **依赖变更 / 前端 / docs** — 设计文档同步由 design-docs-alignment plan 承接

## Notes

- 物理约束:单卡 RTX A4000 16GB,torch 仅 `.venv-gpu`,driver CUDA 13.0;GPU 执行经 `bwrap` loopback 报错时退化到 Docker 隔离(`scripts/run_vram_live_in_docker.sh`)
- 设计基准:`cubie/vram/manager/__init__.py`(目标哲学)+ G2 commit 2534d7c(对称参考)
- 同分支已 done:M1+M2 (dfdf3cb) / M3 G2 (2534d7c) / M2 AC4 G1-G3-G5 (076c126)
- 工作树有 design-docs-alignment plan 的残留(`.ai/decisions.md` 等),本轮严格 selective `git add`,不混入
- 增量推进:M1 改生产 → M2 验证 weight-load 路径 → M3 验证长序列 → M4 收尾。每 milestone Orchestrator 验收
