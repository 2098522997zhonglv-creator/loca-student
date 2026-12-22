#!/usr/bin/env node
'use strict';

/**
 * Playwright 持久化会话服务
 *
 * 协议：stdin/stdout 行分隔 JSON
 * 请求：
 *   - 心跳：{ id, method: "ping", params: {} }
 *   - 探测：{ id, method: "probe", params: {} }  // 页面 URL / cookie / 登录启发式
 *   - 执行：{ id, method: "exec", params: { args: string[], env?: object } }
 *   - 关闭：{ id, method: "close", params: {} }
 *
 * 响应：
 *   - 响应结构：{ id, ok: boolean, stdout?: string[], stderr?: string[], error?: string, state?: object }
 */

const fs = require('fs');
const path = require('path');
const readline = require('readline');
const Module = require('module');
const { execSync } = require('child_process');
const { startObservation } = require('./browser_observation');

function send(msg) {
  process.stdout.write(JSON.stringify(msg) + '\n');
}

const LOGIN_PAGE_URL_RE = /\/login(?:\/|$|\?|#)|#\/login|\/index\/login/i;
const WORK_PAGE_URL_RE = /stdGoods|goods-preview|\/custom\//i;

function isLoginPageUrl(url) {
  return LOGIN_PAGE_URL_RE.test(String(url || ''));
}

function captchaKeepActive(env) {
  const flag = String((env && env.PW_KEEP_CAPTCHA_PAGE) || '').trim().toLowerCase();
  return flag === '1' || flag === 'true' || flag === 'yes';
}

/** 验证码等待/续跑时，选出仍打开的登录标签地址。 */
function chooseCaptchaLoginUrl(pageUrls, env) {
  if (!captchaKeepActive(env)) return '';
  const urls = (pageUrls || []).map((item) => String(item || ''));
  const want = String((env && env.PW_CAPTCHA_PAGE_URL) || '').trim();
  if (want && isLoginPageUrl(want)) {
    const exact = urls.find((item) => item === want);
    if (exact) return exact;
    const partial = urls.find(
      (item) => item && isLoginPageUrl(item) && (item.includes(want) || want.includes(item)),
    );
    if (partial) return partial;
  }
  for (let i = urls.length - 1; i >= 0; i--) {
    if (isLoginPageUrl(urls[i])) return urls[i];
  }
  return '';
}

/**
 * 脚本结束后的工作页。
 * 验证码等待/续跑期间固定登录页；当前页仍是登录页时也不收回商品预览。
 */
function chooseAdoptedPageUrl(pageUrls, currentUrl, env) {
  const urls = (pageUrls || []).map((item) => String(item || '')).filter(Boolean);
  if (!urls.length) return String(currentUrl || '');
  const kept = chooseCaptchaLoginUrl(urls, env);
  if (kept) return kept;
  const current = String(currentUrl || '');
  if (current && isLoginPageUrl(current) && urls.includes(current)) {
    return current;
  }
  const work = urls.filter((item) => WORK_PAGE_URL_RE.test(item));
  const pool = work.length ? work : urls;
  return pool[pool.length - 1];
}

/** 续跑开始时的当前页。验证码续跑即使当前已是商品预览，也回到登录页。 */
function choosePreferWorkingPageUrl(pageUrls, currentUrl, env) {
  const urls = (pageUrls || []).map((item) => String(item || ''));
  const kept = chooseCaptchaLoginUrl(urls, env);
  if (kept) return kept;
  return String(currentUrl || '');
}

function serverLog(...args) {
  try {
    process.stderr.write(args.map(String).join(' ') + '\n');
  } catch (_) {}
}

function parseCli(argv) {
  const out = { skillDir: '' };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--skill-dir') {
      out.skillDir = argv[i + 1] || '';
      i++;
    }
  }
  return out;
}

function checkPlaywrightInstalled(requireFromSkill) {
  try {
    requireFromSkill.resolve('playwright');
    return true;
  } catch (_) {
    return false;
  }
}

function installPlaywright(skillDir) {
  const allow = (process.env.PLAYWRIGHT_AUTO_INSTALL || 'true').toLowerCase() !== 'false';
  if (!allow) return false;

  serverLog('[playwright_persistent_server] Playwright not found. Installing...');
  try {
    execSync('npm install', { stdio: 'inherit', cwd: skillDir });
    execSync('npx playwright install chromium', { stdio: 'inherit', cwd: skillDir });
    serverLog('[playwright_persistent_server] Playwright installed successfully');
    return true;
  } catch (e) {
    serverLog('[playwright_persistent_server] Failed to install Playwright:', e?.message || String(e));
    return false;
  }
}

function createCapturedConsole() {
  const stdout = [];
  const stderr = [];

  const fmt = (args) =>
    args
      .map((a) => {
        if (typeof a === 'string') return a;
        try {
          return JSON.stringify(a);
        } catch (_) {
          return String(a);
        }
      })
      .join(' ');

  return {
    stdout,
    stderr,
    console: {
      log: (...args) => stdout.push(fmt(args)),
      info: (...args) => stdout.push(fmt(args)),
      warn: (...args) => stderr.push(fmt(args)),
      error: (...args) => stderr.push(fmt(args)),
      debug: (...args) => stdout.push(fmt(args)),
    },
  };
}

async function safeClose(target, timeoutMs = 5000) {
  /**
   * Close a Playwright handle with a hard timeout.
   * Returns true if close finished within timeout, false on timeout/error/null.
   * Attach .catch immediately so a late close() rejection cannot become an
   * unhandledRejection after Promise.race already settled on timeout.
   */
  if (!target) return true;
  let timer;
  let timedOut = false;
  const closePromise = Promise.resolve()
    .then(() => target.close())
    .catch(() => undefined);
  try {
    await Promise.race([
      closePromise,
      new Promise((_, reject) => {
        timer = setTimeout(() => {
          timedOut = true;
          reject(new Error('close timeout'));
        }, timeoutMs);
      }),
    ]);
    return !timedOut;
  } catch (_) {
    return false;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

function forceKillBrowserProcess(browser) {
  // Last resort when browser.close() hangs: kill the Chromium child process.
  try {
    const proc = typeof browser?.process === 'function' ? browser.process() : null;
    if (!proc || proc.killed) return false;
    serverLog('[forceKillBrowserProcess] killing pid=', proc.pid);
    try {
      proc.kill('SIGKILL');
    } catch (_) {
      try {
        proc.kill();
      } catch (__) {}
    }
    return true;
  } catch (e) {
    serverLog('[forceKillBrowserProcess]', e?.message || String(e));
    return false;
  }
}

async function main() {
  const cli = parseCli(process.argv.slice(2));
  if (!cli.skillDir) {
    serverLog('Usage: node playwright_persistent_server.js --skill-dir <path>');
    process.exit(2);
  }

  const skillDir = path.resolve(cli.skillDir);
  process.chdir(skillDir);

  const requireAnchor = fs.existsSync(path.join(skillDir, 'package.json'))
    ? path.join(skillDir, 'package.json')
    : path.join(skillDir, 'run.js');
  const requireFromSkill = Module.createRequire(requireAnchor);

  if (!checkPlaywrightInstalled(requireFromSkill)) {
    const installed = installPlaywright(skillDir);
    if (!installed) {
      serverLog('[playwright_persistent_server] Playwright unavailable.');
    }
  }

  let playwright = null;
  let chromium = null;
  let firefox = null;
  let webkit = null;
  let devices = null;
  let helpers = null;

  const state = {
    browser: null,
    context: null,
    page: null,
  };

  async function loadDeps() {
    if (playwright && helpers) return;
    playwright = requireFromSkill('playwright');
    chromium = playwright.chromium;
    firefox = playwright.firefox;
    webkit = playwright.webkit;
    devices = playwright.devices;
    try {
      helpers = requireFromSkill('./lib/helpers');
    } catch (_) {
      helpers = {
        launchBrowser: async (type) => {
          const browsers = { chromium, firefox, webkit };
          return browsers[type || 'chromium'].launch({ headless: false });
        },
        getExtraHeadersFromEnv: () => null,
      };
    }
    helpers.clickTableAction = async (page, rowKeyword, btnText) => {
      const row = page.locator('tr').filter({ hasText: String(rowKeyword || '') }).first();
      await row.hover({ timeout: 4000 }).catch(() => {});
      const btn = row.getByText(String(btnText || ''), { exact: false }).first();
      await btn.click({ force: true, timeout: 8000 });
    };
    helpers.openGoodsRow = async (page, options = {}) => {
      const tab = String(options.tab || '');
      const keyword = String(options.keyword || options.id || '');
      const button = String(options.button || options.action || '预览');
      if (tab) {
        await page.getByText(tab, { exact: false }).first().click({ timeout: 8000 });
      }
      if (keyword) {
        const box = page.locator(
          'input[placeholder*="搜索"], input[placeholder*="商品"], .el-input__inner',
        ).first();
        await box.fill(keyword);
        await page.getByRole('button', { name: /搜索|查询/ }).first()
          .click({ timeout: 5000 })
          .catch(() => box.press('Enter'));
      }
      const row = page.locator('tr').filter({ hasText: keyword || button }).first();
      await row.hover({ timeout: 4000 }).catch(() => {});
      const popupPromise = page.context().waitForEvent('page', { timeout: 8000 }).catch(() => null);
      await row.getByText(button, { exact: false }).first().click({ force: true, timeout: 8000 });
      const popup = await popupPromise;
      const active = popup || page;
      try { await active.waitForLoadState('domcontentloaded', { timeout: 8000 }); } catch (_) {}
      // 必须返回 Playwright Page（可 waitForLoadState / screenshot / evaluate）。
      // 旧版返回纯对象 {url,opened_tab,page_count}，agent 当 Page 用会 TypeError。
      const meta = {
        url: typeof active.url === 'function' ? active.url() : '',
        opened_tab: !!popup,
        page_count: (page.context().pages() || []).length,
      };
      try {
        Object.defineProperty(active, 'openGoodsRowMeta', {
          value: meta,
          writable: false,
          enumerable: false,
          configurable: true,
        });
        // 兼容只读 opened_tab / page_count；勿覆盖 Page.url() 方法
        if (active.opened_tab === undefined) {
          Object.defineProperty(active, 'opened_tab', {
            value: meta.opened_tab,
            enumerable: false,
            configurable: true,
          });
        }
        if (active.page_count === undefined) {
          Object.defineProperty(active, 'page_count', {
            value: meta.page_count,
            enumerable: false,
            configurable: true,
          });
        }
      } catch (_) {}
      return active;
    };
    if (
      typeof helpers.selectOption !== 'function'
      || typeof helpers.clickButton !== 'function'
      || typeof helpers.loginAdminViaUC !== 'function'
      || typeof helpers.clickAdminMenuItem !== 'function'
      || typeof helpers.screenshot !== 'function'
      || typeof helpers.takeScreenshot !== 'function'
      || typeof helpers.describePageForAI !== 'function'
    ) {
      const lib = requireFromSkill('./lib/helpers');
      helpers.selectOption = lib.selectOption;
      helpers.clickButton = lib.clickButton;
      helpers.loginAdminViaUC = lib.loginAdminViaUC;
      if (typeof lib.clickAdminMenuItem === 'function') {
        helpers.clickAdminMenuItem = lib.clickAdminMenuItem;
      }
      if (typeof lib.screenshot === 'function') {
        helpers.screenshot = lib.screenshot;
      }
      if (typeof lib.takeScreenshot === 'function') {
        helpers.takeScreenshot = lib.takeScreenshot;
      }
      if (typeof lib.describePageForAI === 'function') {
        helpers.describePageForAI = lib.describePageForAI;
      }
    }
    // 兜底：即便 helpers 对象已有部分字段，screenshot 别名也必须可用
    if (typeof helpers.screenshot !== 'function') {
      if (typeof helpers.takeScreenshot === 'function') {
        helpers.screenshot = helpers.takeScreenshot;
      } else {
        helpers.screenshot = async (page, name, options = {}) => {
          const pathMod = require('path');
          const dir = process.env.SCREENSHOT_DIR || process.env.ARTIFACT_DIR || '.';
          const raw = String(name || 'shot');
          const fullPath = pathMod.isAbsolute(raw) ? raw : pathMod.join(dir, raw);
          await page.screenshot({ path: fullPath, fullPage: !!options.fullPage, ...options });
          return fullPath;
        };
      }
    }
    helpers.loginWithPassword = async (page, options = {}) => {
      const loginUrl = String(options.loginUrl || options.url || '');
      if (loginUrl && !String(page.url() || '').includes(loginUrl)) {
        await page.goto(loginUrl, { waitUntil: 'domcontentloaded', timeout: 15000 });
      }
      const detect = typeof helpers.detectVisibleCaptchaFields === 'function'
        ? helpers.detectVisibleCaptchaFields
        : (typeof requireFromSkill === 'function'
          ? (requireFromSkill('./lib/helpers').detectVisibleCaptchaFields)
          : null);
      const before = detect ? await detect(page).catch(() => ({ captcha_required: false, captcha_fields: [] })) : { captcha_required: false, captcha_fields: [] };
      const username = String(options.username || '');
      const password = String(options.password || '');
      if (username) {
        await page.locator('#username, input[name="username"], input[name="account"]').first().fill(username);
      }
      if (password) {
        await page.locator('#password, input[name="password"], input[type="password"]').first().fill(password);
      }
      const agree = String(options.agreeText || '同意');
      const agreeBtn = page.getByText(agree, { exact: false }).first();
      if (await agreeBtn.count().catch(() => 0)) {
        await agreeBtn.click({ timeout: 3000 }).catch(() => {});
      }
      await page.locator(
        'button[type="submit"], button:has-text("登录"), button:has-text("授权"), button:has-text("同意")',
      ).first().click({ timeout: 8000 });
      await new Promise((resolve) => setTimeout(resolve, 400));
      const after = detect ? await detect(page).catch(() => before) : before;
      const captchaRequired = Boolean(before.captcha_required || after.captcha_required);
      return {
        url: page.url(),
        cookie_reuse: true,
        captcha_required: captchaRequired,
        captcha_fields: (after.captcha_fields || before.captcha_fields || []).slice(0, 4),
        captcha_images: after.captcha_images || before.captcha_images || 0,
        login_failed_without_captcha: !captchaRequired,
      };
    };
    if (typeof helpers.detectVisibleCaptchaFields !== 'function') {
      try {
        const lib = requireFromSkill('./lib/helpers');
        if (typeof lib.detectVisibleCaptchaFields === 'function') {
          helpers.detectVisibleCaptchaFields = lib.detectVisibleCaptchaFields;
        }
      } catch (_) {}
    }
  }

  function instrumentPageClose(page) {
    if (!page || page.__locaCloseWatch) return;
    page.__locaCloseWatch = true;
    if (typeof page.close === 'function') {
      const orig = page.close.bind(page);
      page.close = async (...args) => {
        const stack = String(new Error('page.close').stack || '')
          .split('\n')
          .slice(1, 4)
          .join(' | ');
        serverLog('[page_close_reason]', 'call', pageUrl(page), stack);
        return orig(...args);
      };
    }
  }

  function watchContextPages(context) {
    if (!context || context.__locaPageWatch) return;
    context.__locaPageWatch = true;
    const logCount = (why, page) => {
      let count = 0;
      try {
        count = (context.pages() || []).length;
      } catch (_) {
        count = -1;
      }
      serverLog('[page_event]', why, 'count=' + count, pageUrl(page));
    };
    const attach = (page) => {
      instrumentPageClose(page);
      capScreenshotPath(page);
      capPageLocators(page);
      page.on('close', () => logCount('close', page));
    };
    try {
      (context.pages() || []).forEach(attach);
    } catch (_) {}
    context.on('page', (page) => {
      logCount('open', page);
      attach(page);
    });
  }

  function getContextOptionsWithHeaders(options = {}) {
    if (!helpers?.getExtraHeadersFromEnv) return options;
    const extra = helpers.getExtraHeadersFromEnv();
    if (!extra) return options;
    return {
      ...options,
      extraHTTPHeaders: {
        ...(extra || {}),
        ...(options?.extraHTTPHeaders || {}),
      },
    };
  }

  async function resetBrowserState() {
    // Drop refs first so concurrent ensureBrowserContextPage cannot reuse them.
    // Close browser first (covers pages/contexts). Sequential page->context->browser
    // left orphans when page.close() hung past timeout and browser never closed.
    const page = state.page;
    const context = state.context;
    const browser = state.browser;
    state.page = null;
    state.context = null;
    state.browser = null;

    serverLog('[resetBrowserState] closing browser (then context/page fallback)');
    if (browser) {
      const ok = await safeClose(browser, 8000);
      if (!ok) {
        serverLog('[resetBrowserState] browser.close timed out; force-killing process');
        forceKillBrowserProcess(browser);
      }
    } else {
      // No browser handle (e.g. only context from launchPersistentContext path).
      await Promise.all([safeClose(page, 3000), safeClose(context, 5000)]);
    }
    serverLog('[resetBrowserState] done');
  }

  function pageUrl(target) {
    try {
      return typeof target?.url === 'function' ? String(target.url() || '') : '';
    } catch (_) {
      return '';
    }
  }

  function adoptOpenedPages() {
    // 点击「定制设置」会打开新标签。脚本里的 page 仍指向列表页时，把工作页留住。
    // 验证码所在登录页保持为当前页，避免被仍打开的 goods-preview 收回。
    if (!state.context || typeof state.context.pages !== 'function') return;
    const pages = (state.context.pages() || []).filter(
      (item) => !(typeof item.isClosed === 'function' && item.isClosed()),
    );
    if (!pages.length) return;
    const currentOpen =
      state.page && !(typeof state.page.isClosed === 'function' && state.page.isClosed());
    const chosen = chooseAdoptedPageUrl(
      pages.map((item) => pageUrl(item)),
      currentOpen ? pageUrl(state.page) : '',
      process.env,
    );
    let pick = null;
    for (const item of pages) {
      if (pageUrl(item) === chosen) pick = item;
    }
    if (!pick && currentOpen && pageUrl(state.page) === chosen) pick = state.page;
    if (pick) state.page = pick;
    serverLog(
      '[adoptOpenedPages]',
      pages.map((item) => pageUrl(item)).join(' | '),
      'current=',
      pageUrl(state.page),
    );
  }

  async function pruneUntrackedResources() {
    // 同一上下文里脚本打开的标签要保留。只丢掉额外的 browser context。
    try {
      adoptOpenedPages();
      if (!state.browser || (typeof state.browser.isConnected === 'function' && !state.browser.isConnected())) {
        return;
      }
      const contexts =
        typeof state.browser.contexts === 'function' ? state.browser.contexts() : [];
      const contextTasks = (contexts || []).map(async (ctx) => {
        try {
          if (state.context && ctx === state.context) return;
          const urls = ((typeof ctx.pages === 'function' ? ctx.pages() : []) || [])
            .map((item) => pageUrl(item))
            .join(' ');
          if (/stdGoods|goods-preview|\/custom\//i.test(urls)) {
            serverLog('[prune_keep_context]', urls);
            return;
          }
          serverLog('[prune_close_context]', urls || '(empty)');
          await safeClose(ctx);
        } catch (e) {
          serverLog('[pruneUntrackedResources]', e?.stack || e?.message || String(e));
        }
      });
      await Promise.all(contextTasks);
    } catch (e) {
      serverLog('[pruneUntrackedResources]', e?.stack || e?.message || String(e));
    }
  }

  async function ensureBrowserContextPage() {
    await loadDeps();

    const browserMissing = !state.browser;
    const browserDisconnected =
      !!state.browser &&
      typeof state.browser.isConnected === 'function' &&
      !state.browser.isConnected();

    if (browserMissing || browserDisconnected) {
      // Close old handles before launching again to avoid orphan Chromium processes.
      await resetBrowserState();
      const browserType = (process.env.PW_BROWSER_TYPE || 'chromium').toLowerCase();
      state.browser = await helpers.launchBrowser(browserType);
    }

    if (!state.context) {
      state.context = await state.browser.newContext(getContextOptionsWithHeaders({}));
      watchContextPages(state.context);
    } else {
      watchContextPages(state.context);
    }

    if (!state.page || (typeof state.page.isClosed === 'function' && state.page.isClosed())) {
      state.page = await state.context.newPage();
    }
    await preferWorkingPage();
  }

  function isBlankUrl(u) {
    const s = String(u || '').trim();
    return !s || s === 'about:blank' || s.startsWith('about:blank') || s === 'chrome://newtab/';
  }

  /** 脚本会自行离开 blank（登录/goto），冷启动仅 about:blank 时必须放行。 */
  function codeBootstrapsFromBlank(code) {
    const s = String(code || '');
    return /page\.goto\s*\(|\.goto\s*\(|loginAdminViaUC|loginViaUC|bringPageByUrl|helpers\.login|newPage\s*\(/.test(
      s
    );
  }

  /** 续跑时 state.page 常停在 about:blank；优先切到仍存活的业务标签。 */
  async function preferWorkingPage() {
    if (!state.context || typeof state.context.pages !== 'function') {
      return { recovered: false, lost: true, url: 'about:blank' };
    }
    const pages = state.context.pages() || [];
    let current = '';
    try {
      if (state.page && !(typeof state.page.isClosed === 'function' && state.page.isClosed())) {
        current = pageUrl(state.page);
      }
    } catch (_) {
      current = '';
    }
    const keptLogin = choosePreferWorkingPageUrl(
      pages.map((item) => pageUrl(item)),
      current,
      process.env,
    );
    if (keptLogin && keptLogin !== current) {
      const hit = pages.find((item) => pageUrl(item) === keptLogin);
      if (hit) {
        try {
          await hit.bringToFront();
        } catch (_) {}
        state.page = hit;
        serverLog('[preferWorkingPage] captcha login page →', keptLogin);
        return { recovered: true, lost: false, url: keptLogin };
      }
    }
    if (!isBlankUrl(current)) {
      return { recovered: false, lost: false, url: current };
    }
    for (let i = pages.length - 1; i >= 0; i--) {
      let u = '';
      try {
        u = pageUrl(pages[i]);
      } catch (_) {
        continue;
      }
      if (isBlankUrl(u)) continue;
      try {
        await pages[i].bringToFront();
      } catch (_) {}
      state.page = pages[i];
      serverLog('[preferWorkingPage] recovered from blank →', u);
      return { recovered: true, lost: false, url: u };
    }
    const urls = pages.map((p) => {
      try {
        return pageUrl(p);
      } catch (_) {
        return '?';
      }
    });
    serverLog('[preferWorkingPage] session lost, only blank tabs', urls.join(' | ') || '(none)');
    return { recovered: false, lost: true, url: current || 'about:blank', openTabs: urls };
  }

  function resolveCodeFromArgs(args) {
    const a = Array.isArray(args) ? args : [];
    if (a.length > 0) {
      const first = a[0];
      if (typeof first === 'string' && fs.existsSync(first)) {
        const filePath = path.resolve(first);
        return fs.readFileSync(filePath, 'utf8');
      }
      return a.join(' ');
    }
    return '';
  }

  const EXEC_DEADLINE_MS = 45000;
  const PAGE_WAIT_MS = 15000;

  /** 相对路径截图改写到 SCREENSHOT_DIR，避免落盘到只读 skill 目录导致 audit exists=False。 */
  function capScreenshotPath(target) {
    if (!target || typeof target.screenshot !== 'function' || target.__shotPathCapped) {
      return;
    }
    const orig = target.screenshot.bind(target);
    target.screenshot = async (options = {}) => {
      const opts = options && typeof options === 'object' ? { ...options } : {};
      if (opts.path && typeof opts.path === 'string') {
        const pathMod = require('path');
        const dir = process.env.SCREENSHOT_DIR || process.env.ARTIFACT_DIR || '';
        if (dir && !pathMod.isAbsolute(opts.path)) {
          const base = pathMod.basename(String(opts.path).replace(/\\/g, '/'));
          opts.path = pathMod.join(dir, base || 'shot.png');
          serverLog('[screenshot_path]', 'rewrote relative →', opts.path);
        }
      }
      return orig(opts);
    };
    target.__shotPathCapped = true;
  }

  /** locator.screenshot 不会走 page.screenshot；验证码裁剪必须同样落到 SCREENSHOT_DIR。 */
  function capLocatorTree(locator) {
    if (!locator || typeof locator !== 'object') return locator;
    capScreenshotPath(locator);
    if (locator.__locatorShotCapped) return locator;
    locator.__locatorShotCapped = true;
    const rebind = (name) => {
      if (typeof locator[name] !== 'function') return;
      const orig = locator[name].bind(locator);
      locator[name] = (...args) => capLocatorTree(orig(...args));
    };
    ['locator', 'filter', 'nth', 'first', 'last', 'and', 'or'].forEach(rebind);
    return locator;
  }

  function capPageLocators(page) {
    if (!page || page.__locatorShotCapped || typeof page.locator !== 'function') return;
    page.__locatorShotCapped = true;
    const origLocator = page.locator.bind(page);
    page.locator = (...args) => capLocatorTree(origLocator(...args));
    if (typeof page.frameLocator === 'function') {
      const origFrame = page.frameLocator.bind(page);
      page.frameLocator = (...args) => {
        const frame = origFrame(...args);
        if (frame && typeof frame.locator === 'function' && !frame.__locatorShotCapped) {
          frame.__locatorShotCapped = true;
          const origFrameLocator = frame.locator.bind(frame);
          frame.locator = (...inner) => capLocatorTree(origFrameLocator(...inner));
        }
        return frame;
      };
    }
  }

  function capWaitTarget(target) {
    if (!target || target.__waitCapped) return;
    if (typeof target.goto === 'function') {
      const goto = target.goto.bind(target);
      target.goto = (url, opts = {}) => goto(url, {
        ...opts,
        timeout: Math.min(Number(opts.timeout) || PAGE_WAIT_MS, PAGE_WAIT_MS),
      });
    }
    if (typeof target.waitForEvent === 'function') {
      const waitForEvent = target.waitForEvent.bind(target);
      target.waitForEvent = (event, opts = {}) => waitForEvent(event, {
        ...opts,
        timeout: Math.min(Number(opts.timeout) || PAGE_WAIT_MS, PAGE_WAIT_MS),
      });
    }
    if (typeof target.waitForLoadState === 'function') {
      const waitForLoadState = target.waitForLoadState.bind(target);
      target.waitForLoadState = (stateName, opts = {}) => waitForLoadState(stateName, {
        ...opts,
        timeout: Math.min(Number(opts.timeout) || PAGE_WAIT_MS, PAGE_WAIT_MS),
      });
    }
    target.__waitCapped = true;
    capScreenshotPath(target);
    capPageLocators(target);
  }

  async function runUserCode(code) {
    const captured = createCapturedConsole();
    const finishObservation = await startObservation(state.context, state.page);
    capWaitTarget(state.page);
    capWaitTarget(state.context);
    try {
      const pages = state.context && typeof state.context.pages === 'function'
        ? (state.context.pages() || [])
        : [];
      for (const pg of pages) {
        capScreenshotPath(pg);
        capPageLocators(pg);
        capWaitTarget(pg);
      }
    } catch (_) {}
    const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

    const safeProcess = Object.assign({}, process, {
      exit: (code) => {
        throw new Error(`process.exit(${code}) blocked in persistent session`);
      },
    });

    // 调试：记录实际执行的代码
    serverLog('[runUserCode] Code length:', code.length);
    serverLog('[runUserCode] Code preview:', code.slice(0, 200));

    try {
      const fn = new AsyncFunction(
      'console',
      'state',
      'helpers',
      'chromium',
      'firefox',
      'webkit',
      'devices',
      'require',
      'process',
      'getContextOptionsWithHeaders',
      `
let { browser, context, page } = state;
async function bringPageByUrl(pattern) {
  const rx = pattern instanceof RegExp ? pattern : new RegExp(String(pattern || ''), 'i');
  const pages = (context && typeof context.pages === 'function' ? context.pages() : []) || [];
  let hit = null;
  for (const pg of pages) {
    try { if (rx.test(pg.url())) { hit = pg; break; } } catch (_) {}
  }
  if (!hit) {
    const urls = pages.map((p) => { try { return p.url(); } catch (_) { return '?'; } });
    throw new Error(
      'page_not_found: no tab matched ' + String(pattern)
      + '; open_tabs=' + (urls.join(' | ') || '(none)')
      + '。用 bringPageByUrl(/goods-list/) 或 /goods-preview/ 选标签；勿对 null 调 bringToFront。'
    );
  }
  await hit.bringToFront();
  page = hit;
  state.page = hit;
  return hit;
}
try {
await (async () => {
${code}
})();
} finally {
if (browser) state.browser = browser;
if (context) state.context = context;
if (page) state.page = page;
}
`
    );

      let deadline;
      const userRun = fn(
        captured.console,
        state,
        helpers,
        chromium,
        firefox,
        webkit,
        devices,
        requireFromSkill,
        safeProcess,
        getContextOptionsWithHeaders
      );
      userRun.catch(() => {});
      const timed = new Promise((_, reject) => {
        deadline = setTimeout(
          () => reject(new Error(
            `execution_deadline 结果未知：等待新页面或页面加载超过 ${EXEC_DEADLINE_MS / 1000} 秒`
          )),
          EXEC_DEADLINE_MS,
        );
      });
      try {
        await Promise.race([userRun, timed]);
      } finally {
        clearTimeout(deadline);
        adoptOpenedPages();
      }
      return { ok: true, stdout: captured.stdout, stderr: captured.stderr };
    } catch (e) {
      let msg = e?.stack || e?.message || String(e);
      // list/pv 未匹配到标签时常见：Cannot read properties of null (reading 'bringToFront')
      if (/bringToFront/i.test(msg) && /null|undefined/i.test(msg)) {
        const urls = (state.context && typeof state.context.pages === 'function')
          ? (state.context.pages() || []).map((p) => {
            try { return pageUrl(p); } catch (_) { return '?'; }
          })
          : [];
        msg = (
          'page_not_found: bringToFront 目标页为 null/undefined。open_tabs='
          + (urls.join(' | ') || '(none)')
          + '。下一脚本用 bringPageByUrl(/goods-list/) 或 bringPageByUrl(/goods-preview/)，'
          + '或先打印 context.pages().map(p=>p.url()) 再选中；禁止对可能为 null 的变量直接 bringToFront。\n'
          + msg
        );
      }
      captured.stderr.push(msg);
      return { ok: false, stdout: captured.stdout, stderr: captured.stderr, error: msg };
    } finally {
      captured.stdout.push(JSON.stringify({ browser_observation: await finishObservation(state.page) }));
    }
  }

  let chain = Promise.resolve();
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

  rl.on('line', (line) => {
    const raw = (line || '').trim();
    if (!raw) return;

    chain = chain.then(async () => {
      let req;
      try {
        req = JSON.parse(raw);
      } catch (_) {
        // 无效 JSON，忽略
        return;
      }

      // 验证请求格式：必须是对象且包含 id
      if (!req || typeof req !== 'object' || Array.isArray(req) || !req.id) {
        // 畸形请求，忽略（无法响应因为没有有效 id）
        serverLog('[playwright_persistent_server] Malformed request ignored:', raw.slice(0, 100));
        return;
      }

      const id = req.id;
      const method = req.method;
      const params = req.params || {};

      // 仅处理允许的 env 变量，过滤敏感变量
      const BLOCKED_ENV_KEYS = ['NODE_OPTIONS', 'PATH', 'HOME', 'USERPROFILE', 'TEMP', 'TMP'];
      if (params.env && typeof params.env === 'object') {
        for (const [k, v] of Object.entries(params.env)) {
          if (BLOCKED_ENV_KEYS.includes(k.toUpperCase())) {
            continue; // 跳过敏感变量
          }
          if (v === null || v === undefined) {
            delete process.env[k];
          } else {
            process.env[k] = String(v);
          }
        }
      }

      try {
        if (method === 'ping') {
          send({ id, ok: true, state: { alive: true } });
          return;
        }

        if (method === 'probe') {
          const pageAlive =
            !!state.page &&
            !(typeof state.page.isClosed === 'function' && state.page.isClosed());
          let pageUrl = null;
          let cookieCount = 0;
          let loggedIn = null;
          let loginHint = 'no_page';
          if (pageAlive) {
            try {
              pageUrl = typeof state.page.url === 'function' ? state.page.url() : null;
            } catch (_) {
              pageUrl = null;
            }
            try {
              const cookies =
                state.context && typeof state.context.cookies === 'function'
                  ? await state.context.cookies()
                  : [];
              cookieCount = Array.isArray(cookies) ? cookies.length : 0;
              const names = (cookies || []).map((c) => String(c.name || '').toLowerCase());
              const authLike = names.some((n) =>
                /session|token|auth|sid|jwt|login|user/.test(n)
              );
              if (cookieCount === 0) {
                loggedIn = false;
                loginHint = 'no_cookies';
              } else if (authLike) {
                loggedIn = true;
                loginHint = 'auth_cookie_present';
              } else {
                loggedIn = null;
                loginHint = 'cookies_present_unclassified';
              }
            } catch (e) {
              loginHint = 'cookie_probe_error';
            }
          }
          send({
            id,
            ok: true,
            state: {
              alive: true,
              pageAlive,
              pageUrl,
              cookieCount,
              loggedIn,
              loginHint,
            },
          });
          return;
        }

        if (method === 'close') {
          await resetBrowserState();
          send({ id, ok: true });
          setTimeout(() => process.exit(0), 10);
          return;
        }

        if (method === 'exec') {
          await ensureBrowserContextPage();
          const code = resolveCodeFromArgs(params.args);
          if (!code) {
            send({
              id,
              ok: false,
              error: 'No code to execute (args empty)',
              stdout: [],
              stderr: [],
            });
            return;
          }
          const pref = await preferWorkingPage();
          // 业务页已丢、只剩 blank：放行本脚本，让登录/goto 或后续同轮步骤恢复现场。
          // 不再因缺少 goto 直接拒跑，否则自愈文案写完本轮已经停住。
          if (pref && pref.lost) {
            serverLog(
              '[pages_before_exec]',
              codeBootstrapsFromBlank(code)
                ? 'PAGE_COUNT blank-only bootstrap continues'
                : 'PAGE_COUNT blank-only, script continues so login/goto can restore',
              (pref.openTabs || []).join(' | ') || 'about:blank'
            );
          }

          const result = await runUserCode(code);
          const beforePrune = state.context && typeof state.context.pages === 'function'
            ? (state.context.pages() || []).length
            : 0;
          await pruneUntrackedResources();
          const openPages = state.context && typeof state.context.pages === 'function'
            ? (state.context.pages() || []).map((item) => pageUrl(item))
            : [];
          if (openPages.length < beforePrune) {
            serverLog('[tabs_dropped]', 'before=' + beforePrune, 'after=' + openPages.length);
          }
          serverLog('[pages_after_exec]', 'PAGE_COUNT=' + openPages.length, openPages.join(' | ') || '-');
          const currentPageUrl = state.page && typeof state.page.url === 'function' ? state.page.url() : null;
          send({
            id,
            ok: !!result.ok,
            stdout: result.stdout || [],
            stderr: result.stderr || [],
            error: result.error,
            state: { pageUrl: currentPageUrl, pages: openPages, pageCount: openPages.length },
          });
          return;
        }

        send({ id, ok: false, error: `Unknown method: ${method}`, stdout: [], stderr: [] });
      } catch (e) {
        const msg = e?.stack || e?.message || String(e);
        send({ id, ok: false, error: msg, stdout: [], stderr: [msg] });
      }
    });
  });

  serverLog('[playwright_persistent_server] Ready. Waiting for commands...');
}

if (require.main === module) {
  main().catch((e) => {
    serverLog('[playwright_persistent_server] fatal:', e?.stack || String(e));
    process.exit(1);
  });
}

module.exports = {
  isLoginPageUrl,
  captchaKeepActive,
  chooseCaptchaLoginUrl,
  chooseAdoptedPageUrl,
  choosePreferWorkingPageUrl,
};
