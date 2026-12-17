# DPVS 源码精读与多租户 VXLAN 开发手册

基线为 iqiyi/dpvs v1.10.2。普通 FullNAT 请读 [第 24 章](#ch24)。网关项目请读 [第 23 章沙箱网关](#ch23)，配套 [gateway_lab.py](gateway_lab.py)。第 16 至 20 章是通用扩展案例，配套模型见 [vtep_lab.py](vtep_lab.py)。

- [01 从一条连接和两个相同的租户开始](#ch01)
- [02 进程、线程、模块和内存](#ch02)
- [03 控制面怎样改变数据面](#ch03)
- [04 跟一条 TCP 连接走完双向转发路径](#ch04)
- [05 服务、连接、模板和生命周期](#ch05)
- [06 多核转发为什么需要管理端口](#ch06)
- [07 五种转发模式与 NAT64](#ch07)
- [08 后端怎样知道真实客户地址](#ch08)
- [09 调度算法、持久化和连接状态](#ch09)
- [10 网络栈、虚拟接口和例外路径](#ch10)
- [11 从硬件选型到启动进程](#ch11)
- [12 在隔离网络验证双臂 FNAT](#ch12)
- [13 配置管理、健康检查与高可用](#ch13)
- [14 观测、容量与故障定位](#ch14)
- [15 现有隧道代码能复用到哪一步](#ch15)
- [16 设计提案 · 明确 VTEP 和负载均衡的职责](#ch16)
- [17 设计提案 · 从外层 UDP 到内层 IPVS，再封回去](#ch17)
- [18 设计提案 · 控制面怎样发布一个租户](#ch18)
- [19 设计提案 · 从双向连接键审计所有表](#ch19)
- [20 设计提案 · 可交付的开发顺序与验收矩阵](#ch20)
- [21 给二次开发者的源码训练路线](#ch21)
- [22 自测、术语和一手资料](#ch22)
- [23 沙箱网关实战 · VNI 如何穿过一段裸 IP 网络](#ch23)
- [24 标准 FullNAT 全流程 · 从服务下发到端口归还](#ch24)

<a id="ch01"></a>

## 01 从一条连接和两个相同的租户开始

> 沙箱网关项目请先读 [第 23 章](#ch23)。双侧 VXLAN 与 FullNAT 是通用教学案例。你的网关只在沙箱侧终止隧道，现有 LB 负责后端调度。

你要修改的是一个在 Linux 用户态运行的四层负载均衡器。DPVS 的名字源于 DPDK-LVS，沿用 LVS 和 Alibaba/LVS 的服务、后端、连接、调度与转发模型。爱奇艺 QLB 团队从 2016 年 4 月开始开发，2017 年 10 月开源。项目主体以 GPLv2 许可，依赖与衍生代码另见 [LICENSE.md](https://github.com/iqiyi/dpvs/blob/v1.10.2/LICENSE.md)。涉及分发修改版时要核对相应义务。

本文固定到 [iqiyi/dpvs v1.10.2](https://github.com/iqiyi/dpvs/tree/v1.10.2)，提交 `4582d20dc6cc16ab123c3b72e245e3ec9a47965b`。可以把源码、示例配置和实测报告看作三类证据。C 文件回答这一版实际写了什么，配置样例回答作者如何部署，历史压测只回答特定环境曾经跑到什么数。第 16 章起以明确标出的设计提案为主。示例在普通工作机上可做静态推演，真实数据面仍需 Linux、DPDK 和相应设备验证。

### 第一个问题，谁在处理连接

当客户端向 VIP 发起 HTTPS 连接时，普通 FNAT 路径根据网络层和传输层字段选一台后端，保存映射并连续改写报文。TLS 仍可由后端终止。DPVS 通常不会为每条代理流在 Linux 内核里建立两条应用 socket。于是 `ss` 没有几十万条业务连接完全正常。要按 HTTP 路径、Header、Cookie、证书做业务决策，可让 RS 是 Nginx、Envoy 或业务网关。一个 HTTP/2 长连接内的众多请求仍可能由同一个 RS 处理。设计容量时分别看连接、包和请求。

| 符号 | 本书取值 | 所属一侧与含义 |
|---|---|---|
| CIP、CP | 192.0.2.23、53124 | 客户端的地址与临时端口 |
| VIP、VP | 192.0.2.100、443 | 用户访问的服务入口 |
| VS | IPv4 / TCP / VIP / 443 | 虚拟服务，含调度策略和后端集合 |
| LIP、LP | 10.0.0.200、40002 | FNAT 代表客户端使用的本地地址及示例端口，端口由池分配 |
| RS、RIP、RP | 10.0.0.11 或 .12，端口 8443 | Real Server 及其监听端点 |
| Director | 一台 DPVS 实例 | 接收请求并决定转发路径 |
| lcore、queue | 逻辑核与硬件收发队列 | 决定谁处理这一批报文，编号未必相等 |
| mbuf | `struct rte_mbuf` | 指向数据并保存长度、标记和上下文的报文描述对象 |

### 第二个问题，谁能区分两个租户

假定 A 和 B 的客户端、VIP、RS、LIP 及全部端口完全重叠。A 的前后网段 VNI 为 10001、20001，B 的为 10002、20002。两个租户甚至可以经同一个对端 VTEP 到达。此时只有内层端点的信息不足以选服务，也不足以查连接。要让这一对测试流同时工作，必须让请求和响应在各自第一次查表之前就能确定身份。

```text
客户侧虚拟网络             本机 DPVS / VTEP                 后端虚拟网络
 A  10001 ──┐         A 前端 → 连接 A → A 后端         ┌── 20001  A
            ├── 同一外层 IP 网络 / 同一物理接口 ───────┤
 B  10002 ──┘         B 前端 → 连接 B → B 后端         └── 20002  B

请求内层  192.0.2.23:53124 → 192.0.2.100:443   两租户相同
响应内层  10.0.0.11:8443  → 10.0.0.200:40002  两租户相同
```

把这个例子保留到最后。每读到一张表，先问“它按什么字段判等”。每读到一个回调，问“它在哪个核执行、谁释放数据”。每增加一个缓存，问“租户被删、远端地址改变、同一 VNI 再分配时它何时失效”。这三问比记住所有文件名更有用。

### 用三条线读完项目

1. **控制线**。从新增一条路由、一个 VS 开始，走到 Unix socket、主核、跨核消息、每核表和查询回复。重点看第 03、18 章。
2. **数据线**。从一个 TCP SYN 开始，跟到 RS 回包、后续包、过期释放。再加入外层封装。重点看第 04 至 06、15 至 17、19 章。
3. **验证线**。先跑普通 FNAT，记录基线。再引入两个地址重叠的租户，测试跨核、重载、删除和取回旧资源。重点看第 11 至 14、20 至 22 章。

<a id="ch02"></a>

## 02 进程、线程、模块和内存

### 拿掉命令行，看看运行中的机器

```text
管理进程       dpip      ipvsadm      keepalived      dpvs-agent ← healthcheck
                  ╲          │             │              ╱
进程边界           └───── Unix domain socket 二进制协议 ───┘
                                   ↓
DPVS 主核          解析命令 → 模块回调 → 本地表 / 消息分发 → 汇总
                                  ↕  ring
转发核 0          RX 0 → 解析 → 本核连接表 → 路由 / 邻居 → TX 0
转发核 1          RX 1 → 解析 → 本核连接表 → 路由 / 邻居 → TX 1
   核间数据包转送              ↕ 可选 redirect ring
物理设备           DPDK PMD  ↔  DMA 描述符 / 网卡队列
例外路径           KNI 语义  ↔  virtio-user  ↔  Linux 网络栈
```

**DPDK** 提供 EAL 环境初始化、PMD 轮询驱动、内存池、环形队列、报文缓冲、设备队列及流规则接口。**DPVS** 在这些基础上实现了地址、路由、邻居、IPv4/IPv6、IPVS、控制接口等功能。**Linux** 仍负责进程、内存与设备环境、管理网络和部分例外流量。常规转发路径绕过内核协议栈，所以 Linux 的 `ip route`、iptables、普通物理口抓包都不能代替 DPVS 自己的观测。

### 进程是如何启动的

读 `src/main.c` 的 `DPVS_MODULES` 宏。它被反复展开为枚举、模块名、初始化函数数组和退出函数数组。只搜索一次 `dp_vs_init()` 的显式调用容易迷路。`main` 将参数交给 `rte_eal_init`，初始化定时器子系统，`modules_init` 按表逐项调用。跟踪一个模块先找到它的注册表，再看 init 做了哪些注册。

| 阶段 | 从哪里进入 | 应画在笔记里的依赖 |
|---|---|---|
| 环境、配置 | `src/main.c`、`src/cfgfile.c`、`src/parser.c` | EAL 可用核、端口、配置路径、启动期与运行期开关 |
| 报文、设备 | `src/mbuf.c`、`src/netif.c`、`src/netif_flow.c` | 动态字段、物理和逻辑端口、队列与 worker 映射 |
| 基础设施 | `src/scheduler.c`、`src/timer.c`、`src/ctrl.c` | 每类核注册哪些任务，回调在哪个循环执行 |
| 虚拟网络 | `src/vlan.c`、`src/ip_tunnel.c`、`src/kni.c` | VLAN、IPIP、GRE、内核例外路径的输入输出约定 |
| 网络层 | `src/inet.c`、`src/ipv4.c`、`src/ipv6/ipv6.c` | 二层协议分派、hook、路由、本地投递、转发 |
| 地址与邻居 | `src/inetaddr.c`、`src/route.c`、`src/neigh.c`、`src/sa_pool.c` | 本地地址、下一跳、MAC、源端口资源 |
| 负载均衡 | `src/ipvs/ip_vs_core.c` | 协议、调度器、服务、连接、计数器、转发函数 |
| 启动运行 | `netif_port_start`、`netif_print_lcore_conf`、`dpvs_lcore_start` | 看启动日志实际输出的端口、队列、核关系 |

模块就绪后，启动可用端口并打印映射，先启动工作核，随后启动日志工作、写 PID 文件、进入正常状态，主核进入控制循环。扩展时既要考虑正常停止时的逆序依赖，也要设计某个初始化步骤失败时撤销之前成功的注册。

### 哪个线程在做什么

- **Master** 接收配置、处理控制消息与统计。把慢网络请求塞进主循环可能拖慢全局配置。这里的 master 与 VRRP 的 MASTER 角色无关。
- **Forwarding worker** 在绑定的 lcore 轮询队列，做转发、处理跨核消息、执行定时任务。标准路径下一条流尽量留在同一核。忙轮询下 CPU 使用率接近 100% 很常见。
- **隔离收包核** 可专门从硬件队列取包，再由 ring 交给转发核。它能缓解长循环造成的漏收，也会增加跨核访问和排队。
- **KNI worker** 可把与内核交互的负担从其他核移走。另有日志等辅助执行路径。启用情况以编译选项、配置和启动日志为准。

`src/scheduler.c` 管理核上的任务和执行频率。`src/ipvs/ip_vs_sched.c` 管理虚拟服务的调度算法。名字相近，职责相差很大。追踪时找 `dpvs_lcore_job_register`、`LCORE_JOB_LOOP` 和具体回调。`src/timer.c` 通过 DPDK 定时器驱动分层时间轮，管理大量超时。慢回调会拉长循环，连带影响 RX、消息和计时器的及时性。

### 内存和所有权

网卡通过 DMA 将报文写入可用缓冲，RX burst 让软件一次拿到一批指针。通常改头后复用原缓冲，省去逐包系统调用和许多复制。深拷贝抓包、跨段整理、额外报文、空间不足都会让路径改变。不能用“零拷贝”推断每个分支都没有复制。

```text
buf_addr ── [headroom] [当前第一段数据] [tailroom]   → next 段
                       ↑ data_off
data_len = 当前段有效字节数       pkt_len = 所有段之和
prepend 向前扩展   adj 从首段移除   append 在末段扩展   trim 缩短末段
```

读头前先确认数据是否连续。`mbuf_header_pointer` 可以返回临时副本，向副本写数据不一定能改到原包。`mbuf_may_pull` 等操作后重新取指针。`rte_pktmbuf_prepend` 可能失败。为多段、共享缓冲、克隆和头部空间不足分别设定处理策略。不要跨进程传递 C 指针，也不要在转交 TX 或 ring 后继续访问已移交的对象。

大页降低地址翻译成本，NUMA 决定内存与网卡相对哪个 CPU 插槽更近。对象池按 socket 分配、连接表按核分区、服务配置有副本、少数索引全局共享。这四种作用域要分开记录。增加字段会改变对象大小、缓存行和内存池总占用。按实际构建的 `sizeof` 与对齐重新算，不能只按新增字段的逻辑字节数乘连接数。

<a id="ch03"></a>

## 03 控制面怎样改变数据面

### 路由命令的完整旅行

以 `./dpip route add 10.0.0.0/24 dev dpdk0` 为例。在工具目录读 `tools/dpip/dpip.c` 与 `tools/dpip/route.c`。前者负责对象和参数分派，后者把 IPv4 路由填进请求结构，以 `SOCKOPT_SET_ROUTE_ADD` 作为操作号调用 `dpvs_setsockopt`。工具 Makefile 把共享的 sockopt 客户端链接进来。

```text
dpip 进程   tools/dpip/route.c → dpvs_setsockopt
                │  AF_UNIX / SOCK_STREAM
主核        sockopt_ctl → sockopts_get → route_sockopt_set
                │
            route_add → route_add_del → route_add_lcore（本核）
                │ msg_make(MSG_TYPE_ROUTE_ADD, seq, ...)
                └ multicast_msg_send(..., DPVS_MSG_F_ASYNC, ...)
工作核      msg_slave_process → route_add_msg_cb
                └ route_msg_process → route_add_lcore（各自本核）
转发时      route4_output → 当前核的路由表
```

这里的 sockopt 是 DPVS 的用户态管理协议。客户端实现在 `tools/keepalived/keepalived/check/sockopt.c`，服务端在 `src/ctrl.c`。`sockopt_register` 登记某段 SET/GET ID 以及回调。主核从 Unix 域流式套接字接收请求并查表分派，响应含版本、操作号、类型、错误码和长度。注意流式传输没有消息边界，扩展时复用现有读写框架，按长度检查二进制载荷。`include/conf/sockopts.h` 的操作号依赖枚举位置，直接在中间插入值可能改变已有编号。

**路由命令成功的含义有边界。** `src/route.c` 的 `route_add_del` 先更新主核，再发异步组播。发送报错时该路径有日志，但末尾仍可能返回成功。`route_sockopt_get` 枚举调用核的本地表。一次 `dpip route show` 不能证明所有 worker 已同时使用新配置。这是以后实现租户变更回执的重要依据。

### 服务命令采用另一种顺序

```text
ipvsadm -A -t 192.0.2.100:443 -s rr
    → tools/ipvsadm/ipvsadm.c
    → tools/keepalived/keepalived/check/libipvs.c / dpvs_add_service
    → dpvs_setsockopt(DPVS_SO_SET_ADD, ...)
    → src/ctrl.c / sockopt_ctl
    → src/ipvs/ip_vs_service.c / dp_vs_service_set
        主核先发 MSG_TYPE_SVC_SET_ADD 异步消息，再继续本核处理
        worker 的 add_msg_cb 再进 dp_vs_service_set
        各核识别请求、查重、调用 dp_vs_service_add
```

`dp_vs_service_set` 用当前 lcore 判断是否为主核，worker 重入同一函数时不会无限广播。加 RS 使用 `DPVS_SO_SET_ADDDEST`、`adddest_msg_cb`、`dp_vs_dest_add`。加 LIP 还跨越地址与服务绑定两个对象，见 `libipvs.c` 的 `SOCKOPT_SET_IFADDR_ADD` 与 `SOCKOPT_SET_LADDR_ADD`。一个高级命令可能包含多个子操作。返回码、部分成功、重复执行是开发新 CLI 时必须写进测试的内容。

### 核间消息到底传了什么

`include/ctrl.h` 定义 `dpvs_msg`、消息类型、回调与回复队列。`msg_type_mc_register` 配置组播处理。`multicast_msg_send` 由主核为各接收核创建单播并发送，跟踪类型、序号和响应核集合。`msg_slave_process` 消费消息，调用注册的函数，把结果带回。主核处理回复，必要时聚合。这里的 multicast 发生在一个进程的多个核之间，不会在以太网上发送组播帧。

| 机制 | 携带的数据 | 成功代表什么 |
|---|---|---|
| 外部 Unix socket | 工具请求和结果 | 模块已返回该错误码 |
| 异步核间消息 | 配置、事件等 | 发送路径已处理，仍需核实各副本结果 |
| 同步组播查询 | 查询条件及各核回复 | 收到回复或超时，需要检查回调错误及一致性 |
| redirect ring | 某个数据包的 mbuf 指针 | 成功入队后接收方拥有报文 |
| 网卡 RX/TX 队列 | DMA 描述符及缓冲 | 硬件收发，语义与配置消息不同 |

`dp_vs_service_get` 有同步汇总分支，查看 `dp_vs_services_copy_percore_stats` 和 `dp_vs_dests_copy_percore_stats`。部分路径按条目顺序相加，数量相同不必然意味着身份一致。新租户统计应按稳定对象标识和代际聚合，缺少核时显式返回不完整信息。`DPVS_MSG_F_ASYNC` 没有跨核事务语义，同步等待超时也不能据此断定没有执行。

### 第一次动手，先做只读的

在隔离调试构建中给一条新增路由和一个新增服务分别记下 `opt_id / msg_type / seq / cid / result`，对比主核与 worker 的先后顺序。在高频转发函数上使用抽样或每核计数，避免每包日志改变时序。完成标志是能区分外部请求号、内部消息序号和业务对象 ID，并能解释为什么不同核的日志可以交错出现。

源码可从 [路由写入](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/route.c#L298)、[服务写入](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_service.c#L861)、[跨核发送](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ctrl.c#L546)、[套接字分派](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ctrl.c#L1356) 四处交叉核对。

<a id="ch04"></a>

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

<a id="ch05"></a>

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

<a id="ch06"></a>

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

第一行的桶号就是 (11 + 8443) mod 16 = 6。独立后端域可拥有独立端口空间，代价是每个 LIP 的预分配会叠加。若多个租户共用无标签后端，必须按反向可区分空间规划端口，详见第 19 章。

官方教程里有一个值得推算的输出。

```text
dpip addr show -s
… sa_used 0 sa_free 1032176 sa_miss 0
```

1,032,176 恰好等于 64,511 × 16，表示多个桶合计的空闲项数。即使另外 15 个桶都空着，一个很忙的后端也只能使用自己所在桶的端口。单个工作核还可能先耗尽它负责的那一组。用 `dpip addr show -v` 可以进一步查看核编号和统计。主核一行包含汇总值，计算总量时要避免与工作核数据重复相加。观察 `sa_miss` 的增量时要记住，它统计分配未命中的次数，后续改用另一个 LIP 仍可能成功。

**估算示例。** 假设单一 TCP 后端端点每秒收到 8,000 条新连接，每个映射平均从分配到归还占用 10 秒，稳态大约需要 80,000 个端口。若转发核数为 4，且流量分布均匀，至少需要两个 LIP 才有足够的端口空间。若同样的流量有一半集中在一个核上，热点核需要约 40,000 个端口，而两个 LIP 在这个核上合计只有约 32,256 个。应先检查队列分布，或者为热点核预留更多 LIP。这个估算只说明端口容量，尚未计算突发流量、故障冗余、连接对象池和其他服务共享 LIP 所占的空间。

增加桶数可以分散多个后端端点之间的碰撞，也会增加预分配内存。只有一个目标端点时，扩大桶数帮不上忙。还有一个容易忽略的细节，源码对 RR、WRR 服务挑选 LIP 时，约有 5% 的机会跨两步，目的是避免后端选择与 LIP 两个轮询序列长期同步，造成特定后端总是分到同一个 LIP。

源码索引　[连接表和对象池](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_conn.c#L1828) · [端口分组](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/sa_pool.c#L713) · [目的分桶](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/sa_pool.c#L311) · [LIP 选择](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_laddr.c#L111) · [网卡流规则](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/netif_flow.c#L263) · [跨核重定向](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_redirect.c#L135)

<a id="ch07"></a>

## 07 五种转发模式与 NAT64

### 先分开三个决策

调度器回答“选哪台 RS”，转发模式回答“交给这台 RS 的包长什么样、回程经过谁”，网络拓扑回答“同一个接口还是两个接口、经过哪些网段”。同一个调度算法可配不同模式，单双臂也不等于某种模式。选择模式时先让网络同事画回程。回程绕开 DPVS 时，它无法执行必须由它完成的逆转换。

在 `src/ipvs/ip_vs_conn.c` 里找 `conn->packet_xmit` 赋值。NAT、FNAT、SNAT 绑定了两个方向的函数，DR 与 TUN 只有请求侧的相应函数。进入 `src/ipvs/ip_vs_xmit.c` 后再按地址族分派，`__dp_vs_xmit_fnat64` 与 `__dp_vs_out_xmit_fnat46` 说明这里的 NAT64 是跨地址族 FNAT 分支。阅读代码时把它和五种基础 fwdmode 分开记。

| 场景 | 典型请求到达 RS 时 | 应答谁负责 | 最需核对的条件 |
|---|---|---|---|
| DR | CIP:CP → VIP:VP，目的 MAC 换为 RS 的 MAC | RS 使用 VIP 直返 | 同一可达二层，RS 本地持有 VIP，管理 ARP 响应 |
| TUN | 外层 IP 去 RS，内层仍是 CIP:CP → VIP:VP | RS 解封、接收 VIP 并直返 | 隧道接收、路由、MTU、VIP 和回程源地址 |
| NAT | CIP:CP → RIP:RP | 回 DPVS 还原 VIP:VP → CIP:CP | 后端必须把到客户端的回程交给正确 DPVS |
| FNAT | LIP:LP → RIP:RP | 回 LIP:LP，DPVS 同时恢复客户和 VIP | LIP 可达、本地端口池、反向查找、真实地址传递 |
| SNAT | 内部发起，源端点换成出口地址与端口，目标保持外部地址 | 外部应答到转换后的地址，DPVS 还原内部目的端点 | 出口选择、匹配规则、地址端口、反向状态 |
| FNAT64 | IPv6 客户访问 IPv6 VIP，后端看到 IPv4 LIP → IPv4 RIP | IPv4 回包依状态恢复到 IPv6 客户 | 双栈地址、路由、头长差、伪首部、ICMP 与 PMTU |

### DR 和 TUN 为什么能直返

以 DR 为例，客户端发给 VIP:443。DPVS 让 RS 作为二层下一跳，IP 层目标仍是 VIP。RS 需要在本机接收 VIP:443，若只监听 RIP:8443 就无法凭目的 MAC 让应用凭空收到端口 443。通常把 VIP 绑定在 RS 的逻辑接口上，限制 RS 对外争答 VIP 的 ARP，让请求按预期进入 Director。RS 直接使用 VIP 向客户回复。大响应节省了 Director 的出口带宽，同时意味着 Director 看不到完整的返回流量。

在 TUN 里，跨三层网络靠外层 IP 到达 RS，解封后的处理类似 DR。看 `dp_vs_xmit_tunnel` 的说明，它直接对报文构造隧道，不依赖预先创建的通用隧道设备。`__dp_vs_xmit_tunnel4`、`__dp_vs_xmit_tunnel6`、`__dp_vs_xmit_tunnel_6o4` 对应不同地址族组合。它们没有 VXLAN 二层段标识。若业务要求多个重叠租户共用 RS，上述两种方案还得让 RS 知道其接收上下文。

### NAT、FNAT 和 SNAT 为什么都需要回程

**NAT** 的示例发送包为 `192.0.2.23:53124 → 10.0.0.11:8443`。RS 对客户回包时若走了另一台普通网关，客户端看到的源地址可能不符合连接期待，或根本不可达。验证不能只确认 RS 收到 SYN。

**FNAT** 把源也换为 `10.0.0.200:40002`，RS 可直接应答到这个地址，网络部署通常更容易。代价是后端只能从额外机制得知原地址，且每个后端方向上都消耗可复用条件受限的端口资源。客户到不同 VIP 的连接最终可能竞争同一组 RS 和 LIP，估算时按真正共享资源的范围合并。

**SNAT** 适用于内部主动发起。比如 `10.0.0.23:53124 → 198.51.100.11:443` 变成 `192.0.2.200:40002 → 198.51.100.11:443`。在代码里对照 `DPVS_FWD_MODE_SNAT` 创建 tuple 的分支，不能把变量名 inbound 一律解释为“第一份请求”。查阅 `dp_vs_redirect_init` 会发现它选取的登记方向也不同。

### 地址族转换多付出的工作

FNAT64 正向将 IPv6 网络头换成 IPv4，反向又需腾出空间恢复 IPv6 头。源、目的地址宽度，EtherType，TTL / Hop Limit，网络层长度字段，传输层伪首部校验，路由与邻居协议均会变化。两个方向的查表键甚至可能具有不同 AF。阅读 `src/ipvs/ip_vs_nat64.c` 时同时打开 `src/ipvs/ip_vs_xmit.c`，找到转换之后何处重新取头部指针。首期 VXLAN 选择同族 FNAT 可以独立验证域隔离，后续再做内外层地址族的组合矩阵。

<a id="ch08"></a>

## 08 后端怎样知道真实客户地址

`getpeername`、抓包看到的 IP 源地址、业务日志里的真实地址可能来自不同层次。FNAT 送到 RS 的线上源地址为 LIP。以下机制把原始客户信息另送给 RS。选择时先确认应用、RS 内核和中间网络各能理解什么。

| 机制 | 信息在哪里 | RS 需要什么 | 先读哪里 |
|---|---|---|---|
| TOA | TCP 私有选项，项目文档指定 opcode 254 | 匹配的 `kmod/toa`，跨族场景另核对 API | `tcp_in_add_toa` |
| UOA | IPv4 私有选项，或 option protocol，协议号 248 | `kmod/uoa` 与应用查询接口，路径需支持相关格式 | `src/ipvs/ip_vs_proto_udp.c` |
| PROXY protocol | 传输层载荷开头，v1 文本支持 TCP，v2 二进制支持 TCP/UDP | 明确开启解析的应用或反向代理 | `src/ipvs/ip_vs_proxy_proto.c` |

### 怎样读 TCP 的真实地址处理

定位 `tcp_fnat_in_handler`。SYN 请求分支处理时间戳和初始化序号。函数用 ACK 值与 `fnat_seq.fdata_seq` 等条件定位插入时机，按 `pp_version` 走 PROXY protocol 或 TOA。不能假定每一个 SYN 都恰好带上 TOA。读到插入失败时还要继续往下看，可能清理 TCP 选项空间重试，或记录错误继续处理。服务可用和真实地址可用应分别验收。

TOA 受 TCP 最多 60 字节头部、已有选项、MTU 与缓冲区可用空间限制。项目附有 RS 侧内核模块。普通同族场景可通过内核对应用呈现原始客户信息。FNAT64 下文档要求应用额外通过 `getsockopt` 和 `TOA_SO_GET_LOOKUP` 取得 IPv6 客户地址。早期 ACK、携带数据首包、首包重传、接近 MTU 的包都值得测。

PROXY protocol 会增加应用载荷字节数。以 TCP 为例，若在原数据之前插入 Δ 字节，后端对这一段之后的数据的确认值也会多出相应字节。要使两个端点的序号空间自洽，需追踪序号、ACK、SACK、重传与首包判定。可从 `tcp_in_add_proxy_proto`、`proxy_proto_insert` 和 `tcp_in_adjust_seq` 追下去。启用 TLS 时接收端要先消费 PROXY 头再处理 TLS 握手。对方没开启解析，TCP 可以握手成功但应用首包失败。

### UDP 的风险不同

UOA 有 ipo 和 opp 两种模式。接收方需要在收到数据后及时通过 `UOA_SO_GET_LOOKUP` 查询。上游默认发送尝试上限为 3，实际配置看 `uoa_max_trail` 等关键字。UOA 发送期会设置 `DPVS_CONN_F_NOFASTXMIT`，状态切换时可能清除此位。**若扩展也用同一位禁止隧道快路，要把禁用原因独立表示或检查所有清位点**，避免 UOA 结束意外打开尚未验证的出口。

UDP PROXY v2 分支检查 `pp_sent`。本版在尝试插入后设置该标记，源码注释也提到插入失败和首个数据报丢失的处理问题。用应用侧统计核对缺失率。客户端地址传递失败时应按业务要求明确定义降级策略。

### 在多租户环境中做选择

若应用已有可信的 PROXY protocol 接收端，先用明确版本做端到端测试。只有来自受信任前置代理、且协议约定清晰的链路才应考虑接纳已有客户信息。若应用无法改造，再评估 TOA/UOA 与目标内核兼容性。任一方案都不自动携带经过本机验证的租户身份。即使两台 RS 都记录到同一个 CIP，也不能用它推断所属 VNI。保留域、服务 ID 与连接关联标识以便对照。详见[项目原始客户地址文档](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/client-address-conservation-in-fullnat.md)。

<a id="ch09"></a>

## 09 调度算法、持久化和连接状态

`src/ipvs/ip_vs_sched.c` 的 `dp_vs_sched_init` 注册了六种调度器。给新流挑选 RS 时从 `svc->scheduler->schedule` 间接调用。先做一个思想实验，同一用户打开 100 个 HTTP/2 请求却只有一条 TCP 连接。只要映射仍然存在，调度器至多在建立这条连接时负责挑选后端，靠轮询无法把这 100 个请求分到 100 台服务器。

| 算法与文件名后缀 | 真实选择依据 | 使用时要验证什么 |
|---|---|---|
| rr | 在可用目的中循环选择 | 观察足够多的新连接。多核游标独立，合计不保证严格交替 |
| wrr | 根据权重、最大权重、公约数和游标轮询 | 3 比 1 指的是长期选择比例。连接时长不等时流量未必按比例分布 |
| wlc | 比较 (256 × 活跃数 + 非活跃数) / 权重 | 当前核可见连接负担不等于后端 CPU 使用率、请求队列或延迟 |
| fo | 优先选择可用且未过载的最高正权重目的 | 故障切换语义，主用节点可能承担大多数流量 |
| conhash | 一致性哈希环，常用源 IP，另有老式 qid 路径 | 共享公网出口会汇聚许多用户，观察热点与扩缩容迁移量 |
| mh | Maglev 查表，源地址为基础，可选源端口和 fallback | 读实际服务标志。节点集合、顺序、权重或配置不一致会影响结果 |

例如 A 权重 2、活跃 10、非活跃 20，B 权重 1、活跃 6、非活跃 0。WLC 对 A 的估算值是 1290，B 是 1536，因此 A 虽然活跃连接更多，仍可能被选中。源码以交叉乘法比较。这个公式是项目实现细节，不能把它当作通用容量公式。

### 三层亲和性

**同一条连接**由连接表维持。**不同连接到相同后端**可以靠 `-p` 持久化模板或基于源的哈希。**同一条流到相同 DPVS 节点**取决于上游 ECMP 等机制。三层分别失效会产生不同症状。哈希稳定不能恢复丢失的 LIP、端口或序列号偏移。

持久化路径进入 `dp_vs_sched_persist`，按源掩码等生成模板条件，通过 `dp_vs_ct_in_get` 查全局模板表。模板存在并且后端有效时，新连接可复用该后端。实际的数据连接仍独立创建。修改权重为零、撤掉后端、模板过期和强制回收是不同动作。检查 `expire_quiescent_template`、服务的相关标志与当前实现，测试老连接、同一源的新连接和全新客户三组行为。

### 协议状态为什么重要

TCP 状态表在 `ip_vs_proto_tcp.c`，用报文方向、标志和旧状态决定新状态。普通 FNAT 可能调整序列号和 TCP 选项。启用 SYN Proxy 后，DPVS 先处理客户侧握手，再组织与后端的握手，缓存必要的 ACK 并衔接序号空间。抓包时要注明是否启用。新增租户身份也要覆盖合成的 SYN、重传、超时 RST 及关联 ICMP，不能只覆盖网卡 RX 包。

UDP 没有 TCP 握手。DPVS 为普通转发维护带超时的流记录，可区分 ONEWAY 与 NORMAL。`ip_vs_proto_udp.c` 初始表的两项为 300 秒，`conf/dpvs.conf.sample` 把 ONEWAY 覆盖为 60 秒。评估传感器上报、DNS 与双向游戏时应分别考虑间隔、回程和端口占用。单包调度有自己的适用条件，不能假设任何 UDP 会话都能省略反向状态。

IETF QUIC 客户端迁移可能改变 IP 和源端口。`--quic` 路径用 `quic_parse_server` 解析约定格式的 DCID，再尝试 `quic_schedule`。RS 必须配合 [CID 格式](https://github.com/iqiyi/dpvs/blob/v1.10.2/include/ipvs/quic.h)。`conhash` 的 qid 针对早期 Google QUIC，代码注明已过时。多租户场景中，即使 CID 能提示 RS，也只能在已确定的租户服务集合内匹配。

`ip_vs_proto.c` 还注册了 SCTP、ICMP 和 ICMPv6。注册处理器只证明有相应协议入口，不代表所有模式的状态转换、真实地址、分片和重定向组合都同样可用。用单独的功能矩阵逐项验证。

<a id="ch10"></a>

## 10 网络栈、虚拟接口和例外路径

### 字节从哪一层开始

读源码时在每个函数旁写下“当前 `mtod` 指向什么”。`lcore_process_packets` 进入时通常指向以太网头。`netif_deliver_mbuf` 用目的 MAC 判断 HOST、广播、多播或 OTHERHOST，并重用 `packet_type`。`netif_rcv_mbuf` 处理 VLAN 等逻辑，记录 L2 长度并用 `rte_pktmbuf_adj` 去掉以太头，才调用相应的协议处理函数。`ipv4_rcv` 入口期望当前字节就是 IP 头。`ipv4_local_in_fin` 给本地协议处理器前还会移去 IP 头。

```text
Ethernet → [可能有 VLAN] → IPv4 → PRE_ROUTING
                                  ├─ IPVS 接管 → 模式专属转发
                                  └─ 继续 → ipv4_rcv_fin → 路由
                                              ├─ LOCAL_IN → 本地协议
                                              ├─ FORWARD → 普通转发
                                              └─ 按返回值处理例外或丢弃

FNAT 常规发送 → LOCAL_OUT → ipv4_output → POST_ROUTING
                → ipv4_output_fin2 → neigh_output → netif_xmit
                → netif_hard_xmit → 逻辑设备 op_xmit 或物理 TX
```

这是常见路径。快速转发能直接到 `netif_xmit`，不能期待所有流量都经过 `POST_ROUTING`。`netif_rcv(dev, eth_type, mbuf)` 只查类型并调用已注册处理器，它不会替你完成一遍物理口的完整二层解析。把还含有内层以太头的 VXLAN 载荷直接交给 IPv4 处理器会错位。

### 用户态 hook 的返回值契约

| 返回值 | `src/inet.c` 中的后续动作 | 新扩展应如何处理 mbuf |
|---|---|---|
| INET_ACCEPT | 继续下一个 hook，最后调用 okfn | 仍交由现有链路处理 |
| INET_STOP | 停止后续 hook，调用 okfn | 不自行释放 |
| INET_REPEAT | 再执行当前 hook | 必须有条件收敛 |
| INET_DROP | 框架释放 mbuf | 自己不要提前释放同一份 |
| INET_STOLEN | 框架认定已被接管 | 接管方负责消费、转交或释放 |

普通 C 函数的 `EDPVS_*` 与上表属于不同语义。特别检查转交失败分支。`dp_vs_redirect_pkt` 成功入队返回 STOLEN，失败返回 DROP。快速发送函数的注释说明 `netif_xmit` 调用会消费 mbuf，即便发送失败也不能再用同一缓冲走慢路径。

### 路由、邻居和虚拟设备

`route4_input` 做本地或网络路由判断，`route4_output` 先找本地再找网络。路由决定出口、下一跳和 MTU。邻居子系统将下一跳 IP 映射到链路层地址。首次解析会暂存待发包，解析成功再发，队列也可能已满。IPv4 走 ARP，IPv6 用 NDP。`src/ipv6/route6.c` 下还有 hlist 和 LPM 路径，切换地址族绝非简单把 32 位地址换成 128 位。

VLAN 以标签区分同一物理链路上的逻辑网络。Bonding 聚合物理链路。IPIP、GRE 演示如何创建虚拟设备、查找隧道、注册收发回调。KNI 把特定流量交给 Linux，供路由协议、探测或诊断使用。v1.10 采用 virtio-user 方案，配置名仍有 KNI。物理口、逻辑口、Linux 设备可能分别有自己的地址和路由。多租户部署要决定哪些内层流量允许进入哪个内核接口，避免未处理的租户包进入共用管理域。

TC 可以在入口和出口分类、排队、整形或丢弃。参考 [TC](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/tc.md) 与 [IPset](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/IPset.md)。外层限速约束隧道总体流量，内层限速才容易区分租户服务。明确每个统计点算内层字节还是含封装的线速字节。

<a id="ch11"></a>

## 11 从硬件选型到启动进程

### 固定可重复的基线

v1.10 系列的官方推荐是 DPDK 24.11。v1.9 对应 20.11，v1.8 对应 18.11。不要把旧版 DPDK KNI 模块安装说明挪到 24.11。选择 Linux 主机或受控虚拟机，先确保有独立管理通道。给数据口换驱动可能立即中断管理连接。Mellanox/NVIDIA mlx5 等采用分叉驱动，按 PMD 文档配置，不照搬其他网卡解绑步骤。

```bash
git clone --branch v1.10.2 --depth 1 https://github.com/iqiyi/dpvs.git
cd dpvs
git rev-parse HEAD
lscpu -e=CPU,CORE,SOCKET,NODE
lspci -nnk
grep -E 'Huge|MemTotal' /proc/meminfo
mount | grep hugetlbfs
bash scripts/dpdk-build.sh -h
```

DPDK 常见依赖有 GCC、Meson、Ninja、Python 与 pyelftools、pkg-config、NUMA 开发库。DPVS 和随附工具还可能需要 automake、popt、libnl、OpenSSL 等开发包。`config.mk` 中 `CONFIG_DPVS_AGENT` 默认 n，编译 Go 工具时再开启，按两个 `go.mod` 准备工具链。硬件同样要核对 RX/TX 队列数、RSS 支持字段、`rte_flow` 实际匹配与 QUEUE 动作、隧道卸载、最大帧长及 NUMA。网卡能被 DPDK 探测到只说明第一步成功。

### 构建与参数核对

获取 [DPDK 24.11 源码](https://fast.dpdk.org/rel/dpdk-24.11.tar.xz) 并按网卡和功能审阅 `patch/dpdk-24.11/`。例如 ixgbe 的流规则可能依赖随附补丁。下面用绝对前缀和独立构建目录演示，假定已在 DPVS 根目录解压出 `dpdk-24.11` 并应用需要的补丁。示例显式指定 libdir 避免不同发行版的 lib64 差异。

```bash
P="$PWD/dpdk-local"
meson setup dpdk-build dpdk-24.11 --prefix="$P" --libdir=lib
ninja -C dpdk-build
ninja -C dpdk-build install
export PKG_CONFIG_PATH="$P/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
export LD_LIBRARY_PATH="$P/lib:${LD_LIBRARY_PATH:-}"
pkg-config --modversion libdpdk
make -j4
make install
ls bin
```

检查 `src/dpdk.mk` 与 [官方构建说明](https://github.com/iqiyi/dpvs/blob/v1.10.2/README.md)。网卡驱动、特定 PMD、内核模块等额外编译参数依主机决定。先按 NUMA 节点规划大页和 CPU。把网卡、使用它的核与 mbuf 池放在同一 socket 上，再测跨 socket 的代价。不要把示例的大页数直接视作最低要求。

使用 `conf/dpvs.conf.sample` 的双端口布局。检查 `global_defs`、`netif_defs`、`worker_defs`、`ipvs_defs` 和 `sa_pool`。第一次逻辑验证可压缩到一主核、一转发核，两个端口各自的 RX/TX 队列数都设 1，转发核在两个端口都负责队列 0，去掉其他 worker 的引用。无硬件规则支持的单转发核实验可设 `sa_pool/flow_enable off`。保留多核时须验证回程归属。CPU 物理映射由 EAL 参数控制，以启动日志打印值为准。

```bash
# 在 bin 目录中核对本版参数。下例假定已准备好 /etc/dpvs.conf。
./dpvs --help
./dpvs -- --help
# 以下 PCI 地址与可用 CPU 仅是示例，替换为已确认的实验设备
./dpvs -- -a 0000:06:00.0 -a 0000:06:00.1 -l 2-3
```

新开终端执行 `./dpip link show` 确认链路、MAC、队列和端口顺序。`dpdk0` 与 `dpdk1` 取决于实际枚举，不能凭接口名称推断内外网。容器也需要正确的设备、大页、CPU、权限和 IPC 路径，见 [容器示例](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/containerized/README.md)。官方将该示例定位为实验性方案。

<a id="ch12"></a>

## 12 在隔离网络验证双臂 FNAT

先确保网络里没有同名地址、路由、VS 或共享 LIP，且没有另一个配置控制器覆盖实验。使用两个独立二层网段。客户端 `192.0.2.23/24` 可直接到外口 `dpdk1`，后端 `10.0.0.11/24`、`10.0.0.12/24` 可直接到内口 `dpdk0`。为便于看懂字节，这次使用明文 HTTP 测试，端口 443 只是数字。后续 TLS 测试应使用相应证书与 HTTPS 服务。

### 先让两台 RS 返回自己的名字

在两台后端各自的空测试目录运行以下命令，将第二台的标识改为 RS2。只在隔离测试网监听，`--bind` 改成对应本机地址。

```bash
printf 'RS1\n' > index.html
python3 -m http.server 8443 --bind 10.0.0.11
```

在与后端相通的测试机先直连两台 RS 确认响应。在 Director 的 `bin` 目录运行以下一次性配置。使用 DPVS 随附的命令，`-A` 新建 VS，`-a` 新增 RS，`-b` 指定 FullNAT。普通发行版自带的 ipvsadm 通常操作内核 IPVS。

```bash
./dpip addr add 192.0.2.100/32 dev dpdk1
./dpip route add 192.0.2.0/24 dev dpdk1
./dpip route add 10.0.0.0/24 dev dpdk0
./ipvsadm -A -t 192.0.2.100:443 -s rr
./ipvsadm -a -t 192.0.2.100:443 -r 10.0.0.11:8443 -b
./ipvsadm -a -t 192.0.2.100:443 -r 10.0.0.12:8443 -b
./ipvsadm --add-laddr -z 10.0.0.200 -t 192.0.2.100:443 -F dpdk0
./dpip -s addr show
./dpip route show
./ipvsadm -ln
./ipvsadm -G
```

`dpvs_add_laddr` 建立带 SAPOOL 属性的地址并关联服务。两步结果都要看。客户端用独立进程发起新连接，禁用环境代理，避免被连接池与代理影响判断。

```bash
for i in 1 2 3 4 5 6; do
    curl --noproxy '*' --connect-timeout 3 --max-time 5 http://192.0.2.100:443/
done
```

**验收**。两台后端都应有机会出现，多个核各自轮询时不保证严格交替。客户端对端始终是 VIP。内侧收到的 IP 源地址应是 LIP，真实客户传递模块可能改变应用层看到的地址。`40002` 是演算值，不保证真实分配。执行 `./dpip neigh show` 检查双方 MAC，再对比 `./ipvsadm -ln --stats --exact` 和 `./dpip -s addr show` 前后增量。普通 HTTP 很快关闭，瞬时连接数为 0 不能证明没有转发。

### 恢复实验前的状态

先停止测试请求、等待连接排空，确认以下对象都只属于本次测试。逐条检查返回值，已存在的共享网段路由、VIP、LIP 应保留。两台 RS 的测试服务可用 Ctrl+C 结束。

```bash
./ipvsadm --del-laddr -z 10.0.0.200 -t 192.0.2.100:443 -F dpdk0
./ipvsadm -d -t 192.0.2.100:443 -r 10.0.0.11:8443
./ipvsadm -d -t 192.0.2.100:443 -r 10.0.0.12:8443
./ipvsadm -D -t 192.0.2.100:443
./dpip route del 10.0.0.0/24 dev dpdk0
./dpip route del 192.0.2.0/24 dev dpdk1
./dpip addr del 192.0.2.100/32 dev dpdk1
```

配置来自 [双臂示例](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/tutorial.md#simple-fnat) 与 [管理工具](https://github.com/iqiyi/dpvs/blob/v1.10.2/tools/ipvsadm/ipvsadm.c)。此处为静态核对后的实验步骤，未在目标网卡执行。

<a id="ch13"></a>

## 13 配置管理、健康检查与高可用

### 谁负责什么状态

`dpvs.conf` 负责进程及数据面基础配置。`<init>` 标注启动期项，部分其他配置可在 SIGHUP 时重读。应检查字段实际注册的类型。dpip 操作地址、路由、邻居、设备及 TC，ipvsadm 操作 VS、RS、LIP 和服务参数。命令下发的是运行时状态，重启恢复要有明确来源。避免脚本、keepalived 和 Agent 同时写同一组对象。

随附的 keepalived 经过 DPVS 适配，可管理服务、探测 RS 并使用 VRRP。Go 方案由 [dpvs-agent](https://github.com/iqiyi/dpvs/blob/v1.10.2/tools/dpvs-agent/dpvs-agent-api.yaml) 提供 HTTP 控制入口，[healthcheck](https://github.com/iqiyi/dpvs/blob/v1.10.2/tools/healthcheck/README.md) 轮询配置和执行检测。后者把 VIP 地址称作 VA，把协议与端口对应的服务称作 VS，把单台后端的探测器称作 Checker。它支持 TCP、UDP、ping、udpping、HTTP/HTTPS 等方式，可根据聚合结果调整后端权重或执行地址与路由相关动作。探测 IP 相同的两租户后端时，探测流量也必须进入各自的网络域。

### 主动检查、被动检查与排空

主动 TCP connect 只能证明某条路径和端口可建立连接，应用级检查还要判断业务响应。被动 `dest-check` 借助真实流量观察握手或 UDP 双向状态，失败后暂时抑制目的。worker 报告 UP/DOWN，主核通知各核关闭或重开调度。没有流量就难以及时感知。**单向 UDP 服务不能按这个双向判据判断健康**。详细条件见 [被动检查文档](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/dest-check.md)。

计划下线 RS 时，先控制新连接选择，再观察活跃、非活跃和模板、确认是否启用了强制过期。排空需要明确长连接的最长等待及客户端重试策略。主动健康检查仍可能把人工置零的权重恢复，因此维护状态必须与控制器协调。

### 主机可用性和已有连接是两个指标

VRRP 可让备用节点接管 VIP。ECMP 让多台 Director 同时通过路由宣告吸收流量。上游路由变化会改变流到达的节点。备机配置、VS 名单和权重一致，无法据此推导出相同的连接表、已占用 LIP 端口、序号偏移、定时器和租户出口。项目 [FAQ](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/faq.md#high-avail) 也提示升级和切换会影响现有连接。

发布演练应分别计量新连接恢复时间、旧连接存活比例、剩余节点承载能力、路由撤回和重新加入耗时。多租户 VTEP 还要记录对端映射何时收敛、各实例使用的 LIP 是否可区分、撤销租户期间如何处理已在路上的报文。若需要跨机保活，明确另立状态复制或流量排空设计，不能把本机 redirect 当成跨机同步。

<a id="ch14"></a>

## 14 观测、容量与故障定位

### 看指标之前先定义口径

PPS 衡量包处理量，CPS 衡量每秒新建连接，CC 衡量并存的状态数量，bit/s 衡量带宽，QPS 更贴近应用请求。一次请求可以使用多个包，多次请求可以复用一条连接，同一个包也可在入口和出口各计一次。把两个接口的包数直接相加会改变口径。稳态下平均在表记录约等于新建速率乘平均在表时间，尾部关闭状态、重试与超时也占资源。

| 观察点 | 检查方式 | 典型解释 |
|---|---|---|
| 端口与核 | `./dpip -s link show`、`./dpip -s link show cpu` | 看各核收发差异、imissed、缓冲不足和错误计数 |
| 地址、路由、邻居 | `./dpip -s addr show`、`./dpip route show`、`./dpip neigh show` | 地址是否就绪，端口池是否分配失败，下一跳是否解析 |
| VS、RS | `./ipvsadm -ln --stats --exact` | 两次采样差除以间隔估计速率，配置变更或计数回退要切断采样区间 |
| 连接与 LIP | `./ipvsadm -lnc`、`./ipvsadm -G` | 小规模实验核对双向端点，大表全量导出可能干扰业务 |
| 进程与消息 | 启动日志、msg timeout、worker loop 耗时 | 控制动作超时可能来自转发核长循环、主核阻塞或消息队列压力 |

可用 `dpdk-pdump`、对端抓包、镜像口，或按 [调试章节](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/tutorial.md#debug-dpvs) 临时打开 forward2kni。复制全量流量有开销，测性能前恢复。TX 卸载前的本地抓包可能看到尚未填好的校验和，应与对端接收结果交叉验证。

### 按最后一个可证实的位置定位

1. 没有外口 RX。检查 VIP 可达性、上游路由、MAC、端口枚举、VLAN 和队列绑定。
2. 有 RX，VS 计数不动。核对包是否属于本机、协议和端口、IP 分片、ACL、服务状态与控制面副本。VXLAN 先确认外层是否在进入普通 UDP 调度前被正确接管。
3. 有服务命中，后端没有请求。看 RS 可用性、LIP 池、路由、邻居、MTU、内外层目标 MAC 与 TX 丢弃。
4. 后端收到请求但客户端超时。先看 RS 是否发回 SYN+ACK，再查回程 VNI、LIP、owner 核、redirect、反向连接键和客户端侧路由。单核好、多核偶发失败时优先核对分流。
5. 首包通，后续包失败。检查快速路径缓存是否绕过封装、租户字段是否被重置、邻居或 VTEP 变更后缓存是否更新。
6. 小包通，大包失败。比较内外 MTU，检查 DF、PMTU、MSS、UDP 长度、分段和校验和卸载。不要依赖 IPVS 为分片 TCP/UDP 完成透明重组。

### 官方性能数据应怎样读

[官方测试](https://github.com/iqiyi/dpvs/blob/v1.10.2/test/release/v1.9.2/performance.md) 来自 **v1.9.2**，机器使用 Xeon E5-2650 v4、双路、每路 12 个物理核、Intel X540 10GbE。另一台机器以 dperf 分隔客户端和 RS。TCP 使用 1 字节载荷、FullNAT、RR、关闭 SYN Proxy。8 个转发核测得 106 万 CPS 与约 794.9 万在表连接。10 核为 124 万 CPS，16 核为 107 万。报告讨论了共享竞争和跨 NUMA 访问。UDP 的另一组 1 字节载荷测试在 4 核入口约 920 万 PPS，8 核约 945 万 PPS，关闭了 UOA。

这些数字没有测 VXLAN。自己的报告至少包含基线 FNAT、仅解封、双向封装、增加租户查表、跨核重定向、打开硬件卸载六组。记录 CPU 型号与频率、NUMA、网卡与驱动、包长分布、单向与双向口径、租户数和热点比例、各核 PPS、CPS、丢包、P50/P99/P99.9、内存、跨核比以及配置生效延迟。把性能提升与隔离回归测试放到同一份发布检查里。

<a id="ch15"></a>

## 15 现有隧道代码能复用到哪一步

### 用四个问题验证一个功能是否存在

先在与手册匹配的 Git 工作区执行这些只读搜索。可以在 IDE 全局搜索相同符号。先看注册入口，再追运行时有没有调用，最后看工具与配置能不能把它实例化。

```bash
git grep -inE 'vxlan|vtep' -- src include tools/dpip
git grep -nE 'gre_init|ipip_init|ip_tunnel_(rcv|xmit)' -- src
git grep -nE 'vlan_xmit|netif_rcv_mbuf|netif_deliver_mbuf' -- src
git grep -nE 'mbuf_userdata_reset|MBUF_FIELD|NOFASTXMIT' -- include src
```

在这一版，第一行在所查目录仅命中 `include/conf/ip_tunnel.h` 的 `TUNNEL_F_VXLAN_OPT`。它是一个标志位。`src/ip_tunnel.c` 中的 `ip_tunnel_init` 注册 IPIP 和 GRE。继续看 `src/ipip.c`，可以看到通过外层 IP 协议号到本地处理函数的机制。没有查到可供部署的通用 VXLAN VTEP 收发与 VNI 隔离实现。依赖库能识别 VXLAN 报文类型、网卡能匹配隧道，都无法单独证明业务层按 VNI 选服务和连接。

| 读哪个实现 | 它能教会你什么 | 照搬时会遇到的区别 |
|---|---|---|
| `src/ipvs/ip_vs_xmit.c` 的 `dp_vs_xmit_tunnel` | IPVS 的转发方法按已选 RS 封装 | 这里已经选完服务与连接。VTEP 要在此之前区分租户 |
| `src/ip_tunnel.c` 的 `ip_tunnel_rcv` | 如何转到逻辑设备、重设来源并重新分派 | 这里向 `netif_rcv` 提交的是 IP 负载。VXLAN 内还有完整以太网头 |
| `ip_tunnel_xmit` | 外层流、外层路由及隧道 MTU 处理 | VXLAN 还要决定内层 MAC、VNI、远端 VTEP 和 UDP 端口 |
| `src/vlan.c` 的 `vlan_xmit` | 虚拟端口的输出回调和底层设备关系 | VLAN ID 的范围、标签位置和网卡剥离语义均不同 |
| `src/netif_flow.c` | 如何将业务规则翻译为 PMD 能力 | 匹配 outer/inner、RSS、解封装、mark 的组合依赖驱动与固件 |
| `src/kni.c` | 用户态与 Linux 之间的交付 | 进入同一内核网络空间可能让重叠地址重新混合 |

### 沿着 mbuf 再走一遍

试看一份未经硬件解封、无 VLAN 的 IPv4 VXLAN 帧。下表采用接收方向的逻辑偏移。各层取指针都要相对当前 data 起点。若 NIC 已经剥去特定头部，先将它的标记与数据归一化。

| 到达位置 | data 起点 | 最容易忘掉的字段或副作用 |
|---|---|---|
| RX burst 后 | 外层以太头 | NIC 可能写入 packet_type、RSS、checksum、VLAN 等元数据 |
| `lcore_process_packets` | 外层以太头 | 物理入口、bond、TX 字段初始化，redirect 也可能经过这里 |
| `netif_deliver_mbuf` | 外层以太头 | 按本机 MAC 等重新分类，`packet_type` 可改作 `ETH_PKT_HOST` 等语义，考虑 KNI copy、TC |
| `netif_rcv_mbuf` 交给协议处理函数 | 外层 IPv4 头 | 已经剥去以太头，`l2_len` 仍可能记录原长度 |
| `ipv4_rcv` 到 PRE_ROUTING | 外层 IPv4 头 | 长度和头部校验，`mbuf_userdata_reset` 清除用户元数据 |
| **拟新增** 外层 hook 消费后 | 内层以太头 | 外层 IPv4 无选项时再移除 36 字节，不能重复移除外层 14 字节 |
| **拟新增** 内层 L2 输入 | 内层 IP 或 ARP | 重新按本段 MAC 分类，重新识别 EtherType，内层接口身份已知 |
| 再次进入 `ipv4_rcv` | 内层 IPv4 头 | 用户字段会再清一次。进入内层 hook 前必须能恢复域 |
| `ipv4_output_fin2` / `neigh_output` | 通常先是内层 IP 头 | 输出侧可能把 `packet_type` 当作 EtherType。正常邻居输出再补以太头 |
| `netif_hard_xmit` 的 `op_xmit` 分支 | 应已是完整内层以太帧 | NO_ARP 等分支可能直接发送，必须明确定义谁负责补头 |

关键源码位于 [二层收包](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/netif.c#L2407)、[IPv4 初始化](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipv4.c#L424)、[用户字段清理](https://github.com/iqiyi/dpvs/blob/v1.10.2/include/mbuf.h#L154)、[隧道接收](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ip_tunnel.c#L768)、[邻居输出](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/neigh.c#L634)。

`netif_rcv` 只按指定协议分派。`netif_deliver_mbuf` 是文件内静态函数。新模块不能凭一个外部声明就调用它。更稳妥的改法是在 `src/netif.c` 抽出受约束的内层二层入口，与原路径共享必要的解析和分类。哪些入口会采样、算流量、执行 TC、上送内核，需要逐项标明内外各做一次还是仅物理口执行。

### 三种边界选择

1. **外部 VTEP**。Linux 或交换机维护隧道和二层到达性，按独立接口或实例把流量交给 DPVS。适合先验证通信和已有 FNAT。若解封后混入同一张表，租户信息就消失了。分实例还需独立队列、资源和控制端点。
2. **DPVS 软件 VTEP**。本书选择此方案，能完整演示单实例的重叠地址。代价在于需要贯穿控制面和许多数据表，必须对例外路径负责。
3. **NIC 加速**。将一部分匹配、标记或封装卸载。先定义软件的语义与基线，再比较硬件路径产出的内层数据和上下文是否一致。只有硬件解封而没有可反查的域标识时，应禁用该规则。

<a id="ch16"></a>

## 16 设计提案 · 明确 VTEP 和负载均衡的职责

> 沙箱网关项目请先读 [第 23 章](#ch23)。双侧 VXLAN 与 FullNAT 是通用教学案例。你的网关只在沙箱侧终止隧道，现有 LB 负责后端调度。

从这里开始，带有 `tenant`、`domain`、`segment`、`generation` 的新增对象、控制操作和示意函数均为设计建议。第 12 章可用于上游基线，这里的配置示意不能直接喂给现有 dpip。用户目标是多租户、按 VNI 隔离重叠地址或业务。以下选取**双侧 VXLAN、静态单播、IPv4 上的 TCP FNAT**作为能验证双向隔离的最小实验。上线范围仍需结合实际拓扑确定。

### 先分清五个概念

- **Underlay** 是 VTEP 之间的承载 IP 网络，关心外层下一跳、MTU、路由和 ECMP。
- **Overlay** 是包裹在隧道里的租户网络，租户看到自己的 IP、以太网和网关。**VTEP** 负责在两者之间封装与解封装。
- **VNI** 是 VXLAN 头中的 24 位网络标识。它通常表示一个二层段，可在不同受控网络中重用。一个租户可拥有多个 VNI。它本身不提供认证与加密。
- **Tenant** 表达资源所属、配置权限、计数和配额。**VRF** 表达路由表选择。**Segment** 表达二层转发范围。三者可存在一对多关系。
- **接收域 domain** 是本设计用于查表的内部身份，包含足以区分入段、业务作用域与该对象生命周期的信息。可用稳定小整数索引不可变对象，具体采用哪些字段取决于允许重叠的最小范围。

```text
                           本地 VTEP 198.51.100.10
前端 VTEP .21                 DPVS / TCP FNAT                后端 VTEP .31
  VNI 10001  ───────▶  A.front  →  conn A  →  A.back  ───────▶  VNI 20001
  VNI 10002  ───────▶  B.front  →  conn B  →  B.back  ───────▶  VNI 20002
  VNI 10001  ◀───────  A.front  ←  conn A  ←  A.back  ◀───────  VNI 20001
  VNI 10002  ◀───────  B.front  ←  conn B  ←  B.back  ◀───────  VNI 20002
```

| 接收入口 | 解析出的域 | 内层接收目标 | 新请求或返回动作 |
|---|---|---|---|
| 前端 .21 / 10001 | A.front | 192.0.2.100:443 | 选 A 的 VS、RS 和 LIP，去 A.back |
| 前端 .21 / 10002 | B.front | 192.0.2.100:443 | 选 B 的 VS、RS 和 LIP，去 B.back |
| 后端 .31 / 20001 | A.back | 10.0.0.200:40002 | 查连接 A 的反向键，去 A.front |
| 后端 .31 / 20002 | B.back | 10.0.0.200:40002 | 查连接 B 的反向键，去 B.front |

外层 .21、.31 均在 198.51.100.0/24 内。这些文档地址仅作演示。一个域可配置多个合法的对端，移动时需明确入站接纳和出站选择策略。不可把上一次收到的源 VTEP 无条件学成租户出口。首版在配置中声明内层网关 MAC、下一跳 MAC、前后端远端 VTEP 与本地可接收的 IP。对端也需知道 VIP、LIP 和客户端或网关的二层到达关系。可以两端都静态配置，后续逐步实现有作用域的 ARP 代理与学习。

### FNAT 必须完成的四次变换

```text
① 收  outer .21 → .10  VNI 10001  inner 192.0.2.23:53124  → 192.0.2.100:443
② 发  outer .10 → .31  VNI 20001  inner 10.0.0.200:40002 → 10.0.0.11:8443
③ 收  outer .31 → .10  VNI 20001  inner 10.0.0.11:8443   → 10.0.0.200:40002
④ 发  outer .10 → .21  VNI 10001  inner 192.0.2.100:443  → 192.0.2.23:53124
```

把 10001 和 20001 同时换成 10002 和 20002 就得到 B。外层源、目的 IP 一样，内层字段也一样。若与 RS 接口约定了 TOA、PROXY protocol 或重写 TCP 序列号，测试时还要检查相关选项和数据长度。第一阶段固定一个 RS，记录这一构建在 TCP FNAT 下的默认 TOA 行为，暂不额外启用 PROXY protocol。每次只改变一个条件。

### 最小闭环的边界

首版只接收配置过的本地单播 VTEP 目的地址、入口范围、对端和 VNI，限定无内层标签、无分片、无 IP 选项、无嵌套、单转发核、静态下一跳。将内层目的 MAC 限于本段本机接收集合，内层仅支持定义好的 LB 业务。未知单播、广播、组播合称 BUM，初版不泛洪。若只实现静态邻居，必须同时安排对端静态解析，避免第一步就卡在 ARP。尚未支持的流量要可计数、明确拒绝或交给已隔离的处理路径。不能为方便调通让它泄入默认租户。

选用这一范围是为了先证明最难的重叠回程。完整二层交换还需要 FDB、MAC 老化和迁移、BUM 复制、环路处理。采用 EVPN 还涉及控制平面学习与撤销。它们都可以独立规划。若实际只做单臂前端 VXLAN，优先阅读第 19 章的共享后端约束。

<a id="ch17"></a>

## 17 设计提案 · 从外层 UDP 到内层 IPVS，再封回去

> 沙箱网关项目请先读 [第 23 章](#ch23)。双侧 VXLAN 与 FullNAT 是通用教学案例。你的网关只在沙箱侧终止隧道，现有 LB 负责后端调度。

### 报文字节与边界

```text
外 Ethernet | 外 IPv4 | UDP | VXLAN | 内 Ethernet | 内 IPv4 | TCP | payload
    14          20       8      8         14          20      ≥20      …
VXLAN 的 8 个字节（从 0 开始）
0          1   2   3      4   5   6       7
Flags      Reserved        VNI             Reserved
08         00  00  00     00  27  11      00       = 10001
```

按 [RFC 7348 第 5 节](https://www.rfc-editor.org/rfc/rfc7348#section-5)，I 位需为 1。发送时其他保留位为 0，接收按标准忽略保留位。默认目的 UDP 端口 4789，历史设备可能配置不同端口。发送源端口可基于稳定的内层流与域散列到动态范围，保持同流稳定并为 ECMP 提供熵。不要将外层源端口作为租户身份。推荐用显式字节操作解析三字节的 VNI，避免未对齐访问和位域布局差异。

```c
/* 示意。调用前确保 v 指向连续且已校验的 8 字节 VXLAN 头 */
uint32_t vni = ((uint32_t)v[4] << 16) | ((uint32_t)v[5] << 8) | v[6];
bool valid = (v[0] & 0x08u) != 0;
```

10001 对应十六进制 0x002711。为配置入口约定主机字节序，为线格式约定网络字节序。越界 VNI 在配置阶段拒绝，避免截断产生别名。是否开放 0 等特殊值由网络约定决定。VNI 有 24 位，`include/netif.h` 的 `NETIF_MAX_PORTS` 是 4096，`mbuf->port` 也有自身位宽与设备语义。不要直接把 VNI 写到 port。小规模可为每段分配受限的逻辑端口，规模化需要单独的域对象表。

### 钩子放在哪里

本版 `src/inet.c` 按优先级升序调用。`src/ipvs/ip_vs_core.c` 的 IPv4 PRE_ROUTING 上，`dp_vs_pre_routing` 为 99，`dp_vs_in` 为 100。若把外层当作普通 UDP 留到本地投递，可能已经进过 IPVS。候选方案是在 IPVS 之前注册一个只处理指定外层入口的 IPv4 hook，检查本地 VTEP 目的地址、协议、目的端口、物理网络作用域和处理阶段。普通非候选包继续原路径。端口在指定本地地址上要有唯一所有者，配置冲突在下发时拒绝。分片需要比读取 UDP 端口更早决定策略，非首片通常没有端口。首版可为专用 VTEP 地址拒绝分片并记录，避免影响共享地址的正常业务。

```text
以下为入口伪代码，函数名和返回值按语义表示
on_outer_pre_routing(m, input):
    if input.stage != PHYSICAL or not local_vtep_input(input, m):
        return ACCEPT
    if dedicated_address_fragment(m): return DROP
    if not udp_for_reserved_listener(m): return ACCEPT
    if not valid_outer_and_vxlan(m): return DROP
    binding = resolve(underlay, local_vtep, udp_dst, vni, remote_vtep)
    if not binding or not binding.admits_packet: return DROP
    if not pull_and_strip_checked(m, outer_ihl + 8 + 8): return DROP
    consume_inner_frame(m, binding)       # 接管成功与失败都由内层完成释放或转送
    return STOLEN                        # 外层调用者至此不再碰 m
```

此处的 input 是建议补充的上下文。上游 `include/inet.h` 中的 `inet_hook_state` 仅包含 hook 编号，不能直接从它取得设备和阶段。要结合入口和 mbuf 建立身份，或扩展传参。

校验要按顺序进行。确认 IP 长度充分、IHL 合法、分片政策、UDP 头在界内、UDP 长度与 IP payload 一致或按明确策略裁剪、VXLAN 头及最小内层帧齐全。校验和状态须分清外层和内层，接收标记未知时有软件路径。IPv4 外层允许 UDP 零校验和，非零时按标准验证。IPv6 外层以计算有效 UDP 校验和为基线，零校验和隧道有额外规范限制。重新解析内层时，不能把外层 RX checksum 良好当作内层也正确。`DROP` 让 hook 框架释放，若已自行消费必须返回 `STOLEN`。这一点可在 `src/inet.c` 的 `INET_HOOK` 实现处核对。

### 上下文怎样活过两次收包

`src/mbuf.c` 注册协议、路由、原始入口等动态字段。`mbuf_userdata_reset` 对 `dynfield1` 做清理。即便另申请动态字段也可能落在这个区域。复制、分段、重定向和报文再生成的行为必须一起审计。可选两种实现。

- **小规模验证**。由逻辑端口恢复 ingress domain。把标准初始化拆成清理和重建，在内层 IPv4 入口重建域，ARP 在 L2 入口直接拿域。对重新入队的报文要保证入口身份不被物理口覆盖。端口释放后晚到队列项仍须校验代际。
- **可扩展实现**。显式传入已校验的 `rx_context`，或使用定义清楚的独立私有区和访问函数。分配新 mbuf 时初始化，进入内层协议栈清理后写入，跨核携带稳定句柄并验证，clone/copy 时显式传播或重建。新造 ICMP、ARP 和重传包从连接或路由获得对应域。禁止将指向栈上临时结构的指针送入 ring。

```text
每包只读来源  ingress_domain + incarnation + ingress_port + stage
每次路由选择  egress_vrf + egress_segment + route_ref
每条连接      front_id + back_id + 双向 tuple + RS / LIP 绑定 + owner
每个域对象    tenant_id + segment + vrf + 合法入口集合 + 当前转发表版本
```

保持来源不可变，单独设置输出域。不要先覆盖包的唯一 VNI 再去反查客户端。切换到新的网络层时按原有协议释放旧路由引用，清理旧的头长、offload 标志和协议指针，再取得新指针。若外层尚未查路由，就无需凭空释放一份引用。

### 输出必须两次做出不同的路由决定

1. 正向从连接取得 A.back，FNAT 后以 RIP 查租户路由。确定本段内层源 MAC、下一跳内层 MAC，生成完整内层 Ethernet。回程同理以 A.front 和 CIP 查表。
2. 通过静态段映射，或按 `(segment, dst MAC)` 查 FDB 得到远端 VTEP。首版固定一个远端时可省略动态 FDB，仍要校验 MAC 可达性。
3. 在逻辑设备 `op_xmit` 或专用出口补 VXLAN、UDP、外层 IP。另按 underlay 路由查远端 VTEP，经过物理口邻居补外层 MAC。限制外层路由递归，不允许重新落到原隧道或被内层业务重新截获。
4. 再审计 FNAT 快路。`__dp_vs_xmit_fnat4` 与 `__dp_vs_out_xmit_fnat4` 均可尝试缓存设备和 MAC 的路径。首轮给 VTEP 连接设置 `DPVS_CONN_F_NOFASTXMIT`。稳定后按域、路由 / 邻居版本、对端和 MTU 做失效，并逐包比对快慢路的线格式。不要假定 POST_ROUTING 一定执行。

### 算清 1450 的来源

承载网络 IP MTU 1500，IPv4 无选项，内层无 VLAN，外层 IP 里需容纳 UDP、VXLAN 和内层 Ethernet。允许的内层 IP 长度为 `1500 − 20 − 8 − 8 − 14 = 1450`。普通 IPv4/TCP 无选项的负载上限为 1410。外层换成 IPv6 基本头时内层 IP 上限 1430。内层每个保留标签再减 4。外层二层帧限制需另算，包括物理链路对标签和 FCS 的定义。VTEP 不应自行分片外层 VXLAN 包。

发送前同时检查 headroom、整包长度、链路 MTU 和路径 MTU。1450 的测试要在 TCP 选项、TOA 等全部处理后计量。测试内层 IP 长度 1449、1450、1451 的包。超限要有明确的 PMTU 反馈或拒绝及可见计数，正式版本要正确送回适当 ICMP 错误并识别被引用报文的租户。只调 TCP MSS 无法解决 UDP。先用软件校验得到参考字节，再打开设备支持的 tunnel checksum、TSO 等能力，检查 `outer_l2_len`、`outer_l3_len`、内层长度和 `ol_flags` 的 PMD 约定。将接收端实际抓包与预期比对，避免将发端尚未由硬件补齐的校验和误判为故障。

<a id="ch18"></a>

## 18 设计提案 · 控制面怎样发布一个租户

> 沙箱网关项目请先读 [第 23 章](#ch23)。双侧 VXLAN 与 FullNAT 是通用教学案例。你的网关只在沙箱侧终止隧道，现有 LB 负责后端调度。

### 让配置模型表达真实的依赖

下面是一份意图清单，可作为接口讨论样例。相同 IP 在不同作用域内含义不同。后端 RIP 必须附属于具体服务和后端域。前端和后端采用同 VNI 的单段场景需要另外定义双向分类，不能靠 front/back 字符串猜方向。

```yaml
# 示例数据，非现有 DPVS 配置语法
revision: 42
underlay: {id: u1, local: 198.51.100.10, udp_dst: 4789, mtu: 1500}
tenants:
  - id: A
    front: {vni: 10001, peer: 198.51.100.21, vrf: A_client}
    back:  {vni: 20001, peer: 198.51.100.31, vrf: A_server}
  - id: B
    front: {vni: 10002, peer: 198.51.100.21, vrf: B_client}
    back:  {vni: 20002, peer: 198.51.100.31, vrf: B_server}
# 对 A 和 B 分别构建独立服务、地址池、二层映射与路由，以下仅列共用的数值
per_tenant_example:
  service: {scope: front, proto: tcp, vip: 192.0.2.100, port: 443, mode: fnat, sched: rr}
  dest: {scope: back, rip: 10.0.0.11, port: 8443, weight: 1}
  local: {scope: back, lip: 10.0.0.200}
```

建议拆成租户、段与绑定、域内地址路由、邻居与 FDB、服务、后端、LIP 池七类资源。每类声明主键、引用方向、所有者、可在线变更字段、删除条件以及观测接口。外层承载资源可以有意共享。所有内层引用都要验证属于同一租户，除非有明确设计的共享策略。配置时检查本地监听冲突、入口选择歧义、目的 VTEP 路由递归、MAC 缺失、反向元组空间和每核资源预算。拒绝不支持的模式比配置成功后静默丢包容易定位。

### 从 CLI 到工作核的改动范围

| 位置 | 基线机制 | 新增设计的具体动作 |
|---|---|---|
| `include/conf/sockopts.h` 与 `include/conf/*.h` | 工具、DPVS 共同使用的命令号和数据布局 | 保持旧编号与结构大小，新增显式版本与长度的操作，定宽整数、保留字段清零、字节序和上限写明 |
| `tools/dpip` | 面向接口、地址、路由等 | 增加段、入口、域、租户路由的增删查、状态和失败原因 |
| `tools/ipvsadm`，`tools/keepalived/keepalived/check/libipvs.c` | 服务、后端、绑定的控制路径 | 为 VS、RS、LIP、查询、清空、保存和恢复透传作用域。旧工具只看到原生默认域 |
| `src/ctrl.c` 与 `include/ctrl.h` | Unix socket 和跨核消息 | 注册版本化处理器、分配消息类型、验证 payload。跨进程不传指针。跨核明确对象保活 |
| `src/main.c`、`src/cfgfile.c` | 模块初始化及静态配置 | 明确依赖，初始化快照、注册 hook，失败逆序撤销，停机先断入口 |
| `src/ipvs/ip_vs_service.c` 等 | 主核和转发核有各自视图 | 创建暂存对象，确认所需核全部就绪后启用，提供按核代际与计数查询 |
| `tools/dpvs-agent`、Keepalived、健康检查 | 各自有配置或序列化逻辑 | 验证 Go 与 C 布局同步。将租户带入探测网络、资源主键和通知，避免同一地址误摘另一租户 |

检查 Git 中的符号链接方向。`tools/keepalived/keepalived/include/conf` 指向公共头所在目录。Windows 上的某些 checkout 会把链接检出为一行路径文本。以 `git ls-files -s` 与 Linux 构建实际包含的头为准。新增结构建议用编译期断言校验偏移，用同一份二进制样本做 C / Go 双向编解码回归。现有 socket 协议是本机 ABI，随手在旧结构中间加一个字段可能令整个工具链错读后续成员。

### 一个可实施的发布协议

既有 `multicast_msg_send` 能传递消息，新语义还要自己补。把“已提交到主核”“各核完成校验”“入口已经对新流生效”分别表示。下面给出一台主机内的实现思路。

```text
管理端           主核                    worker 1         worker 2
stage(42)  →     校验依赖、预算
                 prepare(42)      →     建候选快照        建候选快照
                 收集结果         ←     READY 42         READY 42
                 发布 active=42         批边界读版本      批边界读版本
                 等待观测         ←     SEEN 42          SEEN 42
applied(42) ←    查询核集合完整
                 旧流引用归零、各读者经过安全点后回收 41
```

1. **准备**。按 `request_id + base_revision` 做幂等与并发控制。在不曝光新入口的前提下创建所有依赖。任一核失败，撤销已经准备的那一批。硬件规则与外部系统还有独立的失败语义，需要单列。
2. **发布**。一个方案是各核有自己的版本槽，共用一个原子发布的活动版本，以 release/acquire 保证可见性。一个包或批次固定使用一个完整视图。跨核转送带必要的版本信息并保留旧版本。各核读到版本有时间差。若要求严格切换边界，先暂停受影响的入口并等待在途包到达安全点，再切换。普通一次组播不能给出这个保证。
3. **确认**。回复包括期望核掩码、已应用掩码、失败核、请求号、当前代际、错误码。超时后查询实际状态再补偿。发布后已建的新连接可能引用新对象，不能直接释放回滚。需要保留依赖，并用另一次受控发布恢复期望状态。
4. **排空**。停止接纳新流，仍让旧双向键命中。等连接、模板、定时器、邻居待发队列、redirect ring、硬件规则、健康检查引用都消失后再回收。强制中断必须有独立计数和操作语义。

### 两个容易混淆的版本号

**revision** 描述配置快照。服务从权重 1 改成 2，新连接按新权重选 RS，旧连接照常查到原映射。若每次改配置都把 revision 拼进连接键，所有旧流会失联。**incarnation** 描述域对象的生存期。A 被删后 ID 被 B 重用，旧队列里的句柄不能指向 B。给域 ID 增加代际可保护进程内的晚到引用。

线上标准 VXLAN 头没有内部代际。如果重新使用完全相同的本地地址、对端、VNI、内层元组，网络中迟到的旧帧也会被识别成新租户。仅在内存中加一代无从恢复缺失信息。需要协调两端停发和排空，设置与实际网络相符的重用隔离期，或在过渡期分配新的线格式标识。没有可靠迟到上界且要求严格隔离时，应避免重用可混淆的标识。

<a id="ch19"></a>

## 19 设计提案 · 从双向连接键审计所有表

> 沙箱网关项目请先读 [第 23 章](#ch23)。双侧 VXLAN 与 FullNAT 是通用教学案例。你的网关只在沙箱侧终止隧道，现有 LB 负责后端调度。

### 为什么只给 service 加 VNI 仍然会串流

以 A 先建立、B 随后建立为例。在 [`__dp_vs_in`](https://github.com/iqiyi/dpvs/blob/v1.10.2/src/ipvs/ip_vs_core.c#L934) 中先走协议查连接回调。若同核的 B 包命中 A 的连接，根本到不了 B 的服务调度。即使两个流偶然分在不同核，后续 RSS 改变或反向重定向也会再次暴露问题。另一个提前做决定的位置是 `tcp_conn_lookup` 中的黑白名单。服务之前的匹配同样要知道作用域。

```text
K_in  = (A.front@7, IPv4, TCP, 192.0.2.23, 53124, 192.0.2.100, 443)
K_out = (A.back@4,  IPv4, TCP, 10.0.0.11,  8443,  10.0.0.200, 40002)
K_in  → (conn A, inbound)       K_out → (conn A, outbound)
conn A 保存 front 与 back 两套出口引用，并指向本核 RS、LIP 和计时状态
K_in(B) 与 K_out(B) 只改变相应接收域。@ 后的数是示例对象代际
```

**接收域必须在查找前确定。** 正向插入时从前端入口取域，反向插入时从已选后端的预期接收作用域取域，等 FNAT 分配 LP 后写完整反向键。先把两方向、端口占用和必要的归属索引一起准备好，再让请求离开。任一步失败要撤销已成功的步骤。返回时从包的后端入口直接解析域，在查到连接后才能知道要从哪个前端出口发。

上游 `dp_vs_conn_hashkey` 对 IPv4 用地址和组合端口做 jhash，IPv6 使用向量，协议等还参与逐项判等。**判等决定正确性，哈希影响分布和能否找到同一桶。** 只在哈希加域，哈希碰撞后仍可能串流。只在判等加域可区分对象，但同元组租户会挤在一个桶。插入、查询、反向查找、移除、重建、导出和重定向应复用同一套显式键构造与判等逻辑。避免把含未初始化 padding 的结构整体 memcmp 或散列。

### 表与缓存审计清单

| 对象与源码 | 建议作用域或规则 | 最小反例 |
|---|---|---|
| `src/ipvs/ip_vs_service.c` | 对普通查找、VIP 检测、fwmark、match、通配端口、fallback 在相应服务域内查找 | A 没有服务、B 有同 VIP，A 不能借用 B |
| `include/ipvs/conn.h`、`src/ipvs/ip_vs_conn.c` | 两个 tuple 分别存接收域，覆盖 `dp_vs_conn_get` 的 reverse 和枚举查询 | 并发建立两条完全相同流，交错发送 SYN+ACK |
| `dp_vs_ct_in_get` 及持久化模板 | 共享模板表的域、协议、服务与掩码后的源标识按原逻辑组合 | 同客户端网段在 A 和 B 选到各自后端 |
| `src/ipvs/ip_vs_dest.c`、调度器 | 后端、权重、活跃计数、哈希环从属于服务，后端显式指向出口域 | A 的健康状态变化不触及 B 的同名 RS |
| `src/ipvs/ip_vs_redirect.c` | 全局归属记录也含该方向可见的接收域与对象代际 | 两租户回包在同一错误核到达 |
| `src/ipvs/ip_vs_laddr.c`、`src/sa_pool.c` | 分配、释放使用同一个反向可区分空间，保留核和桶 | 先销毁 A，B 的 LP 仍占用 |
| `src/inetaddr.c` | 防止 dev 为空时仅按重叠地址反查，校验地址所有者和本地路由 | 两个域同时存在 10.0.0.200 |
| `src/route.c`、`src/ipv6/route6.c` | local、network、默认路由与下一跳都按 VRF，underlay 另查 | 同前缀分别去两个 VTEP |
| `src/neigh.c`、ARP/NDP、FDB | IP 邻居按段与接口，FDB 按段和 MAC。排队中的包保留段 | 相同 IP/MAC 在两段映射到两个对端 |
| `src/ipvs/ip_vs_blklst.c`、`src/ipvs/ip_vs_whtlst.c`、IPset、TC | 引用受控的资源命名空间，覆盖前置检查和例外路径 | A 的规则对 B 无影响 |
| ICMP、分片、SYN Proxy、QUIC | 引用包 reverse、重组键、早期握手、CID 解析均需作用域或禁用 | 同 IP ID 的分片不拼成一个包，旧错误不影响新租户 |
| `src/ipvs/ip_vs_xmit.c` | 快路缓存的 MAC、端口、段、远端与路由版本一致 | 更新远端后已有流无旧出口泄漏 |
| `src/kni.c`、监控和控制端 | 默认路由逃逸、内核上送、日志、dump、flush、健康检查都需作用域 | 删除 A 或仅查询 A 时 B 的记录无变化 |

`route4_output` 的实现尤其重要。它依目的地址尝试 `route_out_local_lookup` 和 `route_out_net_lookup`。即使给每个 VNI 建了虚拟口，也不能从这里自动获得独立路由表。`neigh_lookup_entry` 一类路径已有地址及端口概念，如果多个段共用一个端口，仍然可能混在一起。可先用明确的 `route_lookup(vrf, dst)` 和 `neigh_lookup(segment, next_hop)` 接口把层次分开。伪接口只是建议，改动时逐一审计现有调用者。

### 共享无标签后端有一个不可绕过的约束

假定 A、B 都从同一无标签物理口收到 `TCP 10.0.0.11:8443 → 10.0.0.200:40002`，无其他可用标识。两份输入对查表函数完全相同，却要求输出不同。任何确定性的函数都无法同时满足。再多哈希位、再加一张反查表、在连接里记 VNI 都不能使输入产生信息。

| 实际网络条件 | 可用方案 | 代价 |
|---|---|---|
| 后端保留独立 VNI 或独立接口身份 | 按后端接收域查反向 tuple | 允许两租户 LIP:LP 重叠，后端网络必须正确隔离 |
| 共用后端网，LIP 可区分 | 每租户分配可路由的专属 LIP | 占用更多地址，回程需能送回本机 |
| 共用后端网，LIP 也共享 | 按接收域统一分配可区分的 LP，例如租户不相交范围或全局唯一反向键 | 端口容量共享，必须考虑每核分组与回收延迟 |
| 所有可见字段完全相同且无额外上下文 | 配置阶段拒绝或在分配阶段拒绝冲突 | 必须改变至少一个可见条件 |

两个独立 VNI 若最终都由同一未隔离的后端 TCP 栈终止，后端自己也无法同时维护完全相同的连接。验收必须延伸到两个独立 RS 网络空间或等效隔离的终点。

### 跨核转送要解决的两个不同问题

**谁先创建连接**。外层 RSS 可能只看 VTEP 与 UDP 字段。外层端口熵和网卡内层 RSS 能改善分布，无法保证 NAT 两侧同核。本设计在解封且确认域后按稳定的 `hash(front_domain, inner_tuple)` 选择创建核。相同请求、重传在调度前都送到同一 owner。修改核集合会改变哈希，扩缩容需要固定旧映射、迁移或排空。不能对存量连接直接重新取模。

**谁接收返回流量**。用 `(back_domain, reverse_tuple) → (owner, cookie)` 的目录，或让 LIP 端口编码在必要的接收域内可靠定位核。原 `dp_vs_redirect_init` 在 FNAT/NAT 下从 `tuplehash_out` 取键，SNAT 走另一方向。它是改造参照，不能自动解决正向重复建连。反查目录在发往 RS 前发布，销毁时按 cookie 条件移除，防止旧回调删除同键新记录。远端核只读 owner 和稳定标识，切勿跨核直接操作另一个核的可变连接。

```text
核 2 收 A.front SYN → owner=1 → ring 到核 1 → 分配 LP、两键和反向目录 → 发包
核 3 收 A.back 回包 → 目录得到 1 → ring 到核 1 → 本地按 A.back 查 → 发 A.front
核 3 收 B.back 回包 → 目录得到 2 → ring 到核 2 → 本地按 B.back 查 → 发 B.front
```

上游 `dp_vs_redirect_pkt` 给目标核的 ring 传 mbuf，接收端重入 `lcore_process_packets`。调用点可能先恢复以太头。隧道扩展需要约定重入时是外层帧、内层帧还是内层 IP，以及如何恢复端口与域。建议限定一种内层帧加句柄的形式，设置转送次数上限，校验 cookie 和域代际。队列满按明确的所有权分支丢弃并计数，禁止再回落到当前核重建另一条流。统计转送比例、队列峰值、旧代际丢弃和重复创建。

### 从内存成本反推结构

若某次实测布局让每条连接增加 32 字节，1,000 万条连接就多约 305 MiB。还没算分配器对齐、两方向索引、目录和跨 NUMA 的副本。给每个租户完整复制所有大表与 16 个桶的源端口池会快速放大预分配。对比共享分片表加域键、按需创建每域资源、稀疏目录三种布局。用实际构建的 `sizeof`、缓存行布局与实测热点判断。隔离除了查表，还要限制每租户连接、内存、队列、邻居、端口和异常处理预算。

<a id="ch20"></a>

## 20 设计提案 · 可交付的开发顺序与验收矩阵

> 沙箱网关项目请先读 [第 23 章](#ch23)。双侧 VXLAN 与 FullNAT 是通用教学案例。你的网关只在沙箱侧终止隧道，现有 LB 负责后端调度。

### 把开发拆到每次都能证明一个结论

| 变更 | 工程产物 | 合并前应拿出的证据 |
|---|---|---|
| 1　建立基线 | 固定版本、实验配置、基线脚本、单核与多核日志 | 普通 FNAT 四个观测点、连接释放、原有吞吐和延迟 |
| 2　定义作用域 | 默认域、显式域句柄、双向键构造、测试夹具 | 默认域全量兼容。故意让哈希同桶，A、B 仍互不命中 |
| 3　补控制面 | 新增资源模型、版本化 ABI、暂存和按核查询 | 老工具兼容，核失败时不开放未完成的入口 |
| 4　分开内层表 | 地址、路由、邻居、服务、连接、源地址池及策略 | 虚拟注入两个重叠内层网络，各自独立正反查 |
| 5　做软件收发 | 受控外层入口、内层 L2 分派、独立 underlay 输出 | 单核、静态映射下两租户同时成功。普通 UDP 继续原路径 |
| 6　做跨核状态 | 确定性首包分配、反向目录、环形队列和回收 | 强制去回不同核，零重复建连、零错误租户交付 |
| 7　补生命周期 | 排空、对端迁移、版本确认、故障恢复 | 删除和重用时无旧引用误投，新旧统计可对账 |
| 8　扩大边界 | 动态邻居、PMTU、更多协议、快路和 NIC 卸载分次加入 | 每一项都与软件参考路径比对。新增能力单独列支持范围 |

可以先并行做纯编解码单元测试与内部键模型。合并时保持新功能默认关闭。测试用例的输入与预期要先写，特别是两个租户数据一模一样的反例。不要让两个不同的 RS 地址替你完成了隔离。

### 具体搭建一个能暴露错投的实验

在隔离实验环境分别准备 client-A、client-B、rs-A、rs-B 四个网络空间，前端和后端各有一台可连接对应二层段的对端 VTEP。两个客户端持有同一 CIP，两个 RS 持有同一 RIP。每个空间只接入自己的段。初期两个 RS 返回 `tenant=A` 和 `tenant=B` 两个不同的固定响应，另外写入同一批次的请求 ID 便于对账。每个租户一个可达的 VIP、LIP 及独立的邻居映射。应用返回标识仅作校验，DPVS 不据此做转发。

在两个客户的独立空间，可分别用下面的请求人为固定相同端口。按第 12 章的明文测试环境使用。端口若仍在 TIME_WAIT，可等待释放或成对更换一个新源端口。两侧同步发起、重复、交错关闭。物理抓包仅在有相应可见性的受控对端执行，避免在被 PMD 接管的数据接口上依赖普通 Linux 抓包。

```bash
curl --noproxy '*' --interface 192.0.2.23 --local-port 53124 \
     --connect-timeout 3 --max-time 5 http://192.0.2.100:443/
```

控制客户端端口无法保证分配的 LP 相同。要证明完全重叠的反向键，测试版在两个独立后端段中为夹具保留同一合法 LP，或从实际分配中筛选碰撞样本并留存证据。不要在生产池硬编码 LP。每次保留四个方向的 VNI、内外端点、核号、对象代际、连接 ID、有效载荷标识和抓包时钟，确认实际条件达成。条件没达成标为未覆盖。

### 用 24 帧合成抓包做第一次对照

用 Wireshark 打开随附的 [VXLAN-synthetic.pcap](VXLAN-synthetic.pcap)。无需网卡或运行中的 DPVS。它把两台虚拟客户、两台虚拟后端在同一 Director 的四个观测位置编在一个时间轴内。所有帧均人工构造，使用简化的 TCP 握手与短载荷，省略关闭、TCP 选项、TOA、序列号调整、握手代理和卸载。时间间隔是排版顺序，不能据此测延迟。端口 443 承载演示字节，不是 TLS 会话。

| 帧编号 | 内容 | 只看一个变量 |
|---|---|---|
| 1、2 与 3、4 | A 与 B 的 SYN，从前端收到、向后端发出 | 对照第 1 和 3 帧的内层五元组以及 VNI |
| 5、6 与 7、8 | 两组 SYN+ACK 从 RS 返回给客户 | 对照第 5 和 7 帧，观察相同的反向键如何靠 VNI 区分 |
| 9–12 | 两个客户端确认握手 | 连接已存在，应走连接命中 |
| 13–16 | 两个客户端发送相同的 ping 文本 | 对照前后段的源目的地址与端口 |
| 17–20 | 两个后端分别返回 tenant=A 和 tenant=B | 检查第 18 帧走 10001，第 20 帧走 10002 |
| 21–24 | 两个客户端确认响应 | 检查每一侧序号空间与有效载荷长度 |

显示过滤器 `vxlan.vni == 10001 || vxlan.vni == 20001` 只留 A。使用 `frame.number == 5 || frame.number == 7` 比较两个回包。展开外层 UDP、VXLAN、内层 Ethernet、IPv4、TCP。选第 1 帧，按零起点的字节偏移，42 是 VXLAN flags，46–48 为 VNI，50 是内层 Ethernet，64 是内层 IP，84 是 TCP。若只按普通 TCP 四元组做重组，某些分析器可能把两个租户或两个观测点误认为同一流。请按 VNI 与观测点分别核对原始帧。

### 回归矩阵

| ID | 激励与环境 | 应观察到的结果 |
|---|---|---|
| T01 | 功能关闭，普通 TCP/UDP、VLAN、IPv4/IPv6 | 与原版本相同，默认域无新增误丢 |
| T02 | 同一端口但目的不是本 VTEP 的普通 UDP | 继续原路径，无隧道命中 |
| T03 | A/B 同时同五元组，单核同桶 | 两条独立连接，四个方向键命中各自对象 |
| T04 | 回包按 B→A→A→B 交错，独立后端 VNI、同 LP | A 只到 10001，B 只到 10002，终端身份一致 |
| T05 | 改为共享后端且强制同一反向键 | 拒绝冲突，无残留半连接。换唯一端口后两者可用 |
| T06 | 未配置 VNI 或对端不属该段 | 计数后丢弃，无默认路由或 KNI 泄漏 |
| T07 | I 位无效、UDP 长度不符、短帧、分段 mbuf | 合法分段可按支持策略处理，错误包单次释放，无越界读取 |
| T08 | 内层 IP 长度 1449 / 1450 / 1451，承载 1500 | 边界内可转发，超限进入定义的 PMTU 或拒绝路径 |
| T09 | 同 RIP、不同 MAC 或相同 MAC、不同远端 | 邻居与 FDB 没有串段，切换 A 不影响 B |
| T10 | A 后端健康失败，B 健康 | A 新连接按策略摘除，B 继续服务，旧流行为符合约定 |
| T11 | 同 SYN 重传、强制不同 RX 核、回程错核 | 单一 owner，只有一份端口和连接，重定向有上限 |
| T12 | ring 满、内存池空、端口桶空、无 headroom | 可区分失败阶段，失败前占用的对象与引用全部回收 |
| T13 | 一核 prepare 失败或回复迟到，重试同请求号 | 不激活半套配置，重复请求幂等，能查出失败核 |
| T14 | 修改权重、删除 RS、删除 A、同 VNI 重分配 | 存量连接按排空约定工作，旧队列项不误投，无误删 B |
| T15 | 无效内层目的 MAC、ARP、广播、非首片、嵌套 | 按支持清单处理，未实现类型不掉进共享内核路径 |
| T16 | 关闭或打开快路、校验卸载，连续发送大包与小包 | 外端实收字节符合规范，缓存更新后不使用过期 VTEP |
| T17 | 跨实例切换入口或 ECMP 改变 | 独立记录新连接恢复时间、原连接存活率和错误交付数 |
| T18 | 混合长短流、某一租户达到配额，持续反复创建删除 | 其他租户仍有预算，排空后资源回到可解释基线 |

**首轮质量门槛**。错误租户交付和跨域读取应为零。未验证的分支必须可禁用。统计关账时先等待在途队列清空，将有效业务包、按原因丢弃、转送和生成包分开，重定向不能算第二个新请求。把所有 key、cookie 等高基数字段留在受控采样日志，监控按核、域、方向和有限原因项聚合。

### 性能实验的变量与记录格式

同一硬件和编译参数下，依次测原版、默认域、域内查表、软件隧道、跨核、快路、卸载。先固定内层业务大小测每秒包数，再固定外层线速测应用有效吞吐。短连接看 CPS、建立失败与端口，长连接看吞吐和延迟，小包看 Mpps 与 cycles/packet。记录 CPU 型号/频率、NUMA、大页、网卡固件、DPDK、队列、核映射、流数量、租户数量及倾斜程度、包长口径、预热和采样时长。多次重复，报告中位数和离散范围。未实际测量前不要给出性能承诺。

```text
run,commit,features,workers,tenants,flows,inner_ip_bytes,outer_frame_bytes,
offered_pps,delivered_pps,cps,p50_us,p99_us,p999_us,redirect_ratio,
missed_rx,mbuf_fail,sa_miss,wrong_tenant,peak_memory,drained_memory
```

<a id="ch21"></a>

## 21 给二次开发者的源码训练路线

### 前 90 分钟

| 时长 | 实操 | 合上文档后交付什么 |
|---|---|---|
| 0–15 分 | 看第 01、04 章，抄写四个端点 | 独立画出四次收发，标出哪两次用于查表 |
| 15–35 分 | 打开 `src/main.c`、`src/netif.c`、`src/ipv4.c`、`src/ipvs/ip_vs_core.c` | 找出两个函数指针分派和一个 reset，写出 data 当时指向哪层 |
| 35–50 分 | 顺着 `dp_vs_conn_get`、`dp_vs_conn_new`、`dp_vs_laddr_bind` | 画双向键、引用关系与端口归属 |
| 50–65 分 | 看第 03 章，追踪一次添加服务和添加路由 | 能标注外部进程、主核、worker 的分界线 |
| 65–80 分 | 阅读第 16、19 章，运行同目录的 `vtep_lab.py` | 解释为什么共享回程的冲突无法靠连接内字段修复 |
| 80–90 分 | 回答第 22 章前六题 | 不看源码画出你的第一版入口、出口和域定义 |

### 用七天把阅读变成可验证的能力

1. **进程和设备**。固定上游标签与编译参数。读 `DPVS_MODULES` 和 `conf/dpvs.conf.sample`，做一张 lcore×queue×NUMA 表。给每个 worker 标出 RX、TX、消息和定时器的执行点。
2. **数据包**。完成第 12 章普通 FNAT，拿到请求、后端应答和应用标识。用代码标注每层首字节、头长、路由引用与释放责任。没有硬件时先做纸面路径，实测项保持待验证。
3. **状态与资源**。分析两个连接共享 RS 时的调度、端口桶和超时。针对一条连接写出成功与每一个失败出口的资源表。用不同核数推算热点可用端口。
4. **配置与观测**。实践一条只读统计查询。定位工具中设置操作号的代码、消息注册、worker 回调和结果汇总。列出旧工具兼容清单。
5. **协议栈与隧道**。对照 VLAN、IPIP、TUN、VXLAN 的输入层级。手画 10001 的 8 字节头，计算 MTU。给 `mbuf_userdata_reset`、复制、redirect 设计上下文验证点。
6. **隔离**。在教学模型中临时去掉一个方向的域字段，预测哪条测试先失败。在单独副本恢复它，再增加一个测试，例如同一租户两个前端服务域共用后端。把结论写回第 19 章的键清单。
7. **评审**。拿第 20 章逐项标记“静态可证明、模型已验、需 Linux、需真实 NIC、暂不支持”。产出最小变更说明、回滚计划和一份未解决问题列表。按支持边界拍板后再扩协议。

### 函数指针追踪法

阅读 C 网络项目，停在 `ops->func` 或宏时，反向寻找“谁给它赋值”。不要只依赖文本里同名的直接调用。以下命令均为源码阅读定位。

```bash
git grep -nE 'DPVS_MODULES|modules_init|dpvs_lcore_start' -- src/main.c
git grep -nE 'lcore_job_recv_fwd|netif_deliver_mbuf|netif_rcv_mbuf' -- src/netif.c
git grep -nE 'ipv4_rcv|mbuf_userdata_reset|INET_HOOK' -- src/ipv4.c
git grep -nE 'dp_vs_pre_routing|conn_lookup|conn_sched|dp_vs_schedule' -- src/ipvs
git grep -nE 'tuplehash_in|tuplehash_out|dp_vs_conn_hashkey' -- src/ipvs include/ipvs
git grep -nE 'packet_xmit =|packet_out_xmit =|fnat_in_handler' -- src/ipvs
git grep -nE 'route4_output|neigh_output|op_xmit|fast_xmit' -- src
git grep -nE 'SOCKOPT_SET_ROUTE_ADD|MSG_TYPE_ROUTE_ADD|DPVS_SO_SET_ADD' -- src include tools/dpip tools/keepalived/keepalived/check
```

建议每读一个函数都做一行笔记。字段为“谁调用、在哪个核、输入包起点、查表键、读写所有者、成功后谁持有、失败谁清理、跨核后如何重建”。这比把整份调用关系图一次性展开更容易检查自己是否真正理解。

### 离线练习说明

在交付目录使用 Python 3.9 以上执行 `python -X utf8 vtep_lab.py`。程序先演示两个完全重叠的独立租户，再演示共享后端冲突与换端口，最后运行 12 项标准库测试。可以单独运行 `python -X utf8 vtep_lab.py Tests.test_stale_cookie`。模型的 CRC32 分核、字典、固定映射和串行调用为教学简化。它没有复刻 DPDK、实际线程并发、TCP 状态机或网卡收发。模型里的旧 cookie 防护只针对已入本机队列的事件。

<a id="ch22"></a>

## 22 自测、术语和一手资料

先口述，再对照答案。能说出失败后会发生什么，比记住函数拼写更重要。

### 复盘题

1. **为何单改 VS 查找仍会串流？** 已建连接先查，ACL 和重定向也可能先作决定。B 能在进入调度前碰到 A 的状态。
2. **反向键能用前向键简单交换吗？** FNAT 不能。反向收到的是 RIP:RP 到 LIP:LP，作用域通常也变成后端段。
3. **为何在外层 hook 写一次 VNI 不够？** 内层 IPv4 初始化可能清理用户字段，redirect 后还可能重建入口。必须定义可恢复的来源和生命周期。
4. **`netif_rcv` 可以直接消费 VXLAN 解出的内层帧吗？** 它按给定的协议分派。应先解析内层 Ethernet、目的 MAC、标签与 EtherType，再将正确起点交给处理函数。
5. **主核返回成功意味着每个核已应用吗？** 异步操作没有这个保证。至少要查询期望核集合与各核实际代际。
6. **一个无标签入口收到两个完全一样的反向键怎么办？** 给回程补充可观察差异，例如独立 VNI、独立接口、独立 LIP 或互斥 LP。没有区分条件时拒绝冲突。
7. **查出 100 万个可用端口项，能向单一后端端点并发 100 万条吗？** 不能据此推断。需要按单桶、单核、LIP、共享范围、协议与超时计算。
8. **所有转发都必经 POST_ROUTING 吗？** 某些快路直接使用缓存设备与 MAC 发送。需验证最终封装边界。
9. **为什么每个 VNI 一个 netif 仍可能错投？** 输出路由查询未必按入口设备选择独立表，服务与连接也未天然按端口划分。
10. **若因为邻居未解析而排队，能释放域对象吗？** 先确认待发包能否安全取得并验证句柄。通常需保留引用或在代际失效时安全丢弃。
11. **更改权重会改变连接键吗？** 本设计不会。权重属于调度配置，存量映射仍引用已选后端。域销毁并重用身份则要区分对象代际。
12. **HA 切换后 VIP 可达，为什么原连接可能中断？** 连接、端口、序号及计时器可能只在原主机上，入口漂移本身不恢复它们。
13. **能否把 VNI 本身视为租户认证？** VNI 只是一个标识。入口网络、对端、地址和管理权限要分别约束。
14. **外层 IPv4 MTU 1500，内层保留一层 VLAN，最大内层 IP 包多大？** 1446 字节，假设外 IPv4 无选项且采用标准 VXLAN。
15. **软件模型通过后还缺哪几种证据？** 真实编译、隔离网络收发、跨核并发、异常回收、硬件卸载一致性和性能数据。

### 看日志时的术语速查

| 术语 | 读到它时要想到的含义 |
|---|---|
| EAL / PMD | DPDK 环境抽象层 / 轮询模式驱动 |
| NUMA / hugepage | 内存距离与大页。核、队列和内存池的位置影响性能 |
| RSS / RETA / rte_flow | 接收散列 / 散列到队列的重定向表 / 显式流匹配和动作 |
| ring / mempool / mbuf | 有界队列 / 对象池 / 报文描述与缓冲 |
| VS / RS / LIP | 服务入口 / 真实后端 / FNAT 使用的本地地址 |
| FIB / VRF / FDB | IP 转发表 / 路由隔离实例 / 二层 MAC 转发表 |
| VTEP / VNI / BUM | 隧道端点 / VXLAN 网络标识 / 广播、未知单播和组播 |
| ECMP / MTU / PMTU | 等价多路径 / 接口最大传输单元 / 路径最大传输单元 |
| CPS / PPS / P99 | 每秒新建连接 / 每秒包数 / 99% 分位延迟 |
| ABI / owner / epoch | 二进制接口约定 / 可修改对象的所属核 / 对象生命周期代际 |

### 按问题选择一手资料

- [固定源码快照](https://github.com/iqiyi/dpvs/tree/4582d20dc6cc16ab123c3b72e245e3ec9a47965b) 与 [官方 README](https://github.com/iqiyi/dpvs/blob/v1.10.2/README.md) 用于查看范围、构建、版本兼容与限制。
- [官方部署教程](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/tutorial.md)、[配置项](https://github.com/iqiyi/dpvs/blob/v1.10.2/conf/dpvs.conf.items)、[常见问题](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/faq.md) 用于对照实验与命令行。
- [后端健康检查](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/dest-check.md)、[工作核调优](https://github.com/iqiyi/dpvs/blob/v1.10.2/doc/Worker-Performance-Tuning.md) 用于核对运行时行为。
- [DPDK 24.11 编程指南](https://doc.dpdk.org/guides-24.11/prog_guide/index.html)、[rte_mbuf API](https://doc.dpdk.org/api-24.11/rte__mbuf_8h.html)、[PMD 能力矩阵](https://doc.dpdk.org/guides-24.11/nics/overview.html) 用于核对报文、内存和网卡能力，具体以目标 PMD、固件及运行时返回值为准。
- [RFC 7348](https://www.rfc-editor.org/rfc/rfc7348) 定义基本 VXLAN 线格式与 VTEP 行为。[RFC 8200](https://www.rfc-editor.org/rfc/rfc8200) 和 [RFC 6936](https://www.rfc-editor.org/rfc/rfc6936) 有助于理解 IPv6 与 UDP 校验和边界。[RFC 8365](https://www.rfc-editor.org/rfc/rfc8365) 可在规划 EVPN 时继续阅读。

本文基于公开版本静态阅读。项目真实可用性以所用分支、编译宏、Linux 环境、DPDK、NIC 和测试结果为准。控制事务、域对象与多租户 VTEP 为本手册的工程设计提案。

<a id="ch23"></a>

## 23 沙箱网关实战 · VNI 如何穿过一段裸 IP 网络

**建议从这一章开始。** 第 16 至 20 章用双侧隧道和 FullNAT 讲通用隔离问题。这里的新网关 G 只在沙箱侧终止 VXLAN，业务侧仍由现有集群负责选择真实服务器 RS。本文把口述的 fo 暂按三层转发理解，尚未确认是否包含地址转换。A、B 表示两个路径上的 LB 角色，其具体实例、状态共享方式、地址改写尚待现场核对。

### 23.1 拿一条 TCP 流画出边界

~~~
沙箱网络                  新开发                 既有业务网络
沙箱 → VTEP ── VXLAN ──→ G 解封 ── IP ──→ LB A → RS
沙箱 ← VTEP ←─ VXLAN ─── G 封装 ←─ IP ─── LB B ← RS
                     ↑              ↑
              VNI + 远端地址      这里还能看到什么？
~~~

沙箱侧的隧道端点可能在宿主机虚拟交换机，也可能在其他网络设备。回包的外层目的 IP 是这个端点，内层目的 IP 才是沙箱。业务侧“裸 IP”表示去掉隧道，经过以太网设备时仍带下一跳的二层头。若内层目的已经是 LB 的服务地址 VIP，G 只需把它路由过去。若内层目的是真实业务域名解析出的其他地址，先确认 A 是否能匹配该地址。将下一跳设置为 A 只改链路层交付，无法自动把 IP 目的改成 VIP。

先按原样转发。甲和乙都在访问 TCP 服务，序列号即使碰巧不同，也不能用于推断租户。

| 观察点 | 甲 | 乙 | 决策 |
|---|---|---|---|
| G 外层入口 | 198.51.100.21，VNI 10001 | 198.51.100.22，VNI 10002 | 校验端点和 VNI 绑定 |
| G 解封后的 IP | 10.0.0.7:53124 → 192.0.2.100:443 | 与甲相同 | G 仍有租户上下文 |
| A 收到的透明转发包 | 同上 | 同上 | 同一入口域、普通 IPVS 表会冲突 |
| B 输出，假设恢复了 VIP | 192.0.2.100:443 → 10.0.0.7:53124 | 与甲相同 | G 反查遇到一键两值 |

**在 G 建两条带 VNI 的正向记录仍然不够。** 假设回包键为 K，期望同时有 f(K)=甲、f(K)=乙，这个函数无法定义。加大哈希表、改哈希算法、延长超时都无济于事。更早的冲突可能已发生在 A 的连接查找。两个租户测试时必须固定相同源端口，随机端口会掩盖问题。

### 23.2 先选业务约束，再选实现

| 约束 | 可行方向 | 额外验证 |
|---|---|---|
| 保留原 IP 和端口 | 每租户独立转发域，业务侧可用接口或 VLAN 关联 VRF | A 在查连接之前区分域，回程也恢复域，检查 RS 侧是否再次合并 |
| 保留原 IP，允许改端口 | 可考虑按域分配互斥端口段 | 重叠 IP 的回程路由仍须指向正确 G，跨节点分流和非端口协议复杂 |
| 允许改源，A 只支持普通 IP | G 做 SNAT，目标 VIP 不变 | G 拥有双向状态，B 输出需符合预期，业务侧看到转换地址 |
| 每个沙箱都有唯一的业务侧映射 IP | 静态一对一地址映射 | 可用目的地址逆映射，减少逐流状态，消耗地址和路由资源 |
| G 还要把虚拟服务映射成另一个服务地址 | 评估 DNAT 或 FullNAT | 明确谁选择后端、谁维护健康状态、谁做反向还原 |

VRF 是独立的路由表上下文。它本身不会随普通 IP 报文自动跨设备传递。即使 VLAN 不同，若两者进入同一份不含域的连接表仍可能串流。透明模式若能一直保留域，G 可以按 (回程域，沙箱 IP) 查端点，无需强行为每个 TCP 流保存隧道状态。若重叠的是目标业务，且同一个 VIP 在不同租户要访问不同 RS 集合，单纯让源端口不同只能区分流。还需在 A 之前映射到独立 VIP，或让 A 按租户上下文选择服务。

### 23.3 共享业务网络上的一个可验证方案

假设允许改源，A 对两个租户提供同一 VIP，B 交还的是 VIP 的回包。G 的业务侧地址池使用文档示例地址 203.0.113.10，配置独立回程路由。SNAT 在这里同时做源端口转换，常称 NAPT。G 不在本地选择 RS。

| 阶段 | 甲 | 乙 |
|---|---|---|
| 正向索引 | 域甲 + TCP + 原始四元组 | 域乙 + 同一四元组 |
| G 发往 A | 203.0.113.10:40001 → 192.0.2.100:443 | 203.0.113.10:40002 → 192.0.2.100:443 |
| B 交给 G | 192.0.2.100:443 → 203.0.113.10:40001 | 192.0.2.100:443 → 203.0.113.10:40002 |
| G 还原内层 | 192.0.2.100:443 → 10.0.0.7:53124 | 同甲 |
| G 重新封装 | 198.51.100.10 → .21，VNI 10001 | 198.51.100.10 → .22，VNI 10002 |

新网关的反向查找以**收到时已有的字段**为键。这里用业务侧域、地址族、协议、VIP、服务端口、转换 IP、转换端口。VNI 是查找结果。端口 40001 仅在这个例子里对应甲，不应把端口永久等同租户号。为了排障，记录有效时间、原始元组、转换元组、租户、节点和配置代次。共享源 IP 会影响 A 的源地址哈希、会话保持、限流、审计和访问控制。若 A 再做 FNAT，后端通过 TOA 得到的也可能只是 G 的地址。

### 23.4 两个 LB 的状态要单独证明

| A 的行为 | RS 回包可能长什么样 | B 需要具备什么 |
|---|---|---|
| DR 或 IPIP 隧道，RS 按 VIP 响应 | VIP:443 → G 的转换地址和端口 | 可仅作三层转发，检查是否有状态检查或意外命中本地服务 |
| NAT，将 VIP 改为 RIP | RIP:业务端口 → G 的转换地址和端口 | 找到原映射，把源还原为 VIP，或将包交还拥有状态的节点 |
| FNAT，同时改源和目的 | RIP:业务端口 → A 的 LIP:分配端口 | 先解释 LIP 为何能到 B，再验证 B 能恢复 VIP 和 G 的转换元组 |
| 四层全代理 | RS 只看见代理端发起的另一条连接 | 后端连接要交回对应代理，单份 NAT 表不提供 TCP 代理状态 |

例如 A 把 G 的 40001 转成 172.16.0.2:31001，发往 172.16.0.11:8443。B 若只见到 172.16.0.11:8443 → 172.16.0.2:31001，就无法从端口数字推导出 40001。G 的映射即使完全正确，也可能一直等不到 SYN+ACK。同步 VIP 配置、健康检查和浮动 IP 都不能证明有逐流状态。若声称支持同步，验证首包同步时序、端口占用、必要的 TCP 序号修正、故障切换后的回包和删除同步。

在隔离实验环境做一张逐跳记录表。依次记录 G 解封前、G 业务出口、A 出口、RS 入和出、B 出口、G 业务入口、G 封回后的元组、VLAN、MAC、TTL、TCP 标志、时间与节点。用 SYN、SYN+ACK、最后 ACK 确认握手，再测数据和 FIN。若存在 TCP 代理或序号调整，结合两侧连接日志关联。DPDK 直接接管的端口可能无法从普通内核抓包看到流量，可用交换机镜像或数据面采样。

### 23.5 对着源码追两条可能的主线

1. 从 `lcore_job_recv_fwd`、`lcore_process_packets`、`netif_deliver_mbuf`、`netif_rcv_mbuf` 到 `ipv4_rcv`。先画出每一步 mbuf 的 data 指针指向哪一层。检查 `mbuf_userdata_reset`，内层重新进入 IPv4 时必须保证域信息仍然可用。
2. 读 `INET_HOOK` 和 `src/ipvs/ip_vs_core.c` 的 dp_vs_ops。IPv4 PRE_ROUTING 有优先级 99 的 `dp_vs_pre_routing` 和 100 的 `dp_vs_in`。建议在可能误处理外层 UDP 的逻辑之前完成本地隧道识别。若选更早的接收位置，要自行补齐原来 IPv4 栈负责的校验。用阶段标记区分外层、内层和业务回程，限制递归。
3. **普通转发线**。看 `ipv4_rcv_fin` 调 `route4_input`。RTF_LOCALIN 走本地，RTF_FORWARD 还要求 ETH_PKT_HOST，然后 `ipv4_forward` 检查 TTL、MTU 和转发开关，经 FORWARD 到 `ipv4_forward_fin`、`ipv4_output`、POST_ROUTING、邻居输出。注意无路由以及部分非主机报文会返回 EDPVS_KNICONTINUE。租户未授权流量需要明确丢弃策略。只把一个指针挪到内层 IP 而不修复包类型会在此处出错。
4. **SNAT 线**。对照 `doc/tutorial.md` 的 SNAT 匹配服务和地址池，读 `__dp_vs_in`、`dp_vs_snat_schedule`、`dp_vs_conn_new`、`src/ipvs/ip_vs_xmit.c`。用实际 IP 值标注 tuplehash_in 和 tuplehash_out，尤其注意 SNAT 首包由内向外发起。查连接先于新建调度，只改服务匹配条件会漏掉已建连接路径。可复用已有分配和改写逻辑，但仍须解决租户正向键、业务侧反查、转发核归属、封装输出。第 19 章给出逐表审计方法。
5. **回程线**。在被本机地址路由、本地服务或通用快路截获之前识别业务回包。完成反查、还原、按域确定内层目的 MAC，再选远端 VTEP，走独立的底层路由和邻居表。每条分支标注谁持有 mbuf、路由引用和连接引用。接管后不能让外层处理继续使用同一 mbuf。检查快路、重定向、邻居排队和重组后的元数据。

建议先在独立的 G 上验证，不在 A 上修改调度器。若独立做网关流表，应显式划分与 IPVS 的流量范围，避免同一流两次转换。若复用 IPVS，改动 `dp_vs_conn_hashkey` 与 `dp_vs_conn_get` 只是起点，创建、判等、删除、模板、反向索引和 redirect 必须一致。`route4_output` 也没有自动提供租户路由。

### 23.6 控制面要下发什么，数据面何时能收第一包

以下是建议的数据对象，并非上游现成命令。先读第 3 章的 sockopt 与消息分发，再看第 18 章。

| 对象 | 查询输入 | 返回内容 |
|---|---|---|
| 隧道绑定 | 可信入口域、本地 VTEP、远端 VTEP、VNI | 内部域 ID、允许源 IP/MAC、代次 |
| 服务策略 | 域、目标前缀、协议、端口 | 允许或拒绝、下一跳、转换池 |
| 沙箱端点 | 域、沙箱 IP | 目的 MAC、VTEP、VNI、有效期 |
| 连接双索引 | 租户正向键或业务侧反向键 | 同一条流、端点引用、转换元组、owner、超时 |
| 底层邻居 | 底层出口、下一跳 IP | 下一跳 MAC、可达状态 |

发布一个租户时，管理端校验 VNI、地址池、重叠范围及回程可达性，主核生成新代次，工作核先准备依赖项，再切换可见版本。收到全部必要确认后开放入口。中途失败保留旧版本并报告差异。撤租时先停止新建，按策略排空或终止旧流，再回收引用与端口。VNI 和 IP 被重用时，旧连接不得自动指到新租户。代次只能保护本地引用，线上迟到包没有代次，仍要延迟复用具有相同反向键的资源。

首包处理顺序建议为校验绑定、查已有流、选出口、分配端口、安装完整的双向映射、发首包。正反表应原子可见或通过单 owner 串行化，冲突时回滚，禁止覆盖。重传 SYN 复用原记录。回包若先于映射发布到达，容易表现成偶发握手超时。

### 23.7 两级分流与上线前必须踩过的边界

- **节点级**。最简单的有状态原型用每节点独占转换 IP，并让路由把该地址送回该节点。沙箱去程同一流也要稳定落到同一节点。任播和等价多路径不会自动保证跨封装对称。节点故障若没有状态复制，要明确存量连接重建的影响。
- **核级**。去程网卡可能散列外层 UDP，回程散列裸 TCP。先固定单核，再按转换端口归属、网卡流规则或软件 redirect 定向。分流错误要有计数。首包和重传若落到不同核，应在分配前确定同一个 owner。
- **容量**。对固定 VIP、端口和协议，若每个转换 IP 可用 50,000 个端口，峰值 120,000 流，按 80% 使用率至少需向上取整 120000 / 40000 = 3 个地址。再加故障余量、延迟释放、各核不均衡和保留段。每秒新建 2 万、平均持有 6 秒，稳态约 12 万条，需将关闭等待计入持有时间。
- **二层与 MTU**。沙箱如何获得默认网关 MAC 必须有答案，可由虚拟交换机提供静态邻居或受控 ARP 应答。外 IPv4 无选项、无内层标签时，底层 IP MTU 1500 可承载 1450 的内层 IP，外 IPv6 时为 1430。内层一层 VLAN 再减 4。检查两个方向的 DF、ICMP 差错和路径 MTU。TCP MSS 调整覆盖不了 UDP。
- **非理想输入**。非首片没有端口。重组上下文也要区分租户。ICMP 异常消息需解析引用的原始头并处理转换。首版可限定 IPv4、无分片、TCP，超出范围显式统计。避免把未知 VNI、异常长度或不可信来源送往共享服务。VNI 本身不提供身份认证。
- **性能**。先用软件校验和与普通路径建立基准。检查多段 mbuf、头部连续性、封装 headroom、内外层长度字段和网卡卸载标志。单独统计每核流量、端口使用、反查失败、跨核比例和尾延迟。每开启一种优化重放同一组验收场景。

### 23.8 十分钟实验与开发里程碑

打开 [Gateway-SNAT.pcap](Gateway-SNAT.pcap) 或查看 `gateway_lab.py`。该抓包是按本章假设合成的 G 两侧观测样本，未模拟 A、B 内部。第 20 章的 24 帧样本及 `vtep_lab.py` 单独用于双侧 VTEP 教学。

~~~
python gateway_lab.py
python gateway_lab.py -v
~~~

| 帧号 | 看什么 | 预期 |
|---|---|---|
| 1、3 | 两个 VXLAN SYN | VNI 不同，内层 IP 与 TCP 相同 |
| 2、4 | 裸 SYN | 源端口 40001、40002，目的仍为 VIP |
| 5、7 | 裸 SYN+ACK | 目的为转换地址，端口指向不同映射 |
| 6、8 | 封回的 SYN+ACK | 内层目的相同，VNI 与外层目的分别恢复 |
| 9 至 12 | 最后 ACK | 复用各自的转换端口，三次握手完成 |

Wireshark 输入 `vxlan.vni == 10001 || tcp.port == 40001`，应只看到 1、2、5、6、9、10。去掉端口条件后会漏掉所有裸包。样本混合了两个观察点，分析器可能将重复观察识别为重传。教学程序只模拟单核字典，无并发、计时器、真实协议栈或网卡。

| 阶段 | 交付与通过标准 |
|---|---|
| M0 路径确认 | 逐跳记录实际 A/B 模式和 B 输出，明确能否改源及谁拥有反向状态 |
| M1 单租户单核 | 静态绑定，固定远端和下一跳，双向验证 MAC、TTL、校验和、VNI 与回收 |
| M2 两租户重叠 | 同五元组并发，回包颠倒顺序、重传、超时重建，零跨租户交付 |
| M3 多核多机 | 改变队列与节点，核对 owner、故障行为、地址池耗尽与迟到包 |
| M4 控制面与性能 | 热更新、部分核失败回滚、撤租复用、MTU 边界、压力下丢包和延迟 |

排障时先找最后一个正确观察点。A 已看到两条不同连接但 G 没收到回复，先查 RS 与 B。G 收到正确转换端口但反查失败，先查节点和核。反查命中却到错沙箱，查域、代次、端点和内层 MAC。这样每次只排查一段。

<a id="ch24"></a>

## 24 标准 FullNAT 全流程 · 从服务下发到端口归还

**把自己放在 DPVS 的两个网口之间。** 如果只拿到一帧来自 RS 的 TCP 报文，目的地址是负载均衡器自己的 LIP，为什么它最后会离开另一块网卡，源地址还变成了 VIP？沿着这一帧往前追到 SYN，往后追到连接释放，就能把控制面、调度、连接表、协议栈和地址池连起来。

本章独立于 VXLAN。基线是 v1.10.2、IPv4、TCP、双臂直连、轮询调度、普通非持久服务、关闭 SYN Proxy、未配置 PROXY protocol、无丢包和分片。使用第 12 章的地址，固定观察其中一次选择 RS1 的连接。端口 443 在样本中仅作示范，内容是 5 字节请求和 5 字节响应，无 TLS。示例端口、初始序号、时间和 MAC 均为教学取值。

[下载 FullNAT-TCP.pcap，20 帧合成样本](FullNAT-TCP.pcap) · [回看双臂部署](#ch12) · [复习连接表](#ch05) · [复习多核分流](#ch06)

### 24.1 先把四个端点背下来

| 符号 | 地址与端口 | conn 成员 | 谁决定 |
|---|---|---|---|
| C，CIP:CP | 192.0.2.23:53124 | caddr / cport | 客户端选择源地址与临时端口 |
| V，VIP:VP | 192.0.2.100:443 | vaddr / vport | 客户端访问的虚拟服务 |
| L，LIP:LP | 10.0.0.200:40002 | laddr / lport | DPVS 从该服务的本地地址和端口资源中分配 |
| D，RIP:RP | 10.0.0.11:8443 | daddr / dport | 调度器选择的真实服务器及服务端口 |

~~~
客户端             DPVS 外侧 dpdk1     DPVS 内侧 dpdk0          RS1
  C ── C → V ────→ [ 查 IN  / 新建连接 / 改写 ] ──── L → D ──→ D
  C ←─ V → C ───── [ 查 OUT / 已有连接 / 还原 ] ←─── D → L ─── D
                         同一个 dp_vs_conn
~~~

方向永远以访问服务的客户端为参照。INBOUND 是客户端到 RS，OUTBOUND 是 RS 到客户端。两个方向都要经历一次物理 RX 和一次物理 TX。看见 inbound 时不要自动理解为外网卡。尤其留意连接缓存里的 in_dev，它可用于把请求发往 RS。

从客户端看，对端始终是 V。从 RS 的 IP/TCP 头看，对端始终是 L。普通 FNAT 通过改报文和跟踪连接保持两边的 TCP 语义，客户端与 RS 执行握手、拥塞控制、重传和字节流交付。用 Wireshark 会看到两个四元组，DPVS 内部靠一条连接关联它们。开启其他代理功能后需要另画时序图。

### 24.2 报文到来前，控制面准备了什么

在已经按第 11 章启动的独立空白实验环境中，下列命令与第 12 章对应。做过实验的读者直接检查现状，避免重复添加。确认前后网口和实际命名，使用随 DPVS 编译的工具。若地址已产生直连路由，先核对已有路由。

~~~
./dpip addr add 192.0.2.100/32 dev dpdk1
./dpip route add 192.0.2.0/24 dev dpdk1
./dpip route add 10.0.0.0/24 dev dpdk0
./ipvsadm -A -t 192.0.2.100:443 -s rr
./ipvsadm -a -t 192.0.2.100:443 -r 10.0.0.11:8443 -b
./ipvsadm -a -t 192.0.2.100:443 -r 10.0.0.12:8443 -b
./ipvsadm --add-laddr -z 10.0.0.200 -t 192.0.2.100:443 -F dpdk0
~~~

逐条把命令与内存对象对应起来。

1. 外口拥有 VIP，客户端所在网段能把发往 VIP 的以太帧送到 Director。直连时要能解析 VIP 的 MAC，上游路由引流时要检查下一跳。添加 IP 地址与创建 TCP 服务分别生效。
2. 两条路由分别服务于发回 C 和发往 D。请求到达时目的为 V，重写后的实际转发目标是 D。只验证去往 VIP 的路由不能证明两条输出路径正确。
3. -A 创建 `dp_vs_service`，普通服务按地址族、协议、VIP、端口等匹配。rr 绑定轮询调度器。-a 创建 `dp_vs_dest`，-b 指定该后端的 FullNAT 转发模式。阅读 `dp_vs_conn_bind_dest` 会看到按后端转发模式选择函数指针。
4. --add-laddr 把 10.0.0.200 作为这个服务的本地地址，关联 dpdk0 和端口资源。这里配置的是地址，40002 要等首包才分配。核对 LIP 是否在预期设备生效、端口资源是否已建、RS 是否能把回包送到它。
5. 管理命令经本地控制接口送入 DPVS。服务相关请求从 `dp_vs_service_set` 开始追，本地地址从 `src/ipvs/ip_vs_laddr.c` 的 laddr_sockopt_set 和 MSG_TYPE_LADDR_SET_ADD 追。结合第 3 章看工作核配置副本。控制面发布可供建连的对象，首个 SYN 触发数据面创建逐流记录。

~~~
./dpip link show
./dpip addr show
./dpip route show
./dpip neigh show
./ipvsadm -ln
./ipvsadm -G
./ipvsadm -lnc
~~~

服务、后端、LIP 应已出现。空闲时连接表可以为空。邻居表可在首次使用后学习。先在 RS 上确认监听端口是 8443，返回 LIP 的路由正确。无需在 RS 绑定 VIP。跨网段时 RS 的默认网关也无需固定为这台 Director，只需能把发往 LIP 的包送回有状态的节点。

### 24.3 首个 SYN 进入网卡，谁接管这个 mbuf

把第 1 帧放到桌面上。无 VLAN 的 Ethernet 头 14 字节，IPv4 头 20 字节，TCP 基本头 20 字节，MSS 选项 4 字节。IP 总长度 44，捕获长度 58，样本省略物理层填充与 FCS。源端口在从以太帧开头算起的偏移 34，TCP 序号在偏移 38。遇到 VLAN、IP 选项或 mbuf 数据指针已移动时要重新计算偏移。

| 层次 | 阅读入口 | 此时要回答的问题 |
|---|---|---|
| 收包 | `lcore_job_recv_fwd`、`lcore_process_packets` | 哪个 lcore 从哪个 RX queue 得到这一批 mbuf |
| 二层 | `netif_deliver_mbuf`、`netif_rcv_mbuf` | 设备、EtherType、主机包类型是否正确，L2 头是否已移开 |
| 三层 | `ipv4_rcv` | 版本、头长、总长、校验及元数据是否满足继续处理条件 |
| Hook | `INET_HOOK`、`dp_vs_pre_routing`、`dp_vs_in` | IPv4 PRE_ROUTING 中分别注册优先级 99 和 100 的处理逻辑 |
| IPVS | `__dp_vs_in`、`tcp_conn_lookup` | 协议处理器是谁，是否已有连接，是否应丢弃或转交其他核 |

先想一想，VIP 和 LIP 都是本机地址，为什么包没有直接交给本机 TCP 监听程序？因为 PRE_ROUTING 中的 IPVS 有机会先拿到包。正常命中后转发函数接管它，原始 IPv4 收包流程不会再按最初的目的地址继续本地交付。未命中而返回 ACCEPT 才可能继续走 `ipv4_rcv_fin`。ACCEPT 只表示该处放行。

### 24.4 连接未命中，什么时候允许调度

从 `src/ipvs/ip_vs_core.c` 的 __dp_vs_in 看三个输出。conn 给出连接，dir 给出方向，peer_cid 可能提示其他核心拥有它。TCP 的回调绑定可从 `src/ipvs/ip_vs_proto_tcp.c` 末尾的 .conn_lookup 和 .conn_sched 反查。

- `tcp_conn_lookup` 读取端口，结合协议、地址、访问策略等执行查询。`dp_vs_conn_get` 在当前工作核查找。哈希只是定位候选桶，同桶还需逐项判等。若已有重定向信息，先把报文交给对应核心，避免在错误核心重新调度。
- 普通本地未命中进入 `tcp_conn_sched`。排除 SYN Proxy 特殊分支后，要求 SYN 置位且 ACK、FIN、RST 均未置位。抓到孤立 ACK 并不意味着 DPVS 会为它补建一条 FNAT 连接。缺少服务或不符合条件时，检查防御配置和返回的 verdict。
- `dp_vs_service_lookup` 用 V 查到当前核上的服务。`dp_vs_schedule` 对普通服务调 svc->scheduler->schedule。开启持久化可能改走 `dp_vs_sched_persist`，本例跳过。
- `dp_vs_rr_schedule` 从 svc->sched_data 的下一项开始，跳过表头，选择满足 `dp_vs_dest_is_valid` 的对象并更新轮询位置。假设选中 10.0.0.11:8443。不同核的轮询进度可以不同。一个长连接里的后续 HTTP 请求不会每次推进轮询位置。
- 有服务但调度或建连失败时，普通 TCP 调度路径会返回资源错误并设置 DROP。要区分没有可用后端、连接池不足、LIP 绑定失败。三者都可能表现为客户端反复重传 SYN。

### 24.5 创建一条连接，为什么有两把查询键

`dp_vs_conn_new` 是连接生命周期的核心。先沿正常分支，再从函数末尾倒读失败清理标签。把 tuplehash_in 和 tuplehash_out 当成两个方向上的入口索引。以下所有键都写成报文刚进入 DPVS、尚未发生本次改写时的样子。

~~~
tuplehash_in  = IPv4 TCP 192.0.2.23:53124 → 192.0.2.100:443
tuplehash_out = IPv4 TCP 10.0.0.11:8443   → 10.0.0.200:40002
                             ↓
                    同一条 dp_vs_conn
                C、V、L、D、dest、local
          state、timeout、fnat_seq、转发函数、引用
~~~

这里最容易写错的是把 OUT 写成 V → C。那是 DPVS 已经转换完毕的客户端侧输出。RS 实际只看过 L → D，因此它发来的包一定按 D → L 查找。用这条规则也能推导 SNAT 的反查键。

1. 从连接池取对象，填入协议、地址和端口，初始化方向索引及引用。结构定义在 `include/ipvs/conn.h`。打印端口时检查网络字节序，比较抓包数字前使用 ntohs。
2. `dp_vs_conn_bind_dest` 绑定 D。FNAT 分支把 packet_xmit 指向 `dp_vs_xmit_fnat`，packet_out_xmit 指向 `dp_vs_out_xmit_fnat`。连接一旦创建，后续正常报文使用这组已绑定的转发操作。
3. `dp_vs_laddr_bind` 从服务选择本地地址。IPv4 分支构造 dsin 为 D，ssin 指定候选 LIP，调用 `sa_fetch` 得到 LP。分配失败时可以在尝试次数和可用地址数限制内换一个 LIP。端口 40002 并非直接复制 53124。
4. 写入 conn 的 laddr 和 lport，同时覆盖 tuplehash_out 的目的地址和端口。这个次序保证发布前的反向索引与未来真实回包一致。`dp_vs_redirect_init` 准备可选的跨核信息，`dp_vs_conn_hash` 和 `__dp_vs_conn_hash` 将两个方向加入查询结构。
5. 初始化超时与计时器，随后首包的状态迁移会确定该阶段超时。出现失败时沿 unbind_laddr、unbind_dest 等清理路径核对资源所有权。地址池端口、后端引用、连接对象都有自己的释放动作。

**容量怎么算。** 固定 TCP、某个 RIP:RP 和一个 LIP 时，两个并发连接不能拥有相同 LP，否则两个 D → L 回包无法区分。D 不同时有机会复用同一 LIP:LP，能否实现还受地址池按目的分桶及每核端口划分限制。假设一个热点后端每秒接收 4000 条新连接，每条含收尾平均占用 15 秒，就约有 60000 个映射。若每个 LIP 对该目的实际可用 48000 个端口，按 75% 水位规划，至少需要向上取整 60000 / 36000 = 2 个 LIP。再核对最忙核心的实际余量。第 6 章进一步解释 sa_miss。

### 24.6 从第 1 帧到第 2 帧，改写具体在哪里发生

在 `__dp_vs_in` 中，协议状态迁移发生在调用收发函数前。本例输入 SYN 将 NONE 推进 SYN_RECV。`xmit_inbound` 更新入向统计，检查后端与发送回调，调用 conn->packet_xmit。到这里已经有完整映射。知道映射并不保证包一定能送上网线。

~~~
xmit_inbound
  → conn->packet_xmit = dp_vs_xmit_fnat
    → __dp_vs_xmit_fnat4
      → 尝试快速发送，条件不足则继续普通路径
      → route4_output，目的 D，源 L
      → MTU、DF、可选 TTL、协议预处理
      → IPv4 地址 C → V 改成 L → D
      → proto->fnat_in_handler = tcp_fnat_in_handler
      → 校验和处理
      → LOCAL_OUT → ipv4_output → POST_ROUTING
      → 输出邻居与二层头 → netif_xmit → TX 队列
~~~

**普通路径。** `__dp_vs_xmit_fnat4` 用转换后的地址构造 flow4 查路由，此时原包头仍可能是 C → V。看调试器时要同时打印 flow4 和 iph。找不到路由会失败。超 MTU 且 DF 置位时，代码尝试发送需要分片的 ICMP。xmit_ttl 控制这一分支是否处理 TTL，本例使用关闭时的 64 → 64，不套用普通路由必减一的假定。

**三层与四层的先后。** 先写 LIP、RIP，清 IP 校验字段，再由 `tcp_fnat_in_handler` 处理 TCP 选项、序号和源目的端口。TCP 校验和包含 IPv4 伪头，伪头中就有新的源、目的地址。`tcp_send_csum` 要同时考虑软件与硬件卸载。修改选项可能改变头部位置或长度，观察源码如何重新取头指针。只改四个端点而留下原 TCP 校验和，接收方可能直接丢包。

**二层。** 直连 RS 时，发出帧的源 MAC 是内口 MAC，目的 MAC 是 RS 的 MAC。跨路由时目的 MAC 对应下一跳。邻居尚未解析时，关注 `neigh_output` 的等待队列、ARP 请求和后续发送。第一个包比后续包慢可能发生在这里。发送路径还可能先缓存再批量提交给 PMD。

**所有权。** `xmit_inbound` 调用发送回调后执行 `dp_vs_conn_put`，并返回 INET_STOLEN。连接引用与报文所有权是两件事。某些发送失败也返回 STOLEN，因为下层已经消费了 mbuf。不要在上层再次释放，也不要凭返回值宣称 RS 收到包。

### 24.7 从第 3 帧到第 4 帧，SYN+ACK 如何回来

1. RS 看到源 10.0.0.200:40002，目的 10.0.0.11:8443。它向 LIP 回 SYN+ACK。RS 的 ARP 和路由只需知道怎样到 LIP。此时还没有任何一个报文字段要求它知道客户端直达路由。
2. 内网口收到 D → L。进入同一套 PRE_ROUTING 和连接查询。OUT 索引命中，得到原连接与 OUTBOUND 方向。回程不需要把 40002 配成虚拟服务，也无需重新选后端。
3. `tcp_state_trans` 将 SYN+ACK 按 SYN 行处理，在这一版本的普通路径仍处于 SYN_RECV。`xmit_outbound` 执行出向统计并调用 packet_out_xmit。
4. `__dp_vs_out_xmit_fnat4` 的普通路径按 C 查回程路由，源取 V。地址恢复为 V → C。`tcp_fnat_out_handler` 保存 RS 的相关序号信息，把端口改为 443 → 53124，处理窗口、MSS、ACK 和 SACK，记录后续识别 TOA 条件所需的信息。
5. 重新计算或安排卸载校验和，经外侧下一跳发给 C。客户端收到 VIP 回应，确认的是自己发送的序列号空间。第 5 帧按 IN 再次命中原连接，状态进入 ESTABLISHED。

**如果第 3 帧到了却没有第 4 帧，先查哪儿？** 先核对第 3 帧是否精确反转了第 2 帧的地址和端口，再核对节点、lcore、重定向、连接存活，最后检查外侧输出路由与邻居。去改 RR 权重通常不能修复已建连接的回程。

### 24.8 逐帧推演，拿一支笔算完 20 帧

每个逻辑报文在负载均衡器两侧各记录一次。奇数帧为进入 DPVS，偶数帧为离开 DPVS。入向由 C → V 变成 L → D，出向由 D → L 变成 V → C。下表为绝对序号。S、A、P、F 分别代表 SYN、ACK、PSH、FIN。状态列来自源码状态表推导，PCAP 自身无法记录 DPVS 内存状态。



| 帧 | 方向及标志 | 收到 SEQ / ACK | 发出 SEQ / ACK | 载荷字节 | 处理后状态 |
|---|---|---|---|---|---|
| 1 → 2 | 入 S | 1000 / — | 7000 / — | 0 | SYN_RECV |
| 3 → 4 | 出 SA | 9000 / 7001 | 9000 / 1001 | 0 | SYN_RECV |
| 5 → 6 | 入 A | 1001 / 9001 | 7001 / 9001 | 0 | ESTABLISHED |
| 7 → 8 | 入 PA | 1001 / 9001 | 7001 / 9001 | 5 | ESTABLISHED |
| 9 → 10 | 出 PA | 9001 / 7006 | 9001 / 1006 | 5 | ESTABLISHED |
| 11 → 12 | 入 A | 1006 / 9006 | 7006 / 9006 | 0 | ESTABLISHED |
| 13 → 14 | 入 FA | 1006 / 9006 | 7006 / 9006 | 0 | CLOSE_WAIT |
| 15 → 16 | 出 A | 9006 / 7007 | 9006 / 1007 | 0 | CLOSE_WAIT |
| 17 → 18 | 出 FA | 9006 / 7007 | 9006 / 1007 | 0 | TIME_WAIT |
| 19 → 20 | 入 A | 1007 / 9007 | 7007 / 9007 | 0 | TIME_WAIT |

客户端初始序号为 1000。`tcp_in_init_seq` 用本地及后端地址、端口生成新初始序号，这里假设为 7000。于是 fnat_seq.delta 为 6000，按 32 位无符号数计算，可以回绕。该函数有重传保护，已经初始化的连接不应为同一 SYN 反复选择新序号。本例 RS 的初始序号是 9000。

~~~
客户端 → RS     SEQ_D = SEQ_C + 6000   (mod 2^32)
RS → 客户端     ACK_C = ACK_D - 6000   (mod 2^32)
RS → 客户端     SEQ 保持 RS 的序号空间
客户端 → RS     ACK 确认 RS 的序号空间
~~~

- **帧 1～4**。SYN 占一个序号。RS 看到 7000，就回 7001。客户端只发过 1000，所以它必须看到 1001。`tcp_out_adjust_seq` 同时处理包含客户端字节范围的 SACK 块。假设 RS 报告已收到区间 [7011, 7021)，客户端侧应看到 [1011, 1021)。只改累积 ACK 会让选择确认描述错误的字节范围。
- **帧 5～8**。纯 ACK 不占序号，所以第 5、7 帧都从 1001 开始。请求为 ping 加换行，共 5 字节。RS 收到的是 [7001, 7006)。TCP 的 TOA 选项没有占用这段序号空间。
- **帧 9～12**。RS 用一条带数据的 ACK 确认 7006，同时发送 pong 加换行。客户端看到 ACK 1006，自己再确认 9006。若要在两个抓包点核对数据，先比 TCP 载荷再比序号差。整帧哈希和校验和本就会变化。
- **帧 13～20**。客户端 FIN 占一个序号，RS 的 ACK 为 7007，回到客户端为 1007。RS 自己随后发送 FIN，客户端最终确认 9007。最后一个 ACK 仍需进行地址、端口及序号变换。

### 24.9 TCP 选项实验，为什么 ACK 长了 8 字节

先在 Wireshark 比较第 5、6 帧的 IPv4 Total Length 和 TCP Header Length。再看第 7、8 帧。纯 ACK 的 IP 长度从 40 变成 48，带数据请求从 45 变成 53。两组的 TCP 头都从 20 变成 28 字节，载荷分别保持 0 和 5。样本无 IP 选项。

~~~
第 6、8 帧 TCP 基本头后的 8 字节
fe 08 cf 84 c0 00 02 17
│  │  └─┬─┘ └────┬────┘
│  │    │        └─ 192.0.2.23，原始客户端地址
│  │    └────────── 0xcf84 = 53124，原始客户端端口
│  └─────────────── 长度含类型与长度本身，共 8
└────────────────── 254，本版使用的非标准 TCP 选项号
~~~

从 `include/ipvs/proto_tcp.h` 核验 TCP_OPT_ADDR 与 TCP_OLEN_IP4_ADDR。Wireshark 可能按实验性选项显示，直接看原始字节即可。这个例子没有把原始地址写入应用正文。RS 要让应用通过特定接口取到它，需要与该格式兼容的接收端支持。网络头的源仍是 LIP。

**为什么两帧都有 TOA？** `tcp_out_init_seq` 在 SYN+ACK 上记录 fdata_seq = 9000 + 1。客户端的第三次握手和首个请求的 ACK 都是 9001。`tcp_fnat_in_handler` 检查 ACK 数值相等、没有 SYN 和 RST，在未选用 PROXY protocol 的分支尝试插入 TOA。这一判断没有要求 TCP 载荷大于零，也没有用“只执行一次”来描述它。第 11 帧确认号已变为 9006，不再符合。实际应用可能在第三次握手就携带数据，或在收到回复前发送多段数据，因此观察次数会变。

**它怎样把选项放进去？** `tcp_in_add_toa` 检查路径 MTU、TCP 最大头长 60 字节和缓冲区可扩展性，追加空间并移动已有选项及数据，紧随基本头写 TOA，增加 doff 和 IP 长度。doff 的单位为 4 字节，20 → 28 对应 5 → 7。空间不足时调用者在特定错误下尝试 `tcp_in_prune_options` 并重试。日志中出现 TOA 添加失败时，仍应单独核对业务是否转发成功。

**MSS 和时间戳。** RS 在第 3 帧通告 MSS 1460，`tcp_out_adjust_mss` 在 IPv4 下扣掉 8，第 4 帧变成 1452。这个通告约束客户端往 RS 发的数据。1500 − 20 − 20 − 8 = 1452。还要单独考虑其他选项及真实路径 MTU。客户端 SYN 带时间戳时，`tcp_in_remove_ts` 会用 NOP 覆盖相应选项字节，头长不必缩短。教学样本只在握手中带 MSS，便于看清差值。

**不要把同一公式外推到所有特性。** PROXY protocol 会插入应用字节流，需要处理新增的字节及序号差。SYN Proxy 可以改变握手顺序和序号。选项扩展与载荷扩展对 TCP 序号有不同影响。切换特性后先重新量两侧 SYN 和第一段数据，参见第 8 章。

### 24.10 连接状态表怎么读，何时才真正释放端口

打开 `src/ipvs/ip_vs_proto_tcp.c` 第 78～90 行。列表示旧状态，行表示方向和包类型。`tcp_state_idx` 的判断顺序是 RST、SYN、FIN、ACK。因此 SYN+ACK 走 SYN 行，FIN+ACK 走 FIN 行。`tcp_state_trans` 对 FNAT 入向使用偏移 0、出向使用偏移 4。读表时先定方向和标志，再沿旧状态列找目标值。

| 当前事件 | 查表动作 | DPVS 新状态 | 源码默认超时 |
|---|---|---|---|
| 第 1 帧客户端 SYN | INPUT syn × NONE | SYN_RECV | 30 秒 |
| 第 3 帧 RS SYN+ACK | OUTPUT syn × SYN_RECV | SYN_RECV | 30 秒 |
| 第 5 帧 ACK | INPUT ack × SYN_RECV | ESTABLISHED | 90 秒 |
| 第 13 帧客户端 FIN | INPUT fin × ESTABLISHED | CLOSE_WAIT | 7 秒 |
| 第 15 帧 RS ACK | OUTPUT ack × CLOSE_WAIT | CLOSE_WAIT | 7 秒 |
| 第 17 帧 RS FIN | OUTPUT fin × CLOSE_WAIT | TIME_WAIT | 7 秒 |
| 第 19 帧最后 ACK | INPUT ack × TIME_WAIT | TIME_WAIT | 7 秒 |

这些名称是负载均衡器对报文的跟踪状态。对同一帧，客户端 socket、RS socket 和 DPVS 看到的状态可以三者不同。若 RS 先关闭，从 ESTABLISHED 经 OUTPUT fin 进入 FIN_WAIT，再收到客户端 FIN 时经 INPUT fin 到 TIME_WAIT。已建立时 RST 通常转 CLOSE，源码默认 3 秒。其他状态要按表查，例如 SYN_RECV 上的输入 RST 与输出 RST 结果不同。

状态转为 ESTABLISHED 时，满足标志条件的后端从 inactconns 移入 actconns。离开 ESTABLISHED 时反向移动。`dp_vs_conn_set_timeout` 对已建立 TCP 可使用正值的服务级 conn_timeout，否则取协议状态超时表。这里列的是源码初值，部署配置和计时调度都会影响观测时间。正常 `dp_vs_conn_put` 刷新计时器并释放本次引用。90 秒是空闲超时基准，持续有流量的连接可以远超 90 秒。

**最后 ACK 之后，按这个顺序读 `dp_vs_conn_expire`。**

1. 定时器到期，检查特殊处理和受控连接数量等条件。存在依赖时可能推迟回收。
2. 尝试 `dp_vs_conn_unhash`，让查询入口退出可见范围，配合引用计数判断是否仍有人使用。代码有重新挂表并刷新定时器的分支。一次计时器触发不等于对象已经释放。
3. 可以销毁时摘除定时器、解除控制关系，调用协议过期回调。`tcp_conn_expire` 对 FNAT 有双向 RST 处理，但 `tcp_send_rst` 限制在 ESTABLISHED。正常 TIME_WAIT 回收不会因此多出两帧 RST。若空闲已建立连接突然被重置，核对超时及双侧序号。
4. 继续看通用地址资源处理、解除后端绑定和 `dp_vs_laddr_unbind`。FNAT 对应的 LIP 端口在后者经 `sa_release` 归还，随后清理缓存报文和连接对象。要区分释放本次引用、流退出表、端口可再分配及删除服务配置这四件事。

### 24.11 为什么后续报文经过的函数变少

普通路径可以把设备和二层信息留给后续发送。打开 `__dp_vs_fast_xmit_fnat4` 与 `__dp_vs_fast_outxmit_fnat4` 对读。以请求方向为例，若允许快发、未设置 NOFASTXMIT、设备和两端 MAC 等缓存满足条件，快路可以完成 IP、协议回调与校验和处理，前推 Ethernet 头，填缓存 MAC 后调用 `netif_xmit`。缓存不满足时走普通路径。不同方向条件分别判断，别预设第几个包必然走快路。

| 观测点 | 观察到的内容 | 容易漏掉什么 |
|---|---|---|
| `dp_vs_schedule` | 新连接选择后端 | 全部正常已建流量 |
| `tcp_fnat_in_handler` 和 `tcp_fnat_out_handler` | TCP 两向改写 | 该包最终是否成功发出 |
| `route4_output` | 普通路径输出路由 | 快路直接发送 |
| POST_ROUTING | 走完整 IPv4 输出的包 | 绕过这一层的快速发送 |
| 对侧镜像或接收端 | 实际抵达的线上报文 | DPVS 内部所有权与状态变化 |

当发送侧本地抓包显示坏校验和时，核实抓取发生在网卡完成 TX 校验和卸载之前还是之后。对端接收包和物理口镜像更能说明线上结果。若端口由 DPDK 驱动直接接管，普通内核 tcpdump 可能看不到该接口。

### 24.12 单核能通，多核为何丢回包

前侧网卡可根据 C → V 散列到核 3，后侧网卡看见的是 D → L。即便两侧都支持对称 RSS，这两个四元组也没有简单互逆关系。普通连接索引按工作核组织，必须让回程找到 owner。

- 先查端口资源和硬件分流约束。若某部署用四个低位区分 16 个分区，40002 与 15 按位与得 2。这只说明示例中的分区编号，真实队列、lcore 和掩码要对照启动映射。不能用 2 推断物理 CPU 编号。
- 在接收、查表、重定向、实际发送四个点分别记录 lcore 与方向。若本地 miss 后在其他核命中，先核对 peer_cid 和 ring 投递，再看是否需要修正网卡规则。软件重定向存在额外排队成本。
- 跨机器时，连接哈希和本机跨核通信无法找到另一台机器的状态。检查 LIP 的 ARP 或路由归属。配置一致与连接一致是两项独立验证。

### 24.13 同一个 FullNAT 模式换成 UDP 会怎样

四个端点和双向查询原则仍然适用。例如 C:53124 → V:53 可转换为 L:40002 → D:5353，响应必须按 D:5353 → L:40002 命中。UDP 没有 SYN、序号、ACK 和 FIN，首个符合服务条件的数据报即可触发调度，后续报文靠元组和超时维持映射。不要用 TCP 的握手状态解释 UDP 连接数。

读 `src/ipvs/ip_vs_proto_udp.c` 中的 `udp_conn_lookup`、`udp_conn_sched`、`udp_fnat_in_pre_handler`、`udp_fnat_in_handler`、`udp_fnat_out_handler`。预处理还可能涉及 UOA，需检查 g_uoa_mode、g_uoa_max_trail 和接收端支持。切换为 UDP 后实验应比较首个请求、连续请求、首次回复、超过有效空闲期后的新请求，记录是否复用 D 和 LP。一个端口被重新分配后，过迟到达的旧响应可能造成歧义，验证时要同时记录应用事务标识。

### 24.14 实操课，怎样用证据定位 FullNAT 故障

在 Wireshark 中查看 TCP 的原始序号和确认号字段 tcp.seq_raw、tcp.ack_raw，或关闭相对序号显示。默认相对序号会把两侧握手起点都归一化，容易掩盖 6000 的差。下面各行分别作为显示过滤器使用。

~~~
tcp.port == 53124
tcp.port == 40002
tcp.flags.syn == 1
frame.number == 5 || frame.number == 6
tcp.hdr_len == 28
tcp.len == 5
tcp.flags.fin == 1
~~~

从上到下预期命中 10、10、4、2、2、4、4 帧。第 6、8 帧的 TCP 头均为 28 字节。若按 tcp.stream 跟踪，只会看到某一侧的会话。用两侧 IP、端口、载荷、时间和序号差做关联。样本时延人为设定，不可用来估算转发耗时。

**真实实验。** 按第 12 章先让两个后端在 8443 提供明文 HTTP 服务。客户端和 RS 是普通 Linux 网络栈时，可在两端分别抓包。只在自己的隔离实验环境执行，接口用实际名称替换。客户端先运行第一条，RS1 运行第二条，另开客户端终端运行第三条。若轮询选中 RS2，改查 RS2 的抓包。

~~~
tcpdump -ni eth0 -s 0 -w client.pcap 'host 192.0.2.100 and tcp port 443'
tcpdump -ni eth0 -s 0 -w rs1.pcap 'host 10.0.0.200 and tcp port 8443'
curl --noproxy '*' --http1.1 -H 'Connection: close' http://192.0.2.100:443/
~~~

采样前后分别记录 `./ipvsadm -ln --stats --exact`、`./ipvsadm -G`、`./dpip -s addr show`。小规模实验中在连接存活期间查看 `./ipvsadm -lnc`。若请求结束太快，可使用保持连接的测试服务。真实序号、源端口、选项、数据长度、先关闭的一方都可能变化。记录实际值，再按 24.8 的公式重算。

| 最后已确认事实 | 下一项检查 | 可以暂时排除的误解 |
|---|---|---|
| C 发出 SYN，外口未见 | VIP 邻居、路由、VLAN、物理 RX | 此时还没有依据怀疑端口池 |
| 外口收到 SYN，未查到服务 | 地址族、协议、VIP、VP、当前核配置 | VIP 地址存在不代表有该 TCP 服务 |
| 选到 D，未建立连接 | 连接池、可用 LIP、sa_fetch、每核分区 | RS 可用不保证有转换端口 |
| 有连接，未见内侧 SYN | 到 D 的路由、MTU、邻居和 TX | 建表早于发送完成 |
| RS 收到 SYN，没有 SYN+ACK | 监听、入站策略、到 LIP 的回程 | RS 通常无需直接路由到 CIP |
| 内口收到 SYN+ACK，外口没有 | D → L 精确反查、核归属、超时、到 C 的路由 | 回包无需新建虚拟服务 |
| 三次握手正常，大包失败 | DF、ICMP、MSS、选项空间、校验和 | 小包通过不能证明 MTU 合适 |
| 业务通，应用拿不到 CIP | 第 6、8 帧对应的选项、RS 接收支持 | 源地址改成 LIP 是 FNAT 的预期行为 |
| 短连接压测后部分失败 | 按核看 sa_miss、热点 D、关闭等待和端口归还 | 节点总余量不能代表单个桶 |
| 发包统计增长，某个输出 Hook 不增长 | 对照快路、慢路及网卡镜像 | 一个 Hook 的计数不能代表全部转发 |

### 24.15 源码复习卡，关闭答案后自己画图

在 HTML 版点击下表函数名，进入离线源码后也可以在搜索框输入冒号加行号定位，例如 `:934`。行号固定于本书提交。每次先预测变量值，再看源码。

| 文件及参考行 | 要追的动作 | 读完能回答什么 |
|---|---|---|
| ip_vs_core.c 934、1134 | `__dp_vs_in`，dp_vs_ops | 哪个 Hook 先接管，dir 谁填写 |
| ip_vs_proto_tcp.c 739、819 | `tcp_conn_sched`、`tcp_conn_lookup` | 什么情况可能创建新连接 |
| ip_vs_core.c 276，ip_vs_rr.c 37 | `dp_vs_schedule`、`dp_vs_rr_schedule` | 第二个数据段为何不会轮询到另一台 RS |
| ip_vs_conn.c 341、917～934 | `dp_vs_conn_bind_dest`、`dp_vs_conn_new` | 两个发送回调和两个索引何时确定 |
| ip_vs_laddr.c 168～255 | `dp_vs_laddr_bind` | 为什么要把 D 传给端口分配器 |
| ip_vs_conn.c 208、237、1008 | `dp_vs_conn_hashkey`、`__dp_vs_conn_hash`、`dp_vs_conn_get` | 为什么回包只需一次方向正确的查找 |
| ip_vs_xmit.c 392、719 | `__dp_vs_xmit_fnat4`、`__dp_vs_out_xmit_fnat4` | 两次查路由使用哪个目的 IP |
| ip_vs_proto_tcp.c 877、956 | `tcp_fnat_in_handler`、`tcp_fnat_out_handler` | 为什么第 3 帧和第 4 帧的 ACK 差 6000 |
| ip_vs_proto_tcp.c 78、1044、1066 | `tcp_state_idx`、`tcp_state_trans` | 哪个包使连接第一次进入 ESTABLISHED |
| ip_vs_conn.c 515、640、1171 | `dp_vs_conn_set_timeout`、`dp_vs_conn_expire`、`dp_vs_conn_put` | 哪一步才允许端口归还 |

最后做一次闭卷推导。假设另一条连接客户端初始序号 300，DPVS 选出的新序号 8300，RS 初始序号 11000。客户端在握手后连续发 12 字节，RS 一次性确认。先写出内外两侧 SYN+ACK 和数据确认的 SEQ、ACK，再检查下段答案。

**验算。** 差值 8000。RS 的 SYN+ACK 是 11000 / 8301，客户端看到 11000 / 301。RS 若未发送应用数据，确认请求时为 11001 / 8313，客户端看到 11001 / 313。若将 8 字节 TOA 也加到了 8313 上，重新区分 TCP 选项和应用字节。若这些值都能独立推出，再回到第 23 章，把那里的网关转换地址当成这里的 C，就能一层层还原两台设备各自维护的映射。
