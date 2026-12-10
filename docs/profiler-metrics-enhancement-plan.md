# UCM-Fork-A 性能分析 Metrics 增强执行计划（对齐 `ucm-profiler` v2 契约）

> **状态**：待派发执行（2026-12-10）\
> **目标仓库**：`UCM-Fork-A`（`/Users/yulei/workspace/uc-package/UCM-Fork-A`）\
> **协同文档**：`ucm-profiler` 仓库 `docs/naming-and-output-layout-plan.md`\
> **核心目标**：补齐 UCM vLLM Connector 在 **D 侧本机请求级加载墙钟、Scheduler 侧唯一逻辑字节、Connector 耗时注册遗漏、异步任务积压 Gauge、请求级命中分类与 P 侧落盘等待** 六大观测缺口，让 `ucm-profiler` 能以 `/metrics` 为主数据来源准确评估性能，不再依赖脆弱的日志正则或易被并发放大的分片累计求和。

---

## 一、背景与现状核查结论

对当前 `UCM-Fork-A` 代码的直接核查发现以下 5 个明确缺口：

1. **缺少不依赖跨机时钟的 D 侧请求级纯加载墙钟**：
   - 现有 `ucm:pd_kv_handoff_seconds`（[pd_handoff_metrics.py#L94-L135](../ucm/integration/vllm/pd_handoff_metrics.py#L94-L135)）计算 `max(ready_by_rank) - prefill_done_ns`，受限于两机 `time.time_ns()` 时钟同步以及 proxy 必须注入 `ucm_pd_relay=True`（[ucm_connector.py#L462](../ucm/integration/vllm/ucm_connector.py#L462)），且把转发、排队、等待可见和实际加载揉在一起。
   - 实际上 `PDHandoffMetrics.expect_workers()` 到 `worker_report()` 收齐全部 rank 全程都在 D 节点本地，用 `time.monotonic()` 即可直接得到精准的请求级加载墙钟。
2. **缺少 Scheduler 侧唯一逻辑字节计数**：
   - 当前 `load_bytes_total` 与 `save_bytes_total` 按每个 TP Worker 分别上报，不同模型架构（MLA / GQA / HLA）与并行方式下汇总容易出现重复计数或口径歧义。
3. **已有打点未在 `default_metrics_config.py` 注册，且基础/LayerWise 路径漏打耗时**：
   - [hla_connector.py#L2777-L2785](../ucm/integration/vllm/hla_connector.py#L2777-L2785) 已经调用 `ucmmetrics.update_stats({"load_duration": ..., "load_requests_num": ..., "load_blocks_num": ..., "load_speed": ...})`，但 [default_metrics_config.py](../ucm/default_metrics_config.py) 中**并未注册**这 4 个指标，导致 `UCMPromMetrics` 在 [metrics.py#L86-L128](../ucm/integration/vllm/metrics.py#L86-L128) 中将其静默丢弃。
   - [ucm_connector.py#L2666-L2686](../ucm/integration/vllm/ucm_connector.py#L2666-L2686)（`UCMDirectConnector.start_load_kv`）与 [hla_connector.py#L3065-L3104](../ucm/integration/vllm/hla_connector.py#L3065-L3104)（`UCMHybridLinearAttentionLayerWiseConnector`）也漏打了 `load_duration` / `save_duration`。
4. **缺少异步任务积压与并发加载活跃度 Gauge**：
   - 现有仅有 `pd_visibility_waiting_requests`，缺少 `_pending_load_tasks` / `_pending_dump_tasks` 积压数与正在加载的并发请求数，导致压测结束排空（drain）与并发瓶颈判断困难。
5. **缺少 P 侧请求级落盘等待耗时与请求级缓存命中分类**：
   - 现有仅有 token 级命中计数器（`total_prefix_query_tokens_total` / `gpu_hbm_hit_tokens_total` / `ucm_hit_tokens_total`），缺少请求级 full_hit / partial_hit / miss 分类计数；P 侧缺少请求级的保存阻塞等待直方图。

---

## 二、与 `ucm-profiler` 对齐的 Metrics 契约清单（必须严格按名称与类型实现）

所有指标通过现有 `vllm_connector_prefix: "ucm:"` 导出至 vLLM `/metrics`（即 Prometheus 名称为 `ucm:<name>`）：

| 内部指标名 (`name`) | Prometheus 导出名 | 类型 | `worker_rank` 归属 | 单位 / 桶定义 | 语义说明 |
| --- | --- | --- | --- | --- | --- |
| `pd_kv_load_seconds` | `ucm:pd_kv_load_seconds` | Histogram | `scheduler`（加入 `PD_SCHEDULER_METRICS`） | seconds（`_PD_REQUEST_BUCKETS`） | D 侧本机单调时钟请求级 KV 加载墙钟：从 `expect_workers()` 派发加载到最后一个参与 rank 汇报 ready 的耗时（仅在至少一个 rank 实际加载且未失败/未超时/未取消时打点） |
| `pd_loading_requests` | `ucm:pd_loading_requests` | Gauge (`livemostrecent`) | `scheduler`（加入 `PD_SCHEDULER_METRICS`） | requests | D 侧当前正在执行 KV 加载的活跃请求数（`expect_workers` 时入集合，任意终态 `outcome`/取消/失败/抢占/销毁时移出；启动预注册 0） |
| `pd_prefill_save_wait_seconds` | `ucm:pd_prefill_save_wait_seconds` | Histogram | `scheduler` / worker（见 3.5） | seconds（`_PD_REQUEST_BUCKETS`） | P 侧请求在 `wait_for_save` / `get_finished` 阶段等待异步落盘完成的实际阻塞墙钟 |
| `scheduler_load_bytes_total` | `ucm:scheduler_load_bytes_total` | Counter | `scheduler`（加入 `PD_SCHEDULER_METRICS`） | bytes | Scheduler 侧去重后的单份逻辑 KV 加载字节数（每请求只计 1 份，不随 TP rank 翻倍） |
| `scheduler_save_bytes_total` | `ucm:scheduler_save_bytes_total` | Counter | `scheduler`（加入 `PD_SCHEDULER_METRICS`） | bytes | Scheduler 侧去重后的单份逻辑 KV 保存字节数（彻底消除多 TP rank 重复计数） |
| `pending_load_tasks` | `ucm:pending_load_tasks` | Gauge (`livemostrecent`) | per worker rank | tasks | Worker 当前尚未完成的异步加载任务数（`len(self._pending_load_tasks)`） |
| `pending_dump_tasks` | `ucm:pending_dump_tasks` | Gauge (`livemostrecent`) | per worker rank | tasks | Worker 当前尚未完成的异步落盘任务数（`len(self._pending_dump_tasks)`，归零可作为排空判据） |
| `prefix_query_full_hit_requests_total` | `ucm:prefix_query_full_hit_requests_total` | Counter | `scheduler`（加入 `PD_SCHEDULER_METRICS`） | requests | 前缀查询外部全命中请求数（本地 HBM + UCM 外部命中覆盖全部可对齐 block，且 `ucm_hit_tokens > 0`） |
| `prefix_query_partial_hit_requests_total` | `ucm:prefix_query_partial_hit_requests_total` | Counter | `scheduler`（加入 `PD_SCHEDULER_METRICS`） | requests | 前缀查询外部部分命中请求数（`ucm_hit_tokens > 0` 但未达到全命中） |
| `prefix_query_miss_requests_total` | `ucm:prefix_query_miss_requests_total` | Counter | `scheduler`（加入 `PD_SCHEDULER_METRICS`） | requests | 前缀查询外部零命中请求数（`ucm_hit_tokens == 0`） |
| `load_duration` | `ucm:load_duration` | Histogram | per worker rank | ms（`_LOAD_SAVE_DURATION_BUCKETS_MS`） | 补注册并补齐打点：单步同步 `start_load_kv` 或异步 load 从 submit 到完成的单 Rank 墙钟耗时（ms） |
| `load_requests_num` | `ucm:load_requests_num` | Counter | per worker rank | requests | 补注册：`start_load_kv` 成功加载的请求数 |
| `load_blocks_num` | `ucm:load_blocks_num` | Counter | per worker rank | blocks | 补注册：`start_load_kv` 成功加载的 block 数 |

> **重要约束**：
> - `PD_SCHEDULER_METRICS`（[pd_handoff_metrics.py#L10-L25](../ucm/integration/vllm/pd_handoff_metrics.py#L10-L25)）与 `UCMConnectorStats.from_ucm_snapshot`（[metrics.py#L93-L129](../ucm/integration/vllm/metrics.py#L93-L129)）必须同步支持 **Counter / Gauge / Histogram 三类 Scheduler 级指标**路由到 `owner = "scheduler"`！注意当前 [metrics.py#L100-L102](../ucm/integration/vllm/metrics.py#L100-L102) 的 Counter 分支还没有用 `owner = "scheduler" if metric_name in PD_SCHEDULER_METRICS else rank`，本计划必须一并补齐，避免 UniProc 模式下 Scheduler 级 Counter 漂移到不同 worker rank 下。
> - 不修改任何既有指标的名称、单位与含义，保持 100% 向后兼容。

---

## 三、分模块详细改造清单

### 3.1 注册与路由基础设施

1. **[ucm/default_metrics_config.py](../ucm/default_metrics_config.py)**：
   - `_COUNTER_METRICS` 新增：
     - `scheduler_load_bytes_total`、`scheduler_save_bytes_total`
     - `prefix_query_full_hit_requests_total`、`prefix_query_partial_hit_requests_total`、`prefix_query_miss_requests_total`
     - `load_requests_num`、`load_blocks_num`
   - `_GAUGE_METRICS` 新增（均配置 `{"multiprocess_mode": "livemostrecent"}`）：
     - `pd_loading_requests`
     - `pending_load_tasks`
     - `pending_dump_tasks`
   - `_HISTOGRAM_METRICS` 新增：
     - `pd_kv_load_seconds`（使用 `_PD_REQUEST_BUCKETS`）
     - `pd_prefill_save_wait_seconds`（使用 `_PD_REQUEST_BUCKETS`）
     - `load_duration`（ms，桶建议 `[0.1, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000]`，覆盖亚毫秒到 10 秒）
2. **[ucm/integration/vllm/pd_handoff_metrics.py](../ucm/integration/vllm/pd_handoff_metrics.py)**：
   - 将 `pd_kv_load_seconds`、`pd_loading_requests`、`scheduler_load_bytes_total`、`scheduler_save_bytes_total`、`prefix_query_full_hit_requests_total`、`prefix_query_partial_hit_requests_total`、`prefix_query_miss_requests_total`、`pd_prefill_save_wait_seconds` 加入 `PD_SCHEDULER_METRICS`（或拆分为 `SCHEDULER_OWNED_METRICS` 并由 `PD_SCHEDULER_METRICS` 导出兼容）。
3. **[ucm/integration/vllm/metrics.py](../ucm/integration/vllm/metrics.py)**：
   - 在 `UCMConnectorStats.from_ucm_snapshot`（[metrics.py#L93-L103](../ucm/integration/vllm/metrics.py#L93-L103)）的 Counter 分支同样应用 `owner = "scheduler" if metric_name in PD_SCHEDULER_METRICS else rank`，保证 Scheduler 级 Counter/Gauge/Histogram 全部稳定落在 `worker_rank="scheduler"`。
   - 在 `UCMPromMetrics.__init__`（[metrics.py#L256-L258](../ucm/integration/vllm/metrics.py#L256-L258)）继续为 `PD_SCHEDULER_METRICS` 预注册零值基线（含 `pd_loading_requests`）。

### 3.2 D 侧请求级纯加载墙钟与并发加载 Gauge（`pd_kv_load_seconds` + `pd_loading_requests`）

改造 **[ucm/integration/vllm/pd_handoff_metrics.py](../ucm/integration/vllm/pd_handoff_metrics.py)**：
1. `_Handoff` 新增字段：`dispatch_mono: float | None = None`，`loading: bool = False`。
2. `PDHandoffMetrics.__init__` 新增 `self._loading_requests: set[str] = set()`，并初始化上报 `pd_loading_requests: 0`。
3. `expect_workers(self, request_id: str, count: int)`：
   - 记录 `request.dispatch_mono = time.monotonic()`；
   - 将 `request_id` 加入 `self._loading_requests`，并上报 `{PD_LOADING_REQUESTS: len(self._loading_requests)}`。
4. `worker_report(self, request_id: str, ready_by_rank: dict[int, int])`：
   - 当 `len(request.ready_by_rank) == request.workers` 且 `ready_ns > 0`（至少一个 rank 实际加载了 KV）时：
     - **无论 `request.prefill_done_ns` 是否存在、无论跨机时钟顺序是否异常**，只要 `request.dispatch_mono is not None`，均计算本机单调墙钟 `load_elapsed = max(0.0, time.monotonic() - request.dispatch_mono)` 并通过 `outcome(..., load_elapsed=load_elapsed)` 写入 `pd_kv_load_seconds`！
     - 这样即使官方 proxy 未传 `ucm_pd_relay=True`（触发 `missing_timestamp`）或两机 NTP 有轻微偏差（触发 `clock_order`），`ucm:pd_kv_load_seconds` 依然 100% 稳定产出！
5. `outcome()` / `preempt()` / `retire()`：
   - 若 `request_id` 在 `self._loading_requests` 中，立即移除并在本次 `_record(stats)` 中带上 `pd_loading_requests: len(self._loading_requests)`，确保异常/取消/抢占/超时都不会泄漏 Gauge 计数。

> **关键边界检查**：
> - `worker_report` 收到 `no_external_load`（全 0 时间戳）或 `incomplete` 时，**不**打 `pd_kv_load_seconds`，避免把 0 耗时或残缺加载混入均值。
> - 非 PD 场景下如果不需要改变现有 `PDHandoffMetrics` 启用条件，保持仅在 D 侧启用；若需在单机 prefix-cache 场景也观测纯加载，worker 侧 `load_duration`（3.4 节）已完整覆盖。

### 3.3 Scheduler 侧去重逻辑字节计数（`scheduler_load_bytes_total` / `scheduler_save_bytes_total`）

改造 **[ucm/integration/vllm/ucm_connector.py](../ucm/integration/vllm/ucm_connector.py)**：
1. 在 `UCMConnector.build_connector_meta(scheduler_output)`（[ucm_connector.py#L4306-L4347](../ucm/integration/vllm/ucm_connector.py#L4306-L4347)）中，读取已构建的 `metadata.request_meta`：
   - 计算本步逻辑加载总字节与逻辑保存总字节（只算 1 份逻辑 KV，不按 TP rank 重复）：
     - 对标准 `UCMConnector`：通过 `_scheduler_read_block_size()`（已在 [ucm_connector.py#L386](../ucm/integration/vllm/ucm_connector.py#L386) 存在，必要时缓存在实例属性上）获取单块逻辑字节大小 `block_bytes`：
       - 若为 MLA（所有 TP rank 共享同一份 KV latent）：`logical_block_bytes = block_bytes`；
       - 若为非 MLA（各 TP rank 持有独立 KV head 分片）：`logical_block_bytes = block_bytes * tp_size`；
       - `load_bytes = sum(len(rm.load_block_ids[0]) for rm in metadata.request_meta.values()) * logical_block_bytes`；
       - `save_bytes = sum(len(rm.dump_block_ids[0]) for rm in metadata.request_meta.values()) * logical_block_bytes`（若有 tail dump 则按已存块口径计入）。
     - 对 `HLA`（[hla_connector.py](../ucm/integration/vllm/hla_connector.py) 多 group 异构 block 大小）：在 `HLA` 的 Scheduler 侧提供辅助方法 `estimate_metadata_logical_bytes(metadata) -> tuple[int, int]`（基于已发布的各 group block 大小与 group_ids 精确求和，MLA group 计 1 份，rank-private state group 乘以实际 owning rank 数）；无法获取 block 大小时跳过打点（不写 0 假值）。
   - 若 `load_bytes > 0` 或 `save_bytes > 0`，通过 `ucmmetrics.update_stats(...)` 上报 `scheduler_load_bytes_total` / `scheduler_save_bytes_total`。

### 3.4 补齐 Worker 侧 `load_duration`、`save_duration` 与异步任务积压 Gauge

1. **[ucm/integration/vllm/ucm_connector.py](../ucm/integration/vllm/ucm_connector.py)**：
   - `PendingLoadTask` 增加字段 `submit_mono: float = field(default_factory=time.perf_counter)`（或毫秒时间戳）。
   - `UCMDirectConnector.start_load_kv`（[ucm_connector.py#L2590-L2687](../ucm/integration/vllm/ucm_connector.py#L2590-L2687)）：
     - 同步 load 路径：记录 `start_load_kv` 实际加载起止耗时 `load_duration`（ms），连同 `load_requests_num`、`load_blocks_num`、`load_bytes_total` 一起上报；
     - 异步 load 路径：入队 `_pending_load_tasks` 后上报 `pending_load_tasks: len(self._pending_load_tasks)`；在 `_poll_pending_load_tasks()`（[ucm_connector.py#L2947-L2980](../ucm/integration/vllm/ucm_connector.py#L2947-L2980)）完成时计算 `(time.perf_counter() - pending.submit_mono) * 1000` 上报 `load_duration`，并更新 `pending_load_tasks`。
   - `UCMDirectConnector` 异步 dump 路径（`wait_for_save` / `_poll_pending_dump_tasks` / `get_finished`，[ucm_connector.py#L2737-L3006](../ucm/integration/vllm/ucm_connector.py#L2737-L3006)）：
     - 每次 `_pending_dump_tasks` 增删变化后上报 `pending_dump_tasks: len(self._pending_dump_tasks)`，并在 Worker 初始化时预置 0。
2. **[ucm/integration/vllm/hla_connector.py](../ucm/integration/vllm/hla_connector.py)**：
   - `UCMHybridLinearAttentionConnector.start_load_kv`（[hla_connector.py#L2774-L2786](../ucm/integration/vllm/hla_connector.py#L2774-L2786)）：已上报 `load_duration` / `load_requests_num` / `load_blocks_num`，在 3.1 注册后自动生效（同时核对 `load_speed` 是否保留或注册，如无需可删除冗余字段避免未注册噪声）。
   - `UCMHybridLinearAttentionLayerWiseConnector`（[hla_connector.py#L2987-L3500](../ucm/integration/vllm/hla_connector.py#L2987-L3500)）：
     - 记录首层 `_submit_layer_load` 时刻到末层 `_wait_layer_load_pair` 完成时刻的墙钟耗时，上报 `load_duration`；
     - 记录首层 `_submit_layer_dump` 到 `wait_for_save` 完成时刻的墙钟耗时，上报 `save_duration`。

### 3.5 请求级命中分类与 P 侧保存阻塞等待

1. **请求级命中分类**（[ucm/integration/vllm/ucm_connector.py#L4244-L4269](../ucm/integration/vllm/ucm_connector.py#L4244-L4269) `_record_prefix_cache_token_metrics`）：
   - 计算可对齐的最大查询 token 数 `alignable_tokens = (total_tokens // block_size) * block_size`（若配置了 `recompute_tokens` 需扣除保留重算余量，保证全命中判定准确）：
     - `ucm_hit_tokens <= 0` → `prefix_query_miss_requests_total += 1`
     - `ucm_hit_tokens > 0` 且 `gpu_hbm_hit_tokens + ucm_hit_tokens >= alignable_tokens` → `prefix_query_full_hit_requests_total += 1`
     - 其他 `ucm_hit_tokens > 0` → `prefix_query_partial_hit_requests_total += 1`
   - 注意：在 PD D 侧因尚未可见而触发 deferred retry 的同一次请求上，**只在非 deferred 最终放行时记一次**（当前 `_record_prefix_cache_token_metrics` 已在 `if remaining_tokens >= block_size: return None, False` 之后调用，天然只记一次，务必保持该位置不变）。
2. **P 侧保存阻塞等待耗时**（`pd_prefill_save_wait_seconds`）：
   - 在 P 侧 `wait_for_save` / `get_finished` 对 `do_remote_decode` 请求实际阻塞等待落盘完成的区间，按秒记录 `pd_prefill_save_wait_seconds`（若异步落盘未阻塞则为 0 或实际等待秒数），清晰反映“P 侧落盘是否卡住了 Prefill 释放”。

---

## 四、实施顺序与验收标准

### 实施步骤
1. **Step 1**：更新 `default_metrics_config.py`、`pd_handoff_metrics.py`、`metrics.py`（完成全部新指标定义、桶配置与 Scheduler Counter/Gauge/Histogram 路由）。
2. **Step 2**：改造 `PDHandoffMetrics` 落地 `pd_kv_load_seconds` 与 `pd_loading_requests`，并覆盖 `missing_timestamp` / `clock_order` / `failed` / `cancelled` / `timeout` / `no_external_load` 边界。
3. **Step 3**：在 `ucm_connector.py` 与 `hla_connector.py` 补齐 `scheduler_load_bytes_total`、`scheduler_save_bytes_total`、`load_duration`、`save_duration`、`pending_load_tasks`、`pending_dump_tasks`、`prefix_query_*_requests_total` 与 `pd_prefill_save_wait_seconds`。
4. **Step 4**：补齐单元测试并跑通全量指标回归。

### 验收门禁（Agent 执行完毕必须全部通过并附实测命令与结果）
1. **现有指标与连接器单测全过**：
   ```bash
   python -m pytest -q test/test_ucm_connector_metrics.py test/test_ucm_connector_save_load.py test/suites/Unit/test_hla_connector.py test/pd/
   ```
2. **新增专项单测覆盖以下 6 项断言**：
   - `pd_kv_load_seconds`：在未传 `ucm_pd_relay=True`（即 `missing_timestamp`）及故意构造跨机时钟倒挂（`clock_order`）时，仍准确产出本机单调墙钟；在 `no_external_load` / `failed` / `incomplete` 时不产出误报样本；
   - `pd_loading_requests`：多请求并发派发、完成、取消、抢占、失败后 Gauge 严格归零无泄漏；
   - `scheduler_load_bytes_total` / `scheduler_save_bytes_total`：验证通过 `UCMConnectorStats.from_ucm_snapshot` 后归属 `worker_rank="scheduler"`，且 TP=4/8 下 MLA 与 GQA 字节数不重复放大；
   - `load_duration` / `load_requests_num` / `load_blocks_num`：验证注册生效、不再被 `UCMPromMetrics` 静默丢弃，且 `UCMDirectConnector` 与 `HLA LayerWise` 均有产出；
   - `pending_load_tasks` / `pending_dump_tasks`：异步提交递增、完成归零；
   - `prefix_query_{full_hit,partial_hit,miss}_requests_total`：三种命中分支计数准确，D 侧 deferred 重试不重复计数。
3. **检查 Prometheus 导出文本格式**：确认所有新指标均带 `ucm:` 前缀、合法 HELP/TYPE 与 `worker_rank` 标签，无 NaN/负增量，且不破坏 [test/pd/test_grafana_pd_dashboard.py](../test/pd/test_grafana_pd_dashboard.py)。

## 五、实施与验收记录（2026-12-10）

**单测验收通过。** Python 3.12.4，指定回归 **655 passed**，补充的块大小发布与 PP 握手回归 **45 passed**。两次均仅有一条 `pynvml` 弃用提示。

```bash
python -m pytest -q test/test_ucm_connector_metrics.py test/test_ucm_connector_save_load.py test/suites/Unit/test_hla_connector.py test/pd/
python -m pytest -q -o log_cli=false test/suites/Unit/test_block_size_publish.py test/suites/Unit/test_ucm_layerwise_pp.py
```

- 真实 Prometheus 文本验证了 13 项指标的类型、名称、标签及直方图桶。按确认的 Counter 约定，内部名保留 `load_requests_num`、`load_blocks_num`，样本名为 `ucm:load_requests_num_total`、`ucm:load_blocks_num_total`。UniProc 中 Scheduler 与 Worker 交替读取快照时，归属保持稳定。
- D 侧缺少 P 时间戳或跨机时钟倒挂时，仍记录本机加载秒数。无外部加载、失败和不完整请求均无耗时样本。完成、取消、抢占、失败、超时和关闭后，活跃请求 Gauge 均回到 0。
- TP=4/8 覆盖共享 MLA、GQA 分片及 KV head 复制。HLA 按请求和组去重，同一状态恢复到两个目的槽只计一份。Store 对齐填充与标准 LayerWise 的空槽不计入逻辑字节。HLA 多 PP stage 缺少完整分组大小时，跳过对应字节增量。
- Direct 同步和异步加载、HLA LayerWise 加载和保存均完成计时验证。Direct 待处理队列从提交到排空回到 0。前缀查询覆盖全命中、部分命中和零命中，D 侧多次 deferred 重试只计一次。P 侧按步取各 rank 的最大实际阻塞再跨步求和，两个 chunk 分别阻塞 0.25 秒和 0.375 秒时，只导出一个 0.625 秒样本。

- HLA LayerWise 的全成功、部分成功和末层全失败三种场景均验证字节只上报一次。仅当至少一个请求完整加载时，才记录 `load_duration`、成功请求数和成功块数。

**修改文件**

- 注册与导出涉及 `ucm/default_metrics_config.py`、`examples/metrics/metrics_configs.yaml`、`ucm/metrics_dispatcher.py` 和 `ucm/integration/vllm/metrics.py`。
- Connector 实现涉及 `ucm/integration/vllm/` 下的 `pd_handoff_metrics.py`、`ucm_connector.py`、`hla_connector.py` 和 `hma_connector.py`。
- 测试与收集涉及 `test/conftest.py`、`test/test_ucm_connector_metrics.py`、`test/test_ucm_connector_save_load.py`、`test/suites/Unit/test_hla_connector.py` 和 `test/suites/Unit/test_ucm_layerwise_pp.py`。既有 HLA 布局用例已迁到当前 group/slot 接口。本次验收为 CPU 单测，硬件带宽脚本仅参与 pytest 收集。
