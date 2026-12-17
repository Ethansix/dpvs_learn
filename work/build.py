from pathlib import Path
import sys,re,json,html,subprocess,base64
W=Path(__file__).parent
sys.path.insert(0,str(W/'lib'))
import markdown
P=W/'dpvs'
O=W.parent/'outputs'
head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=P,text=True).strip()
assert head=='4582d20dc6cc16ab123c3b72e245e3ec9a47965b'
files=subprocess.check_output(['git','ls-files'],cwd=P,text=True).splitlines()
src={}
for p in files:
    if (p.startswith(('src/','include/','conf/','tools/dpip/','tools/ipvsadm/','kmod/toa/','kmod/uoa/')) or
        p in ('README.md','LICENSE.GPLv2','LICENSE.md','config.mk','Makefile','tools/keepalived/keepalived/check/sockopt.c','tools/keepalived/keepalived/check/libipvs.c','tools/dpvs-agent/dpvs-agent-api.yaml','tools/healthcheck/README.md','scripts/dpdk-build.sh','test/release/v1.9.2/performance.md') or (p.startswith('doc/') and p.endswith('.md'))):
        try: src[p]=(P/p).read_text(encoding='utf8')
        except UnicodeError:print('skipped',p)
src['vtep_lab.py']=(O/'vtep_lab.py').read_text('utf8')
src['gateway_lab.py']=(O/'gateway_lab.py').read_text('utf8')
print('files',len(src),'src chars',sum(map(len,src.values())))
t='\n\n'.join((W/(f+'.md')).read_text('utf8').strip() for f in ['base','flow','transport','practice','vtep','isolation','finish','gateway','fnat'])
t=t.replace('@@FRAMES@@',(W/'fntable').read_text('utf8')).replace('@@PLAYER@@','')
t=t.replace('；','。').replace('§','\x60')
t=t.replace('\x60inet_hook\x60 相应实现处','\x60src/inet.c\x60 的 \x60INET_HOOK\x60 实现处').replace('\x60neigh_lookup\x60 一类','\x60neigh_lookup_entry\x60 一类')
t=t.replace('校验要按顺序进行。','此处的 input 是建议补充的上下文。上游 \x60include/inet.h\x60 中的 \x60inet_hook_state\x60 仅包含 hook 编号，不能直接从它取得设备和阶段。要结合入口和 mbuf 建立身份，或扩展传参。\n\n校验要按顺序进行。')
t=t.replace('第一阶段先关这些扩展，固定一个 RS，每次只改变一个条件。','第一阶段固定一个 RS，记录这一构建在 TCP FNAT 下的默认 TOA 行为，暂不额外启用 PROXY protocol。每次只改变一个条件。')
t=t.replace('官方教程里有一个值得推算的输出。','第一行的桶号就是 (11 + 8443) mod 16 = 6。独立后端域可拥有独立端口空间，代价是每个 LIP 的预分配会叠加。若多个租户共用无标签后端，必须按反向可区分空间规划端口，详见第 19 章。\n\n官方教程里有一个值得推算的输出。')
assert t.count('\x60'*3)%2==0
sections=re.split(r'(?m)^## (\d\d) (.+)\n',t)
chapters=list(zip(sections[1::3], sections[2::3],sections[3::3]))
assert [int(k) for k,_,x in chapters]==list(range(1,25))
for p,ln in re.findall(r'github.com/iqiyi/dpvs/blob/v1.10.2/([^#)\s]+)(?:#L(\d+))?', t):
    if p not in files or ln and p in src and int(ln)>len(src[p].splitlines()):print('bad URL',p,ln)
print('chars',len(t),'CJK',len(re.findall('[\u3400-\u9fff]',t)))
title='DPVS 源码精读与多租户 VXLAN 开发手册'
md='# '+title+'\n\n基线为 iqiyi/dpvs v1.10.2。普通 FullNAT 请读 [第 24 章](#ch24)。网关项目请读 [第 23 章沙箱网关](#ch23)，配套 [gateway_lab.py](gateway_lab.py)。第 16 至 20 章是通用扩展案例，配套模型见 [vtep_lab.py](vtep_lab.py)。\n\n'
md+='\n'.join(f'- [{n} {title}](#ch{n})' for n,title,_ in chapters)+'\n\n'
md+='\n\n'.join(f'<a id="ch{n}"></a>\n\n## {n} {title}\n\n{body.strip()}' for n,title,body in chapters)+'\n'
(O/'DPVS-VXLAN.md').write_text(md,encoding='utf8')
defs={}
for p,s in src.items():
    if not p.endswith(('.c','.h')):continue
    # Restrict to declarations followed by a body or a macro.
    patterns=[r'(?m)^(?:[a-zA-Z_]\w*[\t \*]+){0,9}([a-zA-Z_]\w*)\s*\([^;{}]*?\)\s*\{',
              r'(?m)^#\s*define\s+([A-Za-z_]\w*)\b',
              r'(?m)^struct\s+(\w+)\s*\{']
    for a,pattern in enumerate(patterns):
        for m in re.finditer(pattern,s):
            id=m.group(1)
            if id in ('if','for','switch','while','else','return'): continue
            loc=[p,1+s[:m.start(1)].count('\n')]
            if id not in defs or a==0 and p.startswith('src/'):defs[id]=loc
for p in src:
    defs[p]=[p,1]
    if '/' in p and sum(x.split('/')[-1]==p.split('/')[-1] for x in src)==1:
        defs[p.split('/')[-1]]=[p,1]
for symbol in ['dp_vs_conn_get','dp_vs_conn_hashkey','route4_output','mbuf_userdata_reset','__dp_vs_in','dp_vs_service_set','INET_HOOK','dp_vs_laddr_bind','dpvs_add_service','multicast_msg_send','__dp_vs_xmit_fnat4','netif_rcv_mbuf','dp_vs_redirect_init','tcp_conn_lookup','ipv4_rcv','DPVS_MODULES','dp_vs_in','dp_vs_conn_new','netif_deliver_mbuf','dp_vs_service_lookup','neigh_output']:
    print(symbol,defs.get(symbol))
groups={'24':'VIII　标准 FullNAT 专题','23':'VII　沙箱网关实战','01':'I　运行模型与配置','04':'II　数据面与连接','07':'III　转发与协议','11':'IV　部署、观测与调优','15':'V　VXLAN 多租户设计','21':'VI　学习路线与自测'}
nav=''; content=''
for n,name,body in chapters:
    if n in groups: nav+=f'<div class="group">{groups[n]}</div>'
    nav+=f'<a href="#ch{n}"><b>{n}</b><span>{name.replace("设计提案 · ","")}</span></a>'
    part=markdown.markdown(body,extensions=['tables','fenced_code','sane_lists'])
    part=part.replace('<table>','<div class="table"><table>').replace('</table>','</table></div>')
    if n=='22':
        part=re.sub(r'<li><strong>(.*?)</strong>\s*(.*?)</li>',r'<li><details><summary>\1</summary><div>\2</div></details></li>',part)
    if n=='19': part=(W/'exercise.htm').read_text('utf8')+part
    if n=='24':
        data=base64.b64encode((O/'FullNAT-TCP.pcap').read_bytes()).decode()
        part=part.replace('href="FullNAT-TCP.pcap"',f'download="FullNAT-TCP.pcap" href="data:application/octet-stream;base64,{data}"')
        player=(W/'fnplay.htm').read_text('utf8').replace('@@ROWS@@',(W/'fnrows.json').read_text('utf8'))
        part=part.replace('<h3>24.8', '<span id="fnat-frames"></span><h3>24.8')
        i=part.index('<div class="table">',part.index('id="fnat-frames"'))
        part=part[:i]+player+part[i:]
        part='<p><a href="#fnat-frames">直接打开 20 帧交互推演 ↓</a></p>'+part
    if n=='23':
        data=base64.b64encode((O/'Gateway-SNAT.pcap').read_bytes()).decode()
        part=part.replace('href="Gateway-SNAT.pcap"',f'download="Gateway-SNAT.pcap" href="data:application/octet-stream;base64,{data}"')
    if n=='20':
        data=base64.b64encode((O/'VXLAN-synthetic.pcap').read_bytes()).decode()
        part=part.replace('href="VXLAN-synthetic.pcap"',f'download="VXLAN-synthetic.pcap" href="data:application/octet-stream;base64,{data}"')
    tag='扩展设计' if n=='23' or '16'<=n<='20' else '源码与实践' if n<'16' or n=='24' else '复习与索引'
    content+=f'<section id="ch{n}"><header><span>{n} / 24</span>　{tag}</header><h2>{name.replace("设计提案 · ","")}</h2>{part}</section>\n'
def encode(obj):return json.dumps(obj,ensure_ascii=False,separators=(',',':')).replace('<',r'\u003c').replace('&',r'\u0026')
template=(W/'book.htm').read_text('utf8')
for key,value in [('TITLE',title),('NAV',nav),('ARTICLE',content),('COUNT',str(len(src)-2)),('HEAD',head),('DEFS',encode(defs)),('FILES',encode(src))]:
    template=template.replace('@@'+key+'@@',value)
(O/'DPVS-VXLAN.html').write_text(template,encoding='utf8')
