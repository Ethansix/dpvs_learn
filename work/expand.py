from pathlib import Path
p=Path('work/build.py')
s=p.read_text('utf8').replace("print('files',","src['gateway_lab.py']=(O/'gateway_lab.py').read_text('utf8')\nprint('files',").replace("'finish']","'finish','gateway']").replace('range(1,23)','range(1,24)').replace("groups={","groups={'23':'VII　沙箱网关实战',").replace('{n} / 22','{n} / 23').replace("if '16'<=n<='20'","if n=='23' or '16'<=n<='20'").replace("len(src)-1","len(src)-2").replace("第 16 至 20 章为扩展设计，配套模型见","请先读 [第 23 章沙箱网关](#ch23)，配套 [gateway_lab.py](gateway_lab.py)。第 16 至 20 章是通用扩展案例，配套模型见")
s=s.replace("    if n=='20':","    if n=='23':\n        data=base64.b64encode((O/'Gateway-SNAT.pcap').read_bytes()).decode()\n        part=part.replace('href=\"Gateway-SNAT.pcap\"',f'download=\"Gateway-SNAT.pcap\" href=\"data:application/octet-stream;base64,{data}\"')\n    if n=='20':")
p.write_text(s,'utf8')
p=Path('work/book.htm')
s=p.read_text('utf8').replace('01 — 22','01 — 23').replace('从一条 TCP 连接读懂控制面和数据面，再让两个五元组完全相同的租户同时通过一台负载均衡器。','沙箱送来两个五元组完全相同的连接。拆掉 VXLAN 后，现有负载均衡集群怎样区分它们？回包怎样找到原来的沙箱？').replace('href="#ch21" class="jump">','href="#ch23" class="jump">沙箱网关实战 →</a><a href="#ch21">').replace('第 16 至 20 章为扩展设计。文末有','第 23 章是本项目的网关方案，第 16 至 20 章讲通用扩展设计。第 22 章有').replace("==='vtep_lab.py'",".endsWith('_lab.py')").replace('程序 <code>vtep_lab.py','程序 <code>gateway_lab.py</code> 与 <code>vtep_lab.py')
p.write_text(s,'utf8')
for f in ['base','vtep','isolation','finish']:
 p=Path('work/'+f+'.md')
 import re
 s=re.sub(r'(?m)^(## (?:01|16|17|18|19|20) .+)$',r'\1\n\n> 沙箱网关项目请先读 [第 23 章](#ch23)。双侧 VXLAN 与 FullNAT 是通用教学案例。你的网关只在沙箱侧终止隧道，现有 LB 负责后端调度。',p.read_text('utf8'))
 p.write_text(s,'utf8')
p=Path('work/check.cjs')
s=p.read_text('utf8').replace("await p.screenshot({path:'work/home.png'});","""await p.screenshot({path:'work/home.png'});
await p.click('.hero .jump');
assert(await p.locator('#ch23 a[download]').count()===1);
await p.setViewportSize({width:320,height:760});
assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
await p.locator('#ch23 button.source').filter({hasText:'gateway_lab.py'}).first().click();
console.log(await p.innerText('#srcFoot'));await p.click('#dismiss');
await p.setViewportSize({width:1400,height:880});
""")
p.write_text(s,'utf8')
