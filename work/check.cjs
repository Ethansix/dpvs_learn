const { chromium }=require('C:/Users/22112/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const {pathToFileURL}=require('url'),assert=require('assert');
(async()=>{
const b=await chromium.launch({executablePath:"C:/Program Files/Google/Chrome/Application/chrome.exe",headless:true});
try{
const p=await b.newPage({viewport:{width:1400,height:880},colorScheme:'light'});
let errors=[]; p.on('pageerror',e=>errors.push(e.message));p.on("console",m=>{if(m.type()==="error")errors.push(m.text())});
p.setDefaultTimeout(18000);
await p.goto(pathToFileURL('outputs/DPVS-VXLAN.html').href);
console.log('results',await p.evaluate(()=>['section','table','pre','button.source','details','nav a'].map(tag=>[tag,document.querySelectorAll(tag).length])),errors);
await p.screenshot({path:'work/home.png'});
await p.click('.hero a[href="#ch24"]');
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
await p.click('.hero a[href="#ch23"]');
assert(await p.locator('#ch23 a[download]').count()===1);
await p.setViewportSize({width:320,height:760});
assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
await p.locator('#ch23 button.source').filter({hasText:'gateway_lab.py'}).first().click();
console.log(await p.innerText('#srcFoot'));await p.click('#dismiss');
await p.setViewportSize({width:1400,height:880});

await p.locator('button.source').filter({hasText:/^dp_vs_conn_get$/}).first().click();
console.log('source',await p.locator('#srcFoot').textContent(),await p.locator('#lines .on').innerText());
await p.fill('#query','tuplehash_in');await p.click('#next');console.log(await p.locator('#hits').innerText());await p.fill('#query',':208');console.log(await p.locator('#lines .on').innerText());
await p.click('#dismiss');await p.fill('#search','回程');console.log("matches",await p.locator('#results a').count());await p.fill('#search','');
await p.click('a[href="#ch19"]');await p.selectOption('#access','shared');console.log(await p.innerText('#verdict'));await p.selectOption('#lp','40003');console.log(await p.innerText('#verdict'));
await p.screenshot({path:'work/ch19.png'});await p.click('#theme');
await p.setViewportSize({width:360,height:810});await p.click('#toc');await p.click('nav a[href="#ch22"]');await p.locator('summary').first().click();
console.log("small",await p.evaluate(()=>[document.documentElement.scrollWidth,innerWidth,document.querySelectorAll('details[open]').length]));await p.screenshot({path:'work/small.png'});
await p.click('#up');await p.selectOption('#file','src/netif.c');console.log(await p.innerText('#srcFoot'));await p.click('#dismiss');
for(const width of [320,736]){
 await p.setViewportSize({width,height:840});await p.emulateMedia({colorScheme:width===320?'dark':'light'});if(width===320)await p.goto(pathToFileURL('work/preview.html').href);const fr=p.frames()[1];await fr.waitForSelector('#dpvs-track');
 for(const mode of ['NAT','TUN','NAT64','DR','SNAT','FNAT']){
    await fr.getByRole('button',{name:mode,exact:true}).click();
    const x=await fr.evaluate(()=>[innerWidth,document.documentElement.scrollWidth,document.querySelector('[aria-pressed="true"]').textContent,document.querySelectorAll('.dp-rail').length]);
    assert(x[0]>=x[1]&&x[2]===mode);if(mode==='FNAT')console.log(x);
 }
 await p.screenshot({path:'work/flow'+width+'.png'});
}
console.log('errors',errors);
}finally{await b.close()}
})().catch(e=>{console.error(e);process.exitCode=1})

