# Integration Image Build (`deployment/integration`)

本目录用于直接从当前 Git 仓库构建支持 **独立业务源 + 地面站控制（`GROUND_CTRL`）+ 逐流 TCP/UDP 混合业务（`--fq-rate` + `-M 1200`）** 的整合镜像。

## 1. 卫星网口约定

| 卫星侧网口 | 用途 | IS-IS / TE 角色 |
|---|---|---|
| `eth0` | 馈地链路（连接地面站 `GROUND_CTRL`） | 不计入星间 ISL 队列采样与算路 |
| `eth1`–`eth4` | 4 个邻居卫星星间链路（ISL） | 参与星间 IS-IS、队列采样、Lyapunov 算路与 SRv6 转发 |
| `eth5` | 接入独立业务源节点（`SRC_*`） | 仅作业务源接入，不计入星间 ISL 队列采样与算路 |

## 2. 前置依赖

- 本地已存在基础镜像 `integration:latest`（或通过 `--base-image` 指定其他兼容的 Ubuntu 22.04 + FRR + Python 3.10 整合镜像）。
- 宿主机已安装 `docker` 与 `python3`。

## 3. 一键构建命令

请在 Git 仓库根目录执行：

```bash
# 1) 仅做构建前静态检查与环境核验（不触发 docker build）
./deployment/integration/build.sh --check-only

# 2) 默认一键构建（输出 integration:ground-ext-v3-git-20261226）
./deployment/integration/build.sh

# 3) 自定义镜像标签或基础镜像
./deployment/integration/build.sh \
  --tag integration:my-custom-tag \
  --base-image integration:latest
```

> 安全保护：`build.sh` 默认拒绝覆盖 `integration:latest` 及历史封口标签，避免误操作破坏基线镜像。

## 4. 镜像包含内容

- `/LEO_TE_Controller/integration/`、`/LEO_TE_Controller/throughput/`、`/LEO_TE_Controller/python_te_solver/`、`/LEO_TE_Controller/config/`（均直接取自当前 Git 仓库）
- `/route_monitor.sh`（支持 `GROUND_CTRL` + `GROUND_SENDER_PREFIX=fc00:100::/32` 白名单放行，同时保留原有卫星 sender 严格校验；本地 End 路由使用 `replace`，重复启动安全）
- `/clear_srv6.sh`：仅精确清理主路由表与 table 6004 中的 `encap seg6` 策略路由，普通 IS-IS/直连/loopback 与 `seg6local` 本地 End 路由不受影响，输出 JSON 且幂等
- `/monitor_6504.sh`：`status|stop|start` 管理 UDP 6504 `route_monitor.sh`，通过 `/proc/<pid>/cmdline` 精确匹配，不使用易误杀的 `pkill -f`
- `/demands_ext12.json` 与 `/demands_ext12_v3_tcp.json`（24 条流、95 Mbps、11 TCP / 13 UDP 示例业务）；`/demands_v3.json` 是后者的同内容简短路径，便于现场手工输入

## 5. 双镜像一致性验证

构建完整合镜像与业务源镜像后，可一键核验两个镜像与 Git 源码的一致性：

```bash
./deployment/verify-images.sh \
  --integration-image integration:ground-ext-v3-git-20261226 \
  --traffic-image leo-traffic-source:isis-v6-v3-git-20261226
```
