'use strict';
const downloadKey=require('./key-download.cjs');
const account=require('./account-ui.cjs');
require('./mock-guard.cjs')();
const {chromium}=require('playwright');
const fs=require('node:fs'),path=require('node:path');
const {X509Certificate,createHash}=require('node:crypto');
const assert=require('node:assert/strict');
let stage='setup', throttledResponses=0;
(async()=>{
 if(process.env.MOCK_DEPLOYMENT_CONFIRMED!=='yes')throw new Error('mock confirmation required');
 const dir=process.env.KEY_DIRECTORY,base=process.env.GATEWAY_URL;
 const keyPath=path.join(dir,'admin.key');assert.equal(fs.statSync(keyPath).mode&0o077,0);
 const cert=new X509Certificate(fs.readFileSync(path.join(dir,'server.pem')));
 const pin=createHash('sha256').update(cert.publicKey.export({type:'spki',format:'der'})).digest('base64');
 const browser=await chromium.launch({args:['--ignore-certificate-errors-spki-list='+pin]});
 async function login(key){const context=await browser.newContext();const page=await context.newPage();page.on('response',r=>{if(r.status()===429)throttledResponses++;});await page.goto(base+'/login');await page.locator('#api_key').fill(key);await Promise.all([page.waitForURL(u=>u.pathname!=='/login'),page.getByRole('button',{name:'Sign In',exact:true}).click()]);return {context,page};}
 async function done(page,action){await page.locator('#status').evaluate(el=>el.textContent='');await action();await page.waitForFunction(()=>document.querySelector('#status').textContent==='Done');}
 try{
  const {page:admin}=await login(fs.readFileSync(keyPath,'utf8').trim());await admin.goto(base+'/admin');await admin.locator('#admin').waitFor({state:'visible'});
  const subject='demo-lifecycle-'+Date.now();stage='UI onboarding';
  await admin.locator('#user [name=subject]').fill(subject);await admin.locator('#user [name=name]').fill('Key lifecycle verification');await done(admin,()=>admin.getByRole('button',{name:'Save user',exact:true}).click());
  await admin.locator('#vtab-user-keys').click();await admin.locator('#onboard [name=subject]').selectOption(subject);await admin.locator('#onboard [name=expiresIn]').fill('1d');await done(admin,()=>admin.getByRole('button',{name:'Issue key',exact:true}).click());
  const issued=await downloadKey(admin, '#onboardKey');await admin.locator('#onboardKey').getByRole('button',{name:'Dismiss key',exact:true}).click();
  const {page:user}=await login(issued.key);user.on('dialog', dialog=>dialog.accept());await account.open(user,base);
  const create=(name,lifetime)=>account.create(user,name,lifetime);
  async function infer(key){return await user.evaluate(async key=>{const r=await fetch('/v1/chat/completions',{method:'POST',headers:{'Content-Type':'application/json',Authorization:'Bearer '+key},body:JSON.stringify({model:'mock/demo-cheap',messages:[{role:'user',content:'synthetic key test'}],max_completion_tokens:16})});await r.text();return r.status;},key);}
  stage='duplicate submissions and additional keys';
  let posts=0,release;
  const gate=new Promise(resolve=>release=resolve);
  await user.route('**/api/v1/me/keys', async route=>{
   if(route.request().method()!=='POST')return route.continue();
   posts++;await gate;await route.continue();
  });
  await account.prepare(user,'double-click-test','720h');
  const firstCreated=account.observeCreate(user);
  await user.locator('#create-submit').evaluate(button=>{button.click();button.click();});
  await user.waitForFunction(()=>document.querySelector('#create-submit').disabled);
  release();const first=await account.deliver(user,await firstCreated);
  assert.equal(posts,1);await user.unroute('**/api/v1/me/keys');
  const second=await create('deliberate-additional-key','720h');assert.notEqual(first.id,second.id);
  assert.equal(await infer(first.key),200);assert.equal(await infer(second.key),200);
  const otherLogin=await login(second.key);await otherLogin.page.goto(base+'/manager');
  stage='cross-key usage aggregation';
  await otherLogin.page.waitForFunction(async()=>{const r=await fetch('/api/v1/org/usage');if(!r.ok)throw new Error('usage API HTTP '+r.status);const rows=await r.json();return rows.length===1&&rows[0].requests>=2;},{},{timeout:30000});
  await otherLogin.page.evaluate(()=>loadCharts());
  await otherLogin.page.waitForFunction(()=>chartsCache?.overview?.total_requests>=2 && chartsCache.models.length>0);
  await otherLogin.context.close();
  await user.locator('#key-rows tr').filter({hasText:'deliberate-additional-key'}).waitFor();
  stage='own key revocation';const own=await create('revoke-test','720h');assert.equal(await infer(own.key),200);
  await account.refresh(user);await account.revoke(user,own.id);
  assert.equal(await infer(own.key),401);
  stage='cross-user revocation denied';
  const adminKeys=await admin.evaluate(async()=>(await(await fetch('/api/v1/me/keys')).json()).data);assert.ok(adminKeys.length);
  const cross=await user.evaluate(async id=>(await fetch('/api/v1/me/keys/'+encodeURIComponent(id),{method:'DELETE'})).status,adminKeys[0].id);assert.ok([403,404].includes(cross));
  stage='finite key expiry';
  // The redesigned create dialog only offers long lifetimes; exercise the
  // finite-expiry contract through the same API the dialog uses.
  const short=await user.evaluate(async()=>{const response=await fetch('/api/v1/me/keys',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:'expiry-test',expiresIn:'10s'})});if(!response.ok)throw new Error('short-lived key creation HTTP '+response.status);const created=await response.json();if(!created||!created.key||!created.id)throw new Error('short-lived key response incomplete');return created;});
  assert.equal(await infer(short.key),200);
  // Poll for the expiry to take effect instead of a fixed sleep.
  const deadline=Date.now()+30000;let expired=false;
  while(Date.now()<deadline){if(await infer(short.key)===401){expired=true;break;}await new Promise(r=>setTimeout(r,1000));}
  assert.ok(expired,'short-lived key must stop authenticating after expiry');
  stage='maximum lifetime enforced';const rejected=await user.evaluate(async()=>(await fetch('/api/v1/me/keys',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:'invalid-lifetime',expiresIn:'9999d'})})).status);assert.equal(rejected,400);
  stage='replacement key preserves access';const replacement=await create('replacement','720h');assert.equal(await infer(replacement.key),200);
  stage='issued keys render without paging';
  const batch=await user.evaluate(async()=>{
   for(let i=0;i<8;i++){
    const response=await fetch('/api/v1/me/keys',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:'render-'+i,expiresIn:'1h'})});
    if(!response.ok)return response.status;await response.text();
   }return 200;
  });assert.equal(batch,200);
  await account.refresh(user);
  // The redesigned personal key table has no pager; every issued key renders.
  assert.ok((await user.locator('#key-rows tr').count())>=8,'every issued key must render in the table');
  await user.locator('#key-rows tr').filter({hasText:'render-0'}).first().waitFor();
  await user.locator('#key-rows tr').filter({hasText:'render-7'}).first().waitFor();
  stage='key status rendering';
  const revokedRow=user.locator('#key-rows tr').filter({hasText:'revoke-test'});
  await revokedRow.waitFor();assert.equal(await revokedRow.count(),1);
  assert.equal(await revokedRow.locator('.pill').textContent(),'revoked');
  const expiredRow=user.locator('#key-rows tr').filter({hasText:'expiry-test'});
  await expiredRow.waitFor();assert.equal(await expiredRow.count(),1);
  assert.equal(await expiredRow.locator('.pill').textContent(),'expired');
  assert.ok(await user.locator('#key-rows [data-revoke]').count()>0,'active keys must offer revocation');
  stage='administrator user-scoped revoke all';
  const denied=await user.evaluate(async subject=>(await fetch('/api/v1/management/key-revocations',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({subject,dry_run:false})})).status,subject);
  assert.equal(denied,403);
  await admin.locator('#vtab-people').click();
  await admin.locator('#partner-users-search').fill(subject);
  const targetRow=admin.locator('#partner-users-list tbody tr').filter({hasText:subject});
  await targetRow.waitFor();await targetRow.locator('td').first().click();
  await admin.getByRole('heading',{name:/Active keys \([1-9]/}).waitFor();
  assert.equal(await infer(replacement.key),200);
  admin.once('dialog',dialog=>dialog.dismiss());
  await admin.getByRole('button',{name:'Revoke all keys',exact:true}).click();
  assert.equal(await infer(replacement.key),200);
  admin.once('dialog',dialog=>dialog.accept());
  await admin.getByRole('button',{name:'Revoke all keys',exact:true}).click();
  await admin.getByRole('heading',{name:'Active keys (0)',exact:true}).waitFor();
  assert.equal(await infer(replacement.key),401);assert.equal(await infer(first.key),401);assert.equal(await infer(second.key),401);
  await user.locator('#tab-keys').click();
  await account.refresh(user);
  assert.equal(await user.locator('#key-rows [data-revoke]').count(),0);
  await user.waitForFunction(()=>Array.from(document.querySelectorAll('#key-rows .pill')).some(p=>p.textContent==='revoked'));
  const later=await create('after-revocation','720h');assert.equal(await infer(later.key),200);
  console.log('PASS: UI-created keys revoke and expire; cross-user revocation rejected; excessive lifetime rejected; replacement works');
 }finally{await browser.close();}
})().catch(error=>{
 const status=typeof error.actual==='number'&&typeof error.expected==='number'
  ?' (actual '+error.actual+', expected '+error.expected+')':'';
 // Capture only a known test filename and numeric location, never the message,
 // assertion values, source text or the rest of a potentially sensitive stack.
 const reason=[['Execution context was destroyed','navigation'],['Cannot read properties of null','missing-element'],['Timeout','timeout'],['Unexpected token','invalid-json'],['Target page','page-closed'],['frame was detached','frame-detached'],['is not a function','missing-function']].find(([message])=>String(error.message||'').includes(message));
 const httpStatus=String(error.message||'').match(/usage API HTTP (\d{3})/);
 const location=String(error.stack||'').match(/(?:browser-key-lifecycle|key-download)\.cjs:(\d+):(\d+)/);
 console.error('FAIL at '+stage+status+' (HTTP 429 responses '+throttledResponses+')'+(reason?' (reason '+reason[1]+')':'')+(httpStatus?' (usage HTTP '+httpStatus[1]+')':'')+(location?' (source '+location[0]+')':'')+'; sensitive details withheld');
 process.exitCode=1;
});
