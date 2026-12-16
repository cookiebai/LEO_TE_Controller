# 联调节点队列配置与采集

所有命令均在节点容器的工程目录内执行。

## 1. 在控制卫星启动独立Redis

选任意一颗已完成节点配置和收敛的卫星，只在该节点容器执行：

```bash
cd /LEO_TE_Controller
sh run_integrate.sh db start
sh run_integrate.sh db status
sh run_integrate.sh db url
```

默认识别本节点FRR IPv6 loopback并监听6380端口，同时监听本地127.0.0.1。若平台使用管理网IP，可执行 `sh run_integrate.sh db start --bind <本节点可达IP>`。课题三的6379端口不受影响。`db url` 输出供所有节点使用的连接地址，默认免密码（仅隔离联调网络使用）；如设置 `TE_QUEUE_DB_PASSWORD` 则使用对应认证。通过平台将连接地址传给其他节点。

服务只在显式执行 `db start` 的节点启动，重复启动沿用原地址及凭据。队列快照自动过期，不需要磁盘持久化。`db status` 显示当前上报节点数；`sh run_integrate.sh db stop` 只停止本程序启动的Redis。

## 2. 配置

完成节点的 `configure_node66.py` 配置后，批量在所有节点执行：

```bash
sh run_integrate.sh queue configure
```

识别本地 FRR 业务接口，已有根队列保留，其余配置 16 Mbit/s TBF、32 KB burst、100 ms 队列限制。默认不增加传播时延。可通过 `--rate`、`--burst`、`--latency`、`--delay` 调整新增队列参数。

每个节点返回 `ready`、`ready_interfaces` 和 `total_interfaces`。先批量配置并检查结果；个别接口未就绪时仍可继续采集，默认不因部分失败返回非零退出码。需要严格检查时使用 `configure --strict`。配置报告保存到 `/run/leo-te/queue-config.json`。

TBF 的 16 Mbit/s 是出口实际限速，打流配置的发送需求仍可独立设置。Burst 是令牌桶大小，100 ms 是 TBF 的队列限制参数，并非链路固定时延。Baseline 和 TE 使用相同队列配置。

## 3. 采集

```bash
sh run_integrate.sh queue sample
```

持续采样（默认每秒一次）：

```bash
sh run_integrate.sh queue monitor
```

本地快照 `/run/leo-te/queue.json`。依据实际 IS-IS 邻接建立出口与对端映射，每15秒刷新。`queues_ready` 表示已配置的业务接口均可测；`complete` 还要求所有这些接口具有已识别邻接并采集成功。

同一份快照的 `local_topology` 记录实际 IPv6 地址、接口状态及 veth 对端索引。它独立于 FRR 的 LSDB，随队列自动上报，无需启动第二个采集程序。

## 4. Redis 上报

在每个节点设置控制卫星 `db url` 输出的完整地址并启动采集：

```bash
export TE_QUEUE_REDIS_URL='粘贴db url输出的完整地址'
sh run_integrate.sh queue monitor
```

Redis 使用 `leo:queue:<节点ID>`，值为节点队列 JSON 快照，默认5秒过期。字段包括 `src`、`dst`、`interface`、`queue_bytes`、`qlen_packets`、`drops_total`、采样时间和测量状态。缺测或未映射时算法输入 `queue_bytes=0`，并标记 `fallback_to_zero=true`，原始测量保存在 `raw_queue_bytes`（未测得时为 `null`）。`queue_score_bytes` 单独保留历史拥塞评分。整个节点未上报或数据过期时，后续算法数据融合模块也按零积压处理，并记录缺测。

`qdisc_loss_rate` 为采样窗口新增丢包数与新增发送包数加新增丢包数之比，`loss_sample_packets` 是其分母。由两者转换原有1500字节/丢包惩罚，保留旧的代价数值。

控制卫星上的采集和求解程序可自动读取本机 `/run/leo-te/queue-db/connection.json`，不需要再次配置地址；其他节点上报需要上面的完整地址。程序不依赖 Docker 命令、Docker socket 或额外 LSDB 导出文件。
