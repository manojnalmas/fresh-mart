(() => {
    const API_ORIGIN = window.FRESH_MART_API_ORIGIN;
    const INVENTORY_PATH = '/api/v1/products/admin/inventory/';
    const HISTORY_PATH = '/api/v1/products/admin/inventory/history/';
    const CSRF_PATH = '/api/v1/auth/csrf/';
    const INVENTORY_PAGE_SIZE = 20;
    const HISTORY_PAGE_SIZE = 20;

    const state = {
        initialized: false,
        initialization: null,
        inventoryPage: 1,
        historyPage: 1,
        inventoryHasNext: false,
        historyHasNext: false,
        search: '',
        inventoryStatus: '',
        historyFilters: {},
        productsById: new Map(),
        currentProduct: null,
        pendingCount: null,
        countSubmissionInProgress: false
    };

    class ApiError extends Error {
        constructor(message, statusCode) {
            super(message);
            this.name = 'ApiError';
            this.status = statusCode;
        }
    }

    function element(id) {
        return document.getElementById(id);
    }

    function valueOrDash(value) {
        return value === null || value === undefined || value === ''
            ? '—'
            : String(value);
    }

    function setMessage(id, message, visible = true) {
        const target = element(id);
        if (!target) {
            return;
        }
        target.textContent = message;
        target.hidden = !visible;
    }

    function buildUrl(path, params = {}) {
        if (typeof API_ORIGIN !== 'string' || !API_ORIGIN) {
            throw new Error('The shared API origin is not configured.');
        }
        const url = new URL(`${API_ORIGIN}${path}`);
        Object.entries(params).forEach(([key, value]) => {
            if (value !== undefined && value !== null && value !== '') {
                url.searchParams.set(key, String(value));
            }
        });
        return url.toString();
    }

    function responseErrorMessage(payload, statusCode) {
        if (statusCode === 401 || statusCode === 403) {
            return (
                'Access denied. This dashboard requires an authenticated staff ' +
                'session with products.adjust_product_stock permission.'
            );
        }
        if (statusCode === 409) {
            return (
                'This request conflicts with a previous count. Refresh inventory ' +
                'history before retrying.'
            );
        }
        if (payload && typeof payload.detail === 'string') {
            return payload.detail;
        }
        if (payload && typeof payload === 'object') {
            for (const [field, details] of Object.entries(payload)) {
                const message = Array.isArray(details)
                    ? details.find(item => typeof item === 'string')
                    : typeof details === 'string'
                        ? details
                        : null;
                if (message) {
                    return `${field}: ${message}`;
                }
            }
        }
        return `The inventory API returned ${statusCode}.`;
    }

    async function requestJson(url, options = {}) {
        const headers = {
            Accept: 'application/json',
            ...(options.body ? { 'Content-Type': 'application/json' } : {}),
            ...(options.headers || {})
        };
        const response = await fetch(url, {
            method: options.method || 'GET',
            headers,
            credentials: 'include',
            ...(options.body ? { body: JSON.stringify(options.body) } : {})
        });

        let payload = null;
        if (response.status !== 204) {
            try {
                payload = await response.json();
            } catch {
                payload = null;
            }
        }
        if (!response.ok) {
            throw new ApiError(
                responseErrorMessage(payload, response.status),
                response.status
            );
        }
        return payload;
    }

    function validatePage(payload) {
        if (
            !payload ||
            !Number.isInteger(payload.count) ||
            !Array.isArray(payload.results)
        ) {
            throw new Error('The inventory API returned an invalid page.');
        }
        return payload;
    }

    async function fetchInventoryPage(page, filters = {}) {
        const payload = await requestJson(
            buildUrl(INVENTORY_PATH, {
                page,
                page_size: INVENTORY_PAGE_SIZE,
                search: filters.search,
                status: filters.status
            })
        );
        return validatePage(payload);
    }

    async function fetchStatusCount(status) {
        const payload = await requestJson(
            buildUrl(INVENTORY_PATH, {
                page: 1,
                page_size: 1,
                status
            })
        );
        return validatePage(payload).count;
    }

    function historyQueryParams(page) {
        return {
            page,
            page_size: HISTORY_PAGE_SIZE,
            ...state.historyFilters
        };
    }

    async function fetchHistoryPage(page) {
        const payload = await requestJson(
            buildUrl(HISTORY_PATH, historyQueryParams(page))
        );
        return validatePage(payload);
    }

    function createTextElement(tagName, className, text) {
        const node = document.createElement(tagName);
        if (className) {
            node.className = className;
        }
        node.textContent = valueOrDash(text);
        return node;
    }

    function appendCell(row, content, className = '') {
        const cell = document.createElement('td');
        if (className) {
            cell.className = className;
        }
        if (typeof content === 'string') {
            cell.textContent = content;
        } else if (content) {
            cell.appendChild(content);
        }
        row.appendChild(cell);
        return cell;
    }

    function renderSummary(summary) {
        element('totalProducts').textContent = String(summary.total);
        element('verifiedProducts').textContent = String(summary.verified);
        element('unverifiedProducts').textContent = String(summary.unverified);
        element('lowStockProducts').textContent = String(summary.lowStock);
        element('outOfStockProducts').textContent = String(summary.outOfStock);
    }

    function renderProductStock(product) {
        const content = document.createElement('div');
        const quantity = valueOrDash(product.recorded_stock_quantity);
        const unit = product.stock_base_unit || '';
        const quantityText = unit ? `${quantity} ${unit}` : quantity;

        if (product.stock_unit_verified === true) {
            content.appendChild(
                createTextElement('strong', '', quantityText)
            );
            content.appendChild(
                createTextElement('span', 'admin-cell-note', 'Unit verified')
            );
        } else {
            content.appendChild(
                createTextElement(
                    'strong',
                    'admin-recorded-unverified',
                    `Recorded: ${quantityText}`
                )
            );
            content.appendChild(
                createTextElement(
                    'span',
                    'admin-cell-note',
                    'Unverified — not available stock'
                )
            );
        }
        return content;
    }

    function statusClass(status) {
        const classes = {
            UNVERIFIED: 'admin-status-unverified',
            OUT_OF_STOCK: 'admin-status-out-of-stock',
            LOW_STOCK: 'admin-status-low-stock',
            IN_STOCK: 'admin-status-in-stock'
        };
        return classes[status] || '';
    }

    function productCanVerifyUnits(product) {
        return (
            product.stock_unit_verified !== true &&
            Boolean(
                product.measurement_type &&
                product.stock_base_unit &&
                product.price_per_base_unit !== null &&
                product.price_per_base_unit !== undefined &&
                product.price_display_unit === product.stock_base_unit &&
                product.minimum_quantity !== null &&
                product.minimum_quantity !== undefined &&
                product.currency
            )
        );
    }

    function renderInventory(payload) {
        const rows = element('inventoryRows');
        rows.replaceChildren();
        state.productsById.clear();
        payload.results.forEach(product => {
            state.productsById.set(String(product.id), product);
            const row = document.createElement('tr');

            const productInfo = document.createElement('div');
            productInfo.appendChild(
                createTextElement('span', 'admin-product-name', product.name)
            );
            const productState = product.is_active
                ? 'Active'
                : 'Inactive';
            const categoryState = product.category_is_active
                ? 'Category active'
                : 'Category inactive';
            productInfo.appendChild(
                createTextElement(
                    'span',
                    'admin-product-meta',
                    `Product #${product.id} · ${productState} · ${categoryState}`
                )
            );
            appendCell(row, productInfo);

            const measurement = product.measurement_type
                ? `${product.measurement_type} · ${valueOrDash(product.stock_base_unit)}`
                : 'Unit not configured';
            appendCell(row, measurement);

            appendCell(row, renderProductStock(product));
            appendCell(
                row,
                product.stock_base_unit
                    ? `${valueOrDash(product.low_stock_threshold)} ${product.stock_base_unit}`
                    : valueOrDash(product.low_stock_threshold)
            );

            const priceInfo = document.createElement('div');
            const currency = product.currency === 'INR'
                ? '₹'
                : product.currency
                    ? `${product.currency} `
                    : '';
            priceInfo.appendChild(
                createTextElement(
                    'span',
                    '',
                    `${currency}${valueOrDash(product.price)}`
                )
            );
            if (product.price_per_base_unit && product.price_display_unit) {
                priceInfo.appendChild(
                    createTextElement(
                        'span',
                        'admin-cell-note',
                        `${currency}${product.price_per_base_unit} / ${product.price_display_unit}`
                    )
                );
            }
            appendCell(row, priceInfo);

            const status = createTextElement(
                'span',
                `admin-status-pill ${statusClass(product.inventory_status)}`,
                product.inventory_status
            );
            appendCell(row, status);

            const actions = document.createElement('div');
            actions.className = 'admin-row-actions';
            const countButton = createTextElement(
                'button',
                'admin-count-button',
                'Count stock'
            );
            countButton.type = 'button';
            countButton.addEventListener('click', () => openCountDialog(product));
            actions.appendChild(countButton);
            const historyButton = createTextElement(
                'button',
                'admin-count-button',
                'History'
            );
            historyButton.type = 'button';
            historyButton.addEventListener('click', () => {
                element('historyProductId').value = String(product.id);
                element('historyRecordType').value = '';
                element('historyTransactionType').value = '';
                state.historyFilters = { product_id: String(product.id) };
                state.historyPage = 1;
                loadHistory();
            });
            actions.appendChild(historyButton);
            appendCell(row, actions);
            rows.appendChild(row);
        });

        element('inventoryCount').textContent =
            `${payload.count} product${payload.count === 1 ? '' : 's'}`;
        element('inventoryEmpty').hidden = payload.count !== 0;
        element('inventoryPageLabel').textContent =
            `Page ${state.inventoryPage}`;
        element('inventoryPrevious').disabled = state.inventoryPage <= 1;
        element('inventoryNext').disabled = !payload.next;
        state.inventoryHasNext = Boolean(payload.next);
        setMessage('inventoryMessage', '', false);
    }

    function formatTimestamp(value) {
        if (typeof value !== 'string' || !value) {
            return '—';
        }
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) {
            return value;
        }
        return date.toLocaleString();
    }

    function renderHistoryRecord(record) {
        const row = document.createElement('tr');
        appendCell(row, formatTimestamp(record.timestamp));

        const product = document.createElement('div');
        product.appendChild(
            createTextElement('span', 'admin-product-name', record.product_name)
        );
        product.appendChild(
            createTextElement(
                'span',
                'admin-product-meta',
                `Product #${record.product_id}`
            )
        );
        appendCell(row, product);

        const isPhysicalCount = record.record_type === 'PHYSICAL_COUNT';
        const recordLabel = isPhysicalCount
            ? `Physical count · ${valueOrDash(record.verification_result)}`
            : `Stock movement · ${valueOrDash(record.transaction_type)}`;
        const recordClass = isPhysicalCount
            ? 'admin-record-physical-count'
            : 'admin-record-movement';
        appendCell(
            row,
            createTextElement(
                'span',
                `admin-record-pill ${recordClass}`,
                recordLabel
            )
        );

        const details = document.createElement('div');
        if (isPhysicalCount) {
            details.appendChild(
                createTextElement(
                    'span',
                    '',
                    `Actual count: ${valueOrDash(record.actual_stock)}`
                )
            );
            details.appendChild(
                createTextElement(
                    'span',
                    'admin-cell-note',
                    `Difference: ${valueOrDash(record.difference)}`
                )
            );
        } else {
            details.appendChild(
                createTextElement(
                    'span',
                    '',
                    `Quantity: ${valueOrDash(record.quantity)}`
                )
            );
            details.appendChild(
                createTextElement(
                    'span',
                    'admin-cell-note',
                    `${valueOrDash(record.previous_stock)} → ${valueOrDash(record.new_stock)}`
                )
            );
        }
        details.appendChild(
            createTextElement(
                'span',
                'admin-cell-note',
                `Unit: ${valueOrDash(record.stock_unit)}`
            )
        );
        appendCell(row, details);

        const actor = record.actor_type === 'ADMIN' && record.actor_id !== null
            ? `Admin #${record.actor_id}`
            : valueOrDash(record.actor_type);
        appendCell(row, actor);
        appendCell(row, record.reason);

        const reference = record.reference_type && record.reference_id !== null
            ? `${record.reference_type} #${record.reference_id}`
            : '—';
        appendCell(
            row,
            createTextElement(
                'span',
                '',
                `${valueOrDash(record.source)} · ${reference}`
            )
        );
        return row;
    }

    function renderHistory(payload) {
        const rows = element('historyRows');
        rows.replaceChildren();
        payload.results.forEach(record => {
            rows.appendChild(renderHistoryRecord(record));
        });
        element('historyEmpty').hidden = payload.results.length > 0;
        element('historyPageLabel').textContent = `Page ${state.historyPage}`;
        element('historyPrevious').disabled = state.historyPage <= 1;
        element('historyNext').disabled = !payload.next;
        state.historyHasNext = Boolean(payload.next);
        setMessage('historyMessage', '', false);
    }

    function showAccessError(error) {
        const alert = element('accessError');
        alert.textContent = error.message;
        alert.hidden = false;
        element('dashboardContent').hidden = true;
        element('dashboardMessage').hidden = true;
    }

    function showLoadError(error, messageId) {
        if (error.status === 401 || error.status === 403) {
            showAccessError(error);
            return;
        }
        setMessage(messageId, error.message || 'Unable to load inventory data.');
    }

    async function loadDashboard() {
        const inventoryFilters = {
            search: state.search,
            status: state.inventoryStatus
        };
        const [inventory, statusCounts, history] = await Promise.all([
            fetchInventoryPage(state.inventoryPage, inventoryFilters),
            Promise.all([
                fetchStatusCount('UNVERIFIED'),
                fetchStatusCount('OUT_OF_STOCK'),
                fetchStatusCount('LOW_STOCK'),
                fetchStatusCount('IN_STOCK')
            ]),
            fetchHistoryPage(state.historyPage)
        ]);
        const summary = {
            total: statusCounts[0] + statusCounts[1] + statusCounts[2] + statusCounts[3],
            unverified: statusCounts[0],
            outOfStock: statusCounts[1],
            lowStock: statusCounts[2],
            verified: statusCounts[1] + statusCounts[2] + statusCounts[3]
        };
        renderSummary(summary);
        renderInventory(inventory);
        renderHistory(history);
        element('accessError').hidden = true;
        element('dashboardContent').hidden = false;
        element('dashboardMessage').hidden = true;
    }

    async function loadInventory() {
        element('inventoryEmpty').hidden = true;
        setMessage('inventoryMessage', '', false);
        element('inventoryLoading').hidden = false;
        try {
            const payload = await fetchInventoryPage(state.inventoryPage, {
                search: state.search,
                status: state.inventoryStatus
            });
            renderInventory(payload);
        } catch (error) {
            showLoadError(error, 'inventoryMessage');
        } finally {
            element('inventoryLoading').hidden = true;
        }
    }

    async function loadHistory() {
        try {
            const payload = await fetchHistoryPage(state.historyPage);
            renderHistory(payload);
        } catch (error) {
            showLoadError(error, 'historyMessage');
        }
    }

    function readCookie(name) {
        const cookie = document.cookie
            .split(';')
            .map(value => value.trim())
            .find(value => value.startsWith(`${name}=`));
        if (!cookie) {
            return null;
        }
        return decodeURIComponent(cookie.slice(name.length + 1));
    }

    async function getCsrfToken() {
        await requestJson(buildUrl(CSRF_PATH));
        const token = readCookie('csrftoken');
        if (!token) {
            throw new Error(
                'The CSRF cookie is not readable by this page. Check the configured cookie strategy.'
            );
        }
        return token;
    }

    function newIdempotencyKey() {
        if (
            !window.crypto ||
            typeof window.crypto.randomUUID !== 'function'
        ) {
            throw new Error(
                'Secure idempotency key generation is unavailable in this browser.'
            );
        }
        return window.crypto.randomUUID();
    }

    function countPayload() {
        const actualText = element('actualStockInput').value.trim();
        if (!/^\d+$/.test(actualText)) {
            throw new Error('Enter a non-negative whole-number physical count.');
        }
        const actualStock = Number(actualText);
        if (!Number.isSafeInteger(actualStock)) {
            throw new Error('The physical count is outside the supported range.');
        }
        const reason = element('countReason').value.trim();
        if (!reason) {
            throw new Error('A reason is required for every physical count.');
        }
        if (!element('confirmPhysicalCount').checked) {
            throw new Error('Confirm that the entered quantity is the physical count.');
        }
        return {
            actual_stock: actualStock,
            reason,
            verify_stock_units: element('verifyStockUnits').checked
        };
    }

    function idempotencyKeyFor(productId, payload) {
        const fingerprint = JSON.stringify({ productId, payload });
        if (
            !state.pendingCount ||
            state.pendingCount.fingerprint !== fingerprint
        ) {
            state.pendingCount = {
                fingerprint,
                key: newIdempotencyKey()
            };
        }
        return state.pendingCount.key;
    }

    function dismissCountDialog() {
        const dialog = element('countDialog');
        if (typeof dialog.close === 'function') {
            dialog.close();
        } else {
            dialog.removeAttribute('open');
        }
        state.currentProduct = null;
    }

    function closeCountDialog() {
        if (state.countSubmissionInProgress) {
            return;
        }
        dismissCountDialog();
    }

    function openCountDialog(product) {
        if (state.countSubmissionInProgress) {
            return;
        }
        state.currentProduct = product;
        element('countProductName').textContent = valueOrDash(product.name);
        const recorded = valueOrDash(product.recorded_stock_quantity);
        const unit = product.stock_base_unit
            ? ` ${product.stock_base_unit}`
            : '';
        element('countRecordedNote').textContent =
            product.stock_unit_verified === true
                ? `Previously recorded: ${recorded}${unit}. Enter the new physical count.`
                : `Recorded only: ${recorded}${unit}. This quantity is unverified and must not be treated as available stock.`;
        element('actualStockInput').value = '';
        element('countReason').value = '';
        element('verifyStockUnits').checked = false;
        element('confirmPhysicalCount').checked = false;
        element('verifyStockOption').hidden = !productCanVerifyUnits(product);
        setMessage('countStatus', '', false);

        const dialog = element('countDialog');
        if (typeof dialog.showModal === 'function') {
            dialog.showModal();
        } else {
            dialog.setAttribute('open', '');
        }
    }

    async function submitPhysicalCount(event) {
        event.preventDefault();
        if (state.countSubmissionInProgress) {
            return;
        }
        if (!state.currentProduct) {
            setMessage('countStatus', 'Select a product before recording a count.');
            return;
        }

        const productId = state.currentProduct.id;
        let payload;
        let idempotencyKey;
        try {
            payload = countPayload();
            idempotencyKey = idempotencyKeyFor(productId, payload);
        } catch (error) {
            setMessage('countStatus', error.message);
            return;
        }

        const button = element('submitPhysicalCount');
        state.countSubmissionInProgress = true;
        button.disabled = true;
        setMessage('countStatus', 'Saving physical count…');
        try {
            const csrfToken = await getCsrfToken();
            const result = await requestJson(
                buildUrl(
                    `/api/v1/products/admin/${encodeURIComponent(productId)}/stock/count/`
                ),
                {
                    method: 'POST',
                    headers: {
                        'X-CSRFToken': csrfToken,
                        'Idempotency-Key': idempotencyKey
                    },
                    body: payload
                }
            );
            state.pendingCount = null;
            dismissCountDialog();
            element('historyProductId').value = String(productId);
            element('historyRecordType').value = '';
            element('historyTransactionType').value = '';
            state.historyFilters = { product_id: String(productId) };
            state.historyPage = 1;
            await loadDashboard();
            setMessage(
                'dashboardMessage',
                result.inventory_transaction_id === null
                    ? 'Physical count saved. No stock movement was needed.'
                    : 'Physical count saved and inventory movement recorded.'
            );
        } catch (error) {
            if (error.status === 401 || error.status === 403) {
                setMessage(
                    'countStatus',
                    `${error.message} Check the session, permission, and CSRF token.`
                );
            } else {
                setMessage('countStatus', error.message);
            }
        } finally {
            state.countSubmissionInProgress = false;
            button.disabled = false;
        }
    }

    function bindEvents() {
        element('inventoryFilters').addEventListener('submit', event => {
            event.preventDefault();
            state.search = element('inventorySearch').value.trim();
            state.inventoryStatus = element('inventoryStatusFilter').value;
            state.inventoryPage = 1;
            loadInventory();
        });
        element('historyFilters').addEventListener('submit', event => {
            event.preventDefault();
            const filters = {
                product_id: element('historyProductId').value.trim(),
                record_type: element('historyRecordType').value,
                date_from: element('historyDateFrom').value,
                date_to: element('historyDateTo').value,
                transaction_type: element('historyTransactionType').value
            };
            state.historyFilters = Object.fromEntries(
                Object.entries(filters).filter(([, value]) => value)
            );
            state.historyPage = 1;
            loadHistory();
        });
        element('historyRecordType').addEventListener('change', event => {
            const transactionType = element('historyTransactionType');
            const physicalCount = event.currentTarget.value === 'PHYSICAL_COUNT';
            transactionType.disabled = physicalCount;
            if (physicalCount) {
                transactionType.value = '';
            }
        });
        element('inventoryPrevious').addEventListener('click', () => {
            if (state.inventoryPage > 1) {
                state.inventoryPage -= 1;
                return loadInventory();
            }
        });
        element('inventoryNext').addEventListener('click', () => {
            if (state.inventoryHasNext) {
                state.inventoryPage += 1;
                return loadInventory();
            }
        });
        element('historyPrevious').addEventListener('click', () => {
            if (state.historyPage > 1) {
                state.historyPage -= 1;
                return loadHistory();
            }
        });
        element('historyNext').addEventListener('click', () => {
            if (state.historyHasNext) {
                state.historyPage += 1;
                return loadHistory();
            }
        });
        element('refreshDashboard').addEventListener('click', async () => {
            setMessage('dashboardMessage', 'Refreshing inventory…');
            try {
                await loadDashboard();
            } catch (error) {
                showLoadError(error, 'dashboardMessage');
            }
        });
        element('countForm').addEventListener('submit', submitPhysicalCount);
        element('cancelCountDialog').addEventListener('click', closeCountDialog);
        element('closeCountDialog').addEventListener('click', closeCountDialog);
    }

    function initialize() {
        if (state.initialization) {
            return state.initialization;
        }
        if (state.initialized) {
            return Promise.resolve();
        }
        state.initialized = true;
        bindEvents();
        setMessage('dashboardMessage', 'Checking inventory access…');
        state.initialization = loadDashboard()
            .catch(error => {
                showLoadError(error, 'dashboardMessage');
            })
            .finally(() => {
                state.initialization = null;
            });
        return state.initialization;
    }

    window.AdminInventoryDashboard = Object.freeze({
        initialize,
        loadDashboard,
        loadInventory,
        loadHistory,
        openCountDialog,
        renderHistoryRecord,
        renderProductStock
    });

    document.addEventListener('DOMContentLoaded', initialize);
})();
