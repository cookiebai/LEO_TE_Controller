# 课题四吞吐量与队列数据库

共用控制卫星的Redis（默认6380、DB 0），沿用现有连接地址和账号，不新增服务。课题三6379不变。

| Key | 数据 |
|---|---|
| `leo:queue:<节点ID>` | 当前队列与备用拓扑快照 |
| `leo:throughput:<run-id>:raw` | 一轮测试的发送、接收记录，Redis List |
| `leo:throughput:<run-id>:summary` | 一轮吞吐量汇总（后续统计模块使用） |

## 连接

控制节点运行（已启动时只更新本服务的访问权限，不重启）：

```bash
sh run_integrate.sh db start
sh run_integrate.sh db url
```

各节点的打流程序使用与队列采集相同的完整连接地址：

```bash
export TE_THROUGHPUT_REDIS_URL='填写db url输出的完整地址'
```

打流工具使用每轮统一且唯一的 `run-id`，默认 `rpush` 存储，不使用 `set` 覆盖全网原始记录。Baseline与TE各自采用不同的run-id，不复用旧轮次。Redis账号仅增加 `leo:throughput:*` 及原生列表读写权限。

## 在控制节点汇总原始记录

```bash
sh run_integrate.sh throughput collect --run-id baseline-001 --output-dir /run/leo-te/throughput/baseline-001
sh run_integrate.sh throughput collect --run-id te-001 --output-dir /run/leo-te/throughput/te-001
```

每次采集使用新输出目录。生成 `evidence/`（按业务及发送/接收角色分文件）和 `collect-manifest.json`。过滤不同轮次记录，相同记录去重，存在冲突的同一业务同角色记录不计入；缺失数据留待后续完整性检查。`COLLECTED` 仅表示已收集原始证据，不代表吞吐量测试有效。

本阶段只完成Redis共享与证据汇总，尚未整合打流启动、时间对齐、Baseline/TE比较及完整流程。
