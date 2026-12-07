# 课题四一键流程

前提：卫星网络已建立并互通。平台在所有需要参与测试的节点批量执行同一条命令，脚本自动识别控制节点；不依赖Docker socket或宿主机远程执行。

## 执行

先生成一次本次联调的共享队列数据库凭据：

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(24))'
```

复制输出，在平台上对所有节点批量执行同一条命令（以L0305为控制节点）：

```bash
TE_QUEUE_DB_PASSWORD='粘贴上一步生成的完整字符串' sh /LEO_TE_Controller/run_integrate.sh workflow --controller L0305 --smoke-test
```

也可使用 `--controller fc00:3:5::1` 或实际控制节点的管理网IP。所有节点使用相同凭据；已经手动启动Redis时，使用其现有队列密码，不重新生成密码。工程被移动时，使用实际目录下的 `run_integrate.sh`。

流程包括：独立Redis启动、所有节点队列配置和持续采集、等待上报、数据融合、生成测试需求、求解、策略文件输出。默认等待45秒，依据LSDB当前节点数检查上报，不固定要求66个节点；超时后使用已取得的数据继续计算。可用 `--wait-seconds 90` 调整等待时间。平台应并行分发命令；若平台逐节点串行执行，待全部节点启动采集后在控制节点重复执行同一命令即可。重复执行复用已启动的数据库和同地址采集器。

正式业务需求文件已经准备好时，替换 `--smoke-test`：

```bash
TE_QUEUE_DB_PASSWORD='同一个共享凭据' sh /LEO_TE_Controller/run_integrate.sh workflow --controller L0305 --demands-file /run/leo-te/demands.json
```

业务需求文件只需位于控制节点。正式吞吐量对比须先完成相同队列配置下的Baseline测量；当前流程不自动打流、测吞吐量或执行实际SRv6安装。

遥测数据库默认读取同节点6379。其他地址或多站点可在同一批量命令配置 `TE_METRICS_REDIS_URL` 或 `TE_METRICS_REDIS_URLS`；缺测时继续使用默认值。

## 检查（独立执行）

控制节点：

```bash
cat /run/leo-te/workflow.json
sh /LEO_TE_Controller/run_integrate.sh db status
ls -l /path.cmd/
cat /run/leo-te/policy-export.json
```

`FILES_EXPORTED` 且 `policy_count > 0` 表示完成策略输出，`PARTIAL_EXPORT` 表示部分策略输出。其他节点的 `WORKER_STARTED` 表示采集程序已启动；实际上报数量以控制节点为准。

流程结束后队列采集仍保持运行，便于后续测试。原单模块命令继续有效。
