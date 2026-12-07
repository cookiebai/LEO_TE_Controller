# 课题一 / 三 / 四统一联调镜像

镜像中只有一个节点容器文件系统。课题三程序来自 `dky-cs:latest` 实际文件，不包含原镜像 tar 文件。

## 目录

```text
/
├── etc/frr/                  # 课题一原FRR配置
├── usr/local/bin/start-frr-srv6.sh
├── LEO_TE_Controller/        # 课题四全部现行联调代码、读取适配器及独立Redis
│   ├── integration/telemetry_dky_integrate.py
│   ├── vendor/redis/bin/leo-queue-redis
│   └── run_integrate.sh
├── dky-cs/                   # 课题三原始控制站文件
│   ├── recv_process_packets
│   ├── dky-cs-boot.sh
│   ├── dky-cs-status.sh
│   ├── dky-cs-stop.sh
│   ├── cs.conf
│   ├── scripts/
│   ├── vendor/redis/         # 课题三原Redis工具及必要运行库
│   ├── vendor/python/        # 课题三原Python Redis 6.1.1
│   ├── README.md             # 课题三原说明
│   └── run.sh                # 新增兼容入口
├── root/                    # 仅增加指向 /dky-cs 的兼容链接
├── data/                    # 课题三原有导出路径
└── path.cmd/                # 策略交接目录
```

课题三原始 `/root` 文件保持不变。`/root/` 下的原命令由兼容链接继续使用；原 `start-cs.sh` 保留，但不替换课题一的默认FRR启动程序。独立的Redis运行库和Python依赖不会覆盖课题四的环境。

## 启停与数据库隔离

课题三Redis使用原进程名 `redis-server`、默认6379；课题四Redis使用独立进程名 `leo-queue-redis`、默认6380。课题三原脚本的 `pkill -x redis-server` 不匹配课题四进程。两个数据库的配置、凭据和数据均独立。

选择一颗卫星作控制节点。课题一完成网络配置后，课题三按实际收包口和遥测范围启动原程序：

```bash
bash /dky-cs/run.sh boot --help
bash /dky-cs/run.sh status
```

正式 `boot` 的 `--iface`、`--n-node`、`--orbits`、`--orbit-min/--orbit-max`、`--true-us` 采用课题三约定。原入口 `/root/dky-cs-boot.sh` 同样可用。课题三脚本默认不主动生成探测流量；本镜像提供的是接收和存储的控制站程序 `dky-cs`，节点侧 `dky-send.sh`、`set_cs_mac.sh` 等探测端程序不在这份来源镜像中，仍由课题三准备。

课题四在同一颗卫星内执行：

```bash
cd /LEO_TE_Controller
sh run_integrate.sh db start
sh run_integrate.sh db status
sh run_integrate.sh db url
export TE_METRICS_REDIS_URL='redis://127.0.0.1:6379/0'
```

再按 `/LEO_TE_Controller/integration/README_QUEUE_INTEGRATE.md` 批量启动采集。若课题三在另一节点运行，使用课题三提供的可达Redis地址，不假定其本地监听可以跨容器访问。两套服务均需显式启动，不会在66个节点上自动启动控制站。

课题三与课题四分别停止：

```bash
bash /dky-cs/run.sh stop
sh /LEO_TE_Controller/run_integrate.sh db stop
```

本镜像为联调中间版，课题一最新拓扑配置仍由平台批量部署；打流与吞吐量模块待整合。

## 构建（仅开发环境）

在工程根目录、已导入原基础镜像及 `dky-cs:latest` 的环境执行：

```bash
docker build -f Dockerfile.integrate-root -t frr-srv6-node:leo-integrate-queue-db-isolated-20261204 .
docker build -f Dockerfile.integrate-task3 -t frr-srv6-node:leo-unified-task134-20261204 .
```

现场只需导入最终单镜像，不需要分别导入两个基础镜像。
