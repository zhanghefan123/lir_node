# lir_node

源码按职责分为 `bootstrap`、`api`、`config`、`network`、`traffic`、`learning`、`integrations` 和 `common`。
目录说明、依赖边界、入口和迁移对照见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## IPv6 / SRv6 measured traffic

SRv6 TCP and measured UDP use IPv6 sockets over the installed SRv6 policies.
`IPV6` selects ordinary IPv6 instead, using the independent OSPFv3 service
addresses under `fd00:5ea::/32`. The shared engine is `lir_node/traffic/transports/ipv6.py`.
The asynchronous HTTP API consists of `POST /trafficInfo`, `/startTraffic`,
`/trafficJobStatus`, `/finishTraffic` (UDP sender counts), and `/stopTraffic`.
Jobs are identified by `experiment_name` and `role` (`client` or `server`).
The `chain_simulation run-srv6` command manages readiness, traffic, cancellation,
and result collection. Rebuild the lir_node image and recreate containers after
updating this code. Node reports are written under `/result/srv6/`.
`chain_simulation run-ipv6` uses the same lifecycle and statistics, writes to
`/result/ipv6/`, and waits for ordinary routes via `POST /ipv6RouteStatus`.
Measured IPv6 UDP requires the asynchronous job API and sender completion counts;
use `run-ipv6` to coordinate both endpoints. Direct TCP CLI supports `--network-layer IPV6`.

TCP uses an MSS budget for the outer IPv6 and SRH headers. Measured UDP adds a
24-byte experiment/sequence header, counts unique packets, duplicates and
reordering, and drains for two seconds after receiving the sender counts.
This is application throughput measurement and includes Python processing costs.

源码目录和运行入口统一维护在 [ARCHITECTURE.md](ARCHITECTURE.md)。`resources/` 保存依赖和 FRR 配置，`Dockerfile` 定义镜像构建。

## Adaptive full-correlated sampling

自动 UDP regret / throughput 的 `dynamic-batch` 可设置 `sampling_mode=full_correlated`。
采样阶段的每个数据包向所有路径目标请求 ACK；源端等所有目标达到
`min_ack_for_rtt` 后统一停止新增采样。先触发 `max_sampling_packets` 或
`sampling_timeout_ms` 也会封口，因此未必达到 ACK 阈值。封口后继续收集同一组
已发送样本的 ACK，直到全部返回或 RTO 截止，计数不会截断到阈值。
普通业务在反馈等待期间继续发送，最终共享样本数 N 是运行结果，不是固定配额。

动态模式不得配置 `fixed_batch_packets` 或 `full_correlated_samples_per_batch`。
仍要求 `batch_level`、`standard`、`constant`、`sampled`，并仅支持普通 DAG 的
自动实验；手动学习入口和 PATH_MAB 不支持该组合。动态模式保留原来的路径概率保护，
不切换为 Fixed regret 的边流保护，也不新增 Oracle 诊断。

节点要求内核报告 `mab_dynamic_full_correlated=1`；动态共享反馈使用推送 kind 8，
保留动态反馈原有载荷结构，拒绝把旧独立采样回复当作共享样本。需要同步更新
`chain_simulation`、节点镜像与内核模块。`sending_batches.csv` 中 `sample_packets=N`、
`ack_requests=H*N`，两者分开记账；full-correlated 摘要的业务包数只覆盖已登记批次，
不包含换批空隙的未归属业务，完整运行总量以 sender 摘要为准。

# TCP / UDP 共用流量入口

`start.py client/server` 和 HTTP `/startClient`、`/startServer` 通过 `transport_protocol` 选择 TCP 或 UDP，默认 UDP。所有路径验证业务统一通过 pv0，不再提供旧的 `native=false` 发送分支。TCP 单目的传输支持 LIR、ICING、OPT、FAST_SELIR、EPIC_DATA、ATLAS 和 MULTIPATH_SELIR；SELIR 名称用于拓扑配置的慢版本。多播保持 UDP-only，MAB 实验的准入由其学习入口单独限制。

容器中在原 `start.py` 所在目录操作，例如先在 LirNode-3 启动服务端，再在 LirNode-1 启动客户端：

```bash
python start.py server --transport TCP --network-layer FAST_SELIR --port 12345 --experiment-name tcp_manual
python start.py client --transport TCP --network-layer FAST_SELIR --destinations LirNode-3 --port 12345 --duration 30 --experiment-name tcp_manual
```

TCP 支持 SINGLE、BATCH、DURATION，默认 DURATION。`--processes N` 对应 N 条并发连接和从 `--port` 开始的连续 N 个端口；两端填写一致。`--buffer-size` 是应用写入块大小。裸 `python start.py client` / `server` 仍使用原有 UDP 交互询问。

手工接入配置已移除。客户端读取原有目的节点选择，从 `node_config.json` 解析真实 IP / 节点 ID，自动通知各节点准备 pv0 和静态路由。ICING/OPT/SELiR/EPIC/ATLAS/MULTIPATH_SELIR 的 TCP 正向封装，回程使用普通 IPv4/OSPFv2，需开启 OSPFv2 和 marked 路由；LiR TCP 仍增加反向 LiR 映射。MTU 使用请求参数 `native_mtu` 或 CLI 的 `--mtu`，默认 576。路径会话仍由内核首包触发建立，Atlas/MULTIPATH_SELIR 使用已有路径表而不新增会话握手。同一个目的 IP 的映射不能任意改成另一协议，切换实验时重新创建拓扑。

多路径 TCP 要求固定拓扑 `routing_table_type=3`、对应 Atlas 段表或 MULTIPATH_SELIR 候选路径配置，以及内核 `multipath_tcp=1`。两端选择相同 `--network-layer ATLAS` 或 `--network-layer MULTIPATH_SELIR` 即可。客户端自动使用实验名生成映射租约，完整内层 MTU 加封装头超出源端出口 MTU 时明确拒绝；应用写入大小不等于 TCP 报文大小。CLI 每个实验用例会重建拓扑；手动连续实验需在两端结束后调用 `/releaseNativeTransport`（`experiment_name`、`source`、`target`）释放旧租约，或重建拓扑。TCP 重传、乱序重组和去重由原生 TCP 栈处理。

自动准备需要更新镜像和后端并重新生成节点配置，其中 `endpoints.control_port` 是各容器在宿主机发布的 HTTP 端口。控制请求经 Docker eth0 默认网关发送，不经待建立的路径验证链路。这里仅准备静态配置，不向所有节点下发会话密钥或会话表项。

UDP 默认使用 pv0，`--native=true` 可以省略，`--native=false` 会明确报错。仍沿用原来的目的列表；多播列表为 `[branch, 目的节点1, 目的节点2, ...]`，例如：

```bash
# 在 LirNode-3 和 LirNode-4 各运行一次；源和列表与客户端保持一致
python start.py server --transport UDP --native --network-layer MULTICAST_SELIR \
  --source-node LirNode-1 --destinations LirNode-2 LirNode-3 LirNode-4 --experiment-name udp_multicast

# 在 LirNode-1 运行
python start.py client --transport UDP --native --network-layer MULTICAST_SELIR \
  --destinations LirNode-2 LirNode-3 LirNode-4 --buffer-size 512 --duration 30
```

程序根据源、协议、branch 和目的集合生成一致的组地址，并让接收端在 pv0 上入组。UDP 载荷限制为 `mtu - 28` 字节，默认 MTU 576 时为 548 字节；默认 CLI UDP 载荷为 512 字节。UDP 接收端以 5 秒无数据判定收流结束。普通 IP/SRv6 保持普通网络入口。

HTTP 保留原有参数字段，增加以下可选字段：

| 字段 | 默认值 / 用途 |
| --- | --- |
| transport_protocol | UDP；TCP 时自动使用对应传输入口 |
| native_transport | true；兼容字段，false 已移除 |
| native_mtu | 576；TCP 两端同时用于 MSS 上限 |
| timeout_seconds | 60；连接、等待首包及 socket 等待超时 |
| experiment_name | 结果文件名，不含目录 |
| source_node、destinations（服务端） | 原生多播 UDP 的源节点和完整 branch/目的列表 |

`/trafficStatus` 接受 `transport_protocol`、`listen_port`、`processes`，返回所有指定端口是否完成监听（仅跟踪新 TCP / 原生 UDP 服务端）。`/prepareNativeTransport` 为客户端内部使用，接收 `mtu` 和可选 `mapping`。HTTP 的新流量处理在线程中执行，因此接收流量期间仍能处理准备配置和就绪查询。

TCP 客户端与服务端分别保存 `/result/<实验名>.client.json`、`.server.json`；原生多播 UDP 服务端文件带节点名以避免多个接收端覆盖。TCP 按字节流和 EOF 统计、核对字节数，不把一次 `recv` 当成一个包。

自动实验规划见 [chain_simulation 原生传输实验说明](../../../chain_simulation/docs/path-validation-native.md)。需同步更新 CLI、`lir_node` 镜像和 `pvm.ko` 并重建拓扑；本次未执行运行测试。

当节点配置 `enable_sec_path_mab` 为 `"false"` 时，`sec_path_mab_type` 可以省略，其值不参与策略校验，也不会下发到内核。启用 MAB 时仍必须设置策略为 1、2 或 3。更新这部分 Python 代码后需重建 LirNode 镜像并重新创建容器。

SEC_PATH_MAB 使用原 `/initOsmd` → `/startOsmd` 控制入口，`/initOsmd` 增加 `transport_protocol: "TCP"` 即可选择持续 TCP 业务，默认 UDP；同时可传 `native_mtu`、`timeout_seconds`、`experiment_name`。学习器负责初始选路和后续改路，业务发送器不再逐批创建 socket。回程固定使用 FAST_SELiR，首包建立其会话。业务批次按 pv0 实际承载的载荷包计数，TCP 重传也计为一次转发尝试，握手和纯 ACK 不计入。MAB CLI 单独启动发送器不能代替学习器的初始选路。

迁移后的 UDP/TCP 接收结果使用 JSON，不能直接当成旧文本吞吐量结果；TCP 的应用字节吞吐量与 MAB 每包学习指标也需分别读取。旧的实验参数扫描若需要改变 Bloom filter、清空会话或重载路径，应在不同参数用例间重建拓扑；原地重配会收到 EBUSY。


## LiR 单播 UDP / TCP

LiR 已接入共用 pv0 收发流程，协议选择为 `LIR`。在已有固网 LirNode 拓扑中，先在 LirNode-3 的 start.py 所在目录启动接收端，再在 LirNode-1 启动发送端：

```bash
# UDP：LirNode-3
python start.py server --transport UDP --network-layer LIR --mtu 576 --experiment-name lir_udp
# UDP：LirNode-1
python start.py client --transport UDP --network-layer LIR --destinations LirNode-3 --mtu 576 --buffer-size 512 --duration 3 --experiment-name lir_udp

# TCP：上一组收发结束后，在 LirNode-3 启动
python start.py server --transport TCP --network-layer LIR --mtu 576 --experiment-name lir_tcp
# TCP：LirNode-1
python start.py client --transport TCP --network-layer LIR --destinations LirNode-3 --mtu 576 --buffer-size 1024 --duration 3 --experiment-name lir_tcp
```

LiR 无路径会话握手；TCP 回程自动配置为 LiR，需要目的到源的静态路由。UDP 使用普通数据报，TCP 使用完整字节流。pv0 接收端将解封装的 IPv4 包交回原生协议栈，两种传输共用 LiR 编码、转发及重新编码逻辑。UDP 结果为 `<name>.client.json` 和 `<name>.LirNode-3.server.json`，TCP 为 `<name>.client.json` 和 `<name>.server.json`，均写入 `/result`。

自动创建拓扑和收发实验使用 `chain_simulation` 的 `run-normal --protocol lir --transport UDP|TCP`；参数及限制见 [LiR 实验说明](../../../chain_simulation/docs/normal-lir.md)。本次只做静态检查，未编译或执行上述命令。


## 星座动态 LiR

后端开启 `constellation.lir_enabled` 时，为卫星、地面站生成 `lir_dynamic: "true"`、稳定 IPv4 地址和统一端点信息。Python 初始化 pv0，由后端通过 `/lirControl` 分阶段安装接口与路由快照。此模式仅启用 LiR 单播，支持 UDP/TCP；其他路径验证协议和 SEC_PATH_MAB 仍限定固网。

动态 LiR 的专用快照更新不改变 Bloom filter 参数，也不开放旧接口表、静态路由及会话的破坏性重配。配置、换星行为和调用命令见 [星座 LiR 说明](../../modules/controller/lir/README.md)。
