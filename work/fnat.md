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
3. -A 创建 §dp_vs_service§，普通服务按地址族、协议、VIP、端口等匹配。rr 绑定轮询调度器。-a 创建 §dp_vs_dest§，-b 指定该后端的 FullNAT 转发模式。阅读 §dp_vs_conn_bind_dest§ 会看到按后端转发模式选择函数指针。
4. --add-laddr 把 10.0.0.200 作为这个服务的本地地址，关联 dpdk0 和端口资源。这里配置的是地址，40002 要等首包才分配。核对 LIP 是否在预期设备生效、端口资源是否已建、RS 是否能把回包送到它。
5. 管理命令经本地控制接口送入 DPVS。服务相关请求从 §dp_vs_service_set§ 开始追，本地地址从 §src/ipvs/ip_vs_laddr.c§ 的 laddr_sockopt_set 和 MSG_TYPE_LADDR_SET_ADD 追。结合第 3 章看工作核配置副本。控制面发布可供建连的对象，首个 SYN 触发数据面创建逐流记录。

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
| 收包 | §lcore_job_recv_fwd§、§lcore_process_packets§ | 哪个 lcore 从哪个 RX queue 得到这一批 mbuf |
| 二层 | §netif_deliver_mbuf§、§netif_rcv_mbuf§ | 设备、EtherType、主机包类型是否正确，L2 头是否已移开 |
| 三层 | §ipv4_rcv§ | 版本、头长、总长、校验及元数据是否满足继续处理条件 |
| Hook | §INET_HOOK§、§dp_vs_pre_routing§、§dp_vs_in§ | IPv4 PRE_ROUTING 中分别注册优先级 99 和 100 的处理逻辑 |
| IPVS | §__dp_vs_in§、§tcp_conn_lookup§ | 协议处理器是谁，是否已有连接，是否应丢弃或转交其他核 |

先想一想，VIP 和 LIP 都是本机地址，为什么包没有直接交给本机 TCP 监听程序？因为 PRE_ROUTING 中的 IPVS 有机会先拿到包。正常命中后转发函数接管它，原始 IPv4 收包流程不会再按最初的目的地址继续本地交付。未命中而返回 ACCEPT 才可能继续走 §ipv4_rcv_fin§。ACCEPT 只表示该处放行。

### 24.4 连接未命中，什么时候允许调度

从 §src/ipvs/ip_vs_core.c§ 的 __dp_vs_in 看三个输出。conn 给出连接，dir 给出方向，peer_cid 可能提示其他核心拥有它。TCP 的回调绑定可从 §src/ipvs/ip_vs_proto_tcp.c§ 末尾的 .conn_lookup 和 .conn_sched 反查。

- §tcp_conn_lookup§ 读取端口，结合协议、地址、访问策略等执行查询。§dp_vs_conn_get§ 在当前工作核查找。哈希只是定位候选桶，同桶还需逐项判等。若已有重定向信息，先把报文交给对应核心，避免在错误核心重新调度。
- 普通本地未命中进入 §tcp_conn_sched§。排除 SYN Proxy 特殊分支后，要求 SYN 置位且 ACK、FIN、RST 均未置位。抓到孤立 ACK 并不意味着 DPVS 会为它补建一条 FNAT 连接。缺少服务或不符合条件时，检查防御配置和返回的 verdict。
- §dp_vs_service_lookup§ 用 V 查到当前核上的服务。§dp_vs_schedule§ 对普通服务调 svc->scheduler->schedule。开启持久化可能改走 §dp_vs_sched_persist§，本例跳过。
- §dp_vs_rr_schedule§ 从 svc->sched_data 的下一项开始，跳过表头，选择满足 §dp_vs_dest_is_valid§ 的对象并更新轮询位置。假设选中 10.0.0.11:8443。不同核的轮询进度可以不同。一个长连接里的后续 HTTP 请求不会每次推进轮询位置。
- 有服务但调度或建连失败时，普通 TCP 调度路径会返回资源错误并设置 DROP。要区分没有可用后端、连接池不足、LIP 绑定失败。三者都可能表现为客户端反复重传 SYN。

### 24.5 创建一条连接，为什么有两把查询键

§dp_vs_conn_new§ 是连接生命周期的核心。先沿正常分支，再从函数末尾倒读失败清理标签。把 tuplehash_in 和 tuplehash_out 当成两个方向上的入口索引。以下所有键都写成报文刚进入 DPVS、尚未发生本次改写时的样子。

~~~
tuplehash_in  = IPv4 TCP 192.0.2.23:53124 → 192.0.2.100:443
tuplehash_out = IPv4 TCP 10.0.0.11:8443   → 10.0.0.200:40002
                             ↓
                    同一条 dp_vs_conn
                C、V、L、D、dest、local
          state、timeout、fnat_seq、转发函数、引用
~~~

这里最容易写错的是把 OUT 写成 V → C。那是 DPVS 已经转换完毕的客户端侧输出。RS 实际只看过 L → D，因此它发来的包一定按 D → L 查找。用这条规则也能推导 SNAT 的反查键。

1. 从连接池取对象，填入协议、地址和端口，初始化方向索引及引用。结构定义在 §include/ipvs/conn.h§。打印端口时检查网络字节序，比较抓包数字前使用 ntohs。
2. §dp_vs_conn_bind_dest§ 绑定 D。FNAT 分支把 packet_xmit 指向 §dp_vs_xmit_fnat§，packet_out_xmit 指向 §dp_vs_out_xmit_fnat§。连接一旦创建，后续正常报文使用这组已绑定的转发操作。
3. §dp_vs_laddr_bind§ 从服务选择本地地址。IPv4 分支构造 dsin 为 D，ssin 指定候选 LIP，调用 §sa_fetch§ 得到 LP。分配失败时可以在尝试次数和可用地址数限制内换一个 LIP。端口 40002 并非直接复制 53124。
4. 写入 conn 的 laddr 和 lport，同时覆盖 tuplehash_out 的目的地址和端口。这个次序保证发布前的反向索引与未来真实回包一致。§dp_vs_redirect_init§ 准备可选的跨核信息，§dp_vs_conn_hash§ 和 §__dp_vs_conn_hash§ 将两个方向加入查询结构。
5. 初始化超时与计时器，随后首包的状态迁移会确定该阶段超时。出现失败时沿 unbind_laddr、unbind_dest 等清理路径核对资源所有权。地址池端口、后端引用、连接对象都有自己的释放动作。

**容量怎么算。** 固定 TCP、某个 RIP:RP 和一个 LIP 时，两个并发连接不能拥有相同 LP，否则两个 D → L 回包无法区分。D 不同时有机会复用同一 LIP:LP，能否实现还受地址池按目的分桶及每核端口划分限制。假设一个热点后端每秒接收 4000 条新连接，每条含收尾平均占用 15 秒，就约有 60000 个映射。若每个 LIP 对该目的实际可用 48000 个端口，按 75% 水位规划，至少需要向上取整 60000 / 36000 = 2 个 LIP。再核对最忙核心的实际余量。第 6 章进一步解释 sa_miss。

### 24.6 从第 1 帧到第 2 帧，改写具体在哪里发生

在 §__dp_vs_in§ 中，协议状态迁移发生在调用收发函数前。本例输入 SYN 将 NONE 推进 SYN_RECV。§xmit_inbound§ 更新入向统计，检查后端与发送回调，调用 conn->packet_xmit。到这里已经有完整映射。知道映射并不保证包一定能送上网线。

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

**普通路径。** §__dp_vs_xmit_fnat4§ 用转换后的地址构造 flow4 查路由，此时原包头仍可能是 C → V。看调试器时要同时打印 flow4 和 iph。找不到路由会失败。超 MTU 且 DF 置位时，代码尝试发送需要分片的 ICMP。xmit_ttl 控制这一分支是否处理 TTL，本例使用关闭时的 64 → 64，不套用普通路由必减一的假定。

**三层与四层的先后。** 先写 LIP、RIP，清 IP 校验字段，再由 §tcp_fnat_in_handler§ 处理 TCP 选项、序号和源目的端口。TCP 校验和包含 IPv4 伪头，伪头中就有新的源、目的地址。§tcp_send_csum§ 要同时考虑软件与硬件卸载。修改选项可能改变头部位置或长度，观察源码如何重新取头指针。只改四个端点而留下原 TCP 校验和，接收方可能直接丢包。

**二层。** 直连 RS 时，发出帧的源 MAC 是内口 MAC，目的 MAC 是 RS 的 MAC。跨路由时目的 MAC 对应下一跳。邻居尚未解析时，关注 §neigh_output§ 的等待队列、ARP 请求和后续发送。第一个包比后续包慢可能发生在这里。发送路径还可能先缓存再批量提交给 PMD。

**所有权。** §xmit_inbound§ 调用发送回调后执行 §dp_vs_conn_put§，并返回 INET_STOLEN。连接引用与报文所有权是两件事。某些发送失败也返回 STOLEN，因为下层已经消费了 mbuf。不要在上层再次释放，也不要凭返回值宣称 RS 收到包。

### 24.7 从第 3 帧到第 4 帧，SYN+ACK 如何回来

1. RS 看到源 10.0.0.200:40002，目的 10.0.0.11:8443。它向 LIP 回 SYN+ACK。RS 的 ARP 和路由只需知道怎样到 LIP。此时还没有任何一个报文字段要求它知道客户端直达路由。
2. 内网口收到 D → L。进入同一套 PRE_ROUTING 和连接查询。OUT 索引命中，得到原连接与 OUTBOUND 方向。回程不需要把 40002 配成虚拟服务，也无需重新选后端。
3. §tcp_state_trans§ 将 SYN+ACK 按 SYN 行处理，在这一版本的普通路径仍处于 SYN_RECV。§xmit_outbound§ 执行出向统计并调用 packet_out_xmit。
4. §__dp_vs_out_xmit_fnat4§ 的普通路径按 C 查回程路由，源取 V。地址恢复为 V → C。§tcp_fnat_out_handler§ 保存 RS 的相关序号信息，把端口改为 443 → 53124，处理窗口、MSS、ACK 和 SACK，记录后续识别 TOA 条件所需的信息。
5. 重新计算或安排卸载校验和，经外侧下一跳发给 C。客户端收到 VIP 回应，确认的是自己发送的序列号空间。第 5 帧按 IN 再次命中原连接，状态进入 ESTABLISHED。

**如果第 3 帧到了却没有第 4 帧，先查哪儿？** 先核对第 3 帧是否精确反转了第 2 帧的地址和端口，再核对节点、lcore、重定向、连接存活，最后检查外侧输出路由与邻居。去改 RR 权重通常不能修复已建连接的回程。

### 24.8 逐帧推演，拿一支笔算完 20 帧

每个逻辑报文在负载均衡器两侧各记录一次。奇数帧为进入 DPVS，偶数帧为离开 DPVS。入向由 C → V 变成 L → D，出向由 D → L 变成 V → C。下表为绝对序号。S、A、P、F 分别代表 SYN、ACK、PSH、FIN。状态列来自源码状态表推导，PCAP 自身无法记录 DPVS 内存状态。

@@PLAYER@@

| 帧 | 方向及标志 | 收到 SEQ / ACK | 发出 SEQ / ACK | 载荷字节 | 处理后状态 |
|---|---|---|---|---|---|
@@FRAMES@@

客户端初始序号为 1000。§tcp_in_init_seq§ 用本地及后端地址、端口生成新初始序号，这里假设为 7000。于是 fnat_seq.delta 为 6000，按 32 位无符号数计算，可以回绕。该函数有重传保护，已经初始化的连接不应为同一 SYN 反复选择新序号。本例 RS 的初始序号是 9000。

~~~
客户端 → RS     SEQ_D = SEQ_C + 6000   (mod 2^32)
RS → 客户端     ACK_C = ACK_D - 6000   (mod 2^32)
RS → 客户端     SEQ 保持 RS 的序号空间
客户端 → RS     ACK 确认 RS 的序号空间
~~~

- **帧 1～4**。SYN 占一个序号。RS 看到 7000，就回 7001。客户端只发过 1000，所以它必须看到 1001。§tcp_out_adjust_seq§ 同时处理包含客户端字节范围的 SACK 块。假设 RS 报告已收到区间 [7011, 7021)，客户端侧应看到 [1011, 1021)。只改累积 ACK 会让选择确认描述错误的字节范围。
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

从 §include/ipvs/proto_tcp.h§ 核验 TCP_OPT_ADDR 与 TCP_OLEN_IP4_ADDR。Wireshark 可能按实验性选项显示，直接看原始字节即可。这个例子没有把原始地址写入应用正文。RS 要让应用通过特定接口取到它，需要与该格式兼容的接收端支持。网络头的源仍是 LIP。

**为什么两帧都有 TOA？** §tcp_out_init_seq§ 在 SYN+ACK 上记录 fdata_seq = 9000 + 1。客户端的第三次握手和首个请求的 ACK 都是 9001。§tcp_fnat_in_handler§ 检查 ACK 数值相等、没有 SYN 和 RST，在未选用 PROXY protocol 的分支尝试插入 TOA。这一判断没有要求 TCP 载荷大于零，也没有用“只执行一次”来描述它。第 11 帧确认号已变为 9006，不再符合。实际应用可能在第三次握手就携带数据，或在收到回复前发送多段数据，因此观察次数会变。

**它怎样把选项放进去？** §tcp_in_add_toa§ 检查路径 MTU、TCP 最大头长 60 字节和缓冲区可扩展性，追加空间并移动已有选项及数据，紧随基本头写 TOA，增加 doff 和 IP 长度。doff 的单位为 4 字节，20 → 28 对应 5 → 7。空间不足时调用者在特定错误下尝试 §tcp_in_prune_options§ 并重试。日志中出现 TOA 添加失败时，仍应单独核对业务是否转发成功。

**MSS 和时间戳。** RS 在第 3 帧通告 MSS 1460，§tcp_out_adjust_mss§ 在 IPv4 下扣掉 8，第 4 帧变成 1452。这个通告约束客户端往 RS 发的数据。1500 − 20 − 20 − 8 = 1452。还要单独考虑其他选项及真实路径 MTU。客户端 SYN 带时间戳时，§tcp_in_remove_ts§ 会用 NOP 覆盖相应选项字节，头长不必缩短。教学样本只在握手中带 MSS，便于看清差值。

**不要把同一公式外推到所有特性。** PROXY protocol 会插入应用字节流，需要处理新增的字节及序号差。SYN Proxy 可以改变握手顺序和序号。选项扩展与载荷扩展对 TCP 序号有不同影响。切换特性后先重新量两侧 SYN 和第一段数据，参见第 8 章。

### 24.10 连接状态表怎么读，何时才真正释放端口

打开 §src/ipvs/ip_vs_proto_tcp.c§ 第 78～90 行。列表示旧状态，行表示方向和包类型。§tcp_state_idx§ 的判断顺序是 RST、SYN、FIN、ACK。因此 SYN+ACK 走 SYN 行，FIN+ACK 走 FIN 行。§tcp_state_trans§ 对 FNAT 入向使用偏移 0、出向使用偏移 4。读表时先定方向和标志，再沿旧状态列找目标值。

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

状态转为 ESTABLISHED 时，满足标志条件的后端从 inactconns 移入 actconns。离开 ESTABLISHED 时反向移动。§dp_vs_conn_set_timeout§ 对已建立 TCP 可使用正值的服务级 conn_timeout，否则取协议状态超时表。这里列的是源码初值，部署配置和计时调度都会影响观测时间。正常 §dp_vs_conn_put§ 刷新计时器并释放本次引用。90 秒是空闲超时基准，持续有流量的连接可以远超 90 秒。

**最后 ACK 之后，按这个顺序读 §dp_vs_conn_expire§。**

1. 定时器到期，检查特殊处理和受控连接数量等条件。存在依赖时可能推迟回收。
2. 尝试 §dp_vs_conn_unhash§，让查询入口退出可见范围，配合引用计数判断是否仍有人使用。代码有重新挂表并刷新定时器的分支。一次计时器触发不等于对象已经释放。
3. 可以销毁时摘除定时器、解除控制关系，调用协议过期回调。§tcp_conn_expire§ 对 FNAT 有双向 RST 处理，但 §tcp_send_rst§ 限制在 ESTABLISHED。正常 TIME_WAIT 回收不会因此多出两帧 RST。若空闲已建立连接突然被重置，核对超时及双侧序号。
4. 继续看通用地址资源处理、解除后端绑定和 §dp_vs_laddr_unbind§。FNAT 对应的 LIP 端口在后者经 §sa_release§ 归还，随后清理缓存报文和连接对象。要区分释放本次引用、流退出表、端口可再分配及删除服务配置这四件事。

### 24.11 为什么后续报文经过的函数变少

普通路径可以把设备和二层信息留给后续发送。打开 §__dp_vs_fast_xmit_fnat4§ 与 §__dp_vs_fast_outxmit_fnat4§ 对读。以请求方向为例，若允许快发、未设置 NOFASTXMIT、设备和两端 MAC 等缓存满足条件，快路可以完成 IP、协议回调与校验和处理，前推 Ethernet 头，填缓存 MAC 后调用 §netif_xmit§。缓存不满足时走普通路径。不同方向条件分别判断，别预设第几个包必然走快路。

| 观测点 | 观察到的内容 | 容易漏掉什么 |
|---|---|---|
| §dp_vs_schedule§ | 新连接选择后端 | 全部正常已建流量 |
| §tcp_fnat_in_handler§ 和 §tcp_fnat_out_handler§ | TCP 两向改写 | 该包最终是否成功发出 |
| §route4_output§ | 普通路径输出路由 | 快路直接发送 |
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

读 §src/ipvs/ip_vs_proto_udp.c§ 中的 §udp_conn_lookup§、§udp_conn_sched§、§udp_fnat_in_pre_handler§、§udp_fnat_in_handler§、§udp_fnat_out_handler§。预处理还可能涉及 UOA，需检查 g_uoa_mode、g_uoa_max_trail 和接收端支持。切换为 UDP 后实验应比较首个请求、连续请求、首次回复、超过有效空闲期后的新请求，记录是否复用 D 和 LP。一个端口被重新分配后，过迟到达的旧响应可能造成歧义，验证时要同时记录应用事务标识。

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

采样前后分别记录 §./ipvsadm -ln --stats --exact§、§./ipvsadm -G§、§./dpip -s addr show§。小规模实验中在连接存活期间查看 §./ipvsadm -lnc§。若请求结束太快，可使用保持连接的测试服务。真实序号、源端口、选项、数据长度、先关闭的一方都可能变化。记录实际值，再按 24.8 的公式重算。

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

在 HTML 版点击下表函数名，进入离线源码后也可以在搜索框输入冒号加行号定位，例如 §:934§。行号固定于本书提交。每次先预测变量值，再看源码。

| 文件及参考行 | 要追的动作 | 读完能回答什么 |
|---|---|---|
| ip_vs_core.c 934、1134 | §__dp_vs_in§，dp_vs_ops | 哪个 Hook 先接管，dir 谁填写 |
| ip_vs_proto_tcp.c 739、819 | §tcp_conn_sched§、§tcp_conn_lookup§ | 什么情况可能创建新连接 |
| ip_vs_core.c 276，ip_vs_rr.c 37 | §dp_vs_schedule§、§dp_vs_rr_schedule§ | 第二个数据段为何不会轮询到另一台 RS |
| ip_vs_conn.c 341、917～934 | §dp_vs_conn_bind_dest§、§dp_vs_conn_new§ | 两个发送回调和两个索引何时确定 |
| ip_vs_laddr.c 168～255 | §dp_vs_laddr_bind§ | 为什么要把 D 传给端口分配器 |
| ip_vs_conn.c 208、237、1008 | §dp_vs_conn_hashkey§、§__dp_vs_conn_hash§、§dp_vs_conn_get§ | 为什么回包只需一次方向正确的查找 |
| ip_vs_xmit.c 392、719 | §__dp_vs_xmit_fnat4§、§__dp_vs_out_xmit_fnat4§ | 两次查路由使用哪个目的 IP |
| ip_vs_proto_tcp.c 877、956 | §tcp_fnat_in_handler§、§tcp_fnat_out_handler§ | 为什么第 3 帧和第 4 帧的 ACK 差 6000 |
| ip_vs_proto_tcp.c 78、1044、1066 | §tcp_state_idx§、§tcp_state_trans§ | 哪个包使连接第一次进入 ESTABLISHED |
| ip_vs_conn.c 515、640、1171 | §dp_vs_conn_set_timeout§、§dp_vs_conn_expire§、§dp_vs_conn_put§ | 哪一步才允许端口归还 |

最后做一次闭卷推导。假设另一条连接客户端初始序号 300，DPVS 选出的新序号 8300，RS 初始序号 11000。客户端在握手后连续发 12 字节，RS 一次性确认。先写出内外两侧 SYN+ACK 和数据确认的 SEQ、ACK，再检查下段答案。

**验算。** 差值 8000。RS 的 SYN+ACK 是 11000 / 8301，客户端看到 11000 / 301。RS 若未发送应用数据，确认请求时为 11001 / 8313，客户端看到 11001 / 313。若将 8 字节 TOA 也加到了 8313 上，重新区分 TCP 选项和应用字节。若这些值都能独立推出，再回到第 23 章，把那里的网关转换地址当成这里的 C，就能一层层还原两台设备各自维护的映射。
