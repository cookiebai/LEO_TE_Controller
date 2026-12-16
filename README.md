# LEO TE Controller

面向低轨卫星网络的 SRv6 流量工程控制器。使用实际拓扑、链路容量、时延和队列数据，调用 Lyapunov 单路径求解器，输出路径并核对原生执行器回执及内核 SID。

## 现场联调分支 `integration-20261207`

- [逐步操作与本机 66 星模拟](README_MANUAL_INTEGRATE.md)涵盖卫星控制、地面站动态读取 LSDB、队列采集、持续打流、求解、策略下发和复测。
- [数据库对接](README_DATABASE_INTEGRATE.md)说明课题三时延和丢包率、课题四队列及吞吐量记录的来源。[两阶段批量执行](README_BENCHMARK_INTEGRATE.md)适用于平台依次启动节点的场景。
- [本机启动脚本](联调/start_lab66.py)默认读取同目录的 `课题一/configure_node66.py`。使用镜像内置建网功能时运行 `python3 联调/start_lab66.py --network-setup task4 --plan` 预览。离线镜像和课题一原始脚本单独交付。打包时将[业务配置](联调/demands.json)放到镜像的 `/demands.json`。
- 策略默认通过 TCP 发给课题一。使用 `--policy-owner task4` 时由源卫星安装。运行 `manual publish` 后无需执行旧的宿主机策略回放脚本。

课题内部 IPv6 与 IS-IS 实验见 [控制器 main 分支](https://github.com/cookiebai/LEO_TE_Controller/tree/main) 和 [OpenSN main 分支](https://github.com/cookiebai/workspace/tree/main)。以下保留原工程的历史实验说明。

## 1200节点专用流程

[1200节点手动演示与完整复现（40×30、60×20）](README_1200_MANUAL.md)：现场演示执行 `./lab1200.sh demo`，逐步启动已有容器、原127.0.0.1:8080概览显示实际运行数量，软限额暂停并保留现场；硬保护仍回收。正式路由与吞吐量复现另用preflight/prepare/benchmark。40×30正式流程已于2026-11-26在64GB环境完成1200全流程验收；60×20配置和流程入口已通过测试，尚未重新完成实机吞吐量验收。

## 完整手动流程（先读）

[从拓扑建立到算法、策略和吞吐量对比](README_WORKFLOW.md)：统一梳理内部 OpenSN 与后续原生联调，区分 `run` 与 `benchmark`。不用手工临时目录变量或宿主机目录挂载命令。无挂载联调的管理接口尚需对接，不能把旧镜像说明当成已经完成的新部署方案。

## 选择运行入口

| 使用场景 | 说明与入口 |
| --- | --- |
| 现场已有课题方网络，运行控制器 | [现场运行指南](README_FIELD_20261029.md)，镜像 `leo-te-controller:field-20261029` |
| 一个镜像同时提供控制器和 FRR 节点运行模式 | [2026-10-30 单镜像整合](docs/releases/20261030/single-image.md)，镜像 `leo-te-controller:merged-frr-20261030` |
| 用现有网络中的 2～3 个节点做局部验收 | [小规模验收工具](mini_acceptance/README.md) |
| 按交付的 66 节点 cfg 部署完整网络 | [完整部署指南](README_FULL_DEPLOY_20261027.md) |
| 在 OpenSN 上复现实验 | [实验说明](README_TE_EXPERIMENT.md)、[完整运行手册](README_FULL_RUN_GUIDE.md)、[12×10 手册](12x10手动运行指南.md)、[25×20 手册](25x20手动运行指南.md) |

现场控制器读取已存在的节点；启动控制器不会自动建立拓扑。OpenSN 的实验环境见独立仓库 [cookiebai/workspace](https://github.com/cookiebai/workspace/tree/main)。

## 近期更新

- 2026-10-21：LSDB 解析、实测 qdisc 指标、原生 `path.cmd` 下发与回执检查，支持 Redis Unix socket。
- 2026-10-27：原生队列采集、交付 cfg 部署、Baseline/TE 接收端吞吐量对比。
- 2026-10-29：现场节点识别、队列准备、内核 SID 核对、独立小规模验收工具与 C/Go 探针。
- 2026-10-30：控制器与 FRR 单镜像整合、冲突原件保留、文件与启动验证。
- 2026-11-02：整理源码和文档入口，收录镜像整合构建源码，修复本地运行时的配置与示例路径。

历史接口细节见 [早期集成说明](README_INTEGRATION.md)、[原生队列说明](README_QUEUE_INTEGRATION_20261027.md) 和 [合作方 qdisc 约定](docs/README_QDISC_FOR_PARTNERS.md)。镜像整合的历史验证报告见 [发布目录](docs/releases/20261030/)。报告中的通过结果对应当时归档；当前源码的测试不代表已重新完成现场吞吐量验收。

## 从源码检查

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest mini_acceptance.test_mini -v
.venv/bin/python -m integration.controller --help
```

构建基础镜像：

```bash
docker build -t leo-te-controller:integration-20261021 .
```

现场镜像构建使用 `deployment/build-field.sh`，需要 GCC、Go、Docker 和基础镜像；首次构建会下载并校验 Docker CLI。单镜像整合的重建步骤见 [构建说明](deployment/merged/README.md)。

## 目录

| 目录 | 内容 |
| --- | --- |
| `integration/` | 现场控制器、拓扑与队列适配、部署与吞吐量工具 |
| `python_te_solver/`、`cpp_te_engine/` | Python 算法与 C++ 引擎 |
| `mini_acceptance/` | 现有小规模子网验收 |
| `deployment/` | 镜像、Compose 与整合构建支持 |
| `tests/` | 控制器与实验回归测试 |
| `docs/` | 接口说明和发布验证记录 |

运行输出、构建上下文、镜像归档与 Python 缓存由 `.gitignore` 排除。`build/` 编译产物和 `results/console_manual_*.log` 终端日志已停止跟踪；本地镜像与实验原始记录保留。
