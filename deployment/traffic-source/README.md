# Standalone Traffic-Source Image Build (`deployment/traffic-source`)

本目录用于直接从当前 Git 仓库构建 **独立业务源容器镜像（IS-ISv6 末梢叶子 + 逐流 TCP/UDP 打流器）**，业务源容器通过自身 `eth0` 直连对应卫星的 **`eth5`** 接口。

支持两种构建模式，均读取同一份 Git 仓库源码（零代码重复）：
1. **干净多阶段构建（默认，`Dockerfile`）**：从基础 FRR 路由镜像（自动检测 `frr-srv6-node:latest` 或 `realssd/satellite-router:scale-controlfix-20261121`）+ `integration:latest` 中的轻量纯 Python 依赖（`redis`、`PyYAML`、`networkx`）直接构建，**完全不依赖历史 `leo-traffic-source` 镜像**。
2. **增量覆盖构建（`Dockerfile.incremental`）**：基于已有 `leo-traffic-source` 镜像（默认 `leo-traffic-source:isis-v6-20261218`）快速覆盖当前 Git 仓库的最新业务代码与启动脚本。

## 1. 一键构建命令

请在 Git 仓库根目录执行：

```bash
# 1) 仅做构建前静态检查与环境核验
./deployment/traffic-source/build.sh --check-only

# 2) 默认干净构建（推荐，输出 leo-traffic-source:isis-v6-v3-git-20261226）
./deployment/traffic-source/build.sh

# 3) 增量覆盖构建（基于已有 12/18 业务源镜像快速重建）
./deployment/traffic-source/build.sh --incremental \
  --tag leo-traffic-source:isis-v6-v3-git-20261226-inc

# 4) 显式指定干净构建的基础 FRR 镜像
./deployment/traffic-source/build.sh \
  --mode clean \
  --base-image frr-srv6-node:latest \
  --pydeps-image integration:latest \
  --tag leo-traffic-source:isis-v6-v3-git-20261226
```

## 2. 运行与接口说明

- **容器侧接口**：`eth0`（接入链路 `fc00:100:<hex>::2/64`）与 `lo`（打流源地址 `tx_ip = fc00:200:<hex>::1/128`）。
- **卫星侧对端接口**：统一接入对应卫星的 **`eth5`**（`fc00:100:<hex>::1/64`）。
- **IS-IS 隔离**：`traffic_source_init.py` 自动启用 `set-overload-bit`，仅宣告自身网段与学习路由，不参与任何星间过境转发。
- **关键环境变量**：
  - `NODE_NAME` / `TRAFFIC_NODE_NAME`：初始化 IS-IS 叶子身份时的业务源节点名（如 `SRC_L0306`）；`manual prepare` 阶段不再需要显式传 `--node`，会优先根据 `show isis neighbor` 中的唯一 `Up` 卫星邻居自动推导 `SRC_<卫星名>`，并以 `/run/traffic-source/status.json` 与上述环境变量作为兜底
  - `TRAFFIC_ISIS_MODE`：`auto`（默认自动识别 `integrate66` / `scale1200`）
  - `TRAFFIC_DETECT_TIMEOUT`：接口地址探测超时秒数（默认 `30`）
- **统一准备命令**：业务源镜像内置 `/LEO_TE_Controller/run_integrate.sh`，可与 66 颗卫星执行完全相同的命令：
  ```bash
  cd /LEO_TE_Controller
  sh run_integrate.sh manual prepare --controller <地面站IP>
  ```
- **节点运维极简命令**：双镜像均内置 `/clear_srv6.sh` 与 `/monitor_6504.sh`（0755），仅作为 `run_integrate.sh clear-srv6` / `run_integrate.sh monitor` 的零重复入口；在业务源容器误执行 `clear-srv6` 或无 6504 监听时同样安全幂等返回。

## 3. 一致性验证

```bash
./deployment/verify-images.sh \
  --integration-image integration:ground-ext-v3-git-20261226 \
  --traffic-image leo-traffic-source:isis-v6-v3-git-20261226
```
