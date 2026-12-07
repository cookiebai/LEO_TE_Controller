# 课题内部 IPv6 + IS-IS Level-2（2026-12-08）

本版本仅使用 IPv6 业务流量，不提供 IPv4 业务模式，也不保留 OSPF/OSPFv3 运行入口或自动回退。OpenSN 管理 API、宿主机 SSH/VS Code、Docker 管理网络和 Redis 连接保持原样；联调目录不变。

| 环节 | 本版本实现 |
|---|---|
| 星间、星地接口 | `fd10::/16` 中独立的 /64，两个端点为 ::1、::2，拓扑键为 `IPV6` |
| 基础路由 | IS-IS Level-2 单域（FRR isisd），分批激活、IPv6 FIB 暂存和释放、逐节点前缀及邻接核验 |
| 业务目的地址 | 从接收卫星的 IPv6 业务接口选择，旧缓存必须属于当前接收节点 |
| 内部正式打流 | 原生 UDP/TCP IPv6-only socket；iperf3 使用 `-6`，接收端绑定实际业务地址 |
| TE 策略 | IPv6 业务目的 /128 路由，外层 IPv6 + SRH，内层 IPv6 |
| 16源业务 | 接入网 `fd30::/16`、地面业务目的 `fd31::/16`，IPv6 UDP、IPv6 策略路由 |
| SID | `fd00::/16` 节点身份、`fd01::/16` transit SID，不向基础路由重分发 |

## 手动运行

在本版本所在目录构建三种新镜像（不覆盖原标签）：

```bash
cd ../OpenSN-Library
./container-base/build-ipv6-images.sh
cd ../LEO_TE_Controller
```

| 用途 | 镜像 |
|---|---|
| 普通规模卫星（自动建立邻接） | `realssd/satellite-router:isis-ipv6-20261207` |
| 1200专用卫星（分批激活） | `realssd/satellite-router:isis-ipv6-staged-20261207` |
| 地面站 | `realssd/ground-station:isis-ipv6-20261207` |

它们基于此前使用的本地镜像构建，新服务器需先拥有相应基础镜像。普通和专用卫星镜像不能混用。

所有卫星处于同一个 Level-2 域，NET 由实例 ID 唯一生成；星间接口使用 IPv6 IS-IS 点对点邻接，不启用 IPv4 地址族。固定链路度量为 FRR 默认的 10，SPF 最小间隔 2 秒，供 Baseline 算路。TE 算法仍根据原业务代价独立算路，使用 IPv6-over-SRv6 执行策略。不依赖 IS-IS 的 SRv6 扩展发布策略。

1200入口先完成接口和 NET 配置，等待1200份就绪回执；在全部卫星设置 IPv6 IS-IS FIB 门禁后才分波激活邻接。所有预期 Level-2 邻接 Up 后，分批释放门禁，全节点验证业务前缀。SSH、CPU、内存、磁盘保护保持原样。

普通规模按 [README_WORKFLOW.md](README_WORKFLOW.md) 执行；1200 节点按 [README_1200_MANUAL.md](README_1200_MANUAL.md) 执行。例如：

```bash
./lab1200.sh preflight --scale 60x20
./lab1200.sh prepare --scale 60x20
./lab1200.sh benchmark
./lab1200.sh clean
```

必须先确认无其他项目容器占用，且预检通过。不要在旧协议或旧地址族的拓扑上直接进行新测量。

预检新增 IPv6 邻居表启动检查。当前服务器的 IPv6 阈值为 1024，本版本启动预设为 9600；需要管理员在维护窗口审核后调整，再运行预检。本次没有执行宿主机 sysctl 修改。

```bash
sysctl net.ipv6.neigh.default.gc_thresh3
```

## 验证与适用范围

四容器验证脚本（3颗卫星及1个地面站，独立网络，无端口对外发布，不使用正式 Redis）：

```bash
../.venv/bin/python tests/smoke_ipv6_dataplane.py
../.venv/bin/python tests/smoke_ipv6_dataplane.py --ordinary
```

日常回归：

```bash
../.venv/bin/python -m unittest discover -s tests
```

普通与专用镜像均已独立四容器实机验证，专用流程再次复验：

- 专用镜像：禁止提前建立邻接、分批激活 Level-2、IPv6 FIB 门禁、解除过滤并验证全路径。
- 普通镜像：自动收敛，三角拓扑 Baseline 走 A-C，策略下发后真实抓包确认 A-B-C 路径及内层 IPv6；模拟16源的接入前缀和地面 /128 前缀均成功重分发并连通。
- 两种镜像均通过星地多跳、原生 UDP/TCP、iperf3 UDP/TCP 和 SRv6 抓包验证。最后一轮专用测试进一步逐节点核对全部小拓扑前缀，并确认 isisd 运行、IPv4 IS-IS 路由为空且旧路由进程未启动。

Python 回归测试通过 209 项；Go 卫星和地面节点代理测试通过。原始记录保存在工作区上级 runtime/isis-validation-20261207/，包括各轮成功日志、初次普通镜像 VTY 未就绪记录、回归和预检。

真实小拓扑验证不代表 1200 节点吞吐量验收。需要使用新镜像重新运行完整的 Baseline/TE 三周期对比，才能判断原 15% 提升目标是否达到。IPv6 包头较长、SRH 深度、MTU、邻居表和 IS-IS 收敛开销都可能改变结果，算法成本权重与求解规则保持不变。

旧实验记录和历史文档中的地址及结果不改写。它们不能用作本版本的新测试结果。
