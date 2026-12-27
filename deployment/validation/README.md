# 66-Star & Level-2 Validation Harness (`deployment/validation`)

本目录包含与本仓库强绑定的便携式验证脚本，**无任何个人绝对路径依赖**，可直接在仓库根目录一键复现：

1. **79 容器混合模式实测（方案一 + 方案二）**：
   ```bash
   # 运行方案一（150 s 在线 --fq-rate 切换）与方案二（两段独立建连打流）
   ./deployment/validation/run-experiments.sh both /tmp/v3-validation-out

   # 仅运行方案一或方案二
   ./deployment/validation/run-experiments.sh plan1 /tmp/v3-plan1
   ./deployment/validation/run-experiments.sh plan2 /tmp/v3-plan2
   ```
   - 卫星侧接口约定：`eth0` = 馈地链路（`GROUND_CTRL`），`eth1`–`eth4` = 4 邻居星 ISL，`eth5` = 独立业务源接入口（`SRC_*`）。
   - `manual prepare` 验证约定：66 颗卫星与 12 个业务源均执行完全相同的 `cd /LEO_TE_Controller && sh run_integrate.sh manual prepare --controller fc00:100:63::2`；业务源不传 `--node`，脚本会先核验其能通过唯一 `Up` IS-IS 卫星邻居自动推导 `SRC_Lxxxx`，再核验 78/78 准备回报名称一致。
   - 控制面策略下发约定：`--policy-owner task1` 配套 `--policy-transport udp`（对接卫星侧 `/route_monitor.sh` UDP 6504）；`--policy-owner task4` 沿用默认 `--policy-transport tcp`。

2. **独立业务源 IS-IS Level-2 接入验证（`scale1200` 模式）**：
   ```bash
   ./deployment/validation/verify-isis-level2.sh
   ```
   - 拉起 2 个临时容器（模拟 Level-2 卫星 `eth5` <-> `leo-traffic-source` `eth0`），验证 `TRAFFIC_ISIS_MODE=scale1200` 下 Level-2 邻接 `Up`、`set-overload-bit` 生效、路由学习与双向 `ping6` 连通，结束后自动清理。
