# 课题四：两阶段吞吐量联调

## 1. 前提

先创建卫星容器、接好链路并确认路由收敛。第一阶段由平台逐个节点执行，第二阶段只在选定的控制节点执行。本节示例选卫星 L0305。

选定一个已互通的节点作为控制节点，例如 L0305。控制节点运行独立 Redis（6380），课题三 Redis 仍使用原端口（默认6379）。

## 2. 两阶段执行（功能验证）

**第一阶段：在所有卫星容器内逐个执行同一条准备命令。** 可以按任意顺序执行，无需并行。

```bash
sh /LEO_TE_Controller/run_integrate.sh benchmark-prepare --controller L0305 --run-id test001
```

控制节点启动Redis、配置队列并启动采集器；其他节点启动独立后台进程，配置、采集队列并等待控制节点的实验计划。普通节点的命令启动进程后立即返回，不等待实验完成。默认最长等待7200秒，可用 `--prepare-timeout 14400` 增加等待时间。该阶段不打流。

**第二阶段：全部节点完成准备命令后，只在控制节点执行：**

```bash
sh /LEO_TE_Controller/run_integrate.sh benchmark --controller-only --controller L0305 --run-id test001 --smoke-test --total-duration 120
```

控制节点等待准备心跳（默认最多60秒），记录未准备节点，随后统一发布业务配置和开始时间。自动从当前拓扑选一条测试业务，4 Mbps。单条业务仅验证流程，不用于证明调优收益。

两阶段使用同一控制节点和运行编号。每轮新实验更换运行编号，重新执行两阶段。默认免密码，仅在已隔离的联调网络内使用；数据Redis绑定控制节点指定地址及本地回环，管理命令保留独立认证。已有密码认证的课题四Redis时，两阶段所有命令前均增加 `TE_QUEUE_DB_PASSWORD='原密码'`，不会自动取消已有密码。

### 地面站模式

按手动联调说明启动接入卫星的 LSDB 服务。准备阶段在地面站使用 `benchmark-prepare --ground --controller fd00:100::1 --run-id test001`，所有卫星使用同一条准备命令的普通形式 `benchmark-prepare --controller fd00:100::1 --run-id test001`。地面站第二阶段执行：

```bash
sh /LEO_TE_Controller/run_integrate.sh benchmark --controller-only --ground --controller fd00:100::1 \
  --feeder-probe fd00:200::1 --run-id test001 --smoke-test --total-duration 180
```

替换为现场地址。馈电侧提供动态接入卫星文件时，用 `--feeder-peer-file` 指定该文件。控制面在地面站运行，业务端点仍在卫星上。 [手动联调说明](README_MANUAL_INTEGRATE.md)

## 3. 正式业务

在控制节点准备 `/run/leo-te/demands.json`（采用与算法一致的字段，demand 单位 kbit/s）。例如：

```json
[
  {"id":"biz001","src":"L0305","dst":"L0306","class":"class_2_embb","demand":4000},
  {"id":"biz002","src":"L0306","dst":"L0307","class":"class_3_background","demand":4000}
]
```

按现场实验修改业务列表，确保端点属于已收敛网络。使用相同业务配置贯穿整个实验；正式比较前确保网络处于约定的 Baseline 路由状态，不残留上一轮调优策略。

第一阶段：所有节点逐个执行（换新的运行编号）：

```bash
sh /LEO_TE_Controller/run_integrate.sh benchmark-prepare --controller L0305 --run-id exp001
```

第二阶段：仅在控制节点执行（业务文件也只需在控制节点存在）：

```bash
sh /LEO_TE_Controller/run_integrate.sh benchmark --controller-only --controller L0305 --run-id exp001 --demands-file /run/leo-te/demands.json --total-duration 180 --warmup 10 --baseline-seconds 30 --te-seconds 30 --settle-seconds 10
```

| 参数 | 含义 |
|---|---|
| `--total-duration 180` | 持续打流上限，含预热、Baseline、调优过渡及TE |
| `--warmup 10` | 预热秒数 |
| `--baseline-seconds 30` | Baseline统计窗口 |
| `--te-seconds 30` | TE统计窗口 |
| `--lead-seconds 30` | 发布统一开始时间后，节点准备时间 |
| `--settle-seconds 10` | 输出策略后的过渡时间 |
| `--wait-seconds 30` | 等待队列上报的最长时间 |
| `--ready-timeout 60` | 等待普通节点准备心跳的最长时间 |

总时长应大于预热、两个统计窗口及求解、策略交接所需时间。准备时间和最终证据收集时间不计入打流时长。网络规模较大时适当增加准备和过渡时间。

打流方式（在上述命令末尾添加参数）：

| 方式 | TCP/UDP混合 | 纯TCP | 纯UDP |
|---|---|---|---|
| iperf3 | 默认 | `-t` | `-u` |
| Python | `-native` | `-native -t` | `-native -u` |

混合模式按业务 ID 稳定地交替分配 UDP、TCP；只有一条业务时不会同时产生两种协议。所有业务共用控制节点发布的 Redis 时间计划。

课题三的数据库不在控制节点时，可在第二阶段控制节点命令前增加 `TE_METRICS_REDIS_URL='redis://实际地址:6379/0'`。未取得遥测数据时，使用已定义的默认值继续计算，不伪造测量结果。

## 4. 策略交接：自动或手动

Baseline 窗口结束后，控制节点计算策略，将完整路径写入 `/path.cmd/*.json`，再通过 IPv6 TCP 6504 端口发送给源节点。默认 `--policy-owner task1`，由课题一在源节点接收、安装并返回回执。课题四接管时，先让源节点的课题一接收程序释放 6504 端口。所有节点的 `benchmark-prepare` 和控制节点的 `benchmark` 都加 `--policy-owner task4`。

可在第二阶段加 `--policy-transport udp` 选择 UDP。发送和安装记录见 `policy-install.json`，`sent` 表示通过报文发送的业务数，`installed` 表示确认安装的业务数。

如果需要手动决定TE时间，把 `--manual-te` 加到第二阶段命令末尾。控制节点生成策略后，由现场人员在另一个终端执行：

```bash
sh /LEO_TE_Controller/run_integrate.sh throughput mark-te --run-id exp001 --settle-seconds 3
```

这条命令发布TE窗口，要求Baseline已结束，且剩余打流时间足够。到达总时长仍未标记TE时，打流正常结束并保留Baseline结果。不要重复运行旧编号。

## 5. 检查（独立执行）

第一阶段各节点可查看准备状态和后台日志：

```bash
cat /run/leo-te/throughput/exp001/prepare/status.json
cat /run/leo-te/throughput/exp001/benchmark/workflow.json
```

普通节点 `WORKER_LAUNCHED` 表示后台进程已启动，`WAITING_FOR_PLAN` 表示本地准备完成并在等待。控制节点第一阶段只有 `prepare/status.json`，第二阶段才生成 `benchmark/workflow.json`。后台日志位于普通节点 `prepare/worker.log`。

第二阶段结果（控制节点）：

```bash
D=/run/leo-te/throughput/exp001/benchmark
cat "$D/workflow.json"
cat "$D/queue-config.json"
cat "$D/plan.json"
cat "$D/policy-export.json"
ls -l /path.cmd/
cat "$D/baseline.json"
cat "$D/te.json"
cat "$D/comparison.json"
```

运行中可查看 `workflow.json` 判断是否已输出策略。检查 `ready_workers`、`missing_prepared_workers`、`missing_business_workers`，确认哪些普通节点已向Redis报告准备状态。结束后，`baseline.json`、`te.json` 的 `R_mbps` 为接收端总吞吐量；`comparison.json` 的 `improvement_percent` 为相对变化百分比，`valid` 为对比检查结果。Baseline为零时提升率不定义。缺少的接收业务或时间窗口按零统计，并在 `receive_coverage` 中标出；比较检查未通过时也保留可计算的统计结果。

`policy_count` 是输出文件数，不代表实际安装数量。控制节点的 `plan.json` 包含当前拓扑、队列和遥测回退记录。各节点的 `traffic.log`、`queue-config.json` 和 `workflow.json` 保留本地执行状态。完整原始证据在控制节点 `$D/collected/`。

打流达到设定结束时间后自动停止；队列采集和Redis保持运行，供下一轮复用。原 `workflow`、`solve`、`publish` 等独立命令不变。

若工程被放入其他目录，请使用实际位置的 `run_integrate.sh`。本入口仅用于已建立的联调测试网络。
