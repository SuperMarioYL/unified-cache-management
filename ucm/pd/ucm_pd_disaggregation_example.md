# P/D 分离部署与压测指南

Prefill（P）计算提示词的 KV 缓存，Decode（D）用它继续生成 token。默认由 proxy 先调用 P、再调用 D。DeepSeek V4.1 使用 UCM 共享存储时，可以选择并行加载已有前缀。

| 交接方式 | KV 怎么到 D | proxy 做什么 |
| --- | --- | --- |
| UCM 共享存储 | P 将提示词的 KV 块写入共享缓存。D 按提示词前缀查找并加载可见的块，缺失的部分可能需要重算。 | 将原始请求发给 D，并设置 `do_remote_prefill=true`。 |
| Mooncake 直传（pull） | P 暂时保留待传的 KV 块。D 根据 P 返回的远端引擎和块信息，通过 Mooncake 从 P 拉取所需的 KV。 | 把 P 返回的 `kv_transfer_params` 转交给 D。 |

## DeepSeek V4.1 并行加载前缀

先升级 P、D 和 proxy，确认两端使用同一模型、提示词模板、KV 布局和共享存储。使用 vLLM V1 的 FAWA connector，要求引擎支持绑定 KV cache manager、worker 元数据和请求级 `failed_recving`。两端使用 PP1、`kv_load_failure_policy=fail`、`--no-swa-bounded-replay` 和 `wa_dump_block_wise: true`，D 使用 PCP1。P 可以使用 PCP4。D 的 UCM YAML 还需配置以下参数。

```yaml
use_request_async_load: true
pd_wait_timeout_s: 30
```

在下文的 UCM proxy 启动命令中加上 `--ucm-pd-parallel-load`。该开关需要 `--ucm-pd` 或 `--ucm-config`。引擎在收到首个并行请求时检查支持条件。批量输入和多输出仍按串行流程处理。回退时移除并行开关即可。

对于单输入、单输出，proxy 同时发送同一份提示词，两端的 `kv_transfer_params` 都带 `ucm_pd_parallel_load=true`。P 保持 `do_remote_decode=true`，D 保持 `do_remote_prefill=true`。两端各自查缓存。D 的 KV 就绪后可以计算，proxy 收到 P 的成功响应后才会放行 D 的输出。两端没有额外的通知通道。

* D 首次没有外部命中时，先等目标前缀完整可见，期间不为该请求预分配显存。全命中时只加载一次。
* 部分命中时，D 按最终恢复位置预留显存，先把命中部分的全注意力 KV（FA）读入这份块表。收到所有 rank 的完成报告后，检查最终的滑窗快照（WA）和缺失 FA。第二次只加载缺口和最终 WA。只有最后一次加载成功才允许 vLLM 使用这些块。
* V4.1 的恢复位置为 `floor((提示词长度 - 1) / 哈希块大小) × 哈希块大小`。以每块 128 token 为例，131072 token 复用至多 1023 块，131073 token 复用至多 1024 块。实际块大小以 FAWA 日志为准。

显存会比串行模式更早被占用。首次命中不足开始计时，等待预算包含两端加载和 P 计算所占的重叠时段，P 的 HTTP 成功也不保证新增块已可见。按长请求的实际耗时设置超时。等待超时或加载失败会终止请求，proxy 不自动重试，D 不回退大段重算。P 的 HBM 命中部分若已从共享存储淘汰，D 也可能超时。使用 POSIX AIO 时检查进程的文件描述符上限和日志中的 `EMFILE`，并发打开大量分块文件可能导致写入失败。

### 验证是否发生重叠

先用并发 1 对比串行和并行。用独立请求预先写入约 90% 的共享前缀，确认已对 D 可见，排除两端本地 HBM 命中。检查 `ucm_pd_reserve` 的 local、hit、target 和 `ucm_pd_load` 记录中的 rank、阶段、起止时间与字节数。P 为 producer，D 部分命中依次为 prefix、delta，单次加载为 full。每个阶段的字节数按 worker 实际完成的 Store 记录大小计，包含副本和对齐填充。

校准两台机器的时钟后，运行下面的命令计算 P 和 D 首次加载的时间交集。worker 数按单个 DP 副本填写，每份日志只传一次。

```bash
python ucm/pd/ucm_pd_disaggregation_example.py parallel-overlap \
  --ucm-p prefill.log --ucm-d decode.log --p-workers 4 --d-workers 1
```

每一侧先合并同一请求各 rank 的加载区间，输出重叠毫秒数。时间包含提交、等待及轮询观察完成的开销。日志缺失或同一请求有重复记录时不估算重叠。引擎关闭随机请求 ID 后缀时加 `--exact-ids`。P 没有外部读取时不能计算两端加载重叠。

Grafana 面板 70、71 对比两阶段的读取量、加载耗时、剩余等待和 P 返回到首个有效流式输出的耗时，面板 32 展示并行请求的等待数。并行请求不记录串行的 P 回包到 D 发出、D 发出到首 token 或 `pd_kv_handoff_seconds`。用端到端 TTFT、TPOT、吞吐、显存水位和共享存储带宽评估收益，避免把重叠区间直接相加。

## 用 Prometheus 和 Grafana 查看 P/D

[同一份大盘](../../examples/metrics/grafana_pd.json)（UID `ucm-pd-handoff`）支持 UCM 和 Mooncake。每套部署使用一个 Prometheus job，把 P、D 的 vLLM API、proxy 和可选的 Mooncake TE 指标地址加入同一份 `targets` 列表。每个服务都在自己的 HTTP 端口暴露 `/metrics`，同一份指标只抓取一次。[单 job 采集示例](../../examples/metrics/prometheus_pd.yaml)

- **UCM** 在 P、D 开启 `enable_metrics` 和 `vllm_connector` 导出，保留 vLLM stats。启动 proxy 时指定 `--ucm-pd` 或 `--ucm-config`。仅使用 UCM 时无需增加 TE 端口。[指标配置示例](../../examples/metrics/metrics_configs.yaml)
- **Mooncake pull** 使用 proxy 默认模式。要查看 TE 面板，还需[开启每个 D worker 的指标端口](#开启-mooncake-0314-的原生指标)，把这些端口逐一加入 Prometheus。只抓取 vLLM 和 proxy 时，仍能查看引擎和请求指标。

导入大盘后选择一个部署 job。实例默认使用主机名或 IP 加端口，使用别名时应确保各目标的 `instance` 不同。所有实例下拉框均支持多选。

| 选择项 | 如何选择 |
| --- | --- |
| Prefill instance、Decode instance | 先选 P，再选 D。列表来自 `up`，D 会排除已选的 P。只选对应角色的 vLLM API，跳过 proxy 和 TE 端口。 |
| Proxy instance | 从 `pd_proxy_requests_total` 自动发现，默认全选。请求指标按 proxy 自带的 `backend` 分开统计 UCM 和 Mooncake。 |
| Mooncake TE instance | 从 `mooncake_te_read_requests_total` 或 `mooncake_te_write_requests_total` 自动发现，默认全选。使用 pull 时选参与拉取的 D worker 指标地址，例如 `mooncake-d:9201`、`mooncake-d:9202`。 |

吞吐量和交接次数按角色汇总，交接 P95 先合并所选 D 的直方图桶再计算。排队、缓存水位等面板保留实例维度。大盘无法从 D 的 API 地址推断其 TE 端口。对照面板 47、48 时，请分别选择处理同一批流量的引擎、proxy 和 TE 实例。

短压测回看时，时间范围应覆盖请求前后的抓取点。**交接计数 · 结束时**是进程累计值，**交接增量**和**交接 P95**按整个所选时段计算。下方的趋势图保留 `$__rate_interval` 滚动窗口。如果首次抓到计数时已经是 4，后续一直为 4，Prometheus 只能看到增量为 0，无法还原这 4 次交接的时段分位数。

## 对比 UCM 与 Mooncake

同一个 job 中可通过 proxy 的 `backend` 同时查看两组请求曲线。vLLM 引擎指标没有这个标签，跨实例合并的图会汇总所有选中的引擎。比较引擎性能时，请分别选择各组的 P、D 实例。若还要直接在 Prometheus 中按部署模式和角色查询，可以使用[带标签的多后端采集示例](../../examples/metrics/prometheus_pd_comparison.yaml)。大盘本身不要求 `pd_backend` 或 `pd_role`。

两组使用本仓库的同一版 proxy 和相同的流式请求。对比串行 UCM 和 Mooncake 时，先看 proxy 的 TTFT，再看从发出 D 请求到收到首个有效 token 的时间。这两个指标只使用 proxy 的单调时钟，原版 vLLM 和 vLLM Ascend 即可使用。后一个区间包含 D 排队、KV 加载、首次执行以及响应返回。

**串行 UCM 的 KV 交接耗时**由 UCM connector 采集。串行模式下，proxy 在单输入、单输出请求的 P 参数里自动设置 `ucm_pd_relay=true`。P 在正常结束 prefill 的 connector 回调入口取一次 Unix 纳秒时间，并通过标准 `kv_transfer_params` 返回。proxy 将这次 P 响应的时间戳转交 D。D 收齐 worker 回报后，取实际加载 KV 的最后一个 worker 声明就绪的时刻，每次成功交接只计一个样本。分层加载取最后一个所需层。跨机测量前后应检查 P 和所有 D worker 的时钟偏差。

如使用自有 proxy，在发给 UCM P 的 `kv_transfer_params` 中同时设置 `do_remote_decode=true` 和 `ucm_pd_relay=true`。发给 D 时设置 `do_remote_prefill=true`，并从本次 P 响应复制 `pd_prefill_done_unix_ns`。重算时使用新 P 响应，批量输入或多输出时省略时间戳。

1. UCM 组在 P 和 D 安装同一版 UCM，开启 `enable_metrics` 和 `vllm_connector` 导出，保留 vLLM stats。使用自定义白名单时，除 P/D 和 Store task 指标外，还需启用逻辑字节、前缀命中分类、worker 加载和任务积压指标。白名单中的 `load_requests_num`、`load_blocks_num` 在 `/metrics` 导出为带 `_total` 后缀的 Counter。[指标配置示例](../../examples/metrics/metrics_configs.yaml)
2. Mooncake 组使用 `MooncakeConnectorV1` pull 和 Classic Transfer Engine 0.3.14，在 D worker 上开启下节的原生指标出口。两组分别启动 proxy，UCM 组加 `--ucm-pd` 或 `--ucm-config`，Mooncake 组使用默认模式。独立安装 proxy 时需安装 `prometheus-client`。
3. 如使用带标签的采集示例，将其中的主机名改成实际地址。对两组部署分别抓取 proxy、P 和 D 的 vLLM API，角色分别标记为 `proxy`、`p`、`d`。同一份引擎 registry 只配置一个抓取目标，以免重复累计 token 和等待人数。Mooncake 另抓每个 D worker 的独立 TE 端点，标记 `pd_role=d-te`。按 UCM D 生效的模式填写 `pd_backend=ucm-sync` 或 `ucm-async`。

## 阅读 P/D 大盘

大盘共有 59 个指标面板，每个面板都配有一张中文说明卡。点击面板标题旁的链接图标，可以查看采集端、统计口径和查询使用的 Prometheus 序列。点击说明卡标题旁的「查看原图」可回到对应面板。即使当前没有流量，也可以打开说明。

先查看逻辑请求完成速率和流式 TTFT P95，再查看 P HTTP、P 回包到发 D、发 D 到首 token 的耗时。分段 P95 不可相加。趋势图的每个点取滚动窗口，统计卡和横条的时间范围见各自的指标说明。

标明「所选时段」的 UCM 交接计数用 Prometheus 的 `increase()`，外推到时间窗边界时可能出现小数。短压测要得到精确增量，可以在确认进程未重启后，用压测前后两次抓取的原始计数求差。首次事件才创建的序列，窗口里只有一次抓取时无法计算增量。空白表示当前查询没有可用观测。

| 看什么 | 如何读数 |
| --- | --- |
| 首 token 耗时 | 用 `n=1, stream=true` 发流式请求，查看 TTFT、P HTTP、P 回包到发 D、发 D 到首 token。 |
| 请求负载和结局 | proxy 的 `pd_proxy_requests_total` 按逻辑请求计数。观察完成 QPS 和失败占比，同时看有多少请求在重试或重算后成功。每个请求只记一个结局，重算优先于重试。 |
| P、D 的 prompt token 来源 | P 和 D 各有一张图，每根堆叠横条对应所选实例。横条显示所选结束时刻的滚动窗口里，`vllm:prompt_tokens_by_source_total` 的本地计算、本地缓存命中、外部 KV 三类占比。没有 prompt token 的窗口留空。 |
| P、D 调度排队 | 用当前等待请求数发现积压，用从入队到首次调度的 P95 看已完成观测的等待时间。D 的首次调度等待可能包含 KV 等待，因此与交接耗时有重叠。P95 根据引擎提供的桶插值，样本很少时优先查看旁边的均值。 |
| D 的 token 间延迟（53） | ITL 测量首 token 之后，同一请求相邻两次引擎输出的时间间隔。P50、P95 和 P99 以毫秒显示。P50 稳定而 P99 升高时，可对照面板 48 查看长间隔是否集中在 KV 加载高峰。 |
| P/D token 吞吐（54） | P 统计每秒处理的 prompt token，包含缓存命中部分。D 统计每秒生成的 token。在相同输入、输出长度分布下比较两条曲线，再用面板 27 的来源占比判断 P 实际计算了多少。 |
| KV Cache 水位与抢占（55） | 按实例查看各引擎的平均 KV Cache 使用率和每秒抢占次数。高水位若伴随持续抢占，可进一步查看该实例的等待人数。平均水位会掩盖个别引擎已满的情况。 |
| P/D 运行中请求数（56） | 按实例汇总各引擎当前处于运行状态的请求数。结合面板 54 的 tok/s，可区分吞吐增加时并发是否也在增加。 |
| D 异步 KV 加载阶段（57） | `waiting_to_start` 表示需要异步加载、尚未开始，`in_progress` 表示已经开始、尚未收到完成通知，`completed_waiting` 表示 KV 已就绪、请求还未运行。最后一段持续积压而加载延迟平稳时，优先看 D 的调度容量。此图依赖 D 端 KV consumer 导出 `vllm:num_requests_kv_fetch_by_stage`；vLLM 0.18 原生版本缺少该指标，面板会留空。同步加载也应结合面板 38 解读。 |
| P 输入与 D 实际输出长度（58、63） | 面板 58 用滚动窗口的 P50、P95 看负载何时发生变化。面板 63 用所选时段的完整分桶查看累积分布。例如 P 端上限 2048 的占比是 80%，表示约八成输入不超过 2048 token。D 端按引擎实际生成长度统计，两端分别以本角色结束的请求为样本。 |
| 各副本排队与 KV 水位（59、60） | 在同一 job 内按 `instance` 和 `engine` 对照两图，可定位哪一个引擎同时出现排队和高水位。只抓取每份独立 registry 一次；若旧 exporter 缺少 `engine` 标签，读数精度限于它实际暴露的实例。 |
| UCM 的请求交接 | 三张卡分别显示 `ucm:pd_kv_handoff_seconds` 的 P50、P95、P99；下方独立显示有效样本数和未计时原因。全 HBM 命中计入 `no_external_load`。缺失 P 时间戳、时钟顺序异常、失败及取消分别计数。UniProc 部署中 scheduler 与 worker 共用缓冲区，这五张交接图汇总全部 `worker_rank`。 |
| D 本机 KV 加载耗时（38） | D scheduler 用本机单调时钟从派发加载计到收齐 worker 的回报。至少一个 rank 实际加载且请求加载成功时计一次。缺失 P 时间戳或跨机时钟倒挂时，仍可读取 P50、P95 和均值，单位为秒。 |
| P 等待保存 KV 的耗时（39） | 每个调度步取各 rank 实际阻塞时间的最大值，再跨步累加，P scheduler 在请求结束时记录一次。P95 和均值以秒显示。异步保存已完成、释放时无需等待的请求可产生 0 秒样本。 |
| D 正在加载 KV 的请求数（40） | 汇总所选 D 实例上 scheduler 已派发加载、尚未收齐回报的请求。与等待共享 KV 可见的请求数一起看，可分辨积压出现在派发前还是派发后。 |
| Worker 异步任务积压（41） | 分别查看 D 待完成的 load 和 P 待完成的 dump。每个采样点的总数表示各 worker 的队列积压，最大值表示当时积压最多的单个 worker。压测结束后可据此观察这两类队列是否排空。 |
| Scheduler 逻辑 KV 吞吐（42） | P 保存与 D 加载的曲线按调度派发的唯一逻辑字节换算为 MiB/s。共享和复制的 KV 只算一份，独立分片分别计入。结合面板 11 的实际完成吞吐，可对照调度派发量与 Store 搬运量。 |
| D 前缀查询命中占比（43） | 分母是窗口内已归类的请求速率之和，每个请求只计一次。有外部命中且与 HBM 合计覆盖全部可复用的对齐前缀时计全命中，只覆盖一部分时计部分命中。外部命中为零时计 miss，包括提示词全部命中 HBM 的请求。推迟调度后的重查不重复计数。 |
| D worker 的 KV 加载耗时（44） | 各 rank 的计时单位为毫秒。同步加载按步计时，异步加载从提交计到完成，HLA 分层加载覆盖首层提交到末个所需层完成。面板合并各 rank 的样本后计算 P50、P95 和均值。要看单个请求等齐所有 rank 的耗时，读面板 38。 |
| D worker 加载速率与每次加载块数（45） | 左轴是各 rank 成功加载的请求次数之和（req/s），同一请求由多个 TP rank 加载时会分别计数。右轴是所有 rank 的加载块速率之和除以加载请求速率之和（块/次）。对比业务请求速率时看 proxy 面板。 |
| UCM 慢在哪一段 | P 的 Store 写入与 D 的 Store 读取按成功 task 计时，完成字节按实际 KV 数据列累计。D 可见性等待从首次查询到外部 KV 命中满足调度条件。写入、等待和读取可以重叠。 |
| UCM Store 的工作量 | P 的 dump 和 D 的 load 分开画。成功 task/s 来自各自时延直方图的 `_count`，平均 payload 来自同窗成功字节增量除以 task 数。对标准 Store 布局，这一比值表示每个成功任务平均实际搬运的字节数。一个 Store task 可以覆盖多个请求或层。 |

展开「P/D 联合诊断 · 瓶颈归因与干扰分析」可在同一时间轴上对照 proxy、引擎与传输指标。比较不同并发轮次时，应保持输入输出长度分布、缓存命中条件和并行配置一致。

| 联合诊断面板 | 如何读数 |
| --- | --- |
| TTFT 均值构成与 UCM 占比（47） | 比较正常成功、未重试或重算的单序列请求在 P HTTP、P 回包到发 D、发 D 到首 token 三段的均值。最后一段只统计收到有效流式输出的请求，三段也未覆盖发 P 前的开销。右轴用 UCM 可见性等待和本机加载的均值之和除以 UCM proxy 的 D 首 token 段均值，仅在窗口内有外部加载等所需样本时出值。采样请求可能不同，两个内部计时区间也可能略有重叠，因此读数可超过 100%。 |
| D 加载带宽与解码 ITL（48） | 对照 D 的 ITL P95（毫秒）和成功读取的 MiB/s。UCM 用 D 端 Store 成功加载的字节数，Mooncake 用所选 TE 端点的成功读字节数。带宽峰值与 ITL 尖刺重合时，可在相同解码并发下改变外部加载量，检验是否存在搬运干扰。 |
| P 落盘反压与 Prefill HTTP（49） | 若 P HTTP P95 抬升，先看 P 单卡最大落盘积压，再看请求实际等待保存的 P95。积压与阻塞同时上升提示落盘可能拖慢请求释放。若阻塞接近零，可转查 P 排队和计算耗时。 |
| D 加载并发、积压与慢尾（50） | 逐轮提高负载，观察活跃加载请求数、单卡最大积压与本机加载 P95 从何时开始一起上升。若多卡就绪时间差也拉大，可继续按 worker rank 排查单卡队列和耗时。就绪差只对有有效交接样本且至少两卡实际加载的请求出值。 |
| Store/逻辑 KV 放大比与有效带宽（51） | 左轴分别用 D 读、P 写的 Store 完成字节速率除以对应的 scheduler 派发逻辑字节速率。短窗口会受提交与完成错位影响，磁盘或链路的物理流量须从相应设备采集。右轴用 D 派发的逻辑 MiB 除以同窗成功请求累计的加载秒数，并发请求各自贡献耗时。 |
| P/D 容量配比（52） | 同时查看 P、D 的平均 KV Cache 水位、运行和排队请求数。若 D 排队增长，结合 D 等共享 KV 可见的请求数判断是等待交接，还是容量吃紧。可见性等待可能已包含在 D 的排队统计中，两者应分开读取。 |
| 关键 P95 的样本数（61、62） | 用相同标签和 `$__rate_interval` 查看对应直方图 `_count` 的增量。61 左轴是 proxy 各阶段的请求观测数，右轴是 D 引擎的生成间隔数；62 分别显示有效交接、D 本机加载、多卡就绪差和 P 保存等待的请求样本。多卡样本很少时，单个观察就可能显著改变 P95。增量按抓取窗口外推，可能有小数；缺少序列或抓取不足时留空。 |

使用多个 connector 时，由负责实际传输的 connector 返回交接参数。vLLM 0.18 等版本的 `MultiConnector` 只接受一个子 connector 返回非空参数。在 Mooncake 直传、UCM 仅提供前缀缓存的组合部署中，proxy 应使用 Mooncake 模式，由 Mooncake 返回传输参数。

验收时先发一条覆盖多个完整 KV 块的冷请求，核对 UCM D 的成功读取字节和交接 `_count` 都增加。再重复相同提示，检查实际搬运量和 `no_external_load`。最后保持模型、并行配置、输入长度和到达率一致，对比两组的首 token 指标。

例如，在有效块大小为 128 的 Qwen3-0.6B 测试中，重复同一条 129-token 输入后，UCM 和 Mooncake 的 D 都命中了 128 个本地缓存 token。UCM 在本地计算最后 1 个 token，读取 0 B。Mooncake 从外部取最后 1 个 token，实际读了一个 14 MiB 的 KV 块。将 D 的 token 来源和完成字节数放在一起看，可以分辨延迟变化是由搬运量变化还是搬运变慢引起的。

### 区分 D 等块和多 rank 慢尾

`ucm:pd_visibility_waiting_requests` 是 D scheduler 当前因共享 KV 命中不足而被推迟的请求数。请求第一次被推迟时进入，后续反复 lookup 仍只占一个位置。一旦可以调度、超时回退或终止，就从等待数中移除。启用这些指标时，vLLM API 会为 scheduler 预先注册零值序列，首次等待也能与先前的抓取比较。Grafana 抓取的是一个时刻的值，两次抓取之间结束的短等待可以从耗时直方图的 `_count` 查看。

`ucm:pd_visibility_deferred_<outcome>_seconds` 按连续等待区间采样，从实际推迟计到退出等待，分为 `external_hit`（外部命中足够）、`no_external_load`（可以在本地继续）、`timeout`（回退到本地 prefill）、`cancelled` 和 `other`（其他退场）。同一请求离开后再次进入等待，会产生新的区间。已有的 `ucm:pd_visibility_wait_seconds` 仍从首次 lookup 计到满足调度条件的外部命中，包含首次就命中的请求。观察当前积压时看 gauge，分析已退出的请求时按结局比较等待时间。

`ucm:pd_worker_ready_spread_seconds` 每次有有效交接样本且至少两个 rank 实际加载了 KV 时记录一次，取最后与最先就绪的两个时刻之差。跳过加载的 rank 不参与计算。TP1 或仅一个 rank 实际加载时该直方图样本数为零，延迟面板留空。跨机部署需要校准各 D worker 的时钟。面板同时给出均值和按桶估算的 P95。若窗内只有一次有效交接，均值就是该次实际就绪时间差。若要进一步区分 Cache|Posix 的任务排队、后端读写及设备拷贝，可打开 [Store 大盘](../../examples/metrics/grafana_store.json)。

### 开启 Mooncake 0.3.14 的原生指标

P、D 使用同一版本的 Ascend NPU wheel `mooncake-transfer-engine-npu==0.3.14`。在运行引擎的 Python 环境中用 `python -m pip show mooncake-transfer-engine-npu` 核对版本。以下示例的 D 只有一个 TE 进程。在启动 D 之前设置环境变量，然后照常启动使用 `MooncakeConnectorV1` 的 D 服务。[官方 NPU wheel](https://pypi.org/project/mooncake-transfer-engine-npu/0.3.14/#files)

```bash
export MC_TE_METRIC=1
export MC_TE_METRIC_HTTP_PORT=9201
```

D 是 pull 的发起端。将 `mooncake-d:9201` 加到同一个 job 的 `targets` 即可。这里的 9201 是 HTTP 指标端口，数据传输端口不能用于抓取。在 Prometheus 所在机器执行以下命令，发一条冷请求前后分别读取，确认成功读样本数和字节数均增加。

```bash
curl -fsS http://mooncake-d:9201/metrics | grep -E '^mooncake_te_read_(bytes_total|latency_us_count)'
```

同一网络命名空间内，每个 D worker 的 TE 进程需要不同的监听端口。由启动器分别传入端口，例如 `9201`、`9202`，并将各地址逐一加入抓取列表。独立 Pod IP 可以使用相同端口。共用端口时可能只有一个进程成功监听。

在大盘展开 **Mooncake TE · 采集覆盖、带宽与读写任务**。建议先核对端点数，再看带宽和耗时。

| 面板 | 如何读数 |
| --- | --- |
| 端点覆盖（23） | 对比时段内发现的实例数、结束时可达的实例数和仍在上报 TE 指标的实例数。覆盖率以时段内发现数为分母。全程未采到的 worker 无法自动发现，即使显示 100%，也要与实际 worker 数核对。 |
| 读写带宽（69） | 按方向汇总所选 TE 实例的成功传输量，单位为 MiB/s。pull 重点看 D 端读带宽，面板 11、48 也显示这条曲线。同一 TE 承载的其他业务也会被计入。 |
| 成功任务耗时和大小（19、20） | 合并各 worker 的桶后计算耗时 P50、P95、P99 和任务大小 P50、P95。均值按成功任务数加权。没有成功任务的窗口留空。 |
| 任务完成速率、失败与超时（21、22） | 分别查看读写的全部终态、成功、失败或取消、超时速率。一次 KV 拉取可能产生多个任务，任务速率与 proxy 的请求速率口径不同。 |

`mooncake_te_read_latency_us` 原始单位为微秒，从 task 提交计到 TE 观察到完成，可能包含轮询等待。`mooncake_te_read_bytes_total` 只累计成功字节。`mooncake_te_read_requests_total` 包含成功、失败、取消及超时，`failures_total` 包含取消，超时由 `timeouts_total` 单列。在 Prometheus 中查询时，先按桶上界合并各 worker 的桶增速，再计算分位数并将微秒换算为毫秒。TE 0.3.13 的部署可继续查看 proxy 导出的请求指标。[Mooncake 0.3.14 指标定义](https://github.com/kvcache-ai/Mooncake/blob/v0.3.14/docs/source/design/transfer-engine/index.md#metrics)

例如，Qwen3-0.6B 在两张 910B3 上以 P/D 各 TP1 运行时，一条 129-token 冷请求使 D 的 `mooncake_te_read_latency_us_count` 增加 112、`mooncake_te_read_latency_us_sum` 增加 3,453,638 µs、`mooncake_te_read_bytes_total` 增加 28 MiB。由此得到每个成功 task 平均 30.84 ms、256 KiB。一个请求产生的多个 task 可以并行。短轮次可以直接用前后两次原始计数求均值，长时间走势用大盘的速率和分位数。

## 启动 proxy

先确认引擎就绪。下面以一个 P 实例和一个 D 实例为例，在 proxy 主机执行命令，替换为实际的服务地址。

```bash
curl -fsS http://192.0.2.10:8100/health
curl -fsS http://192.0.2.20:8200/health

python ucm/pd/ucm_pd_disaggregation_example.py \
  --host 0.0.0.0 --port 9000 --workers 2 \
  --prefiller-hosts 192.0.2.10 --prefiller-ports 8100 \
  --decoder-hosts 192.0.2.20 --decoder-ports 8200 \
  --ucm-pd
```

Mooncake 直传使用同一命令，去掉 `--ucm-pd`。已有 UCM 部署也可以沿用 `--ucm-config /etc/ucm/pd.yaml` 启用中转。D 的引擎配置决定同步或异步加载。proxy 可以在无共享目录的机器上运行，Prometheus 从各服务的 HTTP 端点抓取指标。

迁移旧启动命令时，删除 `--prefiller-logs`、`--decoder-logs` 及在线 `--timing-*` 参数。使用 `--proxy-log` 可保存 `pd_request_timing` 日志。每条记录按请求 ID 列出 proxy 实际测得的阶段耗时，单位为毫秒。这里的 `kv_status=observed` 表示取得了 proxy 计时；核对 KV 交接耗时请使用 connector 指标或下文的引擎日志。

用一条单输出流式请求检查链路，然后查看 proxy 的计数。示例中将 `served-model` 换成实际服务的模型名。

```bash
curl -N http://127.0.0.1:9000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"served-model","messages":[{"role":"user","content":"你好"}],"n":1,"stream":true,"max_tokens":8}'
curl -fsS http://127.0.0.1:9000/metrics | grep '^pd_proxy_ttft_seconds_count'
```

运行 AIPerf 时，使用独占测试入口并保存客户端的 profiling records。在轮次开始和结束各抓取一次 proxy、P 和 D 的 `/metrics`，比较同一端点的桶和计数增量。原版 Mooncake 的请求级 KV 交接在指标报表中显示为 NA，两套部署都能比较从发出 D 请求到首个有效 token 的延迟。

## 用 AIPerf 逐请求记录计算客户端 E2E 与 SLO goodput

每轮 AIPerf 0.13.0 压测用 `--export-level records` 保存 `profile_export.jsonl`。从本仓库根目录运行下面的命令，阈值单位均为毫秒。示例要求同一条成功请求同时满足 TTFT ≤ 1000 ms、TPOT ≤ 50 ms、E2E ≤ 10000 ms；对比不同后端时应使用相同的业务阈值。[离线统计脚本](../../benchmarks/analyze_pd_aiperf.py) · [AIPerf 逐请求记录格式](https://docs.nvidia.com/aiperf/v0.13.0/tutorials/metrics-analysis/working-with-profile-export-files)

```bash
python benchmarks/analyze_pd_aiperf.py artifacts/run/profile_export.jsonl \
  --ttft-ms 1000 --tpot-ms 50 --e2e-ms 10000
```

- **E2E** 取成功且未取消请求的 `request_latency`，从客户端开始请求计到最后一个有效内容响应。输出 `e2e_ms` 中的有效样本数和 P50/P95/P99。TTFT 取 `time_to_first_token`，TPOT 取 AIPerf 为该请求计算的平均 `inter_token_latency`。只有一个输出 token 的请求可能缺少 TPOT。
- **Goodput（req/s）** 等于同时满足所有指定阈值的成功请求数，除以本轮首个 profiling 请求开始到最后一个 profiling 请求结束的墙钟秒数。重叠请求共用同一时间窗，失败和取消仍计入窗口，warmup 排除。每个输入文件对应一轮。
- **核对覆盖度** 时，先将压测结束后的 `profiling_requests` 与本轮实际发起数对账，再看 `successful_requests`、`failed_requests` 和 `e2e_ms.n`。成功请求缺少所选 SLO 指标时计入 `slo_missing_requests`；有缺测时，`goodput_req_s` 表示可确认达标的吞吐。省略所有阈值仍会报告 E2E，此时 goodput 为 `null`。测量窗为零时速率也为 `null`。

## 离线估算 Mooncake 交接窗口

需要分析原版 `MooncakeConnectorV1` 的某轮传输时，在 P 保留 vLLM INFO 日志，在 D 保留 scheduler DEBUG 日志，并校准两台主机的时钟。P 的 `Delaying free of … blocks` 表示保留待传块，D 的 `Finished recving KV transfer` 表示 scheduler 收到完成通知，两者之间可能包含排队和调度时间。日志时间使用 UTC JSON 或带小数的 Unix 秒。测试结束后在能读取这两份文件的机器运行：

```bash
python ucm/pd/ucm_pd_disaggregation_example.py compare-handoff \
  --mooncake-p mooncake-p.log --mooncake-d mooncake-d.log > handoff.csv
```

CSV 包含匹配状态，仅 `observed` 行有耗时。使用多份引擎日志时，每个输入文件传一次。分析含旧 UCM 事件的历史日志时，可追加 `--ucm-p`、`--ucm-d`，同步加载加 `--ucm-sync`。在线 proxy 和日常压测均独立于这个命令。
