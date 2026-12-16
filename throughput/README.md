# 联调打流模式

统一入口：`sh /LEO_TE_Controller/run_integrate.sh traffic`。

| 参数 | 工具 | 传输协议 |
|---|---|---|
| 不加模式参数 | iperf3 | UDP + TCP |
| `-u` | iperf3 | UDP |
| `-t` | iperf3 | TCP |
| `-native` | Python socket | UDP + TCP |
| `-native -u` | Python socket | UDP |
| `-native -t` | Python socket | TCP |

混合模式按业务ID排序后交替分配UDP/TCP。每条业务只选择一种协议，保持原业务数量和需求速率；单业务只能使用一种协议（混合模式选UDP）。两个阶段必须使用同一份需求文件、相同模式及节点地址。所有节点使用相同运行编号及开始时间。

`--demands`、`--node-map`、`--duration` 等原参数保留。可加 `--dry-run` 检查本节点任务而不实际发送数据。原网口采样工具独立保留，不纳入这六种业务接收端测量模式。

业务带宽以算法的 `demand` 字段为准，单位 Kbps。`rate_kbps`、`rate_mbps` 等旧配置字段不再覆盖该值。缺少有效 `demand` 时打流不启动，统计标记配置速率未知，不用其他字段代替。

TCP与UDP均记录发送或接收载荷的每秒字节数，沿用 `leo-throughput-sample-v1`、`transport` 字段和现有Redis接口。此阶段只完成打流方式选择和端点采样，尚不代表完整Baseline/TE公平性校验已经完成。

## 缺测处理

在已知业务需求的情况下，缺少个别业务的接收记录时，其每秒接收吞吐量按0计入全网总值，其他业务照常统计。`receive_coverage` 记录实测业务数量与缺测名单，比较结果保留两轮覆盖情况。缺测零值不冒充实际收到0字节的观测记录，发送证据缺失仍标记为未知。全部缺测时也可输出零值结果，不伪造测量时间。

课题四仅负责打流和吞吐量测量，不以策略安装或回执作为统计程序的运行门槛。

## 全网统一时间

控制节点先发布一次时钟计划（45秒后开始，预热3秒，测量20秒）：

```bash
sh run_integrate.sh db start
sh run_integrate.sh throughput sync --run-id test-001 --lead-seconds 45 --warmup 3 --duration 20
```

所有节点以相同 `--run-id test-001 --shared-time` 启动打流入口，使用同一个 `TE_THROUGHPUT_REDIS_URL`，无需各自填写开始时间、预热时间和时长。若填写了与计划不一致的参数，程序会报错而不是产生不一致的测量。每轮使用新运行编号。

Redis TIME 为统一时间基准。节点通过三个时间请求中最短往返时间估计时钟偏差，在本地调度，并把证据时间转换至Redis基准；保留偏差与估计误差，不修改系统时钟。iperf3的原始开始时间只有秒级精度，仍保留原时间及与计划的差异；计划同步不代表实际TCP握手与每个包的到达时间完全一致。

## 有限时长的持续打流

在控制节点配置整轮持续时间，例如120秒（含10秒预热），Baseline和TE各20秒：

```bash
sh run_integrate.sh throughput sync --run-id experiment-001 --total-duration 120 --warmup 10 --baseline-seconds 20 --te-seconds 20 --lead-seconds 45
```

各节点使用同一运行编号和共享时间启动一次打流。Baseline结束后保持打流，执行算法并由现场安排策略切换。准备测量TE时，在控制节点标记：

```bash
sh run_integrate.sh throughput mark-te --run-id experiment-001 --settle-seconds 3
```

TE时间按共享时钟取整到下一个测量边界，必须在原120秒上限内完成；不会自动延长。流量结束后，收集一次全程原始记录，分别使用 `throughput_summary.py --phase baseline` 和 `--phase te`，都传入同一份业务需求、证据目录和 `--phase-plan`（收集目录中的 collect-manifest.json）。两段之外的数据不计入结果，缺测接收窗口按0计入并标注。iperf3原始JSON在打流结束后完整输出，因此两段结果统一在该轮结束后汇总；不影响中途基于实时队列运行算法。

打流代理按固定持续时间及结束宽限检查任务，同时监测宿主机可用内存和本容器cgroup内存使用；异常时终止本代理启动的进程组。TCP实际发送速率可以随拥塞变化，比较时UDP继续检查配置及实际发送速率，不要求TCP发送速率前后相等。实际策略下发及其确认不属于测量门槛。
