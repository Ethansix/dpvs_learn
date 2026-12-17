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

`src/scheduler.c` 管理核上的任务和执行频率；`src/ipvs/ip_vs_sched.c` 管理虚拟服务的调度算法。名字相近，职责相差很大。追踪时找 `dpvs_lcore_job_register`、`LCORE_JOB_LOOP` 和具体回调。`src/timer.c` 通过 DPDK 定时器驱动分层时间轮，管理大量超时。慢回调会拉长循环，连带影响 RX、消息和计时器的及时性。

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
