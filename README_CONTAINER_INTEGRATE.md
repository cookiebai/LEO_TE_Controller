# 联调镜像目录及路径清单

当前为代码中间版，继承 `frr-srv6-node:leo-python-20261202` 的运行环境及启动命令。工程默认安装在 `/LEO_TE_Controller`，也可整体放在任意多层目录下，保持内部目录结构即可。

## 1. 镜像内目录

```text
/
├── LEO_TE_Controller/
│   ├── config/
│   │   ├── controller.yaml
│   │   └── controller_integrate.yaml
│   ├── integration/
│   │   ├── __init__.py
│   │   ├── lsdb_integrate.py
│   │   ├── queue_agent_integrate.py
│   │   ├── queue_db_integrate.py
│   │   ├── topo_sniffer_integrate.py
│   │   ├── telemetry_dky_integrate.py
│   │   ├── lyapunov_solver_integrate.py
│   │   ├── sr_policy_sender_integrate.py
│   │   └── workflow_integrate.py
│   ├── python_te_solver/
│   │   ├── lyapunov_solver.py
│   │   └── sid_compression.py
│   ├── vendor/redis/          # 独立队列Redis及运行库
│   ├── requirements.txt
│   ├── run_integrate.sh
│   └── README_CONTAINER_INTEGRATE.md
├── path.cmd/
├── run/leo-te/
└── etc/frr/
```

包含当前外部联调所需的8个业务模块、2个算法模块、1个包初始化文件、2份YAML配置及独立Redis服务。原OpenSN宿主机专用脚本、历史工程、实验数据不进入节点镜像。课题三原生Redis读取接口已适配，现场地址和打流吞吐量模块待确认。批量运行入口见 [一键流程](README_WORKFLOW_INTEGRATE.md)。

## 2. 路径清单

| 路径 | 用途 | 来源 |
|---|---|---|
| `/LEO_TE_Controller/config/controller.yaml` | 核心算法参数 | 镜像内置 |
| `/LEO_TE_Controller/config/controller_integrate.yaml` | 外部联调参数、Redis配置和业务需求 | 镜像内置 |
| `/etc/frr/frr.conf` | 节点业务接口配置 | 课题一配置 |
| `/cfg.sh` | 可选节点身份文件 | 课题一提供；不存在时读取本地loopback |
| `/run/leo-te/queue-config.json` | 队列配置结果 | configure生成 |
| `/run/leo-te/queue.json` | 队列、独立拓扑快照 | sample或monitor生成 |
| `/run/leo-te/queue-db/` | 独立Redis连接、配置及日志 | 控制卫星 `db start` 生成 |
| `/run/leo-te/plan.json` | 网络指标及算法结果 | solver生成 |
| `/run/leo-te/policy-state.json` | 历史策略状态 | sender生成 |
| `/run/leo-te/policy-export.json` | 策略文件输出结果 | sender生成 |
| `/path.cmd/<biz_id>.json` | 完整物理路径 | sender生成，课题一读取 |

程序按自身文件位置查找默认配置，不依赖当前工作目录或宿主机 `/home/lenovo`。已有的 `--config`、`--demands-file`、`--output` 等选项仍可覆盖默认位置；现场指定文件时使用绝对路径。`topo_sniffer_integrate.py` 是被队列采集和求解模块调用的库，不要求单独启动。

## 3. 容器内命令

可在任何工作目录执行：

```bash
python3 /LEO_TE_Controller/integration/lsdb_integrate.py
python3 /LEO_TE_Controller/integration/queue_db_integrate.py start
python3 /LEO_TE_Controller/integration/queue_agent_integrate.py configure
python3 /LEO_TE_Controller/integration/queue_agent_integrate.py sample
python3 /LEO_TE_Controller/integration/lyapunov_solver_integrate.py
python3 /LEO_TE_Controller/integration/sr_policy_sender_integrate.py
```

也支持 `python3 -m integration.模块名`。镜像默认设置 `PYTHONPATH=/LEO_TE_Controller`，不改变FRR默认启动目录。

## 4. 工程迁移到多层目录

`docker load` 不会改变镜像内部路径。如果现场将整个工程复制到其他目录，例如 `/platform/work/nodes/LEO_TE_Controller`，使用工程内的启动器执行单个模块：

```bash
cd /platform/work/nodes/LEO_TE_Controller
sh run_integrate.sh root
sh run_integrate.sh lsdb
sh run_integrate.sh db start
sh run_integrate.sh queue configure
sh run_integrate.sh queue sample
sh run_integrate.sh solve
sh run_integrate.sh publish
```

启动器根据自身实际路径定位代码和默认配置，也可在其他工作目录通过其绝对路径调用。直接运行迁移后的 Python 文件同样有效。无需修改源码或依赖原 `/LEO_TE_Controller` 目录。启动器只执行指定模块，不自动串联流程。

`/etc/frr/frr.conf`、`/cfg.sh` 和 `/path.cmd` 是实际节点容器内的接口，`/run/leo-te` 是运行期输出目录，不随工程移动。若课题五改变策略目录，可通过 `publish --output-dir` 指定，并保持课题一读取同一路径。

实际运行前需要课题一完成节点配置和收敛。在选定控制卫星启动独立队列Redis（6380），其他节点使用 `db url` 输出的地址上报；课题三遥测Redis是另一个服务，仍需填写现场可达地址。业务需求按实际配置填写。`/path.cmd` 是本节点的目录，跨节点访问仍需双方约定。`/run/leo-te` 存放运行期数据，不作为镜像中的历史结果。
