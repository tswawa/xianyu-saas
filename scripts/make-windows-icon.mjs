// Render the existing brand asset into the Windows notification-area icon.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const image = fs.readFileSync(path.join(root, 'frontend/assets/whale.svg')).toString('base64');
const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || path.join(process.env.PROGRAMFILES || 'C:/Program Files', 'Google/Chrome/Application/chrome.exe'), headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 256, height: 256 }, deviceScaleFactor: 1 });
  await page.setContent('<!doctype html><html><body style="margin:0;width:256px;height:256px;background:#ffd633;display:grid;place-items:center"><img width="240" height="168" src="data:image/svg+xml;base64,' + image + '"></body></html>');
  await page.locator('img').evaluate(image => image.decode());
  await page.screenshot({ path: path.join(root, 'deploy/windows/app.png') });
} finally {
  await browser.close();
}
