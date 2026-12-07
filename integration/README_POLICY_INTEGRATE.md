# 策略文件输出

在控制节点容器的工程根目录执行：

```bash
python3 -m integration.lyapunov_solver_integrate
python3 -m integration.sr_policy_sender_integrate
```

输入为 `/run/leo-te/plan.json`，输出为控制节点的 `/path.cmd/<biz_id>.json`。

```json
{"biz_id":"leo_te_001","src":"L0101","dst":"L0104","mode":"end","priority":10,"via":["L0102","L0103","L0104"]}
```

`biz_id` 由业务ID生成，`mode=end`、`priority=10` 为约定默认值，`via` 来自算法路径（不含源节点，含目的节点）。同一业务更新原文件，使用临时文件原子替换。

`via` 是完整的物理节点序列，不是SRH的SID列表，不设16跳上限，不截断、不压缩。课题一执行端负责将完整路径转换为可安装的SRv6策略，并保证实际转发路径一致。

成功发布的策略保存到 `/run/leo-te/policy-state.json`。本轮求解失败时，对仍有相同业务需求、且路径在当前新鲜拓扑中仍有效的历史策略重新发布；部分求解成功时，只更新成功的业务，其余沿用有效历史策略。首次求解失败时不生成虚构策略。当前拓扑无法核实时，保留现有文件，不重新发布。权威拓扑中路径已无对应邻接时，将本程序发布且内容未被其他程序修改的旧文件移出 `*.json` 匹配范围（保留为 `.withdrawn` 文件）；是否撤销实际路由由执行端负责。

`/run/leo-te/policy-export.json` 分别记录新策略、重新发布的历史策略、保留及停止发布的策略。课题一读取目录并执行，下发及回执由其接口负责；文件输出不代表实际路由已安装。目录位于控制节点，跨容器访问方式待双方确认。
