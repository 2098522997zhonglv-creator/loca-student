// Playwright 辅助函数模块
// Playwright 自动化可复用工具函数

const { chromium, firefox, webkit } = require('playwright');
const path = require('path');
const fs = require('fs');

const TEST_IMAGE_PATH = path.resolve(
  process.env.TEST_IMAGE_PATH ||
  path.join(__dirname, '../../../backend/orchestrator_integration/callie_e2e/fixtures/sample.png')
);

function getTestImagePath() {
  if (!fs.existsSync(TEST_IMAGE_PATH) || !fs.statSync(TEST_IMAGE_PATH).isFile()) {
    throw new Error(`Test upload image does not exist: ${TEST_IMAGE_PATH}`);
  }
  return TEST_IMAGE_PATH;
}

/**
 * 从环境变量解析额外 HTTP 请求头。
 * 支持两种格式：
 * - PW_HEADER_NAME + PW_HEADER_VALUE：单个请求头（简单常用）
 * - PW_EXTRA_HEADERS：多个请求头的 JSON 对象（高级用法）
 * 若两种同时存在，优先使用单请求头格式。
 * @returns {Object|null} 请求头对象；若未配置则返回 null
 */
function getExtraHeadersFromEnv() {
  const headerName = process.env.PW_HEADER_NAME;
  const headerValue = process.env.PW_HEADER_VALUE;

  if (headerName && headerValue) {
    return { [headerName]: headerValue };
  }

  const headersJson = process.env.PW_EXTRA_HEADERS;
  if (headersJson) {
    try {
      const parsed = JSON.parse(headersJson);
      if (typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed)) {
        return parsed;
      }
      console.warn('PW_EXTRA_HEADERS must be a JSON object, ignoring...');
    } catch (e) {
      console.warn('Failed to parse PW_EXTRA_HEADERS as JSON:', e.message);
    }
  }

  return null;
}

/**
 * 以标准配置启动浏览器
 * @param {string} browserType - 浏览器类型：'chromium'、'firefox' 或 'webkit'
 * @param {Object} options - 额外启动配置
 */
async function launchBrowser(browserType = 'chromium', options = {}) {
  const defaultOptions = {
    headless: process.env.HEADLESS !== 'false',
    slowMo: process.env.SLOW_MO ? parseInt(process.env.SLOW_MO) : 0,
    args: ['--no-sandbox', '--disable-setuid-sandbox']
  };
  
  const browsers = { chromium, firefox, webkit };
  const browser = browsers[browserType];
  
  if (!browser) {
    throw new Error(`Invalid browser type: ${browserType}`);
  }
  
  return await browser.launch({ ...defaultOptions, ...options });
}

/**
 * 创建新页面并应用视口与 UA 配置
 * @param {Object} context - 浏览器上下文
 * @param {Object} options - 页面配置
 */
async function createPage(context, options = {}) {
  const page = await context.newPage();
  
  if (options.viewport) {
    await page.setViewportSize(options.viewport);
  }
  
  if (options.userAgent) {
    await page.setExtraHTTPHeaders({
      'User-Agent': options.userAgent
    });
  }
  
  // 设置默认超时时间
  page.setDefaultTimeout(options.timeout || 30000);
  
  return page;
}

/**
 * 智能等待页面就绪
 * @param {Object} page - Playwright 页面对象
 * @param {Object} options - 等待配置
 */
async function waitForPageReady(page, options = {}) {
  const waitOptions = {
    waitUntil: options.waitUntil || 'networkidle',
    timeout: options.timeout || 30000
  };
  
  try {
    await page.waitForLoadState(waitOptions.waitUntil, { 
      timeout: waitOptions.timeout 
    });
  } catch (e) {
    console.warn('Page load timeout, continuing...');
  }
  
  // 若提供了选择器，则额外等待动态内容出现
  if (options.waitForSelector) {
    await page.waitForSelector(options.waitForSelector, { 
      timeout: options.timeout 
    });
  }
}

/**
 * 带重试机制的安全点击
 * @param {Object} page - Playwright 页面对象
 * @param {string} selector - 元素选择器
 * @param {Object} options - 点击配置
 */
async function safeClick(page, selector, options = {}) {
  const maxRetries = options.retries || 3;
  const retryDelay = options.retryDelay || 1000;
  
  for (let i = 0; i < maxRetries; i++) {
    try {
      await page.waitForSelector(selector, { 
        state: 'visible',
        timeout: options.timeout || 5000 
      });
      await page.click(selector, {
        force: options.force || false,
        timeout: options.timeout || 5000
      });
      return true;
    } catch (e) {
      if (i === maxRetries - 1) {
        console.error(`Failed to click ${selector} after ${maxRetries} attempts`);
        throw e;
      }
      console.log(`Retry ${i + 1}/${maxRetries} for clicking ${selector}`);
      await page.waitForTimeout(retryDelay);
    }
  }
}

/**
 * 安全文本输入（输入前可先清空）
 * @param {Object} page - Playwright 页面对象
 * @param {string} selector - 输入框选择器
 * @param {string} text - 要输入的文本
 * @param {Object} options - 输入配置
 */
async function safeType(page, selector, text, options = {}) {
  await page.waitForSelector(selector, { 
    state: 'visible',
    timeout: options.timeout || 10000 
  });
  
  if (options.clear !== false) {
    await page.fill(selector, '');
  }
  
  if (options.slow) {
    await page.type(selector, text, { delay: options.delay || 100 });
  } else {
    await page.fill(selector, text);
  }
}

/**
 * 批量提取多个元素文本
 * @param {Object} page - Playwright 页面对象
 * @param {string} selector - 元素选择器
 */
async function extractTexts(page, selector) {
  await page.waitForSelector(selector, { timeout: 10000 });
  return await page.$$eval(selector, elements => 
    elements.map(el => el.textContent?.trim()).filter(Boolean)
  );
}

/**
 * 截图并附加时间戳
 * @param {Object} page - Playwright 页面对象
 * @param {string} name - 截图名称
 * @param {Object} options - 截图配置
 */
async function takeScreenshot(page, name, options = {}) {
  const pathMod = require('path');
  const timestamp = new Date().toISOString().replace(/[:.]/g, '-');
  const filename = `${name}-${timestamp}.png`;
  const dir =
    process.env.SCREENSHOT_DIR ||
    process.env.ARTIFACT_DIR ||
    process.env.SKILL_OUTPUT_DIR ||
    '.';
  const fullPath = pathMod.join(dir, filename);

  await page.screenshot({
    path: fullPath,
    fullPage: options.fullPage !== false,
    ...options
  });

  console.log(`Screenshot saved: ${fullPath}`);
  return fullPath;
}

/**
 * helpers.screenshot(page, nameOrPath) — LLM 常用别名。
 * 支持 'login_after.png' 或裸名；写到 SCREENSHOT_DIR。
 */
async function screenshot(page, nameOrPath, options = {}) {
  const pathMod = require('path');
  const raw = String(nameOrPath || 'shot').trim() || 'shot';
  const dir =
    process.env.SCREENSHOT_DIR ||
    process.env.ARTIFACT_DIR ||
    process.env.SKILL_OUTPUT_DIR ||
    '.';
  const hasExt = /\.(png|jpe?g|webp)$/i.test(raw);
  const looksLikePath = hasExt || raw.includes('/') || raw.includes('\\');
  if (looksLikePath) {
    const fullPath = pathMod.isAbsolute(raw) ? raw : pathMod.join(dir, raw);
    await page.screenshot({
      path: fullPath,
      fullPage: options.fullPage === true,
      ...options,
    });
    console.log(`Screenshot saved: ${fullPath}`);
    return fullPath;
  }
  return takeScreenshot(page, raw, options);
}

/**
 * 处理登录认证流程
 * @param {Object} page - Playwright 页面对象
 * @param {Object} credentials - 用户名与密码
 * @param {Object} selectors - 登录表单选择器
 */
async function authenticate(page, credentials, selectors = {}) {
  const defaultSelectors = {
    username: 'input[name="username"], input[name="email"], #username, #email',
    password: 'input[name="password"], #password',
    submit: 'button[type="submit"], input[type="submit"], button:has-text("Login"), button:has-text("Sign in")'
  };
  
  const finalSelectors = { ...defaultSelectors, ...selectors };
  
  await safeType(page, finalSelectors.username, credentials.username);
  await safeType(page, finalSelectors.password, credentials.password);
  await safeClick(page, finalSelectors.submit);
  
  // 等待页面跳转或登录成功标识
  await Promise.race([
    page.waitForNavigation({ waitUntil: 'networkidle' }),
    page.waitForSelector(selectors.successIndicator || '.dashboard, .user-menu, .logout', { timeout: 10000 })
  ]).catch(() => {
    console.log('Login might have completed without navigation');
  });
}

/**
 * 滚动页面
 * @param {Object} page - Playwright 页面对象
 * @param {string} direction - 滚动方向：'down'、'up'、'top'、'bottom'
 * @param {number} distance - 滚动像素（仅对 up/down 生效）
 */
async function scrollPage(page, direction = 'down', distance = 500) {
  switch (direction) {
    case 'down':
      await page.evaluate(d => window.scrollBy(0, d), distance);
      break;
    case 'up':
      await page.evaluate(d => window.scrollBy(0, -d), distance);
      break;
    case 'top':
      await page.evaluate(() => window.scrollTo(0, 0));
      break;
    case 'bottom':
      await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
      break;
  }
  await page.waitForTimeout(500); // 等待滚动动画完成
}

/**
 * 提取表格数据
 * @param {Object} page - Playwright 页面对象
 * @param {string} tableSelector - 表格选择器
 */
async function extractTableData(page, tableSelector) {
  await page.waitForSelector(tableSelector);
  
  return await page.evaluate((selector) => {
    const table = document.querySelector(selector);
    if (!table) return null;
    
    const headers = Array.from(table.querySelectorAll('thead th')).map(th => 
      th.textContent?.trim()
    );
    
    // 排除 Element Plus 空态行（.el-table__empty-block 内的 tr），避免把「暂无数据」算进数据行数
    const rows = Array.from(table.querySelectorAll('tbody tr'))
      .filter((tr) => {
        if (tr.closest('.el-table__empty-block')) return false;
        if (tr.querySelector('.el-table__empty-block, .el-table__empty-text')) {
          return false;
        }
        if (tr.classList.contains('el-table__empty-row')) return false;
        return true;
      })
      .map(tr => {
      const cells = Array.from(tr.querySelectorAll('td'));
      if (headers.length > 0) {
        return cells.reduce((obj, cell, index) => {
          obj[headers[index] || `column_${index}`] = cell.textContent?.trim();
          return obj;
        }, {});
      } else {
        return cells.map(cell => cell.textContent?.trim());
      }
    });
    
    return { headers, rows, dataRowCount: rows.length };
  }, tableSelector);
}

/**
 * 表格数据行数：优先接口 total；DOM 计数须排除 .el-table__empty-block 空态行。
 * @param {Object} page
 * @param {string} tableSelector
 * @param {{ apiTotal?: number|null }} [opts]
 */
async function countTableDataRows(page, tableSelector, opts = {}) {
  if (opts && opts.apiTotal != null && Number.isFinite(Number(opts.apiTotal))) {
    return {
      source: 'api_total',
      count: Number(opts.apiTotal),
    };
  }
  const data = await extractTableData(page, tableSelector);
  return {
    source: 'dom_excluding_empty',
    count: data ? data.dataRowCount : 0,
    rows: data ? data.rows : [],
  };
}

/**
 * 等待并关闭 Cookie 提示条
 * @param {Object} page - Playwright 页面对象
 * @param {number} timeout - 最大等待时间
 */
async function handleCookieBanner(page, timeout = 3000) {
  const commonSelectors = [
    'button:has-text("Accept")',
    'button:has-text("Accept all")',
    'button:has-text("OK")',
    'button:has-text("Got it")',
    'button:has-text("I agree")',
    '.cookie-accept',
    '#cookie-accept',
    '[data-testid="cookie-accept"]'
  ];
  
  for (const selector of commonSelectors) {
    try {
      const element = await page.waitForSelector(selector, { 
        timeout: timeout / commonSelectors.length,
        state: 'visible'
      });
      if (element) {
        await element.click();
        console.log('Cookie banner dismissed');
        return true;
      }
    } catch (e) {
      // 当前选择器失败，继续尝试下一个
    }
  }
  
  return false;
}

/**
 * 使用指数退避重试函数
 * @param {Function} fn - 待重试函数
 * @param {number} maxRetries - 最大重试次数
 * @param {number} initialDelay - 初始延迟（毫秒）
 */
async function retryWithBackoff(fn, maxRetries = 3, initialDelay = 1000) {
  let lastError;
  
  for (let i = 0; i < maxRetries; i++) {
    try {
      return await fn();
    } catch (error) {
      lastError = error;
      const delay = initialDelay * Math.pow(2, i);
      console.log(`Attempt ${i + 1} failed, retrying in ${delay}ms...`);
      await new Promise(resolve => setTimeout(resolve, delay));
    }
  }
  
  throw lastError;
}

/**
 * 使用通用配置创建浏览器上下文
 * @param {Object} browser - 浏览器实例
 * @param {Object} options - 上下文配置
 */
async function createContext(browser, options = {}) {
  const envHeaders = getExtraHeadersFromEnv();

  // 将环境变量请求头与传入配置合并
  const mergedHeaders = {
    ...envHeaders,
    ...options.extraHTTPHeaders
  };

  const defaultOptions = {
    viewport: { width: 1280, height: 720 },
    userAgent: options.mobile
      ? 'Mozilla/5.0 (iPhone; CPU iPhone OS 14_7_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.1.2 Mobile/15E148 Safari/604.1'
      : undefined,
    permissions: options.permissions || [],
    geolocation: options.geolocation,
    locale: options.locale || 'en-US',
    timezoneId: options.timezoneId || 'America/New_York',
    // 仅在存在请求头时附加 extraHTTPHeaders
    ...(Object.keys(mergedHeaders).length > 0 && { extraHTTPHeaders: mergedHeaders })
  };

  return await browser.newContext({ ...defaultOptions, ...options });
}

/**
 * 在常见端口检测正在运行的开发服务器
 * @param {Array<number>} customPorts - 额外要检测的端口
 * @returns {Promise<Array>} 检测到的服务 URL 列表
 */
async function detectDevServers(customPorts = []) {
  const http = require('http');

  // 常见开发服务器端口
  const commonPorts = [3000, 3001, 3002, 5173, 8080, 8000, 4200, 5000, 9000, 1234];
  const allPorts = [...new Set([...commonPorts, ...customPorts])];

  const detectedServers = [];

  console.log('🔍 Checking for running dev servers...');

  for (const port of allPorts) {
    try {
      await new Promise((resolve, reject) => {
        const req = http.request({
          hostname: 'localhost',
          port: port,
          path: '/',
          method: 'HEAD',
          timeout: 500
        }, (res) => {
          if (res.statusCode < 500) {
            detectedServers.push(`http://localhost:${port}`);
            console.log(`  ✅ Found server on port ${port}`);
          }
          resolve();
        });

        req.on('error', () => resolve());
        req.on('timeout', () => {
          req.destroy();
          resolve();
        });

        req.end();
      });
    } catch (e) {
      // 端口不可用，继续检测
    }
  }

  if (detectedServers.length === 0) {
    console.log('  ❌ No dev servers detected');
  }

  return detectedServers;
}

/**
 * 获取可读页面文本（便于 AI 理解）
 * @param {Object} page - Playwright 页面对象
 * @returns {string} 页面文本内容
 */
async function getPageText(page) {
  const text = await page.innerText('body');
  const raw = String(text || '');
  if (raw.length <= 1200) return raw;
  return raw.slice(0, 1200) + `\n…[页面正文已截断，原长 ${raw.length} 字符]`;
}

/**
 * 获取页面结构，帮助 AI 理解可交互元素
 * 返回表单、按钮、链接、输入框等简化结构
 * @param {Object} page - Playwright 页面对象
 * @returns {Object} 页面结构信息（表单/按钮/链接/输入框）
 */
async function getPageStructure(page) {
  return await page.evaluate(() => {
    const getSelector = (el) => {
      if (el.id) return `#${el.id}`;
      if (el.name) return `[name="${el.name}"]`;
      if (el.type) return `${el.tagName.toLowerCase()}[type="${el.type}"]`;
      if (el.className) return `${el.tagName.toLowerCase()}.${el.className.split(' ')[0]}`;
      return el.tagName.toLowerCase();
    };

    const clip = (value, max) => String(value || '').replace(/\s+/g, ' ').trim().slice(0, max);
    const inputs = Array.from(document.querySelectorAll('input, textarea, select'))
      .filter(el => (el.type || '') !== 'hidden')
      .slice(0, 12)
      .map(el => ({
      type: el.type || el.tagName.toLowerCase(),
      name: el.name || null,
      id: el.id || null,
      placeholder: clip(el.placeholder, 40) || null,
      selector: getSelector(el),
      value: el.type === 'password' ? '***' : (clip(el.value, 40) || null)
    }));

    const buttonNodes = Array.from(document.querySelectorAll(
      'button, input[type="submit"], input[type="button"], [role="button"], .el-button'
    ));
    const iconNodes = Array.from(document.querySelectorAll(
      'i[title], i[aria-label], svg[aria-label], [class*="el-icon"][title], [class*="el-icon"][aria-label]'
    ));
    const seen = new Set();
    const buttons = [];
    for (const el of buttonNodes.concat(iconNodes)) {
      if (seen.has(el) || buttons.length >= 18) continue;
      seen.add(el);
      const title = clip(el.getAttribute('title') || el.getAttribute('aria-label'), 40);
      const text = clip(el.innerText || el.value, 40);
      const cls = clip(typeof el.className === 'string' ? el.className : '', 80);
      const icon = /delete|remove|edit|plus|add|close|删除|编辑|添加|新增/.test(`${cls} ${title}`)
        ? (title || cls)
        : '';
      if (!text && !title && !icon) continue;
      buttons.push({
        text: text || title || icon,
        title: title || null,
        type: el.type || el.tagName.toLowerCase(),
        selector: getSelector(el),
      });
    }

    const links = Array.from(document.querySelectorAll('a[href]')).slice(0, 8).map(el => ({
      text: clip(el.innerText, 40) || null,
      href: clip(el.href, 120),
      selector: getSelector(el)
    }));

    const headings = Array.from(document.querySelectorAll('h1, h2, h3')).slice(0, 6).map(el => ({
      level: el.tagName,
      text: clip(el.innerText, 80)
    }));

    return {
      title: document.title,
      url: window.location.href,
      headings,
      inputs,
      buttons,
      links: links.filter(l => l.text)
    };
  });
}

/**
 * 以可读格式生成页面描述（供 AI 使用）
 * @param {Object} page - Playwright 页面对象
 * @returns {string} 人类与 AI 都易读的页面描述
 */
async function describePageForAI(page) {
  const structure = await getPageStructure(page);
  let desc = `## Page: ${structure.title}\nURL: ${structure.url}\n\n`;

  if (structure.headings.length > 0) {
    desc += `### Headings\n`;
    structure.headings.forEach(h => { desc += `- ${h.level}: ${h.text}\n`; });
    desc += '\n';
  }

  if (structure.inputs.length > 0) {
    desc += `### Input Fields (${structure.inputs.length})\n`;
    structure.inputs.forEach(i => {
      desc += `- ${i.type}: selector="${i.selector}"`;
      if (i.placeholder) desc += ` placeholder="${i.placeholder}"`;
      if (i.name) desc += ` name="${i.name}"`;
      desc += '\n';
    });
    desc += '\n';
  }

  if (structure.buttons.length > 0) {
    desc += `### Buttons (${structure.buttons.length})\n`;
    structure.buttons.forEach(b => {
      desc += `- "${b.text || 'no text'}": selector="${b.selector}"`;
      if (b.title && b.title !== b.text) desc += ` title="${b.title}"`;
      desc += '\n';
    });
    desc += '\n';
  }

  if (structure.links.length > 0) {
    desc += `### Links (showing ${structure.links.length})\n`;
    structure.links.forEach(l => {
      desc += `- "${l.text}": ${l.href}\n`;
    });
  }

  if (desc.length > 2800) {
    desc = desc.slice(0, 2800) + `\n…[页面描述已截断，原长 ${desc.length} 字符]`;
  }
  return desc;
}

/**
 * Element Plus 下拉：点可见的 select 外壳，再点可见选项，并核对回显。
 * 不要计算坐标，也不要点隐藏的原生 input。
 */
async function selectOption(page, label, optionText) {
  const name = String(label || '').trim();
  const option = String(optionText || '').trim();
  const item = page.locator('.el-form-item').filter({ hasText: name }).first();
  const wrapper = item.locator('.el-select__wrapper, .el-select').first();
  await wrapper.click({ timeout: 8000 });
  const choice = page.locator('.el-select-dropdown:visible .el-select-dropdown__item')
    .filter({ hasText: option })
    .first();
  await choice.click({ timeout: 8000 });
  const shown = String(await wrapper.innerText()).replace(/\s+/g, ' ').trim();
  if (!shown.includes(option)) {
    throw new Error(`selectOption 回显不含「${option}」，当前为「${shown.slice(0, 80)}」`);
  }
  return { label: name, option, shown: shown.slice(0, 120) };
}

/**
 * 探测当前页是否真有可见验证码控件/图；禁止凭文案臆测。
 */
async function detectVisibleCaptchaFields(page) {
  try {
    return await page.evaluate(() => {
      const re = /验证码|captcha|vcode|verify.?code|check.?code|图形码|校验码/i;
      const visible = (el) => {
        if (!el) return false;
        const rect = el.getBoundingClientRect();
        if (rect.width < 2 || rect.height < 2) return false;
        const style = window.getComputedStyle(el);
        if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0) {
          return false;
        }
        return true;
      };
      const fields = [];
      for (const el of document.querySelectorAll('input,textarea,[contenteditable="true"]')) {
        if (!visible(el)) continue;
        const meta = [
          el.name,
          el.id,
          el.placeholder,
          el.getAttribute('aria-label'),
          el.className,
          el.getAttribute('data-testid'),
          el.closest('label') && el.closest('label').innerText,
          el.closest('.el-form-item') && (el.closest('.el-form-item').innerText || '').slice(0, 48),
        ].filter(Boolean).join(' ');
        if (re.test(meta)) {
          fields.push({
            name: el.name || '',
            id: el.id || '',
            placeholder: String(el.placeholder || '').slice(0, 40),
            type: el.type || 'text',
          });
        }
      }
      let captchaImages = 0;
      for (const img of document.querySelectorAll('img,canvas')) {
        if (!visible(img)) continue;
        const meta = [img.alt, img.id, img.className, img.getAttribute('src')].filter(Boolean).join(' ');
        if (re.test(meta)) captchaImages += 1;
      }
      return {
        captcha_required: fields.length > 0 || captchaImages > 0,
        captcha_fields: fields.slice(0, 4),
        captcha_images: captchaImages,
      };
    });
  } catch (_) {
    return { captcha_required: false, captcha_fields: [], captcha_images: 0 };
  }
}

/**
 * 商品中心 UC SSO 跳板按钮文案（常见「前往 [ 用户中心 ] 授权登录」）。
 * 不可用连续子串「前往授权」匹配——中间夹了「用户中心」。
 */
function isUcAuthorizeButtonText(text) {
  const t = String(text || '').replace(/\s+/g, ' ').trim();
  if (!t) return false;
  return /前往.{0,24}授权|用户中心.{0,12}授权|授权登录/.test(t);
}

async function _clickUcAuthorizeIfPresent(page) {
  const hit = await page.evaluate(() => {
    const nodes = Array.from(
      document.querySelectorAll('button, a, [role="button"], .el-button')
    );
    const match = nodes.find((el) => {
      const raw = `${el.innerText || ''} ${el.getAttribute('aria-label') || ''} ${el.title || ''}`;
      const t = raw.replace(/\s+/g, ' ').trim();
      return /前往.{0,24}授权|用户中心.{0,12}授权|授权登录/.test(t);
    });
    if (!match) return { clicked: false };
    match.click();
    return { clicked: true, text: String(match.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40) };
  }).catch(() => ({ clicked: false }));
  if (hit && hit.clicked) {
    await page.waitForLoadState('domcontentloaded', { timeout: 12000 }).catch(() => {});
    await page.waitForTimeout(1200).catch(() => {});
  }
  return hit || { clicked: false };
}

async function _clickAgreeAuthorizeIfPresent(page) {
  const agree = page.locator(
    'button:has-text("同意授权"), button:has-text("同意"), a:has-text("同意授权")'
  ).first();
  if (!(await agree.isVisible().catch(() => false))) return false;
  await agree.click({ timeout: 8000 }).catch(() => {});
  await page.waitForLoadState('domcontentloaded', { timeout: 12000 }).catch(() => {});
  await page.waitForTimeout(800).catch(() => {});
  return true;
}

/**
 * 后台菜单：Element 侧栏，以及站点后台 FastAdmin 的 dt/dd、sidebar 链接。
 * DOM 可见性不可靠时用 evaluate 直点，避免「找到但 not visible」。
 * 同文案取最短节点，避免点到包含子菜单全文的父级。
 */
async function clickAdminMenuItem(page, label) {
  const text = String(label || '').trim();
  if (!text) throw new Error('clickAdminMenuItem: empty label');
  const info = await page.evaluate((t) => {
    const els = Array.from(
      document.querySelectorAll(
        '.el-menu-item, .el-submenu__title, [role="menuitem"], '
        + '.sidebar-menu a, .sidebar a, ul.treeview-menu a, dt a, dd a, a'
      )
    );
    const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const hits = [];
    for (const el of els) {
      const tx = norm(el.innerText || el.textContent || '');
      if (!tx) continue;
      if (tx === t || tx.includes(t)) hits.push({ el, tx, exact: tx === t });
    }
    hits.sort((a, b) => {
      if (a.exact !== b.exact) return a.exact ? -1 : 1;
      return a.tx.length - b.tx.length;
    });
    const hit = hits[0];
    if (!hit) return { found: false };
    const clickable = (hit.el.closest && hit.el.closest('a')) || hit.el;
    clickable.click();
    return { found: true, text: hit.tx.slice(0, 40) };
  }, text);
  if (!info || !info.found) {
    throw new Error(`menu item not found: ${text}`);
  }
  await page.waitForTimeout(600).catch(() => {});
  return { text, clicked: true, matched: info.text || text };
}

async function readAdminDocument(page) {
  const url = String(page.url() || '');
  const doc = await page.evaluate(() => ({
    title: String(document.title || ''),
    htmlLen: document.documentElement ? document.documentElement.outerHTML.length : 0,
    text: String((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').trim(),
  })).catch(() => ({ title: '', htmlLen: 0, text: '' }));
  return {
    url,
    title: String((doc && doc.title) || '').trim(),
    htmlLen: Number((doc && doc.htmlLen) || 0),
    text: String((doc && doc.text) || '').trim(),
  };
}

function adminDocumentBlank(doc) {
  const text = String((doc && doc.text) || '').trim();
  const htmlLen = Number((doc && doc.htmlLen) || 0);
  return !text && htmlLen <= 39;
}

function adminStillOnLoginOrJump(url, text) {
  const href = String(url || '');
  const body = String(text || '');
  return /\/login/i.test(href)
    || /oauth\/authorize/i.test(href)
    || isUcAuthorizeButtonText(body)
    || /前往.*用户中心|授权登录/.test(body);
}

/**
 * 商品中心后台 UC SSO 登录。跳板页无本地 #username，须先点「前往…授权登录」。
 */
async function loginAdminViaUC(page, adminUrl, username, password) {
  if (adminUrl) {
    await page.goto(String(adminUrl), { waitUntil: 'domcontentloaded', timeout: 20000 });
  }
  // SPA 会在 domcontentloaded 之后才落到 #/login 或写出正文；先等路由和正文再判断是否已登录
  await page.waitForFunction(
    () => /\/login/i.test(location.href || '')
      || String((document.body && document.body.innerText) || '').trim().length > 0
      || (
        document.documentElement
        && document.documentElement.outerHTML.length > 39
        && String(document.title || '').trim().length > 0
      ),
    null,
    { timeout: 8000 }
  ).catch(() => {});
  // 已在业务 hash（如 #/ 或 #/goods-list）且无用户名框：视为已登录，勿 8s 空等
  let docNow = await readAdminDocument(page);
  const urlNow = docNow.url;
  let userBox = page.locator('#username, input[name="username"], input[name="account"]').first();
  let hasUserBox = (await userBox.count().catch(() => 0)) > 0
    && (await userBox.isVisible().catch(() => false));
  if (
    !hasUserBox
    && /#\//.test(urlNow)
    && !adminStillOnLoginOrJump(urlNow, docNow.text)
    && !adminDocumentBlank(docNow)
  ) {
    return {
      url: urlNow,
      authenticated: true,
      still_on_login: false,
      http_status: null,
      login_body: '',
      captcha_required: false,
      captcha_fields: [],
      captcha_images: 0,
      already_authenticated: true,
    };
  }

  const bodyProbe = await page.locator('body').innerText().catch(() => '');
  const looksLikeUcJump = !hasUserBox && (
    isUcAuthorizeButtonText(bodyProbe)
    || /前往.*用户中心|授权登录/.test(String(bodyProbe || ''))
  );
  let ssoClicked = { clicked: false };
  if (looksLikeUcJump || !hasUserBox) {
    ssoClicked = await _clickUcAuthorizeIfPresent(page);
    await page.waitForURL(/uc\.|oauth|\/login/i, { timeout: 15000 }).catch(() => {});
  }

  const accountTab = page.getByText('账号登录', { exact: false }).first();
  if (await accountTab.count().catch(() => 0)) {
    await accountTab.click({ timeout: 5000 }).catch(() => {});
    await page.waitForTimeout(500).catch(() => {});
  }

  userBox = page.locator('#username, input[name="username"], input[name="account"]').first();
  hasUserBox = (await userBox.count().catch(() => 0)) > 0
    && (await userBox.isVisible({ timeout: 5000 }).catch(() => false));
  if (!hasUserBox) {
    return {
      url: page.url(),
      authenticated: false,
      still_on_login: true,
      http_status: null,
      login_body: '',
      captcha_required: false,
      captcha_fields: [],
      captcha_images: 0,
      uc_sso_clicked: Boolean(ssoClicked.clicked),
      error: 'uc_sso_no_username',
      message:
        'UC SSO 跳板未出现 #username（勿空等 8s）。'
        + '请确认已点「前往…授权登录」并切到「账号登录」。',
    };
  }

  const beforeCaptcha = await detectVisibleCaptchaFields(page);
  await userBox.fill(String(username || ''), { timeout: 8000 });
  await page.locator('#password, input[name="password"], input[type="password"]').first()
    .fill(String(password || ''), { timeout: 8000 });
  const loginResponse = page.waitForResponse((res) => {
    const method = res.request().method();
    return /POST|PUT/.test(method) && /login|auth|token|oauth/i.test(res.url());
  }, { timeout: 12000 }).catch(() => null);
  // 优先账号登录面板内 submit，避免点到「获取验证码」或钉钉入口
  const submitBtn = page.locator(
    'button.login-button[type="submit"], form button[type="submit"], '
    + 'button[type="submit"]:has-text("登录")'
  ).first();
  if (await submitBtn.count().catch(() => 0)) {
    await submitBtn.click({ timeout: 8000 });
  } else {
    await page.locator('button[type="submit"], button:has-text("登录")').first()
      .click({ timeout: 8000 });
  }
  const response = await loginResponse;
  let body = '';
  let httpStatus = null;
  if (response) {
    httpStatus = response.status();
    try {
      body = JSON.stringify(await response.json()).slice(0, 400);
    } catch (_) {
      try { body = String(await response.text() || '').slice(0, 400); } catch (err) { body = ''; }
    }
  }
  const afterCaptcha = await detectVisibleCaptchaFields(page);
  const challengeInBody = /请输入验证码|请填写验证码|验证码错误|captcha错误|captcha\s*required|invalid\s*captcha/i.test(body);
  const captchaRequired = Boolean(
    beforeCaptcha.captcha_required
    || afterCaptcha.captcha_required
    || challengeInBody
  );
  // 已确认页面要验证码：不要强跳业务页，交给编排暂停等人填码
  if (captchaRequired) {
    return {
      url: page.url(),
      authenticated: false,
      still_on_login: true,
      http_status: httpStatus,
      login_body: body,
      captcha_required: true,
      captcha_fields: (afterCaptcha.captcha_fields || beforeCaptcha.captcha_fields || []).slice(0, 4),
      captcha_images: afterCaptcha.captcha_images || beforeCaptcha.captcha_images || 0,
      uc_sso_clicked: Boolean(ssoClicked.clicked),
    };
  }

  // OAuth 同意授权页：自动点「同意授权」，回到测试后台
  for (let i = 0; i < 10; i += 1) {
    const u = String(page.url() || '');
    if (/#\/(dashboard|goods-list|goods)/i.test(u) && !/\/login|oauth\/authorize/i.test(u)) {
      break;
    }
    const agreed = await _clickAgreeAuthorizeIfPresent(page);
    if (!agreed && !/oauth\/authorize|\/login/i.test(u)) break;
    await page.waitForTimeout(1000).catch(() => {});
  }

  const target = new URL(String(adminUrl || page.url()));
  target.hash = '#/goods-list';
  await page.goto(target.toString(), { waitUntil: 'domcontentloaded', timeout: 20000 }).catch(() => {});
  await page.waitForFunction(
    () => /\/(goods-list|dashboard)/i.test(location.hash || ''),
    null,
    { timeout: 15000 }
  ).catch(() => {});
  const url = page.url();
  const bodyText = await page.locator('body').innerText().catch(() => '');
  const finalDoc = await readAdminDocument(page);
  const stillOnLogin = adminStillOnLoginOrJump(url, bodyText)
    || adminDocumentBlank(finalDoc);
  const finalCaptcha = stillOnLogin ? await detectVisibleCaptchaFields(page) : afterCaptcha;
  return {
    url,
    authenticated: !stillOnLogin,
    still_on_login: stillOnLogin,
    http_status: httpStatus,
    login_body: body,
    // 明确 false：登录失败也不得被旁白「验证码」误暂停
    captcha_required: Boolean(finalCaptcha.captcha_required),
    captcha_fields: finalCaptcha.captcha_fields || [],
    captcha_images: finalCaptcha.captcha_images || 0,
    login_failed_without_captcha: Boolean(stillOnLogin && !finalCaptcha.captcha_required),
    uc_sso_clicked: Boolean(ssoClicked.clicked),
  };
}

async function clickButton(page, text) {
  const label = String(text || '').trim();
  const byText = page.locator(
    'button:visible, [role="button"]:visible, .el-button:visible'
  ).filter({ hasText: label }).first();
  const target = (await byText.count().catch(() => 0))
    ? byText
    : page.locator(`[title="${label}"]:visible, [aria-label="${label}"]:visible`).first();
  await target.click({ timeout: 8000 });
  return { text: label, clicked: true };
}

/**
 * Playwright 无 Puppeteer 的 request.redirectChain()。
 * 用 redirectedFrom() 回溯链，避免模型脚本报 redirectChain is not a function。
 */
function installRedirectChainCompat() {
  try {
    // eslint-disable-next-line global-require
    const { Request } = require('playwright-core/lib/client/network');
    if (Request && Request.prototype && typeof Request.prototype.redirectChain !== 'function') {
      Request.prototype.redirectChain = function redirectChain() {
        const chain = [];
        let req = this;
        // redirectedFrom 指向更早的请求；反向收集后再翻转
        const seen = new Set();
        while (req && typeof req.redirectedFrom === 'function') {
          const prev = req.redirectedFrom();
          if (!prev || seen.has(prev)) break;
          seen.add(prev);
          chain.push(prev);
          req = prev;
        }
        return chain.reverse();
      };
    }
  } catch (e) {
    // 回退：挂到全局，供脚本显式调用 helpers.redirectChain(request)
  }
}

function redirectChain(request) {
  if (!request) return [];
  if (typeof request.redirectChain === 'function') {
    try {
      return request.redirectChain();
    } catch (e) {
      // fall through
    }
  }
  const chain = [];
  let req = request;
  const seen = new Set();
  while (req && typeof req.redirectedFrom === 'function') {
    const prev = req.redirectedFrom();
    if (!prev || seen.has(prev)) break;
    seen.add(prev);
    chain.push(prev);
    req = prev;
  }
  return chain.reverse();
}

// 模块加载时尝试安装兼容（失败则脚本用 helpers.redirectChain）
installRedirectChainCompat();

module.exports = {
  launchBrowser,
  createPage,
  waitForPageReady,
  safeClick,
  safeType,
  extractTexts,
  takeScreenshot,
  screenshot,
  authenticate,
  scrollPage,
  extractTableData,
  countTableDataRows,
  handleCookieBanner,
  retryWithBackoff,
  createContext,
  detectDevServers,
  getExtraHeadersFromEnv,
  getPageText,
  getPageStructure,
  describePageForAI,
  selectOption,
  clickButton,
  clickAdminMenuItem,
  detectVisibleCaptchaFields,
  isUcAuthorizeButtonText,
  loginAdminViaUC,
  installRedirectChainCompat,
  redirectChain,
  TEST_IMAGE_PATH,
  getTestImagePath,
};
