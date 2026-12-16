# 课题四联调操作手册 · 2026-12-14

交付文件 `integration.gz`，导入为单个镜像 `integration:latest`。镜像内置 `/demands.json`，共 24 条业务，配置总需求 95 Mbps。容器内手册在 `/LEO_TE_Controller/README_MANUAL_INTEGRATE.md`。

## 从哪一步开始

| 当前环境 | 第一步 | 策略由谁安装 |
|---|---|---|
| 现场已有互通的卫星 | 直接到第 1 步 | 课题一已启动接收程序时使用默认 `task1` |
| 卫星容器已接线，缺少 IPv6 或 FRR 配置 | 各卫星执行第 0 步 | 无课题一接收程序时选 `task4` |
| 本机从零搭建 66 星 | 直接到文末「本机完整模拟」 | 建议用 `task4` 跑通第一轮 |
| 上一轮已执行完 `measure` | 看「快速复测」 | 沿用原安装方或在新一轮初始化时改选 |

只在需要导入交付包的 Docker 宿主机执行以下命令。在文件所在目录操作。

```bash
docker load -i integration.gz
docker image inspect integration:latest --format '{{.Id}}'
```

导入只更新镜像标签。已有容器仍使用创建时的镜像，重启也不会切换版本。检查已有容器可执行 `docker inspect L0305 --format '{{.Image}}'` 并比较两个 ID。由平台安排用新镜像建节点，已有现场网络不要重复建网。

下文第 0 至 8 步都在容器内操作。卫星控制和地面站控制二选一。建网方式与策略安装方可以独立选择。

## 0. 已接线节点的 IPv6 和 FRR 配置

仅在已有业务网口且需要课题四配置时，在每颗卫星执行一次。会配置本地 IPv6、写入 FRR 配置并在需要时启动或重启 FRR。已收敛时跳过，地面站不执行。

```bash
cd /LEO_TE_Controller
sh run_integrate.sh network prepare
```

自动识别节点身份、读取 `/cfg.sh` 中的链路信息（无链路表时按实际存在的eth口及6×11布局），配置节点loopback、业务口IPv6地址、SRv6接收及FRR IS-IS。已有正确配置的节点不重复重启FRR。缺少网口时跳过并报告，不虚构链路。

实际为60×20布局且没有链路表时，在同一条批量命令后加 `--rings 60 --cols 20`。有有效链路表时按该表配置，不强制节点数量。

各节点执行完成后，在任意节点检查全网收敛：

```bash
sh /LEO_TE_Controller/run_integrate.sh network status
```

`node_count` 和 `directed_link_count` 来自实际FRR LSDB。本机 6×11 布局预期为 66 个节点、242 条有向链路，且 `connected` 为真。现场按实际规模核对。出现 `WAITING_FOR_ISIS` 时先等收敛，再检查 `vtysh -c "show isis neighbor"`。容器创建和 veth 接线由平台或本机宿主机脚本完成。

## 1. 控制节点：初始化

### 卫星作为控制节点

在选定的卫星容器内执行，例如 L0305。

```bash
cd /LEO_TE_Controller
sh run_integrate.sh manual init --controller L0305
```

上面是默认 `--policy-owner task1`，要求课题一接收程序已在各业务源卫星运行。课题四计算策略并发送到源节点，课题一在源节点接收并安装。需要课题四接管时，先让源节点的课题一接收程序释放 6504 端口，再用以下命令初始化本轮。

```bash
sh run_integrate.sh manual init --controller L0305 --policy-owner task4
```

两条初始化命令只选一条。初始化自动启动 Redis（6380）并生成本轮编号。每轮选定一次安装方，统一结果写到 `/run/leo-te/result/`。

### 地面站作为控制节点

地面站需要与卫星双向 IPv6 可达。只填地面站地址无法指定动态馈电发现方式。先在所有可能接入地面站的卫星上启动课题四的 LSDB 服务。以下命令保持运行，由平台后台托管或在独立终端执行。示例的 `fd00:100::1` 换成地面站容器的实际 IPv6 地址。

```bash
sh /LEO_TE_Controller/run_integrate.sh feeder-lsdb serve --controller fd00:100::1
```

在地面站容器内初始化。把 `fd00:200::1` 换成经当前馈电卫星可路由的固定探测地址。程序查询该地址的下一跳来发现接入卫星。

```bash
cd /LEO_TE_Controller
sh run_integrate.sh manual init --ground --controller fd00:100::1 --feeder-probe fd00:200::1
```

馈电侧通过文件提供当前接入卫星时，初始化改用：

```bash
sh run_integrate.sh manual init --ground --controller fd00:100::1 --feeder-peer-file /run/leo-te/feeder-peer
```

该文件由现场接入管理程序随切换更新，内容为一行卫星 IPv6 地址。链路本地地址示例为 `fe80::2%eth1`，也可用 `--feeder-interface eth1` 指定接口。控制器在 `topology` 和 `solve` 时重新发现接入卫星，读取失败或切换时重试，随后可使用卫星队列上报中的邻接信息作为备用拓扑。

端口方向为地面站到接入卫星 TCP `6505` 读取 LSDB，卫星到地面站 TCP `6380` 上报及取时，地面站到业务源卫星 TCP `6504` 下发策略。使用 UDP 下发时相应放通 UDP 6504。地面站控制、课题四接管时，初始化改用以下命令，路由仍安装在源卫星。

```bash
sh run_integrate.sh manual init --ground --controller fd00:100::1 --feeder-probe fd00:200::1 --policy-owner task4
```

## 2. 所有节点：批量准备

卫星控制模式在所有参与节点执行，包括控制卫星。把 L0305 换成实际选定的节点。

```bash
cd /LEO_TE_Controller
sh run_integrate.sh manual prepare --controller L0305
```

地面站模式在参与实验的卫星容器批量执行：

```bash
sh /LEO_TE_Controller/run_integrate.sh manual prepare --controller fd00:100::1
```

配置队列、启动采集并清理课题四上一轮安装的策略。普通节点后台等待打流任务，默认等待2小时。`task4` 模式额外配置 SRv6 接收，并在本轮打流启动后开启策略监听。

## 3. 控制节点：获取拓扑及业务

后面所有命令均在控制节点执行。正式实验直接读取镜像内置业务文件：

```bash
sh run_integrate.sh manual topology --demands-file /demands.json
```

检查输出的 `nodes`、`links`、`demands` 和 `skipped`。业务全部跳过时先核对拓扑和端点。无需从宿主机复制文件。仅测试单条自动业务时，可改为 `sh run_integrate.sh manual topology`。

正式重复实验前，准备阶段自动清理本程序安装的旧策略；其他程序遗留的策略需要先恢复到约定的Baseline状态。

### 课题三数据库连接

课题三的遥测服务需由课题三启动。如果其Redis和控制器在同一个节点，默认读取 `redis://127.0.0.1:6379/0`，上述正式业务命令无需修改。

如果Redis在其他节点，例如 L0101，将第3步替换为以下命令：

```bash
sh run_integrate.sh manual topology --demands-file /demands.json --metrics-url 'redis://[fc00:1:1::1]:6379/0'
```

地址按课题三实际部署填写；课题三需允许该地址跨容器访问。程序保存连接地址，执行 `manual solve` 时自动读取最新数据，无需重复配置。每轮重新初始化后，如仍为远端数据库，需要再次指定该地址。

| 端口 | 用途 |
|---|---|
| 6379 | 课题三链路时延、丢包率 |
| 6380 | 课题四队列、备用拓扑、吞吐量 |

课题三无法访问或指标缺测时继续使用默认参数求解。实际采用的数据查看本轮 `/run/leo-te/result/plan.json` 中的 `metric_sources`、`metric_timestamps`、`fallbacks` 和 `loss_penalty_source`。容器内详见 `/LEO_TE_Controller/README_DATABASE_INTEGRATE.md`。

## 4. 控制节点：启动打流

```bash
sh run_integrate.sh manual traffic --total-duration 300
```

统一时钟，30秒后开始实际打流。此处持续300秒，含10秒预热、20秒Baseline、策略计算及安装、20秒TE和过渡时间。打流仅发生在业务对应的源、目的节点。

程序默认总时长180秒，可按现场需要调整。应确保调优及TE窗口在打流结束前完成。

默认iperf3 TCP/UDP混合打流；在 traffic 命令后添加：

| 工具 | 混合 | 纯TCP | 纯UDP |
|---|---|---|---|
| iperf3 | 默认 | `-t` | `-u` |
| Python | `-native` | `-native -t` | `-native -u` |

单条测试业务的混合模式实际为UDP。可选时间参数：`--warmup 10`、`--baseline-seconds 20`、`--te-seconds 20`、`--lead-seconds 30`；一般不需要填写。总时长应给求解及策略切换留出足够时间。

## 5. 控制节点：执行算法

```bash
sh run_integrate.sh manual solve
```

如果Baseline窗口尚未结束，等待窗口结束后再读取实时数据、计算策略。流量不中断，无需手动计算等待时间。

## 6. 控制节点：发送策略并查看回执

```bash
sh run_integrate.sh manual publish
```

本步先将本轮方案导出到控制节点的 `/path.cmd/`，再读取本轮 JSON 文件，向每个源节点的 IPv6 端口 6504 发送策略。默认由课题一在源节点启动接收程序、安装路由并返回回执。控制节点同时是业务源节点时，策略也通过同一端口交给课题一。`task4` 模式使用镜像内置的接收和安装程序。

默认使用 TCP。指定 UDP 时，在控制节点执行：

```bash
sh run_integrate.sh manual publish --policy-transport udp
```

UDP 会等待回执并有限重试。每条策略使用一条最多1200字节的报文，超出时本轮报告该策略发送失败，可改用 TCP。打流的 `manual traffic -t/-u` 独立选择业务协议。所有参与节点使用新版镜像。

发送和安装结果写到 `/run/leo-te/result/policy-install.json`。`sent` 是已通过报文发送的业务数，`installed` 是确认安装的业务数。`SENT_AWAITING_CONFIRMATION` 表示已发送，仍在等待安装确认。缺失回执时仍可测量吞吐量，安装及转发情况以回执和现场验证为准。

`task4` 模式在源节点使用专用路由表 6004。完整物理路径保存在 JSON 中。等成本 IS-IS 拓扑支持无损压缩时，报文会附带压缩后的 SID 路径。

## 7. 控制节点：标记TE窗口

第 6 步返回后及时执行。默认需要至少 23 秒剩余流量时间（3 秒过渡和 20 秒测量），建议留出余量。

```bash
sh run_integrate.sh manual te
```

默认过渡3秒，再进入TE统计窗口。打流持续运行。课题一安装尚未确认时，TE结果仅反映实际测到的吞吐量。

## 8. 控制节点：汇总结果

```bash
sh run_integrate.sh manual measure
```

等待本轮流量结束并收集已上报结果，计算 Baseline、TE 和提升率，缺测按零统计并标记。

先看 `policy-install.json` 的 `expected`、`installed` 和 `failed_or_missing`，再看 `comparison.json` 的 `comparison_valid` 和 `improvement_percent`。测量完成只能说明统计流程结束。若没有安装回执、出现缺测或提升率为负，需分别核对路由选中情况、业务收发和链路拥塞。

## 快速复测

上一轮 `manual measure` 完成后，复用原容器、拓扑和 Redis。

1. 上一轮由课题一安装时，在源节点撤销本轮策略，确认恢复常规路由，再开始下一轮。课题四安装的策略由下一轮的 `manual prepare` 清理。
2. 控制节点按第1步重新初始化。地面站每轮带上原馈电参数，课题四接管每轮加 `--policy-owner task4`。
3. 按第2步重新批量准备。新一轮打流前，在业务源节点用 `ip -6 route get <目的IPv6> from <源IPv6>` 检查选路，例如在第一条业务的源节点 L0306 执行 `ip -6 route get fc00:1:8::1 from fc00:3:6::1`。
4. 控制节点按第 3 至 8 步执行。每轮重新生成编号，初始化会清除上一轮汇总结果，需留存时先复制 `/run/leo-te/result/`。

若出现 `Insufficient time remaining for a full TE window`，本轮已没有完整 TE 窗口。等待 `manual status` 显示打流结束，再等约 20 秒，从第 1 步开启新一轮。不要重复执行本轮的 `traffic`。

## 检查命令（按需执行，不属于必需流程）

```bash
sh run_integrate.sh manual status
sh run_integrate.sh db status
cat /run/leo-te/queue.json
cat /run/leo-te/result/topology.json
cat /run/leo-te/result/plan.json
ls /path.cmd/
cat /run/leo-te/result/policy-export.json
cat /run/leo-te/result/policy-install.json
ip -6 route show table 6004
cat /run/leo-te/result/comparison.json
```

所有汇总结果集中在 `/run/leo-te/result/`。其中 `baseline.json`、`te.json` 记录两阶段吞吐量，`comparison.json` 记录对比及提升率。新实验从第1步重新执行，覆盖上一轮汇总结果；程序会在后台使用不同的本轮编号，避免旧Redis记录与新测量混合。无需手工清理数据库。

## 最简命令顺序（现场有课题一接收程序）

以卫星 L0305 为控制节点。地面站采用第1、2步的地面站命令。

```bash
cd /LEO_TE_Controller
sh run_integrate.sh manual init --controller L0305
```

所有节点批量：

```bash
cd /LEO_TE_Controller
sh run_integrate.sh manual prepare --controller L0305
```

控制节点依次执行：

```bash
sh run_integrate.sh manual topology --demands-file /demands.json
sh run_integrate.sh manual traffic --total-duration 300
sh run_integrate.sh manual solve
sh run_integrate.sh manual publish
```

发送策略并查看回执后：

```bash
sh run_integrate.sh manual te
sh run_integrate.sh manual measure
```


## 可选：原两阶段自动流程

自动流程每轮使用新的运行编号，默认由课题一通过 TCP 接收并安装策略。课题四接管时，两阶段命令都加 `--policy-owner task4`。使用 UDP 时，控制节点的 benchmark 命令加 `--policy-transport udp`。

所有节点逐个执行：

```bash
sh /LEO_TE_Controller/run_integrate.sh benchmark-prepare --controller L0305 --run-id test001
```

仅控制节点执行：

```bash
sh /LEO_TE_Controller/run_integrate.sh benchmark --controller-only --controller L0305 --run-id test001 --demands-file /demands.json --total-duration 300
```

课题三Redis在其他节点时，在控制节点命令前设置 `TE_METRICS_REDIS_URL`；如需避免额外环境变量，使用前面的手动流程。自动模式输出在 `/run/leo-te/throughput/test001/benchmark/`。


## 本机完整模拟（宿主机逐段执行）

首次创建时请确认本机没有同名节点和旧的 `lab66-state.json`。用本脚本创建且版本匹配的网络可直接执行 B。此示例仅模拟星间模式，不创建地面站和馈电链路，也不自动启动课题三遥测。

### A. 从零建网，只执行一次

```bash
cd ~/bxr_lab/联调
docker load -i integration.gz
sudo python3 start_lab66.py --network-setup task4
```

宿主机创建 66 个容器和 121 对 veth，逐个调用镜像内的 `network prepare` 配置 IPv6 和 FRR。出现 `Network ready` 后进入 B。只需交付包和新版 `start_lab66.py`。仅预览时运行 `python3 start_lab66.py --network-setup task4 --plan`。

如需复现课题一配置，用 `sudo python3 start_lab66.py` **替换**上面的建网命令，另需同目录的 `课题一/configure_node66.py`。两种方式的物理接线相同。

### B. 初始化并批量准备，复测从这里开始

以下命令均在本机宿主机执行。复测时先等上一轮 `measure` 返回。此处选 L0305，由课题四负责安装。

```bash
cd ~/bxr_lab/联调
docker exec L0305 sh /LEO_TE_Controller/run_integrate.sh manual init --controller L0305 --policy-owner task4
```

初始化成功后，按本次本地实验的状态文件准备全部卫星，包括控制卫星。

```bash
python3 - <<'PY'
import json, subprocess
with open('lab66-state.json') as f:
    nodes = json.load(f)['containers']
for name, cid in sorted(nodes.items()):
    print(name, flush=True)
    subprocess.run(['docker', 'exec', cid, 'sh', '/LEO_TE_Controller/run_integrate.sh',
                    'manual', 'prepare', '--controller', 'L0305'], check=True)
PY
```

### C. 获取拓扑、持续打流、求解、下发、测量

```bash
docker exec L0305 sh /LEO_TE_Controller/run_integrate.sh manual topology --demands-file /demands.json
docker exec L0305 sh /LEO_TE_Controller/run_integrate.sh manual traffic --total-duration 300
docker exec L0305 sh /LEO_TE_Controller/run_integrate.sh manual solve
docker exec L0305 sh /LEO_TE_Controller/run_integrate.sh manual publish
docker exec L0305 sh /LEO_TE_Controller/run_integrate.sh manual te
docker exec L0305 sh /LEO_TE_Controller/run_integrate.sh manual measure
```

### D. 检查结果

```bash
docker exec L0305 cat /run/leo-te/result/policy-install.json
docker exec L0306 ip -6 route get fc00:1:8::1 from fc00:3:6::1
docker exec L0305 cat /run/leo-te/result/comparison.json
```

只复测时重复 B、C、D。无需重新导入镜像、删除容器、重建网络或清空 Redis。

### 遇到旧状态文件或同名容器

```bash
docker ps -a --filter label=leo.lab66.owner --format '{{.Names}} {{.Status}}'
docker inspect L0305 --format '{{.Image}}'
docker image inspect integration:latest --format '{{.Id}}'
```

旧网络仍在时不要移走状态文件。确认容器版本、归属和实验结果留存后再决定是否重建。仅当旧实验节点确实全部移除且只剩状态文件时，才将 `lab66-state.json` 改名备份。

## 现场待确认事项

1. 地面站模式下确认馈电切换后，`topology_verification.feeder_lsdb` 记录了新的接入卫星。
2. 确认课题三 Redis 地址和本轮实际采用的遥测数据。
3. 使用课题四内置的正式业务文件，确认业务发收及吞吐量测量完整。
4. 确认本轮策略安装数量和实际转发效果；正式实验评估吞吐量提升。
