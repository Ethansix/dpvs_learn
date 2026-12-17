## 04 跟一条 TCP 连接走完双向转发路径

先看不启用 SYN Proxy 和持久化的普通 IPv4 FullNAT 服务。客户端访问 VIP，DPVS 为它选中一台真实服务器，再从自己的本地地址池取出一对地址和端口。沿这条连接观察四次收发，便能看出回包为什么要回到处理请求的那个工作核。

| 观察位置 | 源端点 | 目的端点 | 动作 |
|---|---|---|---|
| DPVS 从客户端收到 SYN | 192.0.2.23:53124 | 192.0.2.100:443 | 按服务选后端 |
| 发往后端的 SYN | 10.0.0.200:40002 | 10.0.0.11:8443 | 两端地址及端口都可以改写 |
| 从后端收到 SYN+ACK | 10.0.0.11:8443 | 10.0.0.200:40002 | 按回程的键找到原连接 |
| 发给客户端的 SYN+ACK | 192.0.2.100:443 | 192.0.2.23:53124 | 还原客户端认识的服务端点 |

**一条连接有两个查询键。** DPVS 在一个 `dp_vs_conn` 对象里内嵌 `tuplehash_in` 和 `tuplehash_out`。上表第一行和第三行是从网卡收进来的方向，正好对应这两个键。还需匹配地址族和传输层协议。第二行、第四行是转换结果。由此可以解释一个细节，回包的查表键无法通过简单交换第一行的源和目的端点得到。

> 想跟着抓包从三次握手走到端口释放，打开 [第 24 章标准 FullNAT](#ch24)。

### 首包需要完成哪些工作

1. **从队列批量收包。** 常规转发核在 `lcore_job_recv_fwd` 中轮询所负责的收包队列，调用 `netif_rx_burst`，典型情况下由 DPDK 的 `rte_eth_rx_burst` 一次取回多个 `rte_mbuf` 指针。每个 mbuf 关联报文数据和长度、端口、硬件卸载标记等元信息。若配置了隔离接收核，收包和后续处理之间还会经过环形队列。
2. **识别协议。** `lcore_process_packets` 处理一批包，随后按以太网类型交给对应协议。IPv4 进入 `ipv4_rcv`。DPVS 在自己的用户态 `PRE_ROUTING` 阶段挂了两个处理函数，优先级 99 的 `dp_vs_pre_routing` 在前，优先级 100 的 `dp_vs_in` 在后。这里的钩子由 DPVS 自己实现，Linux 内核里的同名链看不到这条普通用户态路径。
3. **先查旧连接。** `__dp_vs_in` 确定协议处理器。TCP 的 `tcp_conn_lookup` 做黑白名单检查，用 `dp_vs_conn_get` 搜索本核连接表。查不到时还可以查询跨核重定向索引。只有在本核没有连接、也无需转交其他核时，才会尝试调度。
4. **按服务选择后端。** 普通 TCP 新连接需要 SYN 置位，且 ACK、FIN、RST 未置位。符合条件时，`tcp_conn_sched` 查服务，`dp_vs_schedule` 调用该服务的调度器，得到一个 `dp_vs_dest`。若启用了持久化，调度前还会查连接模板。SYN Proxy 的建连时机另有处理。
5. **建立映射。** `dp_vs_conn_new` 从内存池取得连接对象，绑定后端及对应的收发函数。FNAT 额外调用 `dp_vs_laddr_bind`，由 `sa_fetch` 从选定 LIP 的端口池分配本地端口。回包键的目的端点随之改为 LIP:LP。随后登记可选的重定向记录，插入双向索引，设置超时。
6. **改写并发出。** TCP 状态更新后，`xmit_inbound` 经函数指针进入 `dp_vs_xmit_fnat`。常规路径向后端查路由、检查 MTU、改写 IP 地址，在 `tcp_fnat_in_handler` 里改写端口，按需处理序列号、TCP 选项及校验和，最后经邻居解析和网卡发送路径发出。DPVS 可以在发送队列中暂存报文，积累一批后调 `rte_eth_tx_burst`。

### 函数指针让调用链断在哪里

```text
netif.c     lcore_job_recv_fwd → netif_rx_burst → lcore_process_packets
               → netif_deliver_mbuf → netif_rcv_mbuf → pt->func
ipv4.c      ipv4_rcv → INET_HOOK(PRE_ROUTING)
ip_vs_core  dp_vs_pre_routing → dp_vs_in → __dp_vs_in
               → prot->conn_lookup → tcp_conn_lookup → dp_vs_conn_get
               → 未命中且无重定向时，prot->conn_sched → tcp_conn_sched
               → dp_vs_service_lookup → dp_vs_schedule
               → svc->scheduler->schedule → dp_vs_conn_new
               → prot->state_trans → xmit_inbound → conn->packet_xmit
ip_vs_xmit  dp_vs_xmit_fnat → __dp_vs_xmit_fnat4
               → 常规路径 route4_output → proto->fnat_in_handler
               → LOCAL_OUT → ipv4_output → POST_ROUTING
ipv4.c      ipv4_output_fin → ipv4_output_fin2 → neigh_output
netif.c     邻居可用时进入发送路径 → netif_xmit → netif_tx_burst
```

读到 `pt->func` 时，去 `src/ipv4.c` 找注册为 IPv4 类型的处理器。读到 `prot->conn_lookup` 时，去 `src/ipvs/ip_vs_proto_tcp.c` 末尾找函数表。读到 `conn->packet_xmit` 时，回到 `dp_vs_conn_bind_dest` 看不同转发模式如何绑定函数。普通 IPv4 FNAT 已经在 PRE_ROUTING 中接管报文，后续按自己的转发路径进入 LOCAL_OUT。只在通用 IPv4 的 FORWARD 钩子加计数，很可能数不到这些连接。

### 每一层如何移交报文

`lcore_process_packets` 保存原端口，处理 bond 从口到主口的映射并清理 `tx_offload`。随后 `netif_deliver_mbuf` 重新使用 `packet_type` 存储二层分类，还可能做 KNI 复制和入口流控。`netif_rcv_mbuf` 处理 VLAN、定位 EtherType 回调、用 `rte_pktmbuf_adj` 移除以太网头。到达 IPv4 回调时，当前数据指针已经指向 IP 头。后续新加隧道处理时，要分清外层以太网头、外层 IP 头、内层以太网头分别在哪一步移除。

| 钩子返回值 | 调用方随后做什么 | 扩展时谁还持有这个包 |
|---|---|---|
| `INET_ACCEPT` | 继续后面的钩子，最后执行 `okfn` | 仍归后续处理链 |
| `INET_STOP` | 跳过剩余钩子，执行 `okfn` | 交给续接函数 |
| `INET_REPEAT` | 再调当前钩子 | 当前钩子须确保重试能推进 |
| `INET_DROP` | 框架释放 mbuf | 返回前不能重复释放同一个包 |
| `INET_STOLEN` | 框架不再处理该包 | 接管方负责发送、排队或释放 |

例如 `xmit_inbound` 调用发送函数后，即使发送报错，也可能返回 `INET_STOLEN`，因为下层已经按其约定消费了 mbuf。新加封装函数如果在内部释放，外层又返回 `INET_DROP`，就错误地释放了两次。反过来，返回 `INET_STOLEN` 却没有人再接管，缓冲池会随时间枯竭。单独测试每个失败出口，检查所有权和统计是否同时正确。

### 一个 SYN+ACK 就能回答两个问题

**问一，DPVS 怎么知道该发回哪个客户端？** 回包按 RIP:RP → LIP:LP 找到连接后，查询结果同时告诉 DPVS 这是回程。于是 `xmit_outbound` 调用 `dp_vs_out_xmit_fnat`，恢复 VIP 和 CIP。TCP 回程处理器把端口改回 VP 和 CP，还会按连接记录调整 ACK、SACK 等字段，并在 SYN+ACK 上处理 MSS。做双侧抓包对照时，TCP 序列号可能存在偏移，不能只靠原始序列号把两侧报文一一对应。

**问二，为什么后面的包通常更便宜？** 同一条连接上的客户端 ACK、数据段、重传包通常直接命中连接表。不需要重选后端或重新分配本地端口。若设备和二层头满足条件，连接还能记录从两侧收到的源、目的 MAC 和网口。随后 `__dp_vs_fast_xmit_fnat4` 等函数可直接构造以太网头并发送。此时仍要查连接、改写所需字段并处理校验和。查连接命中与启用二层快速发送是两个独立条件。

可对照 [二层交付](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/netif.c#L2419)、[钩子执行](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/inet.c#L230)、[IPv4 输出](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipv4.c#L218) 复核报文指针和分支。

## 05 服务、连接、模板和生命周期

### 从服务查找到连接判等

同一个普通 SYN 会经过两类查找。第一类问“这是不是已经建立映射的流”，第二类问“没有旧映射时由哪个服务接手”。理解了先后顺序，就知道为什么只给虚拟服务配置增加租户字段无法隔离已有的流。

`dp_vs_service_lookup` 的通用顺序为非零 fwmark、精确地址和端口、显式 match 条件、最后基于报文的匹配。普通 TCP 新建路径传入的 fwmark 为 0，显式 match 指针为 NULL，所以本例先以 AF_INET、TCP、192.0.2.100、443 和当前核查精确服务，未命中才有可能尝试按 mbuf 匹配。这里的核编号用于选表。普通服务查询不会自动将隧道的 VNI 当成租户标识。

翻开 `include/ipvs/conn.h`，可以按下面几组字段理解 `struct dp_vs_conn`。

| 字段 | 谁填充或读取 | 开发时的含义 |
|---|---|---|
| `caddr/vaddr/laddr/daddr` 及对应端口 | 建连、FNAT、协议处理器 | 从客户端、服务、本地地址和后端四个角度恢复两侧端点 |
| `tuplehash[2]` | 建连、入表、查找、摘表 | 两个嵌入式索引各有方向和地址族，NAT64 等路径要区分两侧地址族 |
| `dest/local` | 绑定、解绑、计数 | 连接持有对后端和本地地址的引用，删除配置时要考虑存量连接 |
| `refcnt/timer/timeout` | 查找、释放、到期回调 | 引用与超时分开管理，超时触发时可能仍有使用者 |
| `packet_xmit/packet_out_xmit` | 绑定后端时写入 | 后续包直接调用选定模式的转发函数 |
| `in_dev/out_dev`、MAC 与 nexthop | 二层快速路径及邻居确认 | 地址、网口、隧道端点变化时要重新确认缓存是否可用 |

**哈希命中一个桶，完整比较才确定连接。** `dp_vs_conn_hashkey` 对 IPv4 的两端地址、端口组合和一个随机种子做哈希，IPv6 使用另一组输入字。`dp_vs_conn_get` 在候选桶里继续比较源、目的端口、两侧地址、协议和地址族。命中后通过 `tuplehash_to_conn` 取回外层结构，增加引用，并从索引给出方向。协议参与最终比较，即使不同协议散列到同一个桶也能被区分。

`reverse` 参数和 `OUTBOUND` 方向是两个概念。普通 SYN+ACK 到达时，以包上原有的 RIP:RP → LIP:LP 查表即可，`reverse=false` 仍然能命中 OUTBOUND。查 ICMP 错误报文引用的原包时才可能需要交换查询两端。将来增加租户判等时，两种查询分支、添加与删除索引的代码都要采用一致的身份规则。

### 持久化模板怎么影响新连接

连接表解决同一条流的后续报文，模板解决同一客户端或客户端网段新建的多条流如何沿用后端。持久化服务进入 `dp_vs_sched_persist`，按设置构造客户端网络地址，以源端口 0 等模板字段查 `dp_vs_ct_in_get`。模板有效时复用其目标，失效或缺失才重新调度并创建模板。实际流仍有自己的普通连接和端口映射。

模板存在带锁的全局 `dp_vs_ct_tbl`。普通连接通过 `dp_vs_control_add` 与模板建立关系。只要仍有受控连接，模板的到期处理就可能延后。客户端换一个源端口、被网卡分配到另一个核，仍有机会复用模板。做多租户扩展时，即使测试中刻意把 A、B 业务分送给不同的核，也要检查它们是否意外共用了一条模板。

### 一个连接何时真正释放

DPVS 根据观察到的 TCP 标志与方向更新连接状态。DR 和隧道模式通常看不到回包，使用单向观察的状态转换表。DPVS 看到的状态与后端主机 `ss` 命令显示的状态可能不同。常规转发后，`dp_vs_conn_put` 刷新连接计时器并减引用。计时器到期时，`dp_vs_conn_expire` 会考虑被引用情况、待重传数据、受控连接等条件。能安全回收时，才移除索引、解绑后端、归还本地端口并释放对象。

| 状态 | 示例配置的超时 | 运维含义 |
|---|---:|---|
| TCP ESTABLISHED | 90 秒 | 两端 socket 尚在，长时间无包也可能丢失中间映射 |
| TCP SYN_SENT / SYN_RECV | 3 秒 / 30 秒 | 建连阶段有独立的计时 |
| TCP FIN_WAIT / TIME_WAIT | 各 7 秒 | 应用关闭后仍可能短暂占用映射 |
| UDP ONEWAY / NORMAL | 60 秒 / 300 秒 | 普通双向转发服务看到回包后，UDP 记录可从单向转为正常状态 |

这些数值取自项目示例。服务级的正数 `conn_timeout` 可以覆盖已建立的 TCP、SCTP 连接及 UDP 会话的相应超时。长连接要让心跳间隔、抖动和允许连续丢失的心跳数与路径上最短的空闲超时相匹配。把所有超时都调大也有成本，尤其在短连接很多的 FNAT 服务上，端口和连接对象会被占用得更久。

源码索引　[收包循环](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/netif.c#L2633) · [IPVS 入口](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_core.c#L934) · [TCP 查表与调度](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_proto_tcp.c#L739) · [新建连接](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_conn.c#L804) · [FNAT 转发](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_xmit.c#L392) · [超时配置示例](https://github.com/iqiyi/dpvs/blob/v1.10.2/conf/dpvs.conf.sample#L286)

继续读 [服务查找顺序](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_service.c#L361)、[连接对象](https://github.com/iqiyi/dpvs/blob/v1.10.2/include/ipvs/conn.h#L63)、[本核查找与模板查找](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_conn.c#L1008)、[过期释放](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_conn.c#L640)。

## 06 多核转发为什么需要管理端口

假设网卡把客户端的 SYN 交给工作核 6。核 6 选出后端和本地端口，在自己的连接表里登记映射。现在回包来了，网卡根据另一对 IP 和端口重新计算 RSS 哈希，完全可能把它交给工作核 8。核 8 查自己的表就会落空。即使网卡支持对称 RSS，它能处理的是原始地址及端口两两互换的情形，FNAT 已经换了两端的地址。

### 哪些数据归单个核，哪些由多个核共享

| 数据 | 所属范围 | 为什么要分清 |
|---|---|---|
| 普通连接的哈希表 | 每个转发核各有一份 | 缩小高频访问中的竞争范围，要求同一条连接的包能到达对应核 |
| 连接对象的内存池 | 通常每个 NUMA 节点一个 | 多个核从同一池分配对象，每核可以保留缓存 |
| 持久化连接模板 | 全局表，带锁 | 同一客户的新连接可能来自不同队列，仍可共享后端选择 |
| 服务与后端配置 | 主核与转发核有各自的服务数据 | 主核通过消息分发变更，工作核就地查询，部分查询需要聚合回复 |
| 可选的重定向索引 | 全局表，带桶锁 | 本核查不到连接时，可以查找拥有该连接的核 |

这版源码给每个普通连接表设了 2²⁰ 个桶，按链表处理冲突。每个 NUMA 节点的连接对象池默认是 2²¹−1 个元素。桶数决定查找时的冲突概率，对象池大小限制能分配多少对象。每条普通连接有两个索引，共用一个对象。即便哈希表足够大，连接对象、端口、报文缓冲和 CPU 中的任何一项都可能先成为瓶颈。

### 硬件分流如何利用端口低位

DPVS 给每个转发核分配一组本地端口。设转发核有 W 个，找到满足 2ᵇ ≥ W 的最小非负整数 b。取端口的低 b 位作为组号。每个核按启用的转发核编号从小到大取得一个组号。即使四个核的实际编号是 2、4、6、8，组号依然是 0、1、2、3。

| 转发核编号举例 | 端口低两位 | 可分配的端口举例 | 单个目的桶内的端口数 |
|---|---:|---|---:|
| 2 | 00 | 1028、1032、1036 | 16,127 |
| 4 | 01 | 1025、1029、1033 | 16,128 |
| 6 | 10 | 1026、1030、1034 | 16,128 |
| 8 | 11 | 1027、1031、1035 | 16,128 |

假设核 6 取到 40002 端口。后端发回的 TCP 包以 LIP 为目的 IP，目的端口为 40002。网卡匹配 `40002 & 3 = 2`，按照 DPVS 预先安装的 `rte_flow` 规则把包交给核 6 对应的 RX 队列。这类规则按地址、端口掩码和协议匹配，可被大量连接复用。在这版实现中，TCP 和 UDP 分别创建规则，绑定端口还要考虑各成员网卡。

若只启用三个转发核，仍须占用两位来编码，组号 3 暂时用不上。按上述默认端口区间，一个 LIP 对一个固定目的端点可用的端口数从 64,511 降到 48,383。关掉硬件分流也不会自动改变这段端口池的分组逻辑。这能解释为什么调整转发核数量后，计算能力和可用端口数可能朝不同方向变化。

### 软件重定向能解决什么

打开 `ipvs_defs` 下 `conn` 的 `redirect` 后，DPVS 可为 FNAT、NAT 和 SNAT 连接建立额外的索引。FNAT 和 NAT 记录 `tuplehash_out`，SNAT 则记录 `tuplehash_in`，因为 SNAT 由内部向外的流量触发。其他工作核若收到符合这些键的报文，会把 mbuf 放入发往所属核的 DPDK 环形队列，由所属核取出继续处理。

这里有三条边界值得记住。

- 它只覆盖记录在索引里的方向。调整 RSS 队列导致客户端方向也换核时，不能指望这套机制解决所有旧连接的问题。
- 它只能转交本进程内的其他核。如果上游把流量切给另一台 DPVS 主机，这台主机没有上一台主机内存中的索引。
- 查共享表、竞争桶锁、跨核移交、重新处理都要花费资源。队列满时可能丢包。应在目标流量模型上测吞吐量和尾延迟。

**从接收核重看一遍路径。** `__dp_vs_in` 在跨核前用 `rte_pktmbuf_prepend` 将当前数据指针回移一个以太网头。`dp_vs_redirect_pkt` 把 mbuf 指针放进目标核的 ring。目标核的 `dp_vs_redirect_ring_proc` 取出一批指针，调用 `lcore_process_packets(..., 1)`，重新进入二层处理。它不会从上一个核执行到一半的 C 调用栈恢复。普通以太网包和已经解封装的包在这个位置可能具有不同的头部布局。

如果下一步加入 VXLAN，要先明确重定向后环里传的是哪一层帧。传内层帧时需要保留已验证的租户、逻辑入口和报文所处阶段，不能让 `mbuf->port`、`packet_type` 或 `tx_offload` 的重写把身份抹掉。传外层帧则要决定哪些解析、计数和入口处理可以重复。当两个租户的回包同为 10.0.0.11:8443 → 10.0.0.200:40002 时，只有内层地址和端口的重定向索引无法区分两者。这里提出的是扩展需要解决的问题。

样例的 `redirect` 默认关闭，`sa_pool` 的 `flow_enable` 默认打开。二者是独立的初始化选项。若网卡不能安装端口池规则，可以评估开启软件重定向并关闭端口池的硬件规则，验证 LIP 添加成功及多核回包路径。单转发核部署也可以关闭这类端口池规则。普通 NAT 没有 FNAT 的本地端口可用于编码，项目教程提供了多核 NAT 的软件重定向方法。

### 为什么还有空闲端口，却出现 sa_miss

在默认范围 1025～65535 内共有 64,511 个端口。一个固定的 LIP 和一个固定的 RIP:RP 之间，同一协议的并发映射必须使用不同的本地端口。但后端端点不同，DPVS 有机会复用本地端口。为避免每次分配都遍历已有连接，DPVS 在各核的端口池里按后端端点分桶，每桶独立管理空闲和占用列表。默认 `pool_hash_size` 为 16。

IPv4 的桶号计算很简单。取后端 IPv4 地址的低 16 位转为整数，加上后端端口，再对桶数取余。IPv6 走另一套哈希计算。

| 后端端点 | 默认桶号 | 与第一行的关系 |
|---|---:|---|
| 10.0.0.11:8443 | 6 | 作为参照 |
| 10.0.0.27:8443 | 6 | 两个端点竞争同一组源端口 |
| 10.0.0.12:8443 | 7 | 可以复用另一个桶中已使用的端口号 |

官方教程里有一个值得推算的输出。

```text
dpip addr show -s
… sa_used 0 sa_free 1032176 sa_miss 0
```

1,032,176 恰好等于 64,511 × 16，表示多个桶合计的空闲项数。即使另外 15 个桶都空着，一个很忙的后端也只能使用自己所在桶的端口。单个工作核还可能先耗尽它负责的那一组。用 `dpip addr show -v` 可以进一步查看核编号和统计。主核一行包含汇总值，计算总量时要避免与工作核数据重复相加。观察 `sa_miss` 的增量时要记住，它统计分配未命中的次数，后续改用另一个 LIP 仍可能成功。

**估算示例。** 假设单一 TCP 后端端点每秒收到 8,000 条新连接，每个映射平均从分配到归还占用 10 秒，稳态大约需要 80,000 个端口。若转发核数为 4，且流量分布均匀，至少需要两个 LIP 才有足够的端口空间。若同样的流量有一半集中在一个核上，热点核需要约 40,000 个端口，而两个 LIP 在这个核上合计只有约 32,256 个。应先检查队列分布，或者为热点核预留更多 LIP。这个估算只说明端口容量，尚未计算突发流量、故障冗余、连接对象池和其他服务共享 LIP 所占的空间。

增加桶数可以分散多个后端端点之间的碰撞，也会增加预分配内存。只有一个目标端点时，扩大桶数帮不上忙。还有一个容易忽略的细节，源码对 RR、WRR 服务挑选 LIP 时，约有 5% 的机会跨两步，目的是避免后端选择与 LIP 两个轮询序列长期同步，造成特定后端总是分到同一个 LIP。

源码索引　[连接表和对象池](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_conn.c#L1828) · [端口分组](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/sa_pool.c#L713) · [目的分桶](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/sa_pool.c#L311) · [LIP 选择](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_laddr.c#L111) · [网卡流规则](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/netif_flow.c#L263) · [跨核重定向](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_redirect.c#L135)
