'use strict';

// Observe the actual browser operation. Do not depend on console.log wording or
// change requests to make a failing application appear to pass.
function valuesFromBody(value, found = [], depth = 0) {
  if (!value || depth > 9 || found.length >= 60) return found;
  if (Array.isArray(value)) {
    for (const item of value.slice(0, 30)) valuesFromBody(item, found, depth + 1);
  } else if (typeof value === 'object') {
    for (const [key, item] of Object.entries(value)) {
      if (/^(text|value|conf_value|name|color)$/i.test(key) && typeof item === 'string' && item.length <= 160) {
        found.push(item);
      } else if (item && typeof item === 'object') valuesFromBody(item, found, depth + 1);
    }
  }
  return [...new Set(found)];
}

function isCartUrl(url) {
  return /\/carts?(?:\/|$|\?)/i.test(url);
}

function isProductLookupUrl(url) {
  return /\/api\/v\d+\/products(?:\/|$|\?)|\/search(?:\/|$|\?)/i.test(String(url || ''));
}

function isCartMutationUrl(url) {
  return /\/(?:cart|carts|basket)\/(?:add|create|update|items)|\/checkout(?:\/|$|\?)|add[-_]?to[-_]?cart/i.test(String(url || ''));
}

function isWriteMethod(method) {
  return /^(POST|PUT|PATCH|DELETE)$/.test(method || '');
}

function summarizeResponse(url, method, status, body, requestBody) {
  const data = body && typeof body.data === 'object' && body.data || {};
  const error = body?.error;
  const bodyCode = body?.code ?? body?.errcode ?? body?.errno ?? body?.status;
  const okCode = [0, 200, '0', '200', 'ok', 'OK', 'success', 'SUCCESS'].includes(bodyCode);
  const errorSet = !!error && error !== 0 && error !== '0' && !(typeof error === 'object' && !Object.keys(error).length);
  const productLookup = isProductLookupUrl(url);
  const rejected = !productLookup && (status >= 400 || (!okCode && (body?.success === false || (errorSet && body?.success !== true))));
  const identifiers = {};
  const visit = (node, depth = 0) => {
    if (!node || typeof node !== 'object' || depth > 6) return;
    for (const [key, value] of Object.entries(node)) {
      if (/^(cart_id|cart_item_id|product_id|order_sn|order_id)$/i.test(key) && value != null) identifiers[key] = value;
      else if (value && typeof value === 'object') visit(value, depth + 1);
    }
  };
  visit(data);
  let path = url;
  try { path = new URL(url).origin + new URL(url).pathname; } catch (_) {}
  return {
    url: path, method, http_status: status,
    action: productLookup ? 'product_lookup' : (isCartMutationUrl(url) ? 'cart' : (isWriteMethod(method) ? 'write' : 'request')),
    write: isWriteMethod(method) && !productLookup,
    success: rejected ? false : (body?.success === true ? true : null),
    retryable: rejected ? (status === 429 || status >= 500) : false,
    error_code: String(error?.status || error?.code || (rejected ? (bodyCode ?? status) : '')),
    message: String(error?.message || body?.message || body?.msg || (typeof error === 'string' ? error : '') || '').slice(0, 600),
    request_values: valuesFromBody(requestBody), identifiers,
    request_product_id: requestBody?.product_id ?? requestBody?.id ?? null,
    request_quantity: requestBody?.num ?? requestBody?.quantity ?? null,
    ...(isCartUrl(url) && method === 'GET' && Array.isArray(data.cart) ? {
      cart_count: data.cart.length, select_quantity: data.settlement?.select_quantity,
      items_amount: data.settlement?.items,
      cart_items: data.cart.map(item => ({ values: valuesFromBody(item),
        quantity: item.num ?? item.quantity ?? item.qty,
        product_id: item.product_id, cart_id: item.cart_id, cart_item_id: item.cart_item_id })),
    } : {}),
  };
}

async function startObservation(context, page) {
  const responses = [], pending = [];
  const screenshots = [];
  const trackedPage = page;
  const installValidationObserver = () => {
    window.__skillValidationObserver?.disconnect();
    window.__skillValidationErrors = [];
    window.__skillUiMessages = window.__skillUiMessages || [];
    window.__skillFormErrors = window.__skillFormErrors || [];
    const pushText = (bucket, text) => {
      const message = String(text || '').replace(/\s+/g, ' ').trim().slice(0, 160);
      if (!message || window[bucket].includes(message)) return;
      window[bucket].push(message);
    };
    const scan = () => {
      window.__skillUiMessages = window.__skillUiMessages || [];
      window.__skillFormErrors = window.__skillFormErrors || [];
      for (const el of document.querySelectorAll('.el-message, .el-message__content, .el-notification__content')) {
        pushText('__skillUiMessages', el.innerText);
      }
      for (const el of document.querySelectorAll('.el-form-item__error')) {
        pushText('__skillFormErrors', el.innerText);
      }
      for (const el of document.querySelectorAll('.text-error,[aria-invalid="true"]')) {
        if (!el.offsetParent) continue;
        const field = el.matches('input,textarea') ? el : (el.closest('.attribute-item,.el-form-item,[data-field]') || el.parentElement)?.querySelector('input,textarea');
        const message = (el.innerText || el.validationMessage || '').trim();
        if (field && field.value === '' && message && !window.__skillValidationErrors.includes(message)) window.__skillValidationErrors.push(message);
      }
    };
    window.__skillValidationObserver = new MutationObserver(scan);
    window.__skillValidationObserver.observe(document, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['class', 'aria-invalid'] });
    scan();
  };
  if (page) {
    await page.addInitScript(installValidationObserver);
    await page.evaluate(installValidationObserver).catch(() => {});
  }
  const originalScreenshot = page?.screenshot;
  if (originalScreenshot) {
    page.screenshot = async function(options) {
      const output = await originalScreenshot.call(this, options);
      if (options?.path) screenshots.push(String(options.path));
      return output;
    };
  }
  let writesStarted = 0;
  let cartWritesStarted = 0;
  const onRequest = request => {
    const type = request.resourceType();
    if (type === 'document') return;
    if (!isWriteMethod(request.method())) return;
    if (isProductLookupUrl(request.url())) return;
    if (isCartMutationUrl(request.url())) {
      cartWritesStarted++;
      writesStarted++;
      return;
    }
    if (!/^(xhr|fetch)$/.test(type)) return;
    writesStarted++;
  };
  const onResponse = response => {
    const request = response.request();
    const method = request.method(), url = response.url();
    const type = request.resourceType();
    if (type === 'document') {
      responses.push({ url, method, http_status: response.status(), action: 'navigation' });
      return;
    }
    const previewGet = method === 'GET' && /goods|preview|attribute|custom|std/i.test(url);
    if (!isCartUrl(url) && !(isWriteMethod(method) && /^(xhr|fetch)$/.test(type)) && !previewGet) return;
    pending.push((async () => {
      let body, requestBody, rawText = '';
      try { body = await response.json(); } catch (_) {
        try { rawText = await response.text(); } catch (err) { rawText = ''; }
      }
      if (!body && !rawText) return;
      try { requestBody = request.postDataJSON(); } catch (_) {}
      const summary = body
        ? summarizeResponse(url, method, response.status(), body, requestBody)
        : { url, method, http_status: response.status(), write: isWriteMethod(method), action: isWriteMethod(method) ? 'write' : 'request', success: response.status() < 400 ? null : false };
      const excerptSource = body ? JSON.stringify(body) : rawText;
      summary.body_excerpt = String(excerptSource || '').slice(0, 240);
      if (previewGet && !summary.write) summary.action = 'preview';
      // Capture each row before the caller can move to the next parameter row.
      // The end-of-script DOM belongs only to the last row of a batch.
      try {
        summary.previews = await request.frame().evaluate(() => [...document.querySelectorAll('.text-preview,[data-testid="preview"]')].map(el => (el.innerText || '').trim().slice(0, 200)));
      } catch (_) {}
      responses.push(summary);
    })().catch(() => {}));
  };
  context.on('request', onRequest);
  context.on('response', onResponse);
  return async page => {
    if (originalScreenshot && trackedPage) trackedPage.screenshot = originalScreenshot;
    context.off('request', onRequest);
    context.off('response', onResponse);
    await Promise.allSettled(pending);
    const kept = responses.slice(-8).map(item => {
      if (!item || typeof item !== 'object') return item;
      const copy = { ...item };
      if (typeof copy.message === 'string' && copy.message.length > 180) {
        copy.message = copy.message.slice(0, 180);
      }
      if (Array.isArray(copy.request_values)) copy.request_values = copy.request_values.slice(0, 6);
      if (Array.isArray(copy.previews)) copy.previews = copy.previews.slice(0, 4);
      if (Array.isArray(copy.cart_items)) copy.cart_items = copy.cart_items.slice(0, 4);
      return copy;
    });
    const observation = {
      responses: kept,
      responses_omitted: Math.max(0, responses.length - kept.length),
      screenshots: screenshots.slice(0, 4),
      page_url: page?.url?.() || '',
      writes_started: writesStarted, cart_writes_started: cartWritesStarted,
    };
    try {
      Object.assign(observation, await page.evaluate(() => ({
        title: document.title, ready: document.readyState,
        cart_empty: /\/(?:cart|cart\/index)\/?$/.test(location.pathname) && /(?:your\s+)?cart\s+is\s+empty|购物车(?:是)?空的|购物车为空/i.test(document.body.innerText),
        input_values: [...document.querySelectorAll('input,textarea')]
          .filter(el => el.offsetParent && !/password|email|hidden/.test(el.type || '') && !/token|secret|card|captcha/i.test(el.name || ''))
          .map(el => String(el.value || '').slice(0, 80)).slice(0, 8),
        // 可见验证码控件单独上报，供编排门禁；不得只靠旁白「验证码」臆测
        captcha_fields: [...document.querySelectorAll('input,textarea')].filter(el => {
          const rect = el.getBoundingClientRect();
          if (rect.width < 2 || rect.height < 2) return false;
          const meta = [el.name, el.id, el.placeholder, el.getAttribute('aria-label'), el.className].join(' ');
          return /验证码|captcha|vcode|verify.?code|图形码/i.test(meta);
        }).map(el => ({
          name: el.name || '',
          id: el.id || '',
          placeholder: String(el.placeholder || '').slice(0, 40),
          type: el.type || 'text',
        })).slice(0, 4),
        captcha_required: [...document.querySelectorAll('input,textarea,img,canvas')].some(el => {
          const rect = el.getBoundingClientRect();
          if (rect.width < 2 || rect.height < 2) return false;
          const meta = [el.name, el.id, el.placeholder, el.alt, el.className, el.getAttribute && el.getAttribute('src')].filter(Boolean).join(' ');
          return /验证码|captcha|vcode|verify.?code|图形码/i.test(meta);
        }),
        validation_errors: [...document.querySelectorAll('.text-error,[role="alert"],[aria-invalid="true"],.el-form-item__error')]
          .filter(el => el.offsetParent).map(el => (el.innerText || el.validationMessage || '').trim())
          .filter(Boolean).slice(0, 8),
        ui_messages: (window.__skillUiMessages || []).slice(0, 6),
        form_errors: (window.__skillFormErrors || []).slice(0, 6),
        empty_validation_blocked: [...document.querySelectorAll('.text-error,[aria-invalid="true"]')].some(el => {
          if (!el.offsetParent) return false;
          const field = el.matches('input,textarea') ? el : (el.closest('.attribute-item,.el-form-item,[data-field]') || el.parentElement)?.querySelector('input,textarea');
          return field && field.value === '' && (el.innerText.trim() || el.getAttribute('aria-invalid') === 'true');
        }),
        previews: [...document.querySelectorAll('.text-preview,[data-testid="preview"]')]
          .map(el => (el.innerText || '').trim().slice(0, 200)).slice(0, 8),
        empty_validation_errors: window.__skillValidationErrors || [],
      })));
    } catch (_) {}
    return observation;
  };
}

module.exports = { startObservation, summarizeResponse, valuesFromBody, isCartUrl, isCartMutationUrl, isProductLookupUrl, isWriteMethod };
