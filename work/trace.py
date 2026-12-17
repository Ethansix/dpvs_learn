"""Create a self-contained offline Ethernet trace. No sockets or transmission."""
from pathlib import Path
import socket,struct
from scapy.layers.l2 import Ether
from scapy.layers.inet import IP,UDP,TCP
from scapy.layers.vxlan import VXLAN
from scapy.utils import wrpcap,rdpcap,checksum
out=Path('outputs/VXLAN-synthetic.pcap')
frames=[]
for i,(from_client,flags,seq,ack,payload) in enumerate([
    (True,'S',1000,0,b''),(False,'SA',5000,1001,b''),(True,'A',1001,5001,b''),
    (True,'PA',1001,5001,b'ping\n'),(False,'PA',5001,1006,b'tenant=X\n'),(True,'A',1006,5010,b'')]):
    for tenant in (0,1):
        for incoming in (True, False):
            front=from_client==incoming
            vni=(10001 if front else 20001)+tenant
            tip=21 if front else 31
            outer_s,outer_d=(tip,10) if incoming else (10,tip)
            a,ap,b,bp=('192.0.2.23',53124,'192.0.2.100',443) if front else ('10.0.0.200',40002,'10.0.0.11',8443)
            sm,dm=('23','01') if front else ('02','11')
            if not from_client:
                a,b,ap,bp=b,a,bp,ap
                sm,dm=dm,sm
            data=payload.replace(b'X',b'AB'[tenant:tenant+1])
            packet=(Ether(src=f'02:00:00:00:01:{outer_s}',dst=f'02:00:00:00:01:{outer_d}')/
                    IP(src=f'198.51.100.{outer_s}',dst=f'198.51.100.{outer_d}',id=300+len(frames),ttl=64,flags='DF')/
                    UDP(sport=51000+outer_s*100+outer_d,dport=4789)/
                    VXLAN(flags=0x08,vni=vni)/
                    Ether(src=f'02:00:00:00:00:{sm}',dst=f'02:00:00:00:00:{dm}')/
                    IP(src=a,dst=b,ttl=64 if incoming else 63,id=i+1,flags='DF')/
                    TCP(sport=ap,dport=bp,seq=seq,ack=ack,flags=flags,window=16384)/data)
            packet.time=1700000000+0.01*len(frames)
            frames.append(packet)
wrpcap(str(out),frames)
trace=rdpcap(str(out))
assert len(trace)==24
for i,p in enumerate(trace):
    buf=bytes(p)
    ip=buf[14:34];udp=buf[34:];inner=buf[64:84];tcp=buf[84:]
    assert checksum(ip)==0 and checksum(inner)==0
    assert checksum(ip[12:20]+struct.pack('!BBH',0,17,len(udp))+udp)==0
    assert checksum(inner[12:20]+struct.pack('!BBH',0,6,len(tcp))+tcp)==0
    assert int(p[VXLAN].flags)==8 and p[VXLAN].vni==int.from_bytes(buf[46:49],'big')
    assert p[UDP].dport==4789
    if i%4 in (0,1):
        other=bytes(trace[i+2])
        assert buf[64:84]==other[64:84] and buf[84:100]==other[84:100]
    print(i+1,p[VXLAN].vni,p[TCP].flags,p[TCP].sport,p[TCP].dport,bytes(p[TCP].payload))
