# 课题内部 IPv6 业务面（2026-12-07）

本版本仅使用 IPv6 业务流量，不提供 IPv4 业务模式或自动回退。OpenSN 管理 API、宿主机 SSH/VS Code、Docker 管理网络和 Redis 连接保持原样；联调目录不变。

| 环节 | 本版本实现 |
|---|---|
| 星间、星地接口 | `fd10::/16` 中独立的 /64，两个端点为 ::1、::2，拓扑键为 `IPV6` |
| 基础路由 | OSPFv3（FRR ospf6d），分批激活、IPv6 FIB 暂存和释放、逐节点前缀及邻接核验 |
| 业务目的地址 | 从接收卫星的 IPv6 业务接口选择，旧缓存必须属于当前接收节点 |
| 内部正式打流 | 原生 UDP/TCP IPv6-only socket；iperf3 使用 `-6`，接收端绑定实际业务地址 |
| TE 策略 | IPv6 业务目的 /128 路由，外层 IPv6 + SRH，内层 IPv6 |
| 16源业务 | 接入网 `fd30::/16`、地面业务目的 `fd31::/16`，IPv6 UDP、IPv6 策略路由 |
| SID | `fd00::/16` 节点身份、`fd01::/16` transit SID，不向基础路由重分发 |

## 手动运行

在本版本所在目录编译两种新镜像（不覆盖原标签）：

```bash
cd ../OpenSN-Library
./container-base/build-ipv6-images.sh
cd ../LEO_TE_Controller
```

镜像标签为 `realssd/satellite-router:ipv6-20261207` 和 `realssd/ground-station:ipv6-20261207`。它们基于此前已使用的本地镜像构建，新的服务器需要先拥有相应基础镜像。

普通规模按 [README_WORKFLOW.md](README_WORKFLOW.md) 执行；1200 节点按 [README_1200_MANUAL.md](README_1200_MANUAL.md) 执行。例如：

```bash
./lab1200.sh preflight --scale 60x20
./lab1200.sh prepare --scale 60x20
./lab1200.sh benchmark
./lab1200.sh clean
```

必须先确认无其他项目容器占用，且预检通过。不要在旧 IPv4 拓扑上直接进行新测量。

预检新增 IPv6 邻居表启动检查。当前服务器的 IPv6 阈值为 1024，本版本启动预设为 9600；需要管理员在维护窗口审核后调整，再运行预检。本次没有执行宿主机 sysctl 修改。

```bash
sysctl net.ipv6.neigh.default.gc_thresh3
```

## 验证与适用范围

四容器验证脚本（3颗卫星及1个地面站，独立网络，无端口对外发布，不使用正式 Redis）：

```bash
../.venv/bin/python tests/smoke_ipv6_dataplane.py
```

日常回归：

```bash
../.venv/bin/python -m unittest discover -s tests
```

本机两次独立重建小拓扑已通过 OSPFv3 邻接、FIB 暂存与释放、卫星到地面站连通和原生 UDP/TCP。第二次进一步抓到外层 IPv6、Routing Header 43、SRH type 4 及内层 IPv6；iperf3 UDP/TCP 也完成传输。回归测试通过 206 项，两种 Go 节点代理测试通过。

真实小拓扑验证不代表 1200 节点吞吐量验收。需要使用新镜像重新运行完整的 Baseline/TE 三周期对比，才能判断原 15% 提升目标是否达到。IPv6 包头较长、SRH 深度、MTU、邻居表和 OSPFv3 收敛开销都可能改变结果，算法成本权重与求解规则保持不变。

旧实验记录和历史文档中的地址及结果不改写。它们不能用作本版本的新测试结果。
