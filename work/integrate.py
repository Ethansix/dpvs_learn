from pathlib import Path
p=Path('build.py')
s=p.read_text('utf8').replace("'finish','gateway']","'finish','gateway','fnat']").replace('range(1,24)','range(1,25)').replace('t=t.replace(\'；\'',"""t=t.replace('@@FRAMES@@',(W/'fntable').read_text('utf8')).replace('@@PLAYER@@','')
t=t.replace('；'""").replace('请先读 [第 23','普通 FullNAT 请读 [第 24 章](#ch24)。网关项目请读 [第 23').replace("groups={'23'", "groups={'24':'VIII　标准 FullNAT 专题','23'").replace('{n} / 23','{n} / 24').replace("if n<'16' else", "if n<'16' or n=='24' else")
s=s.replace("    if n=='23':","""    if n=='24':
        data=base64.b64encode((O/'FullNAT-TCP.pcap').read_bytes()).decode()
        part=part.replace('href="FullNAT-TCP.pcap"',f'download="FullNAT-TCP.pcap" href="data:application/octet-stream;base64,{data}"')
        player=(W/'fnplay.htm').read_text('utf8').replace('@@ROWS@@',(W/'fnrows.json').read_text('utf8'))
        part=part.replace('<h3>24.8', '<span id="fnat-frames"></span><h3>24.8')
        i=part.index('<div class="table">',part.index('id="fnat-frames"'))
        part=part[:i]+player+part[i:]
        part='<p><a href="#fnat-frames">直接打开 20 帧交互推演 ↓</a></p>'+part
    if n=='23':""")
p.write_text(s,'utf8')
p=Path('book.htm')
s=p.read_text('utf8').replace('01 — 23','01 — 24').replace('<a href="#ch23" class="jump">','<a href="#ch24" class="jump">FullNAT 全流程 →</a><a href="#ch23" class="jump">').replace('第 23 章是本项目','第 24 章可逐帧学习普通 FullNAT。第 23 章是本项目')
p.write_text(s,'utf8')
p=Path('flow.md')
s=p.read_text('utf8').replace('### 首包需要完成哪些工作','> 想跟着抓包从三次握手走到端口释放，打开 [第 24 章标准 FullNAT](#ch24)。\n\n### 首包需要完成哪些工作')
p.write_text(s,'utf8')
p=Path('check.cjs')
s=p.read_text('utf8').replace("await p.click('.hero .jump');","""await p.click('.hero a[href="#ch24"]');
assert(await p.locator('#ch24 a[download]').count()===1);
await p.click('a[href="#fnat-frames"]');
await p.setViewportSize({width:320,height:740});
for(let i=0;i<10;i++){
 if(i)await p.click('#fnnext');
 assert((await p.innerText('#fntx')).includes('帧 '+(i*2+2)));
 assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
}
await p.click('#fnprev');await p.selectOption('#fnstep','2');
assert((await p.innerText('#fntx')).includes('48 B'));
console.log('FNAT OK',await p.innerText('#fnstate'));
await p.locator('#ch24 button.source').filter({hasText:/^tcp_fnat_in_handler$/}).first().click();
console.log(await p.innerText('#srcFoot'));await p.click('#dismiss');
await p.setViewportSize({width:1400,height:880});
await p.click('.hero a[href="#ch23"]');""")
p.write_text(s,'utf8')
