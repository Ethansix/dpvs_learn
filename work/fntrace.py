from scapy.layers.l2 import Ether
from scapy.layers.inet import IP,TCP
from scapy.utils import wrpcap,rdpcap,checksum
import struct,json
from pathlib import Path
from ipaddress import IPv4Address
C=('192.0.2.23',53124)
V=('192.0.2.100',443)
L=('10.0.0.200',40002)
D=('10.0.0.11',8443)
toa=struct.pack('!H',53124)+IPv4Address(C[0]).packed
steps=[
(1,'S',1000,0,b'','SYN_RECV','首包调度，建立双向索引。初始序列号增加 6000。'),
(0,'SA',9000,7001,b'','SYN_RECV','反向命中。还原 ACK，MSS 从 1460 调为 1452。'),
(1,'A',1001,9001,b'','ESTABLISHED','纯 ACK 也符合条件，内侧加入 8 字节 TOA。'),
(1,'PA',1001,9001,b'ping\n','ESTABLISHED','5 字节请求，仍符合 TOA 条件。'),
(0,'PA',9001,7006,b'pong\n','ESTABLISHED','RS 确认 7006，客户端看到 1006。'),
(1,'A',1006,9006,b'','ESTABLISHED','ACK 已前移，不再加入 TOA。'),
(1,'FA',1006,9006,b'','CLOSE_WAIT','客户端发 FIN，再消耗一个序号。'),
(0,'A',9006,7007,b'','CLOSE_WAIT','RS 确认客户端的 FIN，仍可从 RS 发数据。'),
(0,'FA',9006,7007,b'','TIME_WAIT','RS 发 FIN，进入收尾等待。'),
(1,'A',1007,9007,b'','TIME_WAIT','最后 ACK 仍走已有连接，端口等待超时回收。')]
frames=[];rows=[];table=[]
for i,(f,flags,seq,ack,data,state,note) in enumerate(steps):
    row=[]
    for out in (0,1):
        inside=f==out
        a,b,ma,mb=(L,D,2,11) if inside else (C,V,23,1)
        if not f:a,b,ma,mb=b,a,mb,ma
        x=seq+6000*f*out
        y=ack-6000*(1-f)*out
        options=[]
        if i==0:options=[('MSS',1460)]
        if i==1:options=[('MSS',1460-out*8)]
        if i in (2,3) and out: options=[(254,toa)]
        p=Ether(src=f'02:00:00:00:00:{ma:02x}',dst=f'02:00:00:00:00:{mb:02x}')/IP(src=a[0],dst=b[0],id=51+i,flags='DF',ttl=64)/TCP(sport=a[1],dport=b[1],flags=flags,seq=x,ack=y,options=options,window=16384)/data
        p.time=1700000000+i*.01+out*.0001
        frames.append(p)
        row.append([f'{a[0]}:{a[1]} → {b[0]}:{b[1]}',f'{x} / {y if y else "—"}',len(bytes(p))-14])
    rows.append([flags,len(data),state,note,*row])
    table.append(f'| {2*i+1} → {2*i+2} | {"入" if f else "出"} {flags} | {row[0][1]} | {row[1][1]} | {len(data)} | {state} |')
path='../outputs/FullNAT-TCP.pcap'
wrpcap(path,frames)
trace=rdpcap(path)
assert len(trace)==20
for k,p in enumerate(trace):
    b=bytes(p)[14:]
    assert checksum(b[:20])==0 and checksum(b[12:20]+struct.pack('!BBH',0,6,len(b)-20)+b[20:])==0
    assert (b[40:48]==bytes([254,8])+toa)==(k in (5,7))
    assert bytes(p[TCP].payload)==steps[k//2][4]
    if k%2:
        q=trace[k-1]
        assert (p[TCP].seq-q[TCP].seq,p[TCP].ack-q[TCP].ack)==((6000,0) if steps[k//2][0] else (0,-6000))
for stream in [trace[0::2],trace[1::2]]:
    assert len(stream)==10
for port in (443,8443):
    nxt={}
    for p in trace:
        t=p[TCP]
        if port not in (t.sport,t.dport):continue
        if t.sport in nxt:assert t.seq==nxt[t.sport]
        if t.flags.A:assert t.ack==nxt[t.dport]
        nxt[t.sport]=t.seq+len(bytes(t.payload))+int(t.flags.S)+int(t.flags.F)
print('20 frames OK',toa.hex())
Path('fnrows.json').write_text(json.dumps(rows,ensure_ascii=False),'utf8')
Path('fntable').write_text('\n'.join(table),'utf8')
