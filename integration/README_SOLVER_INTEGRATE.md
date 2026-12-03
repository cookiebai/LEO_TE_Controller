# 联调算法输入与求解

在控制节点的工程根目录执行：

```bash
python3 -m integration.lyapunov_solver_integrate
```

配置文件 `config/controller_integrate.yaml` 引用原 `controller.yaml` 的求解参数。`demands: []` 留待业务需求确认；空列表只采集并融合网络状态，返回 `WAITING_FOR_DEMANDS`。

联调求解器输出完整物理路径，不限制为16跳，也不执行SID压缩。实际SID编码及段数限制由课题一的下发器负责；课题内部的16个压缩SID限制保持不变。

每轮先读取 FRR LSDB，再从队列快照恢复独立拓扑并比对。优先使用有效 LSDB，必要时使用两端实际接口报告形成的备用拓扑。`topology_verification` 保存两路节点数、链路数、匹配数量及差异，`topology.source` 记录实际采用的来源。没有对应双方接口证据的链路不会补造。

队列数据库地址通过 `TE_QUEUE_REDIS_URL` 配置，读取 `leo:queue:<节点ID>`。链路遥测地址通过 `TE_METRICS_REDIS_URL` 配置。两者可以指向不同 Redis 或同一 Redis。正式课题三接口待确认，目前约定适配后的数据存于 `leo:link_metrics`，JSON 格式：

```json
{
  "timestamp": 1796227200,
  "links": [
    {"src":"L0101","dst":"L0102","capacity_mbps":16,"delay_ms":10,"loss_rate":0.01}
  ]
}
```

时间戳使用实际采样的 Unix 秒，`loss_rate=0.01` 表示1%。队列缺测或过期按0处理；容量、时延和丢包率缺测暂按配置中的16 Mbps、10 ms、0处理。各字段的回退记录随计划保存。

丢包惩罚优先使用同一采样窗口的 `loss_rate` 和 `loss_sample_packets`：`1500 × round(loss_rate × loss_sample_packets)` 字节。当丢包率未舍入且分母一致时，等价于原来的新增丢包数乘1500。缺少遥测分母时使用本地 qdisc 采样窗口的丢包率及包数；若希望使用仅有丢包率的遥测，可配置 `loss_penalty_ms`（默认0），设为100时，1%对应1 ms额外等效排队代价。固定权重方案会改变原有代价。实际代价来源记录在 `loss_penalty_source`。

填写实际业务需求后可使用 `--demands-file`，沿用内部 `id`、`src`、`dst`、`class`、`demand`（Kbps）字段。输出 `/run/leo-te/plan.json`，包含输入拓扑、融合指标及计算路径。缺测、读取失败及无效可选指标使用上述默认值。个别业务不可达时保留其他业务的方案；无可用拓扑时返回 `WAITING_FOR_TOPOLOGY`，无需求时返回 `WAITING_FOR_DEMANDS`，求解异常时返回 `SOLVER_ERROR`，均记录结果供后续处理。本模块只计算方案，策略交接在后续模块完成。
