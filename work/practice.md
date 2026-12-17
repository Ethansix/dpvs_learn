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
