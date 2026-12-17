---
name: playwright-skill
description: 浏览器自动化执行工具。用于执行 Web 页面测试、表单填写、登录验证、截图等浏览器操作。
---

# Playwright 浏览器自动化

## Callie 商品中心回归常用路径

- 测试环境后台商品列表固定路由：`/public/admin/index.html#/goods-list`。域名必须来自本次任务的测试分支配置，不得自行拼生产域名或猜其他语言站点域名。
- 商品中心 SSO 登录用 `helpers.loginAdminViaUC(page, adminUrl, username, password)`（位置参数）。跳板文案多为「前往 [ 用户中心 ] 授权登录」；helper 会点授权→「账号登录」→填账密→必要时「同意授权」，成功判据是回到测试后台 `#/goods-list`。侧栏菜单优先 `helpers.clickAdminMenuItem(page, "基础商品管理")`（evaluate 直点，勿对不可见 submenu 硬 click）。
- 常规品多语言展示验证：从商品列表打开目标行“预览”，在预览页顶部打开语言选择器，使用实际下拉选项切换，比较切换前后语言标识和商品文案。不要把“多语言翻译”维护入口当作展示验收，也不要猜 `callie-de-*` / `callie-fr-*` 域名。
- 上传测试素材默认使用 `require('./lib/helpers').getTestImagePath()`，返回仓库内 `backend/orchestrator_integration/callie_e2e/fixtures/sample.png` 的绝对路径；`TEST_IMAGE_PATH` 环境变量可覆盖。先确认文件存在，再上传并核验页面预览/成功状态。

## 连续执行与耗时

对已给定 URL、颜色、文本和数量的购物车测试，先以 `knowledge_search` 查询必要规则并判断适用性，再调用内置表单操作：
1. `execute_skill_script(skill_name="playwright-skill", browser_plan={"action":"inspect_form","url":"目标 PDP","screenshots":true})`：读取真实 DOM 并返回 `bindings`，无需重复读取 Skill。
2. 同一会话调用 `browser_plan={"action":"run_form_test","url":"同一 PDP","binding_ref":"current_dom","rows":[{"key":"row-1","value":"文本","color":"完整颜色名","quantity":1}],"empty_check":true,"no_extras":true,"screenshots":true}`：连续执行必填、预览、参数行与购物车回读。绑定由 Runtime 直接从当前 DOM 获取，不让模型复制或重写。参数行必须对应当前任务，不包含已执行行；额外前置操作先在原脚本路径完成。
3. `needs_binding` 表示未知控件，按 snapshot 修复当前步骤；已确认的成功和业务失败都保留，未知写入先回查。此操作不能覆盖上传、登录、下单等额外目标。

等待页面条件、实际响应、预览更新；不要插入固定秒数等待。使用 Runtime 的 page/context 与原生 script，读取本机产物使用 Node fs，避免跨系统 shell 命令。内置操作已经读取页面结构，原始脚本仍先检查当前 DOM。


执行浏览器自动化任务，支持页面测试、表单操作、登录验证等。**Runtime 默认主浏览器**；`playwright-cli` / `browser-use` 仅作二层等价备用（切换前探测可用性并尽量共享会话）。

## 业务断言与证据（复杂用例必读）

| 检查对象 | 合格证据 | 不能作为通过依据 |
|---|---|---|
| 登录 | 当前用户信息或受保护资源验证 | 填过表单、存在密码框、`login_ok=true` 硬编码 |
| 上传/预览 | 上传返回与文件关联 + 预览实际更新 | 点过上传、源码含 preview、占位图/旧图 |
| 购物车 | 加购响应及购物车回读（商品/数量/金额） | 仅点击 Add To Cart、空车、别的商品 |
| 订单 | 本次创建的真实订单标识并回读状态 | URL 含 order、知识库示例号、`cart_id` 冒充 `order_sn` |

动作与预期必须拆开节点（如「上传」+「预览断言」）。工具 `succeeded` ≠ 业务通过。结果未知时先回查，不重放加购/下单。

## Playwright ≠ Puppeteer

- **禁止**使用 Puppeteer API `request.redirectChain()`（Playwright 没有该方法）。
- 需要重定向链时：用 `request.redirectedFrom()` / `redirectedTo()` 回溯，或 `helpers.redirectChain(request)`。
- 核对只读页面时记录：HTTP 状态、`page.url()` 最终地址、`page.title()`；不要猜测加购/登录。
- 脚本必须打印可入账证据行：`FINAL_URL:`、`TITLE:`、（列表页）`ROWS:` / `ROWS_COUNT:`。
- 后台搜索优先 `page.goto(listUrl + '?url_key=' + encodeURIComponent(key))`；
  **禁止** `waitForNavigation` + 表单提交长时间挂死（易 timeout_unknown 空转）。
- 查商品前台地址：优先按知识库域名规则拼前台 URL；后台 `/_site_admin` / `goods.php` 不算交付物。

## 商品中心（高频暗坑）

- **表格「数据行数」**：优先用列表接口响应里的 `total`；DOM 计数用 `helpers.countTableDataRows(page, tableSelector, { apiTotal })` 或 `helpers.extractTableData`，必须排除 `.el-table__empty-block` / 空态行，勿把「暂无数据」算成 1 行。属断言口径问题，空表有 empty-block 时不算产品缺陷。
- 商品列表默认停在「所见所得品」。查常规品必须先切到「常规品」Tab，再搜索。
- 行内「定制设置」默认不可见。先 hover 该行，再用 force 点击；或直接 `helpers.openGoodsRow(page, { tab: "常规品", keyword, button: "定制设置" })` / `helpers.clickTableAction` / `browser_plan` 的 `goods_row_action`。
- `helpers.openGoodsRow(page, opts)` **返回 Playwright Page**（新标签或原页），可直接 `waitForLoadState` / `screenshot` / `evaluate`。元数据在 `page.openGoodsRowMeta`（`{url, opened_tab, page_count}`），不要把返回值当纯对象再用。
- 前台预览入口是该行的「预览」。不要猜首页 URL，不要去 `#/dashboard` 扒 `dpiProxyUrl`。
- 打开新标签后留在当前会话。后续脚本继续用 Runtime 的 `page`，不要把已打开的商品页关掉。
- stdGoods：属性组的「新增」是标题行文字按钮，`helpers.clickButton(page, "新增")`。属性项的添加/删除是行内图标（title / aria-label），不要点隐藏 input，不要用坐标。
- 下拉用 `helpers.selectOption(page, "表单项文字", "选项文字")`，它会点 `.el-select__wrapper` 和可见的 `.el-select-dropdown__item` 并核对回显。
- 保存用 `helpers.clickButton(page, "保存")`。非 GET 接口的 method/url/status/body，以及 `.el-message`、`.el-form-item__error`，工具会放进 `auto_capture`。不要再写 MutationObserver 或劫持 fetch/XHR。
- goods-preview：用自动捕获的接口 body 或控件回显确认定制属性，不要傻等 `innerText`。canvas 数量不能代替属性值。
- 账号按域名隔离。`uc.netflying.net` / `ps-local-test` 只用本轮给出的后台账号，并调用 `helpers.loginAdminViaUC(page, adminUrl, username, password)`：先点「前往…用户中心…授权登录」（不是连续字「前往授权」），再「账号登录」，提交后看返回的 `http_status` / `login_body` / `uc_sso_clicked`；无 `#username` 时 helper 立即返回 `uc_sso_no_username`，禁止空等 8s。不要在钉钉扫码页直接 `fill('#username')`。callie 前台（`-web`）和 `wangXIang2020.php` 各用各的账号。环境探测先跳过带验证码的站点，继续不需要验证码的用例；只有当前用例提交登录被验证码拦住时才截图暂停。用户回验证码后留在当前 page 填写，禁止 `page.goto` 或刷新。知识库里的其他环境账号不能覆盖本轮账号。
- 登录后台或前台不要使用 `browser_plan` 的 `inspect_form`。打开 `#/login` 后直接传 `script`，调用 `helpers.loginAdminViaUC(page, adminUrl, username, password)`。`inspect_form` 只用于已登录后的前台商品定制页；当前是登录页或后台列表时它会立刻返回，不要拿登录页或列表 URL 去等表单。
- 继续执行其他用例时，只从已锁定模块里还没跑过的用例往下做，不要并发把多个模块的用例列表全拉回来。

## ⚠️ 强制规则：先获取页面结构，再操作元素

**禁止猜测选择器！禁止通过截图识别元素！**

打开任何页面后，必须**立即**调用 `helpers.describePageForAI(page)` 获取页面元素列表，然后根据返回的选择器进行操作。

```javascript
// 打开页面后第一件事：获取页面结构
await page.goto('http://example.com');
const desc = await helpers.describePageForAI(page);
console.log(desc);  // 输出所有可交互元素及其选择器
```

输出示例：
```
## Page: loca_stude
URL: http://192.168.150.114:8913/login

### Input Fields (2)
- text: selector="#username" placeholder="请输入用户名"
- password: selector="#password" placeholder="请输入密码"

### Buttons (1)
- "登录": selector="button[type="submit"]"
```

然后根据输出的选择器进行操作：
```javascript
await page.fill('#username', 'admin');
await page.fill('#password', '123456');
await page.click('button[type="submit"]');
```

## 使用方法

优先通过 `execute_skill_script(skill_name="playwright-skill", script="原始 JavaScript", session_id="本任务会话")` 调用。`script` 支持真实换行、引号和正则，不需要 shell 转义；非空 `script` 优先于兼容字段 `command`，空 `script` 按未提供处理。已确认的页面结构和同一隔离游客会话在本任务内复用。

兼容旧调用时可传 `command`：

```
node run.js "your playwright code here"
```

`command` 经 shell 传输时需要正确转义；优先使用 `script` 避免 Windows 引号问题。不要添加 --session、--inline、--eval 参数。

## 参数化测试的推进与收敛

- 首次读取页面结构后，用稳定定位器连续完成同类参数行；可在一次 `script` 内用循环、逐行 try/catch 和 finally 截图，减少模型往返。保留每行参数、预览、响应与证据。
- 用 `page.waitForResponse` 观察实际点击触发的请求。HTTP 400 / FAILED_PRECONDITION 等明确业务拒绝记为该行失败，继续剩余参数行；不要对同一错误反复诊断或自行切换对照商品。超时或状态未知先回读，避免重放可能已成功的写入。
- 所有行结束后回读本会话购物车，核验商品、颜色、文本、数量、金额及真实标识。失败行没有生成标识时如实写明。交付中文逐项报告与截图；工具正常退出不等于用例通过。
- 使用 Runtime 已提供的 `browser/context/page`，无需重复启动浏览器。保持会话到核验结束；仅当任务明确要求重建会话时替换。

## 截图路径约定

**必须使用环境变量 `process.env.SCREENSHOT_DIR`** 作为截图保存目录。系统会自动设置该变量指向 playwright-skill 目录下的 `media/screenshots/` 子目录。

截图命名建议：`case_{case_id}_step{step_number}.png`

**示例**：
```javascript
const screenshotDir = process.env.SCREENSHOT_DIR || './media/screenshots';
await page.screenshot({ path: `${screenshotDir}/case_11_step1.png` });
```

## 基础示例

### 打开页面并截图

```bash
node run.js "const dir = process.env.SCREENSHOT_DIR; const browser = await chromium.launch({ headless: false }); const page = await browser.newPage(); await page.goto('http://example.com'); await page.screenshot({ path: dir + '/example.png' }); console.log('截图已保存:', dir + '/example.png'); await browser.close();"
```

### 登录测试（带截图）

```bash
node run.js "const dir = process.env.SCREENSHOT_DIR; const browser = await chromium.launch({ headless: false, slowMo: 100 }); const page = await browser.newPage(); await page.goto('http://192.168.150.114:8913/'); await page.screenshot({ path: dir + '/step1_open.png' }); await page.fill('input[type=\"text\"]', 'admin'); await page.fill('input[type=\"password\"]', 'admin123456'); await page.screenshot({ path: dir + '/step2_filled.png' }); await page.click('button[type=\"submit\"]'); await page.waitForTimeout(2000); await page.screenshot({ path: dir + '/step3_result.png' }); console.log('截图已保存到', dir); await browser.close();"
```

### 表单填写

```bash
node run.js "const browser = await chromium.launch({ headless: false }); const page = await browser.newPage(); await page.goto('http://example.com/form'); await page.fill('input[name=\"username\"]', 'testuser'); await page.fill('input[name=\"email\"]', 'test@example.com'); await page.click('button[type=\"submit\"]'); console.log('表单提交完成'); await browser.close();"
```

## 其他 helpers 函数

### helpers.getPageStructure(page) - 获取结构化 JSON

返回 JSON 对象，适合程序化处理。

```javascript
const structure = await helpers.getPageStructure(page);
console.log(JSON.stringify(structure, null, 2));
```

### helpers.getPageText(page) - 获取纯文本内容

返回页面所有可见文本。

```javascript
const text = await helpers.getPageText(page);
console.log(text);
```

## 常用 API

### 浏览器启动

```javascript
// 可见模式（推荐调试）
const browser = await chromium.launch({ headless: false, slowMo: 100 });

// 无头模式（后台执行）
const browser = await chromium.launch({ headless: true });
```

### 页面导航

```javascript
await page.goto('http://example.com');
await page.goto('http://example.com', { waitUntil: 'networkidle' });
```

### 元素定位与操作

```javascript
// 输入文本
await page.fill('input[name="username"]', 'admin');
await page.fill('input[type="password"]', '123456');

// 点击
await page.click('button[type="submit"]');
await page.click('text=登录');
await page.click('.login-btn');

// 等待元素
await page.waitForSelector('.success-message');
await page.waitForURL('**/dashboard');
```

### 常用选择器

| 选择器类型 | 示例 |
|-----------|------|
| CSS | `input[name="username"]`, `.login-btn`, `#submit` |
| 文本 | `text=登录`, `button:has-text("提交")` |
| 类型 | `input[type="text"]`, `input[type="password"]` |
| 占位符 | `input[placeholder*="账号"]`, `input[placeholder*="密码"]` |

### 截图（使用环境变量）

```javascript
const dir = process.env.SCREENSHOT_DIR;
await page.screenshot({ path: `${dir}/screenshot.png` });
await page.screenshot({ path: `${dir}/full.png`, fullPage: true });
```

### 等待

```javascript
await page.waitForTimeout(2000);  // 等待2秒
await page.waitForLoadState('networkidle');  // 等待网络空闲
```

## 完整测试流程示例

执行一个完整的登录测试：

```bash
node run.js "const dir = process.env.SCREENSHOT_DIR; const browser = await chromium.launch({ headless: false, slowMo: 100 }); const page = await browser.newPage(); console.log('步骤1: 打开登录页'); await page.goto('http://192.168.150.114:8913/'); await page.screenshot({ path: dir + '/step1_open.png' }); console.log('步骤2: 输入账号'); await page.fill('input[type=\"text\"]', 'admin'); console.log('步骤3: 输入密码'); await page.fill('input[type=\"password\"]', 'admin123456'); await page.screenshot({ path: dir + '/step2_input.png' }); console.log('步骤4: 点击登录'); await page.click('button[type=\"submit\"]'); await page.waitForTimeout(2000); await page.screenshot({ path: dir + '/step3_result.png' }); console.log('登录结果 - 当前URL:', page.url()); await browser.close(); console.log('测试完成，截图保存在:', dir);"
```

## 注意事项

1. **截图路径**：必须使用 `process.env.SCREENSHOT_DIR` 环境变量
2. **代码格式**：inline 代码用分号分隔语句，写在一行内
3. **引号转义**：字符串内的双引号需要转义 `\"`
4. **browser.close()**：非持久化模式下执行完毕后务必关闭浏览器
5. **console.log()**：用于输出执行进度和结果
6. **headless: false**：调试时使用可见模式，方便观察

## 持久化会话模式

对于需要**跨多个步骤保持浏览器打开**的场景（如自动化测试用例），使用 `session_id` 参数：

### ⚠️ 核心规则（必须严格遵守）

1. **session_id 必须完全一致**：整个测试流程中所有步骤**必须使用完全相同的 session_id 字符串**，否则会创建新浏览器导致状态丢失！
   - ✅ 正确：所有步骤都用 `session_id="case_11"`
   - ❌ 错误：第一步用 `case_11`，第二步用 `case-11`，第三步用 `test-case-11`（这会创建3个不同的浏览器！）
2. **直接使用 `page` 变量**：无需 `chromium.launch()`，系统自动管理
3. **不要调用 `browser.close()`**：浏览器由系统管理，空闲 15 分钟自动关闭

### 持久化模式示例

**步骤 1：打开页面**
```python
execute_skill_script(
    skill_name="playwright-skill",
    command='node run.js "await page.goto(\'http://example.com\'); console.log(page.url());"',
    session_id="test-case-001"
)
```

**步骤 2：填写表单（复用同一浏览器）**
```python
execute_skill_script(
    skill_name="playwright-skill",
    command='node run.js "await page.fill(\'input[name=username]\', \'admin\'); await page.fill(\'input[name=password]\', \'123456\');"',
    session_id="test-case-001"
)
```

**步骤 3：点击登录（继续复用）**
```python
execute_skill_script(
    skill_name="playwright-skill",
    command='node run.js "await page.click(\'button[type=submit]\'); await page.waitForTimeout(2000); console.log(\'登录后URL:\', page.url());"',
    session_id="test-case-001"
)
```

### 持久化 vs 非持久化对比

| 特性 | 非持久化（无 session_id） | 持久化（有 session_id） |
|------|--------------------------|------------------------|
| 浏览器生命周期 | 代码手动管理 | 系统自动管理 |
| 启动方式 | `chromium.launch()` | 直接使用 `page` |
| 关闭方式 | `browser.close()` | 自动关闭（15分钟空闲） |
| 跨步骤状态 | 不保持 | 保持（登录态、cookie等） |
| 适用场景 | 单步操作 | 多步骤测试用例 |
