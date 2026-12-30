// Браузерный smoke: Playwright-обход публичных страниц и трёх кабинетов на демо-данных.
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');
import fs from 'node:fs';
import path from 'node:path';

const BASE = process.env.BPL_BASE_URL || 'http://127.0.0.1:8090';
const SCREENS = process.env.BPL_SCREENS_DIR || 'var/screens';
const EXEC = process.env.BPL_CHROMIUM_PATH || undefined;
fs.mkdirSync(SCREENS, { recursive: true });

const problems = [];
const shots = [];
const browser = await chromium.launch({
  headless: true,
  executablePath: EXEC,
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
});

async function shot(page, name) {
  const file = path.join(SCREENS, `${name}.png`);
  await page.screenshot({ path: file, fullPage: true });
  shots.push(file);
}

async function visit(page, url, expected, name) {
  const resp = await page.goto(BASE + url, { waitUntil: 'domcontentloaded', timeout: 30000 });
  const status = resp ? resp.status() : 0;
  if (status >= 400) problems.push(`${url}: HTTP ${status}`);
  const text = await page.locator('body').innerText();
  for (const needle of expected) {
    if (!text.includes(needle)) problems.push(`${url}: не найдено «${needle}»`);
  }
  if (name) await shot(page, name);
}

async function login(page, phone, password = 'demo12345') {
  await page.goto(BASE + '/login', { waitUntil: 'domcontentloaded' });
  await page.fill('input[name="phone"]', phone);
  await page.fill('input[name="password"]', password);
  await Promise.all([
    page.waitForLoadState('domcontentloaded'),
    page.click('form[action="/login"] button[type="submit"]'),
  ]);
}

const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
const page = await context.newPage();
page.on('console', (m) => { if (m.type() === 'error') problems.push(`console error на ${page.url()}: ${m.text()}`); });
page.on('pageerror', (e) => problems.push(`pageerror на ${page.url()}: ${e.message}`));

// 1. Публичная часть (гость).
await visit(page, '/', ['База предметов лизинга', 'Каталог'], '01-home');
await visit(page, '/catalog', ['Каталог объявлений', 'JCB'], '02-catalog');
// живой поиск без перезагрузки
await page.goto(BASE + '/catalog', { waitUntil: 'domcontentloaded' });
await page.fill('#catalog-filters input[name="q"]', 'JCB');
await page.waitForTimeout(700);
const filtered = await page.locator('#catalog-results').innerText();
if (!filtered.includes('JCB')) problems.push('/catalog: живой поиск по JCB не показал объявление');
await shot(page, '03-catalog-search');
await visit(page, '/catalog/PL-000001', ['JCB', 'Условия вознаграждения'], '04-listing');
await visit(page, '/map', ['Карта', 'Москва'], '05-map');
await visit(page, '/help', ['Помощь'], '06-help');
await visit(page, '/docs/rules', ['Правила'], '07-rules');
await visit(page, '/register', ['Регистрация'], '08-register');
await visit(page, '/login', ['Вход'], '09-login');

// 2. Агент.
await login(page, '+79990000001');
await visit(page, '/agent/findings', ['Мои находки', 'FD-'], '10-agent-findings');
await visit(page, '/agent/findings/FD-000001', ['FD-000001', 'JCB'], '11-agent-finding');
await visit(page, '/agent/findings/new', ['Сообщить о находке'], '12-agent-new');
await visit(page, '/agent/tickets', ['Обращения'], '13-agent-tickets');
await visit(page, '/agent/subscriptions', ['Подписка', 'Подписка активна'], '14-agent-subscriptions');
await visit(page, '/rewards', ['Вознаграждения', 'RW-'], '15-agent-rewards');
await visit(page, '/agent/profile', ['Профиль'], '16-agent-profile');
await context.clearCookies();

// 3. Заказчик (owner).
await login(page, '+79990000002');
await visit(page, '/customer/listings', ['Мои объявления', 'PL-'], '17-customer-listings');
await visit(page, '/customer/listings/new', ['Новое объявление'], '18-customer-new');
await visit(page, '/customer/listings/PL-000001', ['JCB', 'Редактирование'], '19-customer-listing');
await visit(page, '/customer/listings/PL-000001/results', ['Результаты'], '20-customer-results');
await visit(page, '/customer/tickets', ['Обращения'], '21-customer-tickets');
await visit(page, '/customer/staff', ['Сотрудники'], '22-customer-staff');
await visit(page, '/customer/profile', ['Профиль'], '23-customer-profile');
await visit(page, '/rewards', ['Вознаграждения', 'RW-'], '24-customer-rewards');
await context.clearCookies();

// 4. Админ/суперадмин.
await login(page, '+79990000099');
await visit(page, '/admin', ['Панель администратора', 'Разделы'], '25-admin');
await visit(page, '/admin/orgs', ['Организации'], '26-admin-orgs');
await visit(page, '/admin/moderation/listings', ['Модерация объявлений'], '27-admin-moderation');
await visit(page, '/admin/moderation/listings/PL-000004', ['на модерации', 'Manitou'], '28-admin-listing-review');
await visit(page, '/admin/cases', ['Дела по находкам', 'FD-'], '29-admin-cases');
await visit(page, '/admin/cases/FD-000001', ['FD-000001', 'PL-000001'], '30-admin-case');
await visit(page, '/admin/moderation/materials', ['Модерация материалов'], '31-admin-materials');
await visit(page, '/admin/rewards', ['Вознаграждения', 'RW-'], '32-admin-rewards');
await visit(page, '/admin/users', ['Пользователи'], '33-admin-users');
await visit(page, '/admin/audit', ['Журнал аудита'], '34-admin-audit');
await visit(page, '/admin/settings', ['Настройки'], '35-admin-settings');
await visit(page, '/admin/access', ['Доступы'], '36-admin-access');

await browser.close();
console.log(`Скриншотов: ${shots.length}; сохранены в ${SCREENS}`);
if (problems.length) {
  console.error('Проблемы smoke:');
  for (const p of problems) console.error(' - ' + p);
  process.exit(1);
}
console.log('Браузерный smoke: OK');
