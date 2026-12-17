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

把 10001 和 20001 同时换成 10002 和 20002 就得到 B。外层源、目的 IP 一样，内层字段也一样。若与 RS 接口约定了 TOA、PROXY protocol 或重写 TCP 序列号，测试时还要检查相关选项和数据长度。第一阶段先关这些扩展，固定一个 RS，每次只改变一个条件。

### 最小闭环的边界

首版只接收配置过的本地单播 VTEP 目的地址、入口范围、对端和 VNI，限定无内层标签、无分片、无 IP 选项、无嵌套、单转发核、静态下一跳。将内层目的 MAC 限于本段本机接收集合，内层仅支持定义好的 LB 业务。未知单播、广播、组播合称 BUM，初版不泛洪。若只实现静态邻居，必须同时安排对端静态解析，避免第一步就卡在 ARP。尚未支持的流量要可计数、明确拒绝或交给已隔离的处理路径。不能为方便调通让它泄入默认租户。

选用这一范围是为了先证明最难的重叠回程。完整二层交换还需要 FDB、MAC 老化和迁移、BUM 复制、环路处理。采用 EVPN 还涉及控制平面学习与撤销。它们都可以独立规划。若实际只做单臂前端 VXLAN，优先阅读第 19 章的共享后端约束。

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

校验要按顺序进行。确认 IP 长度充分、IHL 合法、分片政策、UDP 头在界内、UDP 长度与 IP payload 一致或按明确策略裁剪、VXLAN 头及最小内层帧齐全。校验和状态须分清外层和内层，接收标记未知时有软件路径。IPv4 外层允许 UDP 零校验和，非零时按标准验证。IPv6 外层以计算有效 UDP 校验和为基线，零校验和隧道有额外规范限制。重新解析内层时，不能把外层 RX checksum 良好当作内层也正确。`DROP` 让 hook 框架释放，若已自行消费必须返回 `STOLEN`。这一点可在 `inet_hook` 相应实现处核对。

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
