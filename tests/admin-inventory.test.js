const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const scriptPath = path.join(__dirname, '..', 'admin-inventory.js');
const htmlPath = path.join(__dirname, '..', 'admin-inventory.html');
const cssPath = path.join(__dirname, '..', 'admin-inventory.css');

class MockElement {
    constructor(tagName = 'div') {
        this.tagName = tagName;
        this.children = [];
        this.listeners = {};
        this.attributes = {};
        this.className = '';
        this.disabled = false;
        this.hidden = false;
        this.value = '';
        this.checked = false;
        this._textContent = '';
    }

    get textContent() {
        return this._textContent + this.children
            .map(child => child.textContent)
            .join('');
    }

    set textContent(value) {
        this._textContent = String(value);
        this.children = [];
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    addEventListener(name, callback) {
        this.listeners[name] = callback;
    }

    replaceChildren(...children) {
        this.children = children;
    }

    setAttribute(name, value) {
        this.attributes[name] = value;
    }

    removeAttribute(name) {
        delete this.attributes[name];
    }

    showModal() {
        this.hidden = false;
    }

    close() {
        this.hidden = true;
    }
}

function response(status, payload) {
    return {
        status,
        ok: status >= 200 && status < 300,
        json: async () => payload
    };
}

function deferred() {
    let resolve;
    const promise = new Promise(resolvePromise => {
        resolve = resolvePromise;
    });
    return { promise, resolve };
}

function inventoryProduct(overrides = {}) {
    return {
        id: 7,
        name: 'Apples',
        is_active: true,
        category_is_active: true,
        measurement_type: 'WEIGHT',
        stock_base_unit: 'g',
        recorded_stock_quantity: 1200,
        stock_unit_verified: false,
        low_stock_threshold: 500,
        inventory_status: 'UNVERIFIED',
        price: '12.50',
        currency: 'INR',
        price_per_base_unit: '0.1800',
        price_display_unit: 'g',
        minimum_quantity: 250,
        package_size_quantity: null,
        package_size_unit: null,
        ...overrides
    };
}

function createDashboardContext(options = {}) {
    const ids = [
        'accessError',
        'dashboardContent',
        'dashboardMessage',
        'totalProducts',
        'verifiedProducts',
        'unverifiedProducts',
        'lowStockProducts',
        'outOfStockProducts',
        'inventoryFilters',
        'inventorySearch',
        'inventoryStatusFilter',
        'inventoryRows',
        'inventoryCount',
        'inventoryLoading',
        'inventoryEmpty',
        'inventoryPageLabel',
        'inventoryPrevious',
        'inventoryNext',
        'inventoryMessage',
        'historyFilters',
        'historyProductId',
        'historyRecordType',
        'historyDateFrom',
        'historyDateTo',
        'historyTransactionType',
        'historyRows',
        'historyEmpty',
        'historyPageLabel',
        'historyPrevious',
        'historyNext',
        'historyMessage',
        'refreshDashboard',
        'countDialog',
        'countForm',
        'countProductName',
        'countRecordedNote',
        'actualStockInput',
        'countReason',
        'verifyStockOption',
        'verifyStockUnits',
        'confirmPhysicalCount',
        'countStatus',
        'submitPhysicalCount',
        'cancelCountDialog',
        'closeCountDialog'
    ];
    const elements = Object.fromEntries(
        ids.map(id => [id, new MockElement(id.endsWith('Rows') ? 'tbody' : 'div')])
    );
    elements.dashboardContent.hidden = true;
    elements.accessError.hidden = true;
    elements.inventoryEmpty.hidden = true;
    elements.historyEmpty.hidden = true;
    elements.inventoryMessage.hidden = true;
    elements.historyMessage.hidden = true;
    elements.countStatus.hidden = true;

    const requests = [];
    const documentEvents = {};
    const document = {
        cookie: options.cookie === undefined
            ? 'csrftoken=test-csrf-token'
            : options.cookie,
        getElementById: id => elements[id] || null,
        createElement: tagName => new MockElement(tagName),
        addEventListener(name, callback) {
            documentEvents[name] = callback;
        }
    };
    const statusCounts = {
        UNVERIFIED: 1,
        OUT_OF_STOCK: 2,
        LOW_STOCK: 3,
        IN_STOCK: 4
    };
    const context = {
        window: {
            FRESH_MART_API_ORIGIN: 'https://api.example.test',
            crypto: {
                randomUUID: options.randomUUID || (() => 'test-idempotency-key')
            }
        },
        document,
        URL,
        fetch: async (url, requestOptions = {}) => {
            requests.push({ url, options: requestOptions });
            const parsedUrl = new URL(url);
            if (options.fetch) {
                const customResponse = options.fetch(parsedUrl, requestOptions);
                if (customResponse !== undefined) {
                    return customResponse;
                }
            }
            if (parsedUrl.pathname.endsWith('/api/v1/auth/csrf/')) {
                return response(200, {});
            }
            if (parsedUrl.pathname.endsWith('/api/v1/products/admin/inventory/history/')) {
                return response(200, {
                    count: 0,
                    next: null,
                    previous: null,
                    results: []
                });
            }
            if (parsedUrl.pathname.endsWith('/api/v1/products/admin/inventory/')) {
                if (options.inventoryStatus) {
                    return response(options.inventoryStatus, {
                        detail: 'Not authorized.'
                    });
                }
                const status = parsedUrl.searchParams.get('status');
                if (status) {
                    return response(200, {
                        count: statusCounts[status],
                        next: null,
                        previous: null,
                        results: []
                    });
                }
                const results = options.inventoryResults === undefined
                    ? [inventoryProduct()]
                    : options.inventoryResults;
                return response(200, {
                    count: options.inventoryCount === undefined
                        ? results.length
                        : options.inventoryCount,
                    next: options.inventoryHasNext &&
                        parsedUrl.searchParams.get('page') === '1'
                        ? 'https://api.example.test/api/v1/products/admin/inventory/?page=2'
                        : null,
                    previous: null,
                    results
                });
            }
            if (parsedUrl.pathname.endsWith('/stock/count/')) {
                return response(200, {
                    product_id: 7,
                    previous_stock: 1200,
                    actual_stock: 1200,
                    difference: 0,
                    stock_unit_verified: false,
                    audit_id: 33,
                    inventory_transaction_id: null
                });
            }
            throw new Error(`Unexpected request: ${url}`);
        }
    };

    vm.createContext(context);
    vm.runInContext(fs.readFileSync(scriptPath, 'utf8'), context, {
        filename: 'admin-inventory.js'
    });
    return {
        context,
        documentEvents,
        elements,
        requests
    };
}

test('admin page loads only runtime config and its standalone dashboard script', () => {
    const html = fs.readFileSync(htmlPath, 'utf8');

    assert.match(html, /runtime-config\.js/);
    assert.match(html, /admin-inventory\.js/);
    assert.doesNotMatch(html, /<script[^>]+(?:script|cart)\.js/);
});

test('dashboard uses protected APIs and displays backend statuses and summary counts', async () => {
    const { context, elements, requests } = createDashboardContext();

    await context.window.AdminInventoryDashboard.initialize();

    const inventoryRequest = requests.find(request =>
        request.url.includes('/api/v1/products/admin/inventory/')
    );
    const historyRequest = requests.find(request =>
        request.url.includes('/api/v1/products/admin/inventory/history/')
    );
    assert.ok(inventoryRequest);
    assert.ok(historyRequest);
    assert.equal(inventoryRequest.options.credentials, 'include');
    assert.equal(historyRequest.options.credentials, 'include');
    assert.equal(elements.totalProducts.textContent, '10');
    assert.equal(elements.verifiedProducts.textContent, '9');
    assert.equal(elements.unverifiedProducts.textContent, '1');
    assert.equal(elements.lowStockProducts.textContent, '3');
    assert.equal(elements.outOfStockProducts.textContent, '2');
    assert.equal(elements.inventoryRows.children.length, 1);

    const stockText = elements.inventoryRows.children[0].children[2].textContent;
    assert.match(stockText, /Recorded: 1200 g/);
    assert.match(stockText, /Unverified — not available stock/);
    assert.match(elements.inventoryRows.children[0].children[5].textContent, /UNVERIFIED/);
    assert.equal(elements.inventoryEmpty.hidden, true);
});

test('inventory empty state appears only after a successful zero-product response', async () => {
    const { context, elements } = createDashboardContext({
        inventoryCount: 0,
        inventoryResults: []
    });

    await context.window.AdminInventoryDashboard.initialize();

    assert.equal(elements.inventoryRows.children.length, 0);
    assert.equal(elements.inventoryEmpty.hidden, false);
    assert.match(
        fs.readFileSync(cssPath, 'utf8'),
        /\.admin-empty-state\[hidden\]\s*\{\s*display:\s*none\s*;/
    );
});

test('inventory loading and API error are separate from empty results', async () => {
    let rejectInventory;
    const { context, elements } = createDashboardContext({
        fetch: () => new Promise((resolve, reject) => {
            rejectInventory = reject;
        })
    });
    elements.inventoryEmpty.hidden = false;

    const loading = context.window.AdminInventoryDashboard.loadInventory();
    assert.equal(elements.inventoryLoading.hidden, false);
    assert.equal(elements.inventoryEmpty.hidden, true);
    rejectInventory(new Error('Inventory unavailable.'));
    await loading;
    assert.equal(elements.inventoryLoading.hidden, true);
    assert.equal(elements.inventoryEmpty.hidden, true);
    assert.match(elements.inventoryMessage.textContent, /Inventory unavailable/);
});

test('inventory and history filters use the documented API query parameters', async () => {
    const { context, elements, requests } = createDashboardContext();
    await context.window.AdminInventoryDashboard.initialize();

    elements.inventorySearch.value = 'fresh apples';
    elements.inventoryStatusFilter.value = 'LOW_STOCK';
    await elements.inventoryFilters.listeners.submit({
        preventDefault() {}
    });

    elements.historyProductId.value = '7';
    elements.historyRecordType.value = 'MOVEMENT';
    elements.historyDateFrom.value = '2026-02-01';
    elements.historyDateTo.value = '2026-02-28';
    elements.historyTransactionType.value = 'STOCK_IN';
    await elements.historyFilters.listeners.submit({
        preventDefault() {}
    });

    const inventoryRequests = requests.filter(request =>
            request.url.includes('/api/v1/products/admin/inventory/') &&
            !request.url.includes('/history/')
        );
    const historyRequests = requests.filter(request =>
        request.url.includes('/api/v1/products/admin/inventory/history/')
    );
    const inventoryUrl = new URL(
        inventoryRequests[inventoryRequests.length - 1].url
    );
    const historyUrl = new URL(
        historyRequests[historyRequests.length - 1].url
    );
    assert.equal(inventoryUrl.searchParams.get('search'), 'fresh apples');
    assert.equal(inventoryUrl.searchParams.get('status'), 'LOW_STOCK');
    assert.equal(historyUrl.searchParams.get('product_id'), '7');
    assert.equal(historyUrl.searchParams.get('record_type'), 'MOVEMENT');
    assert.equal(historyUrl.searchParams.get('date_from'), '2026-02-01');
    assert.equal(historyUrl.searchParams.get('date_to'), '2026-02-28');
    assert.equal(historyUrl.searchParams.get('transaction_type'), 'STOCK_IN');
});

test('inventory pagination follows the server-provided next link', async () => {
    const { context, elements, requests } = createDashboardContext({
        inventoryHasNext: true
    });
    await context.window.AdminInventoryDashboard.initialize();

    assert.equal(elements.inventoryNext.disabled, false);
    await elements.inventoryNext.listeners.click();

    const pageTwoRequest = requests.find(request => {
        const url = new URL(request.url);
        return (
            url.pathname.endsWith('/api/v1/products/admin/inventory/') &&
            !url.searchParams.has('status') &&
            url.searchParams.get('page') === '2'
        );
    });
    assert.ok(pageTwoRequest);
    assert.equal(elements.inventoryPageLabel.textContent, 'Page 2');
    assert.equal(elements.inventoryNext.disabled, true);
});

test('protected inventory failure presents a clear access error', async () => {
    const { context, elements } = createDashboardContext({
        inventoryStatus: 403
    });

    await context.window.AdminInventoryDashboard.initialize();

    assert.equal(elements.dashboardContent.hidden, true);
    assert.equal(elements.accessError.hidden, false);
    assert.match(elements.accessError.textContent, /authenticated staff session/);
    assert.match(elements.accessError.textContent, /products\.adjust_product_stock/);
});

test('physical count requires confirmation and a reason before submitting', async () => {
    const { context, elements, requests } = createDashboardContext();
    const dashboard = context.window.AdminInventoryDashboard;
    await dashboard.initialize();
    dashboard.openCountDialog(inventoryProduct());
    elements.actualStockInput.value = '1200';
    elements.countReason.value = '';
    elements.confirmPhysicalCount.checked = false;

    let prevented = false;
    await elements.countForm.listeners.submit({
        preventDefault() {
            prevented = true;
        }
    });

    assert.equal(prevented, true);
    assert.match(elements.countStatus.textContent, /reason is required/i);
    assert.equal(requests.some(request => request.url.endsWith('/stock/count/')), false);
});

test('physical count sends credentials, CSRF, idempotency, and a count payload', async () => {
    const { context, elements, requests } = createDashboardContext();
    const dashboard = context.window.AdminInventoryDashboard;
    await dashboard.initialize();
    dashboard.openCountDialog(inventoryProduct());
    elements.actualStockInput.value = '1200';
    elements.countReason.value = 'Shelf count';
    elements.confirmPhysicalCount.checked = true;

    await elements.countForm.listeners.submit({
        preventDefault() {}
    });

    const csrfRequest = requests.find(request =>
        request.url.endsWith('/api/v1/auth/csrf/')
    );
    const countRequest = requests.find(request =>
        request.url.endsWith('/api/v1/products/admin/7/stock/count/')
    );
    assert.ok(csrfRequest);
    assert.equal(csrfRequest.options.credentials, 'include');
    assert.ok(countRequest);
    assert.equal(countRequest.options.method, 'POST');
    assert.equal(countRequest.options.credentials, 'include');
    assert.equal(countRequest.options.headers['X-CSRFToken'], 'test-csrf-token');
    assert.equal(
        countRequest.options.headers['Idempotency-Key'],
        'test-idempotency-key'
    );
    assert.deepEqual(
        JSON.parse(countRequest.options.body),
        {
            actual_stock: 1200,
            reason: 'Shelf count',
            verify_stock_units: false
        }
    );
    assert.match(elements.dashboardMessage.textContent, /No stock movement was needed/);
});

test('physical count submission keeps the dialog and product locked until completion', async () => {
    const csrfResponse = deferred();
    const { context, elements, requests } = createDashboardContext({
        fetch: parsedUrl => parsedUrl.pathname.endsWith('/api/v1/auth/csrf/')
            ? csrfResponse.promise
            : undefined
    });
    const dashboard = context.window.AdminInventoryDashboard;
    await dashboard.initialize();
    dashboard.openCountDialog(inventoryProduct());
    elements.actualStockInput.value = '1200';
    elements.countReason.value = 'Shelf count';
    elements.confirmPhysicalCount.checked = true;

    const submission = elements.countForm.listeners.submit({
        preventDefault() {}
    });
    await new Promise(resolve => setImmediate(resolve));

    elements.cancelCountDialog.listeners.click();
    elements.closeCountDialog.listeners.click();
    dashboard.openCountDialog(inventoryProduct({ id: 8, name: 'Oranges' }));

    assert.equal(elements.countDialog.hidden, false);
    assert.equal(elements.countProductName.textContent, 'Apples');
    assert.equal(elements.submitPhysicalCount.disabled, true);

    csrfResponse.resolve(response(200, {}));
    await submission;

    const countRequest = requests.find(request =>
        request.url.endsWith('/api/v1/products/admin/7/stock/count/')
    );
    assert.ok(countRequest);
    assert.equal(elements.historyProductId.value, '7');
    assert.equal(elements.countDialog.hidden, true);
    assert.equal(elements.submitPhysicalCount.disabled, false);
});

test('physical count idempotency keys differ for different products', async () => {
    let keyNumber = 0;
    const { context, elements, requests } = createDashboardContext({
        randomUUID: () => `test-idempotency-key-${++keyNumber}`,
        fetch: parsedUrl => parsedUrl.pathname.endsWith('/stock/count/')
            ? response(500, { detail: 'Count failed.' })
            : undefined
    });
    const dashboard = context.window.AdminInventoryDashboard;
    await dashboard.initialize();

    dashboard.openCountDialog(inventoryProduct());
    elements.actualStockInput.value = '1200';
    elements.countReason.value = 'Shelf count';
    elements.confirmPhysicalCount.checked = true;
    await elements.countForm.listeners.submit({ preventDefault() {} });

    dashboard.openCountDialog(inventoryProduct({ id: 8, name: 'Oranges' }));
    elements.actualStockInput.value = '1200';
    elements.countReason.value = 'Shelf count';
    elements.confirmPhysicalCount.checked = true;
    await elements.countForm.listeners.submit({ preventDefault() {} });

    const keys = requests
        .filter(request => request.url.endsWith('/stock/count/'))
        .map(request => request.options.headers['Idempotency-Key']);
    assert.equal(keys.length, 2);
    assert.notEqual(keys[0], keys[1]);
});

test('physical count retry keeps its key for the same product and payload', async () => {
    let keyNumber = 0;
    const { context, elements, requests } = createDashboardContext({
        randomUUID: () => `test-idempotency-key-${++keyNumber}`,
        fetch: parsedUrl => parsedUrl.pathname.endsWith('/stock/count/')
            ? response(500, { detail: 'Count failed.' })
            : undefined
    });
    const dashboard = context.window.AdminInventoryDashboard;
    await dashboard.initialize();

    for (let attempt = 0; attempt < 2; attempt += 1) {
        dashboard.openCountDialog(inventoryProduct());
        elements.actualStockInput.value = '1200';
        elements.countReason.value = 'Shelf count';
        elements.confirmPhysicalCount.checked = true;
        await elements.countForm.listeners.submit({ preventDefault() {} });
        assert.equal(elements.submitPhysicalCount.disabled, false);
    }

    const keys = requests
        .filter(request => request.url.endsWith('/stock/count/'))
        .map(request => request.options.headers['Idempotency-Key']);
    assert.equal(keys.length, 2);
    assert.equal(keys[0], keys[1]);
});

test('physical count gets a new key when its payload changes', async () => {
    let keyNumber = 0;
    const { context, elements, requests } = createDashboardContext({
        randomUUID: () => `test-idempotency-key-${++keyNumber}`,
        fetch: parsedUrl => parsedUrl.pathname.endsWith('/stock/count/')
            ? response(500, { detail: 'Count failed.' })
            : undefined
    });
    const dashboard = context.window.AdminInventoryDashboard;
    await dashboard.initialize();

    dashboard.openCountDialog(inventoryProduct());
    elements.actualStockInput.value = '1200';
    elements.countReason.value = 'Shelf count';
    elements.confirmPhysicalCount.checked = true;
    await elements.countForm.listeners.submit({ preventDefault() {} });

    dashboard.openCountDialog(inventoryProduct());
    elements.actualStockInput.value = '1250';
    elements.countReason.value = 'Shelf count';
    elements.confirmPhysicalCount.checked = true;
    await elements.countForm.listeners.submit({ preventDefault() {} });

    const keys = requests
        .filter(request => request.url.endsWith('/stock/count/'))
        .map(request => request.options.headers['Idempotency-Key']);
    assert.equal(keys.length, 2);
    assert.notEqual(keys[0], keys[1]);
});

test('zero-difference physical count is represented as an auditable physical count', () => {
    const { context } = createDashboardContext();
    const row = context.window.AdminInventoryDashboard.renderHistoryRecord({
        record_type: 'PHYSICAL_COUNT',
        audit_id: 33,
        transaction_id: null,
        product_id: 7,
        product_name: 'Apples',
        transaction_type: null,
        quantity: null,
        previous_stock: 1200,
        new_stock: null,
        actual_stock: 1200,
        difference: 0,
        stock_unit: 'g',
        actor_type: 'ADMIN',
        actor_id: 5,
        reason: 'Shelf count',
        timestamp: '2026-02-01T10:00:00Z',
        verification_result: 'VERIFIED',
        source: null,
        reference_type: null,
        reference_id: null
    });
    const rowText = row.textContent;

    assert.match(rowText, /Physical count/);
    assert.match(rowText, /VERIFIED/);
    assert.match(rowText, /Actual count: 1200/);
    assert.match(rowText, /Difference: 0/);
    assert.match(rowText, /Shelf count/);
});
