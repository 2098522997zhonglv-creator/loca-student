'use strict';

// Reusable form executor. Bindings come from the current DOM, never a product
// URL/ID or a selector guessed by the model. Unknown widgets return a snapshot
// for repair; already observed writes are not retried here.
const path = require('path');
const { valuesFromBody, isCartUrl } = require('./browser_observation');

async function discover(page) {
  return page.evaluate(() => {
    const visible = el => !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const norm = text => (text || '').replace(/\s+/g, ' ').trim();
    const mark = (name, el) => {
      if (!el) return null;
      document.querySelectorAll(`[data-loca-plan="${name}"]`).forEach(x => x.removeAttribute('data-loca-plan'));
      el.setAttribute('data-loca-plan', name);
      return `[data-loca-plan="${name}"]`;
    };
    const groupFor = el => el.closest('.attribute-item,.el-form-item,fieldset,[data-field],[role="group"]');
    const inputs = [...document.querySelectorAll('input,textarea')].filter(el => visible(el) && !el.disabled && !el.readOnly);
    const textFields = inputs.filter(el => /^(text|textarea)$/.test(el.type || el.tagName.toLowerCase()) && !/search|quantity|qty/i.test([el.name, el.className, el.placeholder].join(' ')));
    const labelled = textFields.filter(el => /(?:\btext\b|文本|文字)/i.test(norm(groupFor(el)?.innerText || el.labels?.[0]?.innerText)));
    const text = labelled.length === 1 ? labelled[0] : textFields.length === 1 ? textFields[0] : null;
    const quantity = [...document.querySelectorAll('input')].filter(el=>visible(el)&&!el.disabled).find(el => /qty|quantity/i.test([el.name, el.className, el.id].join(' ')) || el.type === 'number');
    const submits = [...document.querySelectorAll('button,a,div,span,[role="button"]')].filter(el => visible(el) && /^(?:add\s+to\s+(?:cart|bag)|加入购物车|加入購物車)$/i.test(norm(el.innerText)));
    const submit = submits.find(el => el.matches('button,[role="button"]') || /add[-_]?cart/i.test(el.className || '')) || submits[0];
    const cart = [...document.querySelectorAll('a[href]')].find(el => {
      try { const url = new URL(el.href); return visible(el) && url.origin === location.origin && /\/(?:cart|basket)(?:\/index)?\/?$/.test(url.pathname); } catch (_) { return false; }
    });
    const cartControls=[...document.querySelectorAll('button,[role="button"],a,div')].filter(el=>visible(el) &&
      (/^(?:shopping\s*)?cart$/i.test(el.getAttribute('aria-label') || el.title || '') || /(?:^|\s)cart[-_](?:btn|button)(?:\s|$)/i.test(el.className || '')));
    const cartControl=cartControls.length===1 ? cartControls[0] : null;
    const groups = [...document.querySelectorAll('.attribute-item,fieldset,[data-field]')].filter(visible).map((el,i) => ({
      selector:mark('group-'+i,el),
      label: norm(el.innerText).slice(0, 250),
      displayed_value:norm(el.innerText).split('*').slice(1).join('*').trim(),
      hasText: !!el.querySelector('input:not([type="hidden"]),textarea'),
      options: [...new Set([...el.querySelectorAll('option,[role="option"],[role="radio"],[class*="select-item"]')].filter(visible).map(x => norm(x.innerText)).filter(Boolean))].slice(0, 40),
    })).slice(0, 15);
    return { text: mark('text', text), quantity: mark('quantity', quantity), submit: mark('submit', submit),
      cart_url: cart?.href || '', cart_control:mark('cart',cartControl), quantity_readonly:!!quantity?.readOnly, groups, text_candidates: textFields.map(el => ({name:el.name, placeholder:el.placeholder, label:norm(groupFor(el)?.innerText).slice(0,120)})) };
  });
}

async function selectExact(page, value, scope = null) {
  const binding = await page.evaluate(({value,scope}) => {
    const root = scope ? document.querySelector(scope) : document;
    if(!root) return {error:"选项组已变化，需要重新绑定"};
    const norm = t => (t || '').replace(/\s+/g, ' ').trim();
    const visible = el => !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const native = [...root.querySelectorAll('select')].filter(visible).find(el => [...el.options].some(o => norm(o.label) === value));
    let target = native, selected = native ? [...native.selectedOptions].some(o=>norm(o.label)===value) : false;
    if (!target) {
      const candidates = [...root.querySelectorAll('button,label,div,span,li,[role="option"],[role="radio"]')]
        .filter(el => visible(el) && norm(el.innerText) === value);
      const resolve = el => {
        let target = el;
        for (let p=el; p && p!==document.body && norm(p.innerText)===value; p=p.parentElement) {
          if (p.matches('button,label,[role="option"],[role="radio"]')) return p;
          if (/select-item|option|tile/i.test(p.className || '')) target=p;
        }
        return target;
      };
      const targets = [...new Set(candidates.map(resolve))];
      if (targets.length !== 1) return {error:`选项 ${value} 需要明确绑定，匹配 ${targets.length} 个节点`};
      // Click the actual label/content, not merely its containing tile.
      // Vue/custom controls often attach the handler to an inner element;
      // clicking its ancestor never dispatches that child's handler.
      const isSelected = el => el.getAttribute('aria-selected')==='true' || el.getAttribute('aria-checked')==='true' || el.checked===true ||
        [...el.classList].some(c=>/(?:^|[-_])(?:active|selected|checked)$/.test(c) && !/inactive|unselected|unchecked|not[-_]/.test(c));
      selected=[targets[0],...targets[0].querySelectorAll('*')].some(isSelected);
      target = candidates.find(el => resolve(el)===targets[0] && ![...el.children].some(child=>visible(child)&&norm(child.innerText)===value)) || targets[0];
    }
    document.querySelectorAll('[data-loca-plan="choice"]').forEach(x => x.removeAttribute('data-loca-plan'));
    target.setAttribute('data-loca-plan','choice');
    return {selector:'[data-loca-plan="choice"]', native:target.tagName==='SELECT',selected};
  }, {value,scope});
  if (binding.error) throw new Error(binding.error);
  if (binding.selected) return;
  if (binding.native) await page.selectOption(binding.selector, {label:value});
  else await page.locator(binding.selector).click();
}

async function screenshot(page, plan, name) {
  if (plan.screenshots) await page.screenshot({path:path.join(process.env.SCREENSHOT_DIR, name + '.png'),fullPage:false});
}

async function waitEnabled(page, selector) {
  await page.waitForFunction(selector=>{
    const el=document.querySelector(selector);
    return el && el.getClientRects().length && !el.disabled && el.getAttribute('aria-disabled')!=='true' && el.getAttribute('aria-busy')!=='true' &&
      ![...el.classList].some(c=>/(?:^|[-_])disabled$/.test(c));
  },selector,{timeout:15000});
}

async function requiredCheck(page, bindings) {
  const context = page.context();
  let requests = 0;
  const count = req => { if(isCartUrl(req.url()) && /POST|PUT|PATCH/.test(req.method())) requests++; };
  context.on('request', count);
  let resolveResponse;
  const response = new Promise(resolve => { resolveResponse = resolve; });
  const onResponse = res => { if(isCartUrl(res.url()) && /POST|PUT|PATCH/.test(res.request().method())) resolveResponse({passed:false, errors:[`空文本触发加购 HTTP ${res.status()}`]}); };
  context.on('response', onResponse);
  try {
    await page.locator(bindings.text).fill('');
    Object.assign(bindings,await discover(page));
    await waitEnabled(page,bindings.submit);
    await page.locator(bindings.submit).click();
    const validation = page.waitForFunction(() => [...document.querySelectorAll('.text-error,[role="alert"],[aria-invalid="true"]')]
      .filter(el => el.getClientRects().length).map(el => (el.innerText || el.validationMessage || '').trim()).filter(Boolean).length > 0,
      null, {timeout:8000}).then(async handle => {
        await handle.dispose();
        return {passed:requests===0, errors:await page.locator('.text-error,[role="alert"],[aria-invalid="true"]').allTextContents()};
      }).catch(() => ({passed:false, errors:['未观察到空文本必填拦截']}));
    return await Promise.race([validation, response]);
  } finally { context.off('request', count); context.off('response', onResponse); }
}

async function goodsRowAction(page, plan) {
  const tab = String(plan.tab || '');
  const keyword = String(plan.keyword || plan.id || '');
  const button = String(plan.button || plan.row_action || '预览');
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
  return {
    url: typeof active.url === 'function' ? active.url() : '',
    opened_tab: !!popup,
    page_count: (page.context().pages() || []).length,
    button,
    keyword,
    tab,
  };
}

function hrefOf(page) {
  try { return String(typeof page.url === 'function' ? page.url() : page.url || ''); } catch (_) { return ''; }
}

function parseHref(raw) {
  const text = String(raw || '');
  try {
    const url = new URL(text);
    return { href: text, origin: url.origin, host: url.host, path: url.pathname, hash: url.hash.split('?')[0] };
  } catch (_) {
    return { href: text, origin: '', host: '', path: text, hash: '' };
  }
}

function objectIdFrom(raw) {
  const text = String(raw || '');
  const patterns = [
    /[?&#](?:goods_?id|product_?id|case_?id|testcase_?id|id)=(\d{2,8})/i,
    /\/(?:goods-preview|goods|products?|preview|cases?)\/(\d{2,8})(?:\/|$|\?|#)/i,
    /(?:CASE[_-]?|goods[_-]|product[_-])(\d{2,8})\b/i,
  ];
  for (const re of patterns) {
    const match = text.match(re);
    if (match) return String(match[1]);
  }
  return '';
}

function wantedObjectId(plan, want) {
  return String(
    (plan && (plan.product_id || plan.goods_id || plan.case_id || plan.testcase_id || plan.id))
    || objectIdFrom(want)
    || ''
  );
}

function selectExactPage(pages, want) {
  const target = String(want || '');
  if (!target) return null;
  return (pages || []).find((item) => hrefOf(item) === target) || null;
}

function pageIdentityError(href, plan, want) {
  const got = parseHref(href);
  const expected = parseHref(want);
  if (expected.origin && got.origin && got.origin !== expected.origin) {
    return 'cross_origin';
  }
  if (plan && plan.env) {
    const env = String(plan.env);
    if (got.host && env && !got.host.includes(env) && !String(want || '').includes(env)) {
      return 'env_mismatch';
    }
    if (got.host && env && want && parseHref(want).host && got.host !== parseHref(want).host) {
      return 'env_mismatch';
    }
  }
  const wantId = wantedObjectId(plan, want);
  const gotId = objectIdFrom(href);
  if (wantId && gotId && wantId !== gotId) return 'object_mismatch';
  if (wantId && !gotId) return 'object_missing';
  return '';
}

async function execute(page, plan) {
  const started = Date.now();
  const result = {action:plan.action, status:'needs_binding', rows:[], steps:[], duration_ms:0};
  try {
    if (plan.action === 'goods_row_action') {
      result.goods_row = await goodsRowAction(page, plan);
      result.status = 'completed';
      return result;
    }
    if (plan.action === 'page_info') {
      const pages = (page.context() && page.context().pages()) || [page];
      const want = String(plan.url || '');
      result.page_count = pages.length;
      let active = null;
      if (want) {
        active = selectExactPage(pages, want);
        if (!active) {
          result.status = 'needs_relocate';
          result.message = '指定页面不存在，需要重新定位';
          result.url = hrefOf(page);
          return result;
        }
      } else {
        active = page;
      }
      const identityError = want ? pageIdentityError(hrefOf(active), plan, want) : '';
      if (identityError) {
        result.status = 'needs_relocate';
        result.identity_error = identityError;
        result.message = '页面域名、环境或对象与目标不一致，需要重新定位';
        result.url = hrefOf(active);
        return result;
      }
      try { await active.bringToFront(); } catch (_) {}
      result.url = hrefOf(active);
      result.title = await active.title().catch(() => '');
      result.snapshot = await discover(active).catch(() => null);
      result.text = await active.evaluate(() => ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').trim().slice(0, 800)).catch(() => '');
      if (!result.snapshot && !result.text) {
        result.status = 'needs_relocate';
        result.message = '页面正文和快照都读取失败，需要重新定位';
        return result;
      }
      if (plan.screenshots) await screenshot(active, plan, 'page_info');
      result.status = 'completed';
      return result;
    }
    if (plan.action === 'inspect_form') {
      const targetUrl = String(plan.url || page.url() || '');
      if (/\/login(?:\/|$|\?|#)|#\/login/i.test(targetUrl)) {
        result.status = 'needs_binding';
        result.page_kind = 'login';
        result.page_url = targetUrl;
        result.message = '当前为登录页/列表页，请先完成登录并进入商品详情页再调用 inspect_form';
        return result;
      }
      await page.goto(plan.url,{waitUntil:'domcontentloaded', timeout:8000});
      const pageKind = await page.evaluate(() => {
        const url = location.href || '';
        const text = ((document.body && document.body.innerText) || '').slice(0, 800);
        if (/\/login(?:\/|$|\?|#)|#\/login/i.test(url) || /账号登录|钉钉扫码|扫码登录/.test(text)) return 'login';
        const customizer = /加入购物车|add to cart|goods-preview|定制器|属性组/i.test(text) || /goods-preview|\/products?\//i.test(url);
        if (!customizer && (/商品列表|用例列表|#\/goods|后台/.test(url + text))) return 'admin_list';
        return '';
      }).catch(() => '');
      if (pageKind) {
        result.status = 'needs_binding';
        result.page_kind = pageKind;
        result.page_url = page.url();
        result.message = '当前为登录页/列表页，请先完成登录并进入商品详情页再调用 inspect_form';
        return result;
      }
      const previewPage = /goods-preview/i.test(String(page.url() || targetUrl));
      try {
        if (previewPage) {
          // 后台预览页通常没有「加入购物车」。只等可见文本框，超时后仍返回 snapshot。
          await page.waitForFunction(() => [...document.querySelectorAll('input,textarea')].some(el => el.getClientRects().length && !el.readOnly && /text|textarea/.test(el.type || el.tagName.toLowerCase())), null, {timeout: 8000});
        } else {
          await page.waitForFunction(() => [...document.querySelectorAll('input,textarea')].some(el => el.getClientRects().length && !el.readOnly && /text|textarea/.test(el.type || el.tagName.toLowerCase()))
            && [...document.querySelectorAll('button,a,div,span')].some(el => /^(add\s+to\s+(cart|bag)|加入购物车)$/i.test((el.innerText || '').trim())), null,{timeout:20000});
        }
      } catch (waitErr) {
        result.message = String((waitErr && waitErr.message) || waitErr);
      }
      result.bindings = await discover(page);
      await screenshot(page,plan,'01_plan_page');
      result.status = result.bindings.text && result.bindings.submit && (result.bindings.cart_url || result.bindings.cart_control) ? 'ready' : 'needs_binding';
      return result;
    }
    if (plan.action !== 'run_form_test') throw new Error('不支持的执行计划动作');
    const target = new URL(plan.url), current = new URL(page.url());
    if (current.origin!==target.origin || current.pathname!==target.pathname) throw new Error('当前页面与计划目标不同，需修复当前节点');
    // DOM bindings belong to the executor. Never ask an LLM to round-trip
    // selectors/options/readonly metadata: a shortened copy is not a binding.
    const bindings = await discover(page);
    if (!bindings?.text || !bindings?.submit || (!bindings?.cart_url && !bindings?.cart_control)) throw new Error('计划缺少已识别表单绑定');
    // Preserve explicitly requested no-extra defaults. Unknown additional
    // mandatory groups are returned for binding, not silently omitted.
    if (plan.no_extras) {
      const unknown = (bindings.groups || []).filter(g => !g.hasText && !plan.rows.some(r => g.options.includes(r.color)) && !/no,?\s*thanks|不需要|无需|不要/i.test(g.label));
      if(unknown.length) throw new Error('额外属性需要绑定：'+unknown.map(g=>g.label).join('；'));
      for(const group of bindings.groups || []) {
        const none=[...new Set(group.options || [])].filter(x=>/^no,?\s*thanks\.?$|^(?:不需要|无需|不要)$/i.test(x));
        if(none.length===1 && group.selector) await selectExact(page,none[0],group.selector);
        else if(none.length===0 && /^no,?\s*thanks\.?$|^(?:不需要|无需|不要)$/i.test(group.displayed_value || '')) continue;
        else if(/no,?\s*thanks|不需要|无需|不要/i.test(group.label) && !group.hasText) throw new Error('无法确认不添加额外选项，需要绑定');
      }
    }
    Object.assign(bindings,await discover(page));
    if(plan.empty_check) {
      if(plan.rows[0]?.color) await selectExact(page,plan.rows[0].color);
      Object.assign(bindings,await discover(page));
      result.empty_check = await requiredCheck(page,bindings);
      result.steps.push({node_id:'empty_check',...result.empty_check});
      await screenshot(page,plan,'02_plan_empty_check');
    }
    for(const row of plan.rows) {
      const record = {key:row.key, value:row.value, color:row.color, quantity:row.quantity};
      try {
        if(row.color) await selectExact(page,row.color);
        Object.assign(bindings,await discover(page));
        await page.locator(bindings.text).fill(row.value);
        Object.assign(bindings,await discover(page));
        if(bindings.quantity) {
          const quantity=page.locator(bindings.quantity), expected=String(row.quantity || 1);
          if(await quantity.inputValue()!==expected) {
            if(bindings.quantity_readonly) throw new Error('数量下拉需绑定目标选项');
            await quantity.fill(expected);
          }
        }
        else if(row.quantity && row.quantity!==1) throw new Error('数量控件需要明确绑定');
        await page.waitForFunction(value => [...document.querySelectorAll('.text-preview,[data-testid="preview"],[class*="preview"]')]
          .some(el => el.getClientRects().length && (el.innerText || '').includes(value)),row.value,{timeout:10000});
        await screenshot(page,plan,`${row.key}_preview`);
        await waitEnabled(page,bindings.submit);
        const response = page.waitForResponse(res => isCartUrl(res.url()) && /POST|PUT|PATCH/.test(res.request().method()),{timeout:15000});
        // Consume a possible timeout immediately; an uncertain write must not
        // turn into an unhandled rejection or an automatic retry.
        response.catch(()=>{});
        await page.locator(bindings.submit).click();
        const res = await response;
        let body; try {body=await res.json();} catch (_) {body=null;}
        record.http_status=res.status(); record.success=res.ok() && body?.success!==false;
        record.retryable=res.status()===429 || res.status()>=500;
        record.response_url=res.url();
        let sent; try {sent=res.request().postDataJSON();} catch (_) {}
        const values=valuesFromBody(sent);
        if(!values.includes(row.value) || (row.color&&!values.includes(row.color)) || String(sent?.num ?? sent?.quantity)!==String(row.quantity || 1)) {
          record.parameter_mismatch=true; result.status='needs_binding';
        }
        await screenshot(page,plan,`${row.key}_result`);
      } catch(error) {
        record.error=String(error.message || error); record.status='unknown';
        // Remaining rows need model repair if a write may be in flight.
        result.rows.push(record); result.message=record.error;
        return result;
      }
      result.rows.push(record);
    }
    Object.assign(bindings,await discover(page));
    if(bindings.cart_url) await page.goto(bindings.cart_url,{waitUntil:'domcontentloaded'});
    else {
      await page.locator(bindings.cart_control).click();
      await page.waitForFunction(() => /\/(?:cart|basket)(?:\/index)?\/?$/.test(location.pathname) ||
        [...document.querySelectorAll('h1,h2,h3,[role="dialog"],[class*="cart"],[class*="drawer"]')].some(el=>el.getClientRects().length &&
          /shopping cart|your cart|my cart|view cart|cart is empty|购物车为空/i.test(el.innerText || '')),null,{timeout:15000});
    }
    const cartEndpoint=result.rows.find(r=>r.response_url)?.response_url;
    if(cartEndpoint) {
      // Read only the endpoint observed from the actual UI write, using the
      // same browser credentials. No invented endpoint or patched payload.
      result.cart_readback=await page.evaluate(async url => {
        const r=await fetch(url,{credentials:'include'});return {http_status:r.status,body:await r.json()};
      },cartEndpoint);
    }
    if(result.rows.every(r=>r.success===false)) await page.waitForFunction(() => /(?:your\s+)?cart\s+is\s+empty|购物车为空/i.test(document.body.innerText),null,{timeout:15000});
    else await page.waitForFunction(()=>document.readyState==='complete',null,{timeout:15000});
    await screenshot(page,plan,'03_plan_cart');
    result.status=result.rows.some(r=>r.parameter_mismatch||r.retryable) ? 'needs_binding' : 'completed';
    return result;
  } catch(error) {
    result.message=String(error.message || error);
    result.snapshot=await discover(page).catch(()=>null);
    return result;
  } finally {result.duration_ms=Date.now()-started;}
}

module.exports={
  execute,
  discover,
  selectExact,
  goodsRowAction,
  selectExactPage,
  pageIdentityError,
  objectIdFrom,
};
