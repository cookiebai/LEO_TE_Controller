# 联调算法输入与求解

在控制节点的工程根目录执行：

```bash
python3 -m integration.lyapunov_solver_integrate
```

配置文件 `config/controller_integrate.yaml` 引用原 `controller.yaml` 的求解参数。`demands: []` 留待业务需求确认；空列表只采集并融合网络状态，返回 `WAITING_FOR_DEMANDS`。

联调求解器输出完整物理路径，不限制为16跳，也不执行SID压缩。实际SID编码及段数限制由课题一的下发器负责；课题内部的16个压缩SID限制保持不变。

每轮先读取 FRR LSDB，再从队列快照恢复独立拓扑并比对。优先使用有效 LSDB，必要时使用两端实际接口报告形成的备用拓扑。`topology_verification` 保存两路节点数、链路数、匹配数量及差异，`topology.source` 记录实际采用的来源。没有对应双方接口证据的链路不会补造。

控制卫星的独立队列Redis由 `sh run_integrate.sh db start` 启动（默认6380），算法自动读取本机连接配置，也可通过 `TE_QUEUE_REDIS_URL` 覆盖，读取 `leo:queue:<节点ID>`。课题三 `dky-cs:latest` 镜像使用 Redis 6.0.16，默认端口6379、DB 0。原镜像的 `/root/dky-cs-boot.sh` 只绑定 `127.0.0.1`，跨容器读取前需要课题三提供平台内可访问的受控Redis地址。若求解器与Redis在同一容器或网络命名空间，可使用 `redis://127.0.0.1:6379/0`。实际站点数量及地址待确认。

原生格式为 Redis List，每条值为 `Unix秒,指标值`，最多5条，key TTL 3600秒。例如：

```text
data:ts0:10104:10304:delay  ->  1791683569.095551,4.027000
data:ts0:10104:10304:loss   ->  1791683569.095551,0.01
```

`10104` 映射为 `L0104`，`10304` 映射为 `L0304`。时延值已经是ms，丢包率0.01表示1%，不再做单位转换。按LSDB中的实际有向链路匹配，反向链路单独读取。`telemetry.timeslice: null` 自动跨时间片选择每个指标最新的有效样本；如确认不启动时间片，可设为 `0`，按现有拓扑直接批量读取对应键。默认最大数据年龄60秒，按实际刷新周期调整。单个Redis读取失败不影响其他站。

```bash
export TE_METRICS_REDIS_URL='redis://实际控制站地址:6379/0'
# 多控制站时，使用逗号分隔实际地址，优先于单地址配置：
export TE_METRICS_REDIS_URLS='redis://控制站1:6379/0,redis://控制站2:6379/0'
sh run_integrate.sh solve
```

旧归一化 JSON 接口仍可通过 `telemetry.format: normalized` 与 `redis_key: leo:link_metrics` 使用；`--telemetry-file` 功能不变。课题三原生数据库未发现带宽指标和丢包次数统计分母。容量缺测16 Mbps、时延缺测10 ms、丢包率缺测0、队列缺测0；缺测不是实测值。`plan.json` 的 `link_metrics` 记录原生数据时间戳、站点、时间片及回退字段。

联调使用小权重 `loss_penalty_ms: 10`：丢包率1%折算0.1 ms、10%折算1 ms等效排队代价，实际路径代价仍沿用原公式。仅当同一采样窗口的 `loss_sample_packets` 可用时，使用 `1500 × round(loss_rate × loss_sample_packets)` 字节还原旧惩罚；原生只提供丢包率时使用小权重，缺少遥测时可使用本地qdisc窗口惩罚。课题内部算法、配置与队列采集保持不变。实际代价来源记录在 `loss_penalty_source`。

填写实际业务需求后可使用 `--demands-file`，沿用内部 `id`、`src`、`dst`、`class`、`demand`（Kbps）字段。输出 `/run/leo-te/plan.json`，包含输入拓扑、融合指标及计算路径。缺测、读取失败及无效可选指标使用上述默认值。个别业务不可达时保留其他业务的方案；无可用拓扑时返回 `WAITING_FOR_TOPOLOGY`，无需求时返回 `WAITING_FOR_DEMANDS`，求解异常时返回 `SOLVER_ERROR`，均记录结果供后续处理。本模块只计算方案，策略交接在后续模块完成。
