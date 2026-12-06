# lir_node 代码组织

目录按职责划分。启动、接口、配置、网络操作、流量任务、在线学习和 ChainMaker 集成分别维护；普通流量和学习实验的结果写入各有一个明确入口。

```text
lir_node/                         # 镜像项目
├── Dockerfile
├── resources/                    # 依赖清单、FRR 配置
├── dev/                          # 私有 HTTP 调试配置、历史备份和输出；不进入镜像
└── lir_node/                     # Python 导入根目录；容器内为 /lir_node
    ├── start.py                  # 节点进程 / 流量 CLI 薄入口
    ├── chainmaker_start.py       # ChainMaker 监督进程薄入口
    ├── traffic_service/          # 仅保留 python -m traffic_service 命令入口
    ├── bootstrap/                # 节点启动顺序、退出信号
    ├── api/
    │   ├── http/                 # Flask / 标准库 HTTP 服务及各类路由
    │   └── cli/                  # 参数解析、交互提示和交互式客户端适配
    ├── config/                   # node_config 读取、校验、能力和端点描述
    ├── network/
    │   ├── kernel/               # Netlink、内核配置、MAB 指令和反馈解码
    │   ├── native/               # pv0 准备、映射、控制请求和路由
    │   └── ...                   # LiR 动态路由、故障控制、FRR、SRv6、接口、tc
    ├── traffic/
    │   ├── service.py            # 任务请求解析和执行分派
    │   ├── requests.py           # /startClient、/startServer 的请求编排
    │   ├── preparation.py        # 跨节点准备、任务映射租约及清理
    │   ├── jobs.py               # 唯一的任务注册表、取消和完成状态
    │   ├── readiness.py          # 唯一的监听就绪注册表
    │   ├── results.py            # 普通流量 JSON 结果写入
    │   ├── info.py               # 汇总节点流量能力
    │   ├── dispatch.py           # 协议分派
    │   ├── models/               # 客户端、服务端参数对象
    │   ├── protocols/            # LiR / MAB 接收任务适配
    │   ├── transports/           # TCP、UDP、IPv6/SRv6、native socket
    │   └── measurement/          # 测量帧、收发循环、计数与汇总
    ├── learning/
    │   ├── context.py            # Simulator 状态和当前实例
    │   ├── models/               # 图、路径、边和候选流模型
    │   ├── algorithms/           # OSMD、投影、采样、概率和反馈更新
    │   ├── batching/             # 实验和常驻探测共用的在途批次账本
    │   ├── feedback/             # 公共段模型更新、源节点共享观测
    │   ├── strategies/           # fixed-batch、dynamic-batch、path_mab
    │   ├── controllers/          # 实验生命周期、HTTP 控制用例、页面按需学习
    │   ├── faults/               # 故障事件与调度线程
    │   ├── traffic.py            # 学习采样流量的预算和生命周期
    │   ├── continuous_sender.py  # 三种自动 UDP regret 模式共用发送函数
    │   ├── pacing.py             # 最小提交间隔和共用发送统计
    │   ├── batch_traffic.py      # fixed/path regret 的内核自动批次控制
    │   ├── dynamic_traffic.py    # dynamic regret 的异步采样控制
    │   └── results/              # 统一批次输出、regret 统计、页面概率历史
    ├── integrations/chainmaker/  # 监督进程、P2P、UDP 探测和异步学习
    ├── common/                   # 协议枚举、共享节点类型、小型通用工具
    └── tests/
        ├── config/               # 配置检查用例
        ├── traffic/              # HTTP 与真实回环收发用例
        └── manual/               # 手动诊断示例，不参与 unittest 自动发现
```

## 日常从哪里看

| 想了解的内容 | 入口 |
| --- | --- |
| 容器启动过程 | `lir_node/bootstrap/node.py` |
| HTTP 接口 | `lir_node/api/http/traffic.py`、`traffic_routes.py`、`learning.py`、`network.py`、`chainmaker.py` |
| 创建、查询、取消流量任务 | `lir_node/traffic/service.py`、`jobs.py` |
| IPv6/SRv6 与 native 单播收发 | `lir_node/traffic/transports/ipv6.py`、`unicast.py` |
| 页面按需 MAB | `lir_node/learning/controllers/manual.py` |
| 命令行实验整体流程 | `lir_node/learning/controllers/control.py` → `lifecycle.py` → `experiment.py` |
| fixed/path 自动 regret | `lir_node/learning/batch_traffic.py`、`sender_bridge.py`；准备和反馈保留在策略模块 |
| fixed-batch 吞吐分支 | `lir_node/learning/strategies/fixed_batch.py` |
| 三种自动 UDP regret 的发送节拍 | `lir_node/learning/continuous_sender.py`、`pacing.py` |
| dynamic-batch 算法分支 | `lir_node/learning/strategies/dynamic_batch.py` |
| path_mab 模型及手动/吞吐循环 | `lir_node/learning/strategies/fixed_batch_path_mab.py` |
| 批次和学习状态输出 | `lir_node/learning/results/recorder.py` |
| regret 窗口、路径计数和故障版本 | `lir_node/learning/results/regret.py` |
| 内核 MAB 报文和反馈格式 | `lir_node/network/kernel/mab.py`、`feedback_codec.py`、`feedback.py` |
| ChainMaker 相关逻辑 | `lir_node/integrations/chainmaker/` |

## 依赖和状态边界

- `api` 负责接收请求、解析输入和返回响应；实验启动和网络配置用例分别委托给 `learning/controllers`、`traffic`、`network`。
- `config` 读取和验证配置，不下发内核指令，不修改路由。实时接口查询位于 `network/interfaces.py`。
- `network` 不访问流量任务注册表，也不导入学习控制器。内核配置实例仍只有 `network/kernel/configurator.py` 中的一份；MAB 指令通过 `MabCommands` 复用同一 Netlink 客户端。
- `traffic/jobs.py` 和 `traffic/readiness.py` 分别拥有任务与监听状态。不存在旧导入路径的 `sys.modules` 别名。映射清理先检查任务已停止，再释放租约并清理学习所有权；沿用原来的锁和顺序。
- 自动 UDP regret 的 fixed-batch、dynamic-batch、path_mab 共用 `continuous_sender.run_continuous_sender` 和 `pacing.AbsolutePacer`，按最小提交间隔发送，迟到不集中补发；dynamic 的零间隔仍表示不限速。发送统计统一由 `pacing` 格式化，提交间隔不代表线上出包间隔。
- fixed/path 自动 regret 由 `batch_traffic` 和 `sender_bridge` 管理内核批次、反馈与模型；dynamic 的采样控制由 `dynamic_traffic` 和策略模块管理。`fixed_batch_normal` 只保留准备和更新，不再提供同步发送循环。
- 自动 fixed/path 反馈使用 v2 就绪扫描顺序，按实际 epoch 从账本匹配发送快照，允许先更新后发批次。模型版本严格递增，最后反馈编号可以回退；积压与完成度按集合/数量核对。dynamic、手动/吞吐和 ChainMaker 保留各自流程。
- 手动/吞吐模式仍使用策略循环及 `NativeMabTraffic`。`batching/ledger.py` 和 `feedback/link.py` 也供 ChainMaker 使用，不能随旧实验循环删除。`common/files.py`、`network/tc.py` 保留为手动工具，`dev/archive` 不进入镜像。
- `learning/algorithms/osmd.py` 对运行上下文仅保留类型检查依赖；`network/kernel/mab.py` 对学习路径也仅保留类型检查依赖。
- `integrations/chainmaker` 使用通用网络与学习能力。`config/probing.py` 校验探测参数；集成目录的 `probing.py` 负责真实 UDP 收发与预算，`learning.py` 协调固定批次发送和异步反馈，TCP 始终非采样。同源各目标通过 `feedback/shared_quality.py` 共享段观测，保留独立概率、批次和内核状态；普通实验不使用此共享估计器。
- CLI 的旧交互入口仍可在缺少参数时询问；交互提示集中在 `api/cli`。普通测量 HTTP 入口不经过交互式客户端适配器。

## 启动入口

从 Python 导入根目录执行：

```text
python start.py container
python start.py client ...
python start.py server ...
python -m traffic_service
python chainmaker_start.py <ChainMaker command...>
```

Docker 继续调用 `/lir_node/start.py container`；ChainMaker 镜像继续调用 `/lir_node/chainmaker_start.py`。薄入口使外部启动命令保持稳定，内部仅使用新模块路径。

节点启动依次处理 FRR、接口就绪、按需初始化 native 内核、SRv6 路由，然后选择 HTTP 服务。native 节点由 `api/http/server.py` 注册各组 Flask 路由；轻量服务使用 `api/http/standalone.py`，不会执行节点内核初始化。

独立部署 `python -m traffic_service` 时，应部署当前 Python 源码树。旧版只复制 `traffic_service/` 的部署方式已不适用，因为该目录现在仅包含命令入口。

## 迁移对照

| 原目录 / 模块 | 现在的位置 |
| --- | --- |
| `modules/config` | 纯配置在 `config`；路由、native、故障操作在 `network`；P2P 在 `integrations/chainmaker` |
| `modules/kernel`、`modules/netlink` | `network/kernel` |
| `modules/server/http_server.py` | `api/http`，业务编排下沉到对应领域目录 |
| `modules/online` | `learning`；内核反馈数据放在 `network/kernel/feedback.py` |
| `apps/transport` | `traffic/transports`、`traffic/protocols`、`traffic/dispatch.py`；CLI 在 `api/cli` |
| `apps/user` | `traffic/models` 与 `api/cli` |
| `traffic_service` 中的业务实现 | `traffic`、`config`、`learning/controllers`、`integrations/chainmaker` |
| `defined_types`、`tools` | `common`，领域专属工具归各领域 |
| `test`、`traffic_service/tests` | `tests/config`、`tests/traffic`、`tests/manual` |

原 `traffic_jobs.py`、`traffic_runtime.py`、`modules/config/node_config.py`、`apps/transport/srv6.py` 转发模块和重复 JSON 响应实现已经移除。未使用的空终端命令占位也已移除。`dev/archive` 只保存原有历史资料，不参与运行或导入。

## 本次验证范围

仅做静态检查：Python 语法、内部导入及符号引用、旧路径残留、HTTP 路由清单、启动脚本路径和关键算法/输出实现的迁移前后对照。未运行测试用例、构建镜像、启动服务或连接容器；实际网络行为尚未验证。

## 中文注释约定

Python 模块、类和函数统一使用中文文档字符串。协议名、函数名、配置键和输出字段保留原标识，便于直接搜索对应代码。

- 模块说明写清职责和上下游调用关系。
- 函数第一句说明实际工作；短小的转换、查询函数用一句完整说明即可。
- 参数不直观、存在单位或状态约束时，补充“参数”“返回”“前置条件”等说明。秒、毫秒、微秒和 ppm 不混用。
- 关键流程说明锁、后台线程、停止条件和资源清理顺序；取消请求与任务已经退出分别描述。
- 行内注释解释原因和约束，避免用停用代码、空的参数模板或重复代码字面的注释代替说明。
- 注释中的“内部协作”列出可静态确定的主要依赖；线程池回调、后台任务和观察器关系另外在模块或函数正文说明。

## 沿调用链阅读

### 节点启动

```text
start.main
  → bootstrap.node.main
  → Starter.main_logic
      → network.frr.start_frr
      → 等待配置接口出现（动态 LiR 按其启动条件处理）
      → network.kernel.configurator.load_kernel_configuration（启用 native 时）
      → network.srv6（启用 SRv6 时）
      → api.http.server 或 api.http.standalone
```

### 页面流量任务

```text
/startTraffic
  → api.http.traffic.handle
      → traffic.service.request_info：先同步校验请求
      → traffic.jobs.start(data, traffic.service.run)：登记任务并启动后台线程
          → traffic.service.run
              → 普通测量：transports → measurement.streams
              → LiR/MAB 接收：protocols → TCP/native UDP
              → 页面 MAB 发送：learning.controllers.manual.run

/trafficJobStatus → jobs.get → Task.snapshot
/stopTraffic     → Task.cancel → 停止事件、关闭套接字 → 后台线程退出
/finishTraffic   → jobs.finish → UDP 接收收尾窗口
映射清理         → preparation.release_task_mappings → 确认任务退出后释放租约
```

### 自动 MAB 实验

```text
/initOsmd → learning.controllers.control.init_osmd_core
             → lifecycle.init_by_http → initialize.initialize → SimGraph
/startSync → control.start_sync_core → regret 模式下启动故障调度线程
/startOsmd → control.start_osmd_core → lifecycle.start_by_http
             → experiment.start_real
                 → ResultRecorder：批次与模型状态
                 → RegretCollector：regret 模式下的计数、排名版本和统计窗口
                 → strategies：固定批次、动态批次或 path_mab
                     → algorithms.osmd：选路、损失更新和投影
                     → network.kernel.mab：路径指令与 ACK 反馈
                     → learning.traffic：连续业务流与逐批采样配额
```

固定批次 regret 分支的主循环是“处理已有反馈 → 更新模型 → 独立选路 → 发满本批采样配额”。采样结束不代表 ACK 已全部返回，迟到反馈通过历史路径和发送概率快照关联到原批次。throughput 与动态批次各自保留自己的循环，应继续进入对应策略文件阅读。

### 几个容易混淆的状态

| 状态 | 负责位置 | 何时变化 |
| --- | --- | --- |
| 发送批次 `epoch` | 策略与 `Simulator` | 自动实验按 run_id 隔离，每组首批为 1、epoch_base 为 0；独立手动调用仍按基准对齐 |
| 模型状态 `state_id` | `ResultRecorder.update` | 消费反馈并完成一次模型更新；同一状态可以发送多批，一次更新也可消费多批反馈 |
| 故障排名 `version` | `RegretCollector.publish_version` | 同步故障真值、重算路径评分并发布新的排名快照 |
| 统计窗口 | `RegretCollector` 与内核统计 | 由 `regret_window_ms` 划分时间；一个窗口可以包含多个故障版本分段 |

`sending_batches.csv` 的 `model_state_id` 关联 `learning_probabilities.csv` 的 `state_id`；故障排名快照保存在 `fault_schedule.json`，路径计数按对应版本解释后汇总为 regret 窗口。这里的三个编号各自服务于发送、学习和真值统计，不应互相替代。

概率表为每模型一行的宽表，各边或路径对应独立 probability_edge_… / probability_path_… 列，模型更新和发布时间只记录一次。feedback_epochs 数组关联本次学习消费的批次；ACK 和观测损失分别放在批次表的 expected_acks、received_acks、observed_losses JSON 对象列中，不再按全体动作重复展开模型行。内存记录也采用每模型一份快照，调试开关仅增加对应动作的权重列。
