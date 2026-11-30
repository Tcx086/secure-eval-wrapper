// Synthetic UI transitions only; never starts MCE or reads market rows.
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createCollectorServer } from '../collector-server.mjs';
import { collectorFixture, NOW } from './split-fixtures.mjs';
const {chromium}=await import(process.env.DASHBOARD_PLAYWRIGHT_PATH ? pathToFileURL(process.env.DASHBOARD_PLAYWRIGHT_PATH).href : 'playwright');
const root=mkdtempSync(join(tmpdir(),'mce-browser-'));collectorFixture(root);
const real=process.env.MCE_FIXTURE_RECEIPT ? JSON.parse(readFileSync(process.env.MCE_FIXTURE_RECEIPT,'utf8')) : {};
let clock=NOW;
let value={...real,schema_version:'dashboard-mce-observation-v1',authority:'READ_ONLY_MCE_METADATA',at:new Date(NOW).toISOString(),state:'AWAITING_AUTHORIZATION',source_total:50,source_enabled:29,authorized:false};
const update=()=>writeFileSync(join(root,'mce.json'),JSON.stringify(value));update();
const server=createCollectorServer({runRoot:root,hostObservationRoot:root,now:()=>clock});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
const browser=await chromium.launch({headless:true});
try {
 const page=await browser.newPage({viewport:{width:1440,height:1000}}),errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.goto(`http://127.0.0.1:${server.address().port}`,{waitUntil:'networkidle'});
 await page.getByRole('button',{name:'MCE',exact:true}).click();
 const status=page.locator('.mce-status');await page.waitForFunction(()=>document.querySelector('.mce-status')?.textContent.includes('awaiting authorization'));
 assert.match(await status.innerText(),/29 \/ 50/);assert.doesNotMatch(await status.innerText(),/New observations · last cycle\n0/);
 const screenshots=process.env.DASHBOARD_SCREENSHOT_ROOT;if(screenshots)mkdirSync(screenshots,{recursive:true});
 for(const width of [1440,390]){
  await page.setViewportSize({width,height:1000});
  if(screenshots)await page.screenshot({path:join(screenshots,`mce-preview-${width}.png`),fullPage:false});
  if(!await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)) console.log(await page.evaluate(()=>[...document.querySelectorAll('*')].filter(e=>e.getBoundingClientRect().right>innerWidth).slice(0,20).map(e=>({tag:e.tagName,cls:e.className,width:e.getBoundingClientRect().width,right:e.getBoundingClientRect().right}))));
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 }
 value={...value,state:'RUNNING',resources:{cpu_percent:12.3},at:new Date(NOW).toISOString()};update();
 await page.waitForFunction(()=>document.querySelector('.mce-status')?.textContent.includes('12.3%'));
 clock+=91000;
 await page.waitForFunction(()=>document.querySelector('.mce-status')?.textContent.includes('Status unavailable'));
 assert.doesNotMatch(await status.innerText(),/12\.3%/);
 value={...value,state:'AWAITING_AUTHORIZATION',resources:{},at:new Date(clock).toISOString()};update();
 await page.waitForFunction(()=>document.querySelector('.mce-status')?.textContent.includes('awaiting authorization'));
 await page.route('**/api/collector',route=>route.abort());
 await page.waitForFunction(()=>document.querySelector('.mce-status')?.textContent.includes('Dashboard disconnected'));
 await page.unroute('**/api/collector');
 await page.waitForFunction(()=>document.querySelector('.mce-status')?.textContent.includes('awaiting authorization'));
 await page.reload({waitUntil:'networkidle'});assert.equal(await page.getByRole('button',{name:'MCE',exact:true}).getAttribute('aria-pressed'),'true');
 assert.deepEqual(errors,[]);
 console.log('MCE_BROWSER=PASS desktop/mobile, prepared, running, stale, disconnect/recovery, persisted navigation, no JavaScript errors');
} finally {await browser.close();await new Promise(resolve=>server.close(resolve));rmSync(root,{recursive:true,force:true});}
