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
