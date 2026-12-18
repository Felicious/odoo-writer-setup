// Browser part of smoke_test.py: clicks through the dashboard page in Chromium. Changes nothing.
// Usage: node browser_check.js <playwright-core folder> <chromium> <a running version>
const { chromium } = require(process.argv[2]);
const version = process.argv[4];
const results = [];
const check = (name, ok) => { results.push(ok); console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`); };

(async () => {
  const browser = await chromium.launch({ executablePath: process.argv[3] });
  const context = await browser.newContext({ viewport: { width: 1000, height: 800 } });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.goto('http://odoo.localhost/');
  const card = page.getByRole('region', { name: `Odoo ${version}` });
  await card.getByText('Running').waitFor({ timeout: 30000 });

  // Open as another user: the menu survives a refresh of the list, then opens Odoo as demo.
  await card.getByRole('button', { name: `Open ${version} as another user` }).click();
  await page.waitForTimeout(4000);
  check('the Open as menu stays open across a refresh', await card.getByRole('menuitem').count() >= 3);
  const [odoo] = await Promise.all([context.waitForEvent('page'),
    card.getByRole('menuitem', { name: /^demo/ }).click()]);
  await odoo.waitForLoadState('load');
  const info = await odoo.evaluate(() => fetch('/web/session/get_session_info', { method: 'POST',
    headers: { 'Content-Type': 'application/json' }, body: '{}' }).then(r => r.json()));
  check('the menu opens Odoo as demo', info.result.username === 'demo' && odoo.url().endsWith('/odoo'));
  await odoo.close();
  check('the menu closes after a choice', await card.getByRole('menu').count() === 0);
  await card.getByRole('button', { name: `Open ${version} as another user` }).click();
  await card.getByRole('menu').waitFor();
  await page.keyboard.press('Escape');
  await page.waitForTimeout(300);
  check('Escape closes the menu', await card.getByRole('menu').count() === 0);

  // Apps: the search hides the apps that don't match.
  await card.getByRole('button', { name: 'Apps' }).click();
  const search = page.getByRole('searchbox', { name: 'Search apps' });
  await search.waitFor();
  const all = await page.locator('.apps label:visible').count();
  await search.fill('zzz-no-such-app');
  check('the app search hides apps that do not match', all > 10 && await page.locator('.apps label:visible').count() === 0);
  await page.getByRole('button', { name: 'Cancel' }).click();

  // Snapshots: the dialog opens, with its button on one line. Nothing is saved here.
  await card.getByRole('button', { name: 'Snapshots' }).click();
  const label = page.getByRole('textbox', { name: 'Snapshot name' });
  await label.waitFor();
  check('the snapshot button fits on one line',
    await page.getByRole('button', { name: 'Save snapshot' }).evaluate(b => b.getBoundingClientRect().height < 40));
  await page.getByRole('button', { name: 'Close' }).click();

  // Reset: the dialog asks first; Cancel changes nothing.
  await card.getByRole('button', { name: 'Reset' }).click();
  check('Reset asks first', await page.getByRole('button', { name: `Reset ${version}`, exact: true }).isVisible());
  check('the Reset dialog shows no stray text', !(await page.locator('dialog').textContent()).includes('null'));
  await page.getByRole('button', { name: `More ways to reset ${version}` }).click();
  check('Reset ▾ offers Reset without demo data',
    await page.getByRole('menuitem', { name: 'Reset without demo data' }).isVisible());
  await page.getByRole('button', { name: 'Cancel' }).click();

  // Hide: the dialog asks first; Cancel changes nothing.
  await card.getByRole('button', { name: 'Hide' }).click();
  check('Hide asks first', await page.getByRole('dialog').getByRole('button', { name: 'Hide' }).isVisible());
  await page.getByRole('button', { name: 'Cancel' }).click();
  check(`${version} still runs after Cancel`, await card.getByText('Running').isVisible());

  // Update: the dialog asks first; Cancel changes nothing.
  await card.getByRole('button', { name: 'Update' }).click();
  check('Update asks first', await page.getByRole('dialog').getByRole('button', { name: 'Update' }).isVisible());
  await page.getByRole('button', { name: 'Cancel' }).click();

  check('the Quick tests section is on the page', await page.getByRole('heading', { name: 'Quick tests' }).isVisible());

  check('no errors in the page', errors.length === 0);
  await browser.close();
  process.exit(results.includes(false) ? 1 : 0);
})().catch(e => { console.error(String(e).slice(0, 800)); process.exit(2); });
