'use strict';

const assert = require('assert');
const { execute } = require('./browser_plan_executor');

function fakePage(url, { text = '商品预览', failRead = false } = {}) {
  const page = {
    url: () => url,
    title: async () => 'preview',
    bringToFront: async () => {},
    evaluate: async () => {
      if (failRead) throw new Error('read failed');
      return text;
    },
    context: () => null,
  };
  return page;
}

function withPages(pages, current) {
  const ctx = { pages: () => pages };
  pages.forEach((page) => {
    page.context = () => ctx;
  });
  current.context = () => ctx;
  return current;
}

async function run() {
  const wrongFirst = fakePage('https://shop.example/#/goods-preview/608');
  const target = fakePage('https://shop.example/#/goods-preview/609');
  const current = withPages([wrongFirst, target], wrongFirst);
  const hit = await execute(current, {
    action: 'page_info',
    url: 'https://shop.example/#/goods-preview/609',
  });
  assert.equal(hit.status, 'completed');
  assert.equal(hit.url, 'https://shop.example/#/goods-preview/609');

  const missing = await execute(current, {
    action: 'page_info',
    url: 'https://shop.example/#/goods-preview/700',
  });
  assert.equal(missing.status, 'needs_relocate');

  const cross = fakePage('https://other.example/#/goods-preview/609');
  const crossCurrent = withPages([cross], cross);
  const crossOut = await execute(crossCurrent, {
    action: 'page_info',
    url: 'https://shop.example/#/goods-preview/609',
  });
  assert.equal(crossOut.status, 'needs_relocate');

  const empty = fakePage('https://shop.example/#/goods-preview/609', {
    text: '',
    failRead: true,
  });
  const emptyCurrent = withPages([empty], empty);
  const emptyOut = await execute(emptyCurrent, {
    action: 'page_info',
    url: 'https://shop.example/#/goods-preview/609',
  });
  assert.equal(emptyOut.status, 'needs_relocate');

  console.log('page_info identity ok');
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
