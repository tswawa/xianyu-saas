// Browser QA against the real local Windows binary, never synthetic HTTP mocks.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const executable = path.resolve(process.argv[2] || path.join(root, '../xianyu-windows-build/app/XianyuSaaS.exe'));
const data = fs.mkdtempSync(path.join(os.tmpdir(), 'xianyu-exe-browser-'));
const results = path.resolve(root, '../xianyu-windows-build/browser-results');
fs.mkdirSync(results, { recursive: true });
const log = fs.openSync(path.join(data, 'launcher.log'), 'a');
const processApp = spawn(executable, ['--data-dir', data, '--no-browser'], { stdio: ['ignore', log, log], windowsHide: true });
let browser;
try {
  let running;
  for (let attempt = 0; attempt < 240; attempt++) {
    if (processApp.exitCode !== null) throw new Error('Native application exited before browser QA');
    try { running = JSON.parse(fs.readFileSync(path.join(data, 'running.json'), 'utf8')); break; } catch {}
    await new Promise(resolve => setTimeout(resolve, 250));
  }
  if (!running) throw new Error('Native application did not become ready');
  const origin = running.origin;
  browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || path.join(process.env.PROGRAMFILES || 'C:/Program Files', 'Google/Chrome/Application/chrome.exe'), headless: true });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  const headers = { Origin: origin, 'X-SaaS-Browser-Intent': 'browser-write' };
  const credentials = { username: 'native-ui-owner', password: randomBytes(24).toString('hex') };
  for (const endpoint of ['register', 'login']) {
    const response = await context.request.post(origin + '/xianyu-saas/api/auth/' + endpoint, { data: credentials, headers });
    if (!response.ok()) throw new Error('Local browser account initialization failed');
  }
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(origin + '/xianyu-saas/', { waitUntil: 'networkidle' });
  await page.locator('#releaseNoticeDialog[open]').waitFor();
  await page.screenshot({ path: path.join(results, 'notice-1440.png') });
  await page.locator('#acknowledgeReleaseNotice').click();
  await page.locator('#releaseNoticeDialog').waitFor({ state: 'hidden' });
  await page.locator('#workspace').waitFor({ state: 'visible' });
  const checks = [];
  for (const [width, height] of [[1920,1080],[1440,900],[1366,768],[1280,720],[1024,768]]) {
    await page.setViewportSize({ width, height });
    await page.locator('[data-view="home"]').first().click();
    await page.waitForTimeout(200);
    const layout = await page.evaluate(() => ({
      overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
      zoom: getComputedStyle(document.documentElement).zoom,
      scale: window.visualViewport?.scale || 1,
      dpr: window.devicePixelRatio,
    }));
    if (layout.overflow || Number(layout.zoom || 1) !== 1 || layout.scale !== 1 || layout.dpr !== 1) throw new Error('Native UI layout failed at ' + width);
    await page.screenshot({ path: path.join(results, 'overview-' + width + '.png') });
    checks.push({ width, height, ...layout });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.locator('[data-view="shops"]').first().click();
  await page.waitForTimeout(200);
  await page.screenshot({ path: path.join(results, 'shops-1440.png') });
  await page.locator('[data-view="goods"]').first().click();
  await page.locator('[data-view="cards"]').filter({ visible: true }).first().click();
  await page.waitForTimeout(200);
  await page.screenshot({ path: path.join(results, 'cards-1440.png') });
  if (errors.length) throw new Error('Native frontend JavaScript errors: ' + JSON.stringify(errors));
  const record = { ok: true, executable: true, mocked_server: false, widths: checks, javascript_errors: errors,
    native_tray_running: processApp.exitCode === null, real_platform_account_operations: 0 };
  fs.writeFileSync(path.join(results, 'results.json'), JSON.stringify(record, null, 2));
  console.log(JSON.stringify(record));
} finally {
  if (browser) await browser.close();
  spawnSync(executable, ['--data-dir', data, '--stop', '--no-browser'], { windowsHide: true, timeout: 20000 });
  await new Promise(resolve => { if (processApp.exitCode !== null) resolve(); else { processApp.once('exit', resolve); setTimeout(resolve, 30000); } });
  if (processApp.exitCode === null) processApp.kill();
  fs.closeSync(log);
}
