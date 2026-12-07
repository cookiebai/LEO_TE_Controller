# 联调节点队列配置与采集

将 `lsdb_integrate.py`、`topo_sniffer_integrate.py` 和 `queue_agent_integrate.py` 放在同一目录。所有命令均在节点容器内执行。

## 1. 配置

完成节点的 `configure_node66.py` 配置后，批量在所有节点执行：

```bash
python3 queue_agent_integrate.py configure
```

识别本地 FRR 业务接口，已有根队列保留，其余配置 16 Mbit/s TBF、32 KB burst、100 ms 队列限制。默认不增加传播时延。可通过 `--rate`、`--burst`、`--latency`、`--delay` 调整新增队列参数。

每个节点返回 `ready`、`ready_interfaces` 和 `total_interfaces`。先批量配置并检查结果；个别接口未就绪时仍可继续采集，默认不因部分失败返回非零退出码。需要严格检查时使用 `configure --strict`。配置报告保存到 `/run/leo-te/queue-config.json`。

TBF 的 16 Mbit/s 是出口实际限速，打流配置的发送需求仍可独立设置。Burst 是令牌桶大小，100 ms 是 TBF 的队列限制参数，并非链路固定时延。Baseline 和 TE 使用相同队列配置。

## 2. 采集

```bash
python3 queue_agent_integrate.py sample
```

持续采样（默认每秒一次）：

```bash
python3 queue_agent_integrate.py monitor
```

本地快照 `/run/leo-te/queue.json`。依据实际 IS-IS 邻接建立出口与对端映射，每15秒刷新。`queues_ready` 表示已配置的业务接口均可测；`complete` 还要求所有这些接口具有已识别邻接并采集成功。

同一份快照的 `local_topology` 记录实际 IPv6 地址、接口状态及 veth 对端索引。它独立于 FRR 的 LSDB，随队列自动上报，无需启动第二个采集程序。

## 3. Redis 上报

数据库地址确定后，在各节点设置实际 Redis 地址并启动采集：

```bash
python3 queue_agent_integrate.py monitor --redis-url redis://实际数据库地址:6379/0
```

Redis 使用 `leo:queue:<节点ID>`，值为节点队列 JSON 快照，默认5秒过期。字段包括 `src`、`dst`、`interface`、`queue_bytes`、`qlen_packets`、`drops_total`、采样时间和测量状态。缺测或未映射时算法输入 `queue_bytes=0`，并标记 `fallback_to_zero=true`，原始测量保存在 `raw_queue_bytes`（未测得时为 `null`）。`queue_score_bytes` 单独保留历史拥塞评分。整个节点未上报或数据过期时，后续算法数据融合模块也按零积压处理，并记录缺测。

`qdisc_loss_rate` 为采样窗口新增丢包数与新增发送包数加新增丢包数之比，`loss_sample_packets` 是其分母。由两者转换原有1500字节/丢包惩罚，保留旧的代价数值。

数据库由联调环境提供。程序不依赖 Docker 命令、Docker socket 或额外 LSDB 导出文件。
