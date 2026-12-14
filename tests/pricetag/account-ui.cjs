'use strict';
// Operations on the upstream account UI. Secrets stay in this module; the
// reveal panel masks the credential until it is explicitly shown and clears
// it again once the user acknowledges it.
const assert=require('node:assert/strict');
exports.open=async(page,base)=>{
 await page.goto(base+'/account?tab=keys');
 await page.locator('#view-keys').waitFor({state:'visible'});
 await exports.settled(page);
};
// The redesigned account page has no refresh control; returning to the keys
// tab is the supported way to re-fetch the personal key list.
exports.refresh=async page=>{
 const response=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/v1/me/keys'&&r.request().method()==='GET');
 response.catch(()=>{}); // a navigation failure must not surface as an unhandled rejection
 const navigation=page.goto(new URL('/account?tab=keys',page.url()).toString());
 if(!(await navigation).ok())throw new Error('account page navigation failed');
 await page.locator('#view-keys').waitFor({state:'visible'});
 if((await response).status()!==200)throw new Error('personal key list failed');
 await exports.settled(page);
};
// The keys table renders a loading row until the initial fetch resolves.
exports.settled=async page=>{
 await page.waitForFunction(()=>!document.querySelector('#key-rows .loading'));
};
// lifetime is a select value offered by the create dialog ('720h', '2160h'
// or '4320h'); the redesigned dialog no longer accepts custom lifetimes.
exports.prepare=async(page,name,lifetime)=>{
 await page.locator('#create-btn').click();
 await page.locator('#key-name').fill(name);
 await page.locator('#key-expiry').selectOption(lifetime);
};
// Register the creation-response waiter before the submit click so gated or
// intercepted requests are still observed.
exports.observeCreate=page=>page.waitForResponse(r=>new URL(r.url()).pathname==='/api/v1/me/keys'&&r.request().method()==='POST').then(async r=>{
 if(!r.ok())throw new Error('personal key creation HTTP '+r.status());
 let created;try{created=await r.json();}catch{throw new Error('personal key creation response was not JSON');}
 // The id is interpolated into attribute selectors below and the returned
 // credential is compared against the reveal panel; reject anything the API
 // might return outside those contracts.
 if(!created||!/^[A-Za-z0-9-]+$/.test(created.id||''))throw new Error('personal key creation response incomplete');
 if(!created.key||/\s/.test(created.key))throw new Error('personal key creation response missing credential');
 return created;
});
exports.deliver=async(page,created)=>{
 await page.locator('#reveal-step').waitFor({state:'visible'});
 await page.locator('#reveal-show').click();
 const raw=await page.locator('#reveal-key').textContent();
 assert.ok(raw,'reveal did not display the credential');
 const key=raw.trim();
 // The reveal must show exactly the credential the creation response issued.
 assert.equal(key,created.key,'reveal did not display the issued credential');
 assert.ok(!/\s/.test(key),'reveal must contain only the credential');
 await page.locator('#reveal-saved').check();await page.locator('#reveal-done').click();
 assert.equal((await page.locator('body').textContent()).includes(key),false,'secret retained after acknowledgement');
 return {id:created.id,key};
};
exports.create=async(page,name,lifetime)=>{
 await exports.prepare(page,name,lifetime);
 const created=exports.observeCreate(page);
 await page.locator('#create-submit').click();
 return exports.deliver(page,await created);
};
exports.revoke=async(page,id)=>{
 // The id is interpolated into attribute selectors; keep it provably
 // selector-safe (observeCreate enforces the same contract).
 if(!/^[A-Za-z0-9-]+$/.test(id))throw new Error('unsafe key id');
 await page.locator('#key-rows [data-revoke="'+id+'"]').click();
 const response=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/v1/me/keys/'+id&&r.request().method()==='DELETE');
 await page.locator('#revoke-confirm').click();
 if((await response).status()!==204)throw new Error('personal key revocation failed');
 await page.locator('#revoke-overlay').waitFor({state:'hidden'});
 // The re-rendered list drops the revoke action for the removed key; the
 // update does not pass through a loading row, so wait for the new render.
 await page.locator('#key-rows [data-revoke="'+id+'"]').waitFor({state:'detached'});
};
