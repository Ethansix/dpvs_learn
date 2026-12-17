import sys,struct
sys.path.insert(0,'outputs')
from gateway_lab import Gateway,request,flip,FLOW,BIND
from scapy.layers.l2 import Ether
from scapy.layers.inet import IP,UDP,TCP
from scapy.layers.vxlan import VXLAN
from scapy.utils import wrpcap,rdpcap,checksum
g=Gateway()
frames=[]
def eth(a,b):
    return Ether(src=f'02:00:00:00:00:{a:02x}',dst=f'02:00:00:00:00:{b:02x}')
for j,(flags,seq,ack) in enumerate([('S',100,0),('SA',900,101),('A',101,901)]):
    back=j==1
    for i,vni in enumerate(BIND):
        wire=request(g,vni)
        peer=BIND[vni][0]
        gw='198.51.100.10'
        for ingress in (True,False):
            tunnel=ingress!=back
            flow=(g.receive(flip(wire))[2] if tunnel else flip(wire)) if back else (FLOW if tunnel else wire)
            _,s,sp,d,dp=flow
            p=IP(src=s,dst=d,id=j+1,ttl=(60 if back else 64)-int(not ingress),flags='DF')/TCP(sport=sp,dport=dp,flags=flags,seq=seq,ack=ack)
            if tunnel:
                a,b=(10,21+i) if back else (21+i,10)
                p=eth(a,b)/IP(src=gw if back else peer,dst=peer if back else gw)/UDP(sport=51000+i,dport=4789)/VXLAN(flags=8,vni=vni)/(eth(1,7) if back else eth(7,1))/p
            else:
                p=(eth(12,10) if back else eth(10,11))/p
            p.time=1700000000+len(frames)*.001
            frames.append(p)
path='outputs/Gateway-SNAT.pcap'
wrpcap(path,frames)
trace=rdpcap(path)
assert len(trace)==12
for i,p in enumerate(trace):
    b=bytes(p)[14:]
    assert checksum(b[:20])==0
    assert (VXLAN in p)==(i%2==int(i//4==1))
    if VXLAN in p:
        assert p[VXLAN].vni==10001+i%4//2 and p[UDP].dport==4789
        assert checksum(b[12:20]+struct.pack('!BBH',0,17,len(b)-20)+b[20:])==0
        b=b[50:]
    assert checksum(b[:20])==checksum(b[12:20]+struct.pack('!BBH',0,6,len(b)-20)+b[20:])==0
    f=FLOW if VXLAN in p else request(g,10001+i%4//2)
    assert ('tcp',IP(b).src,p[TCP].sport,IP(b).dst,p[TCP].dport)==(flip(f) if i//4==1 else f)
print('12 frames OK')
