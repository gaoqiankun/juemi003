# VRAM 通用显存管理 — provider 同构缩小版三家 + 单卡穷举实验

Date: 2026-05-27
Status: done
Branch: feat/vram-manager-redesign

## Goal

在已完成的 M1–M5 运行壳(`cubie/vram/manager/` + `tests/vram/manager/_live_cuda_harness.py`)
之上,实现**三个与真实 provider 行为同构的缩小版 provider**(对应
hunyuan3d / step1x3d / trellis2),复用 `GenericModel` 的真实 nn.Module 显存机制,
但重塑成真实 provider 的形状:**三 canonical GPU stage(ss/shape/material)+ export 跨
stage 显存模式 + weight/inference 分离 + 可调 profile + OOM 注入点**。

然后用这三家 provider 在**真实单卡 CUDA(RTX A4000 16GB)**上跑遍**所有单卡真实运行
情况(场景 1–22)**并断言,验证通用显存管理调度系统在 provider 同构负载下鲁棒稳定。

完全在**实验层**实现(`tests/vram/manager/` 或 `cubie/vram/manager/live/`,Worker 判断
更合适处),**零生产代码改动**:不碰 `cubie/model/providers/`、不碰真实 3D 模型、
不碰旧 allocator。

### 与真实 provider 的同构对应(必须贴近)

| 维度 | 真实 provider | 缩小版要求 |
|------|--------------|-----------|
| GPU stage | ss(0.20)/ shape(0.45)/ material(0.35) | 同名同权重三 stage,逐 stage 真实占/放显存 |
| 内部结构 | geometry + texture 两段,stage 间 empty_cache | 两段激活,中间 empty_cache |
| 资源拆分 | weight 常驻 + per-task inference 工作集 | weight=nn.Parameter 常驻,inference=激活工作集 |
| 生命周期 | load weight → run_batch(多 stage)→ mesh 留 CUDA → export 释放 | 同序;export 前 inference 显存不释放 |
| 需求量级 | step1x≈27GB/batch、hunyuan≈24、trellis≈20(weight≈20–24GB) | 按比例缩到 16GB 可跑,三家相对量级保持差异 |
| 选项 | resolution / num_inference_steps / batch_size 等 | 可调选项改变 inference_mb(经 vram_demand) |
| OOM 注入 | `CUBIE_FAKE_OOM=shape` 等 | 可注入 stage 中途 OOM / 失败 |
| 需求接缝 | 旧 `estimate_*_vram_mb`(待迁移) | 实现新 `vram_demand(model_id, options) -> ProviderDemand` |

> 三家差异化:weight 大小不同、inference 随选项放大方式不同(类比 batch/分辨率)、
> stage 权重相同但绝对耗时/显存不同——让实验能区分"放置决策对不同 profile 的反应"。

## 真实运行情况矩阵(单卡,场景 1–22)

实验套件必须逐项真实跑通并断言。23–25 跨卡/MIGRATE 受物理单卡限制,标 deploy 延后。

**A. 单模型生命周期**
1. 冷启动 load weight → idle resident,账本与实测一致。
2. 原地推理:idle 模型 inference 余量够 → ss/shape/material 三 stage + export 跑通。
3. 推理完释放 inference,weight 留驻 idle 待复用(无重复 load)。
4. 主动卸载 evict:weight 真实释放,账本归零。

**B. 多模型共存 / 驱逐**
5. 共卡:两个小 profile provider 容量够 → 共驻,均不被误驱逐。
6. 空闲 LRU 驱逐:新模型放不下 → 逐最久未用 idle,顺序确定。
7. busy 永不被驱逐:运行中(持 lease)模型即便 LRU 最旧也不被选中。
8. loading / evicting 状态不被选为驱逐候选。

**C. 容量与拒绝**
9. 超单卡容量(weight+inference > 卡)→ CUDA 前结构化拒绝,无真 OOM。
10. 驱逐所有可驱逐 idle 后仍放不下 → 拒绝(NO_PLACEMENT_AFTER_EVICTION)。

**D. OOM 故障路径**
11. booking 通过但真 kernel OOM(hint 偏低)→ 同卡 evict idle peer → bump retry 一次成功。
12. 无 peer 可驱逐 → no_peer 降级 → 二次 OOM 任务干净失败、账本恢复一致。
13. 请求者自膨胀 OOM(设计 §10 缺口):empty_cache 动不了 allocated → retry 必败 →
    任务干净失败、不崩、账本一致。
14. stage 中途失败(ss/shape/material 任一注入)→ 物理回滚、lease 释放、账本一致。

**E. 选项驱动需求**
15. 选项(batch_size / resolution / 面数类比)改变 inference_mb → 放置决策随之变。
16. 同模型同选项 → 同需求 → 同决策(确定性可复现)。
17. 三家不同 weight/inference profile:量级差异真实体现在放置/驱逐结果上。

**F. 多 stage 显存模式**
18. gpu stage 出 mesh(仍在 CUDA)→ export stage 才释放:lease 跨 gpu+export 两 stage,
    中间窗口账本不误报"推理 0 + 外部 N"(对齐设计 §11 lease 动机)。
19. stage 间 empty_cache(geometry→texture 之间)真实发生,峰值/残留在容差内。

**G. 并发**
20. 并发 acquire 经单写者串行,无账本撕裂、不超卡容量(max_active_backend_writes==1)。

**H. 账本 vs 实测对账**
21. 每步后逻辑账本与 `torch.cuda` 实测占用在容差内一致(drift ≤ 容差)。
22. external 漂移检测:注入账本外占用,probe 正确归因 external 并暴露 drift。

## Milestones

### N1 — 三个同构缩小版 provider
- 复用/扩展 `GenericModel` 的真实 nn.Module 显存机制(weight=Parameter,inference=激活)。
- 三个 provider 类:`ScaledHunyuan3DProvider` / `ScaledStep1X3DProvider` /
  `ScaledTrellis2Provider`(命名 Worker 定),各自:
  - 暴露 `stages`(ss 0.20 / shape 0.45 / material 0.35);
  - `run`/`run_batch` 风格的多 stage 前向,逐 stage 真实占/放显存,stage 间 empty_cache;
  - weight/inference 分离,profile 差异化且缩到 16GB 可跑;
  - 实现 `vram_demand(model_id, options) -> ProviderDemand`,选项语义只在 provider 内解析;
  - 支持 OOM / stage 失败注入(类比 `CUBIE_FAKE_OOM`)。
- 通过 `ModelDemandCalculator` 接缝接入,与 `GenericModelDemandCalculator` 并存。

### N2 — 接入 ResidentManager harness
- 三家 provider 经 demand calculator + model_factory 接入既有 `ResidentManager`。
- export 跨 stage 的 inference 持有用既有 lease 机制(`allocate_inference` 占位 +
  `run_real_forward` 真实前向),不重复计账。
- harness 工具(`_live_cuda_harness.py`)按需扩展支持三家 profile / OOM 注入 / 多 stage。

### N3 — 单卡穷举实验 + 断言
- 实验套件(GPU-marked,`.venv-gpu`)逐项覆盖场景 1–22,真实 CUDA 断言。
- 每步账本 vs 实测对账(沿用 drift 160MB / forward 64MB 容差,Worker 可按需校准并记录)。
- 确定性、并发串行、OOM 故障路径、stage 中途失败回滚全部断言。

## Acceptance Criteria

- AC1 三个与真实 provider 行为同构的缩小版 provider 存在,各自具备三 stage(ss/shape/
  material)+ export 跨 stage 显存模式 + weight/inference 分离 + 差异化 profile +
  OOM/stage 失败注入,均在 16GB 单卡可跑。
- AC2 三家均经 `vram_demand(model_id, options) -> ProviderDemand` 接缝声明确定性需求;
  选项语义只在 provider 内解析,纯内核不读选项。
- AC3 三家经 `ResidentManager` 真实驱动 CUDA 占用/释放并维护账本;决策来自纯
  `plan_placement`。
- AC4 场景 1–22 全部用三家 provider 在真实单卡 CUDA 上跑通并断言通过(含 OOM 故障路径
  三种结局、stage 中途失败回滚、账本对账、确定性、并发串行、lease 跨 export)。
- AC5 跨卡/MIGRATE(23–25)明确标注 deploy 延后,代码结构证明换多卡无需改调度逻辑。
- AC6 **零生产代码改动**:`cubie/model/providers/`、旧 allocator、真实 3D 模型均未改;
  `pyproject.toml` / `uv.lock` 零改动(`git diff` 为空)。
- AC7 验证通过:
  - `uv run python -m pytest tests/vram -q`(GPU 测试本地有卡时经 `.venv-gpu` 真实执行)
  - `uv run ruff check .`
- AC8 报告含:三家 provider API 与同构映射、各场景 PASS/观察值、账本 vs 实测对账数据、
  OOM 三结局观察、剩余 deploy 验证边界、`.ai/decisions.md` 跨模块变更、friction。

## Files

- 新增缩小版 provider:`cubie/vram/manager/live/` 或 `tests/vram/manager/`(Worker 判断;
  复用 `cubie/vram/manager/model.py` 的 `GenericModel` 机制,torch 延迟 import)。
- 实验/测试:`tests/vram/manager/`(GPU-marked,沿用 `_live_cuda_harness.py`)。
- 报告:`.ai/tmp/report-vram-isomorphic-providers.md`。

## Out of Scope

- 真实 3D provider(hunyuan3d/step1x3d/trellis2)代码改动或接线。
- 旧 allocator 参照/替换、生产 engine/stage/pipeline 接线。
- 本地跨卡 / 迁移真实验证(物理单卡,延后 deploy 双卡)。
- 依赖变更(`pyproject.toml` / `uv.lock`)、前端、provider vendor/ext。

## Notes

- 物理约束:单卡 RTX A4000 16GB,driver CUDA 13.0,torch 仅在本地 `.venv-gpu`。
- 这三家 provider 是"行为同构测试替身",目的是把 M5 的通用模型实验升级为
  **provider 同构负载**,逼近真实 3D 模型的 stage/lease/OOM 行为,使实验结论可外推。
- 是后续"真实 provider 接 vram_demand 接缝 + 生产迁移"步骤的前置验证,但本 plan 不做迁移。

## Summary

在 M1–M5 运行壳之上,纯实验层(`tests/vram/manager/`)实现三个与真实 provider 行为同构
的缩小版 provider(hunyuan3d / step1x3d / trellis2 同构),复用 `GenericModel` 真实
nn.Module 显存机制,重塑成三 canonical stage(ss/shape/material)+ export 跨 stage 显存
模式 + weight/inference 分离 + 可调 profile + OOM/stage 失败注入,并经既有
`ResidentManager` 真实驱动单卡 CUDA(RTX A4000 16GB)。场景 1–22 全部真实 CUDA 跑通
并断言通过;23–25 跨卡/MIGRATE 受单卡物理限制标注 deploy 延后。零生产代码改动。

## Key Decisions

- 场景 11–13 所需 OOM 自愈/重试逻辑刻意只放在实验测试(`TransientOOMBackend` +
  `_acquire_with_retry`/`_evict_oldest_idle_peer`),生产 `ResidentManager` 不变,
  保持"AC6 零生产改动"。
- provider 选项语义只在 provider profile 内解析(batch/resolution/steps/detail →
  `inference_mb`),纯 planner 只收 `ProviderDemand`,沿用既有设计边界。
- export 阶段 CUDA 残留建模为小 mesh tensor 常驻 + 既有 active lease,验证 lease 动机
  而不在账本重复计 inference。

## Changes

- 新增 `tests/vram/manager/_isomorphic_providers.py`:`ScaledProviderBase`(基于
  `GenericModel`),三 stage 真实占/放显存、geometry→texture 间 empty_cache、mesh 留
  CUDA 至 `export_glb()`、`failure_stage`/`fake_oom_stage`/`CUBIE_FAKE_OOM` 注入、
  `vram_demand` 接缝。
- 新增 `tests/vram/manager/_isomorphic_provider_catalog.py`:三 provider 类 +
  `ScaledProviderDemandCalculator`(demand 接缝 + model factory)。
- 新增 `tests/vram/manager/test_isomorphic_providers_lifecycle_gpu.py`:场景 1–8、10、
  15–22。
- 新增 `tests/vram/manager/test_isomorphic_providers_faults_gpu.py`:场景 9、11–14
  (实验级 OOM 重试 + stage 失败回滚)。

## Notes

- 验证(Orchestrator 独立核验):`git diff` 对 `cubie/`/`pyproject.toml`/`uv.lock`/
  `web/` 为空(AC6);`uv run ruff check` 全过;CPU 套件 `64 passed, 31 skipped`。
- GPU 结果(Worker 经 `.venv-gpu` + 提权沙箱):`76 passed`,场景 1–22 全 PASS,账本
  对账 drift ≤160MB,OOM 三结局均有观测,证据 `.ai/tmp/vram-isomorphic-observations.jsonl`。
- Friction:`apply_patch` 与 GPU pytest 撞 `bwrap` loopback 沙箱错误,用 `uv run` 绕过;
  `.venv-gpu` 有无害 numpy/torch 警告;均未改依赖。
