// Browser acceptance uses synthetic accounts on a mock benchmark deployment.
// Supply a server certificate and protected key directory; never enable traces
// or screenshots while a one-time key is visible.
'use strict';
const downloadKey=require('./key-download.cjs');
const account=require('./account-ui.cjs');
require('./mock-guard.cjs')();
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const { X509Certificate, createHash } = require('node:crypto');
const assert = require('node:assert/strict');
const base = process.env.GATEWAY_URL;
const directory = process.env.KEY_DIRECTORY;
if (!base || !directory || process.env.MOCK_DEPLOYMENT_CONFIRMED !== 'yes') {
  throw new Error('Set GATEWAY_URL, KEY_DIRECTORY and MOCK_DEPLOYMENT_CONFIRMED=yes for the benchmark only');
}
function readKey(name) {
  const file = path.join(directory, name + '.key');
  const stat = fs.lstatSync(file);
  if (!stat.isFile() || stat.isSymbolicLink() || (stat.mode & 0o077)) throw new Error('Key file must be private');
  return fs.readFileSync(file, 'utf8').trim();
}
async function done(page, action) {
  await page.locator('#status').evaluate(el => { el.textContent = ''; });
  await action();
  await page.waitForFunction(() => document.querySelector('#status').textContent === 'Done');
}
(async () => {
  const cert = new X509Certificate(fs.readFileSync(path.join(directory, 'server.pem')));
  const pin = createHash('sha256').update(cert.publicKey.export({ type: 'spki', format: 'der' })).digest('base64');
  const browser = await chromium.launch({ args: ['--ignore-certificate-errors-spki-list=' + pin] });
  async function login(key) {
    const context = await browser.newContext();
    const page = await context.newPage();
    await page.goto(base + '/login');
    await page.locator('#api_key').fill(key);
    await Promise.all([page.waitForURL(url => url.pathname !== '/login'), page.getByRole('button', { name: 'Sign In', exact: true }).click()]);
    await account.open(page,base);
    return { page, context };
  }
  try {
    const { page: admin, context: adminContext } = await login(readKey('admin'));
    await admin.getByRole('link', {name:'My team',exact:true}).waitFor();
    await admin.goto(base + '/admin');
    await admin.locator('#admin').waitFor({ state: 'visible' });
    await admin.getByRole('link', {name:'My team',exact:true}).waitFor();
    await admin.locator('#user [name=subject]').fill('demo-ui-onboard');
    await admin.locator('#user [name=name]').fill('Demo UI Onboarding');
    await done(admin, () => admin.getByRole('button',{name:'Save user',exact:true}).click());
    assert.equal(await admin.locator('#partner-users-page-size').inputValue(), '5');
    await admin.locator('#partner-users-search').fill('demo-ui-onboard');
    const managedRow=admin.locator('#partner-users-list tbody tr').filter({hasText:'demo-ui-onboard'});
    await managedRow.waitFor();
    await managedRow.locator('.partner-role').focus();await admin.keyboard.press('Enter');await admin.keyboard.press('Escape');
    assert.equal(await admin.locator('#partner-detail-ov.show').count(),0);
    await managedRow.locator('.partner-manager').click();await admin.keyboard.press('Escape');
    assert.equal(await admin.locator('#partner-detail-ov.show').count(),0);
    await managedRow.getByRole('button',{name:'Edit',exact:true}).click();
    assert.equal(await admin.locator('#user [name=subject]').inputValue(),'demo-ui-onboard');
    assert.equal(await admin.locator('#user [name=subject]').getAttribute('readonly'),'');
    await admin.locator('#newUser').click();
    assert.equal(await admin.locator('#user [name=subject]').getAttribute('readonly'),null);
    const userCard=await admin.locator('#tab-people > .card').boundingBox();
    await admin.locator('#vtab-user-quota').click();
    const quotaCard=await admin.locator('#tab-user-quota > .card').boundingBox();
    assert.equal(quotaCard.x,userCard.x);assert.equal(quotaCard.width,userCard.width);
    await admin.locator('#budget [name=subject]').selectOption('demo-ui-onboard');
    await admin.locator('#budget [name=monthly_usd]').fill('5');
    await done(admin, () => admin.getByRole('button', { name: 'Set override', exact: true }).click());
    // The overrides table is always visible beneath the editor.
    assert.equal(await admin.locator('#budgetDetails').isVisible(),true);
    assert.equal(await admin.locator('#status').isVisible(),false);
    await admin.locator('#budgetSearch [name=search]').fill('demo-ui-onboard');
    await done(admin,()=>admin.locator('#budgetSearch button').click());
    const overrideRow=admin.locator('#budgets tr').filter({hasText:'demo-ui-onboard'});
    await overrideRow.waitFor();assert.equal(await overrideRow.count(),1);
    admin.once('dialog',dialog=>dialog.accept());
    await done(admin,()=>overrideRow.getByRole('button',{name:'Remove override',exact:true}).click());
    assert.match(await admin.locator('#budgetCurrent').textContent(),/Inherits global default/);
    await admin.locator('#budget [name=monthly_usd]').fill('5');
    await done(admin,()=>admin.getByRole('button',{name:'Set override',exact:true}).click());
    await admin.locator('#vtab-user-keys').click();await admin.locator('#onboard [name=subject]').selectOption('demo-ui-onboard');
    await admin.locator('#onboard [name=expiresIn]').fill('2d');
    await done(admin, () => admin.getByRole('button', { name: 'Issue key', exact: true }).click());
    const issued = await downloadKey(admin, '#onboardKey');
    assert.ok(issued.key, 'one-time onboarding key missing');
    await admin.locator('#onboardKey').getByRole('button', { name: 'Dismiss key', exact: true }).click();
    assert.equal(await admin.locator('#onboardKey').isVisible(), false);
    const { page: user, context: userContext } = await login(issued.key);user.on('dialog', dialog=>dialog.accept());
    assert.equal(await user.getByRole('link', {name:'My team',exact:true}).isVisible(),false);
    assert.equal(await user.locator('#admin').isVisible(), false);
    const statuses = await user.evaluate(async () => {
      const result = [];
      for (const route of ['/api/v1/management/users', '/api/v1/management/prices', '/api/v1/admin/partner-users', '/api/v1/admin/partner-users/00000000-0000-0000-0000-000000000001/keys']) {
        result.push((await fetch(route, { headers: { 'X-Forwarded-User': 'admin', 'X-MaaS-Username': 'admin' } })).status);
      }
      return result;
    });
    assert.deepEqual(statuses, [403, 403, 403, 403]);
    await account.refresh(user);
    assert.ok(await user.locator('#key-rows button').count(), 'issued key absent from personal list');
    // Unique per run: the onboarding subject is a fixed name, so a previous
    // run's revoked key must not collide with this row lookup.
    const personalName='demo-personal-key-'+Date.now();
    const personal=await account.create(user,personalName,'720h');
    assert.ok(personal.key,'personal key missing');
    await account.refresh(user);await account.revoke(user,personal.id);
    const row=user.locator('#key-rows tr').filter({hasText:personalName});
    await row.waitFor();assert.equal(await row.count(),1);
    assert.equal(await row.locator('.pill').textContent(),'revoked');
    await userContext.close();
    await adminContext.close();
    console.log('PASS: UI user onboarding, budget save, finite-key issuance/login, role isolation, own-key creation and revocation');
  } finally { await browser.close(); }
})().catch(() => {
  // Avoid Playwright call logs exposing fields or one-time secret responses.
  console.error('FAIL: browser management acceptance; credentials and response bodies withheld');
  process.exitCode = 1;
});
