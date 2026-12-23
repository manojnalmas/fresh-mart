// Shopping cart management
const CART_API_ORIGIN = window.FRESH_MART_API_ORIGIN;
if (!CART_API_ORIGIN) {
    throw new Error('The shared API origin is not configured.');
}
const CART_API_URL = `${CART_API_ORIGIN}/api/v1/cart/`;
const CSRF_API_URL = `${CART_API_ORIGIN}/api/v1/auth/csrf/`;
const AUTH_ME_API_URL = `${CART_API_ORIGIN}/api/v1/auth/me/`;
const AUTH_LOGIN_API_URL = `${CART_API_ORIGIN}/api/v1/auth/login/`;
const guestCartMeasurementFields = [
    'measurement_type',
    'base_unit',
    'price_per_base_unit',
    'minimum_quantity',
    'quantity_step',
    'package_size_quantity',
    'package_size_unit',
    'currency'
];

let guestCartLoadError = null;
let cart = loadGuestCart();
let cartMode = 'pending';
let cartSnapshot = null;
let cartInitializationError = null;
let cartReady = null;
let loginInProgress = false;

function getGuestCartMeasurementSnapshot(item) {
    if (!item || typeof item !== 'object') {
        return null;
    }

    const hasSnapshot = guestCartMeasurementFields.some(field =>
        Object.prototype.hasOwnProperty.call(item, field)
    );
    if (!hasSnapshot) {
        return null;
    }

    return Object.fromEntries(guestCartMeasurementFields.map(field => [
        field,
        item[field] ?? null
    ]));
}

function loadGuestCart() {
    try {
        const storedCart = localStorage.getItem('cart');
        if (storedCart === null) {
            return [];
        }

        const parsedCart = JSON.parse(storedCart);
        if (!Array.isArray(parsedCart)) {
            throw new Error('Saved cart data is not a list.');
        }

        const normalizedCart = normalizeGuestCart(parsedCart);
        if (JSON.stringify(parsedCart) !== JSON.stringify(normalizedCart)) {
            try {
                localStorage.setItem('cart', JSON.stringify(normalizedCart));
            } catch (error) {
                console.error('Unable to migrate the saved guest cart.', error);
            }
        }
        return normalizedCart;
    } catch (error) {
        guestCartLoadError = error;
        console.error('Unable to read the saved guest cart.', error);
        return [];
    }
}

function normalizeGuestCart(items) {
    const normalizedItems = [];
    const itemIndexes = new Map();

    items.forEach(item => {
        if (!item || typeof item !== 'object' || Array.isArray(item)) {
            throw new Error('Saved cart contains an invalid item.');
        }

        const nestedProduct = item.name && typeof item.name === 'object'
            ? item.name
            : null;
        const productId = nestedProduct && nestedProduct.id !== undefined
            ? nestedProduct.id
            : item.productId;
        const hasProductId = productId !== undefined && productId !== null;
        const id = hasProductId ? productId : item.id;
        const name = nestedProduct ? nestedProduct.name : item.name;
        const price = Number(
            nestedProduct ? nestedProduct.price : item.price
        );
        const quantity = Number(item.quantity);

        if (
            (typeof id !== 'number' && typeof id !== 'string') ||
            String(id).trim() === '' ||
            (hasProductId &&
                (!Number.isInteger(Number(id)) || Number(id) < 1)) ||
            typeof name !== 'string' ||
            !Number.isFinite(price) ||
            price <= 0 ||
            !Number.isInteger(quantity) ||
            quantity < 1
        ) {
            throw new Error('Saved cart contains invalid item data.');
        }

        const normalizedItem = {
            id: String(id),
            name,
            price,
            quantity,
            ...(getGuestCartMeasurementSnapshot(item) ||
                getGuestCartMeasurementSnapshot(nestedProduct) ||
                {})
        };
        const existingIndex = itemIndexes.get(normalizedItem.id);
        if (existingIndex === undefined) {
            itemIndexes.set(normalizedItem.id, normalizedItems.length);
            normalizedItems.push(normalizedItem);
        } else {
            const existing = normalizedItems[existingIndex];
            const existingSnapshot =
                getGuestCartMeasurementSnapshot(existing);
            const incomingSnapshot =
                getGuestCartMeasurementSnapshot(normalizedItem);
            const incompatibleSnapshots =
                existingSnapshot &&
                incomingSnapshot &&
                (
                    existingSnapshot.measurement_type !==
                        incomingSnapshot.measurement_type ||
                    existingSnapshot.base_unit !== incomingSnapshot.base_unit
                );
            const ambiguousWeightMerge =
                (existingSnapshot && !incomingSnapshot &&
                    ['WEIGHT', 'VOLUME'].includes(
                        existingSnapshot.measurement_type
                    )) ||
                (!existingSnapshot && incomingSnapshot &&
                    ['WEIGHT', 'VOLUME'].includes(
                        incomingSnapshot.measurement_type
                    ));

            if (incompatibleSnapshots || ambiguousWeightMerge) {
                itemIndexes.set(normalizedItem.id, normalizedItems.length);
                normalizedItems.push(normalizedItem);
            } else {
                existing.quantity += quantity;
                if (incomingSnapshot) {
                    Object.assign(existing, incomingSnapshot);
                }
            }
        }
    });

    return normalizedItems;
}

function saveGuestCart(updatedCart) {
    if (guestCartLoadError) {
        throw new Error(
            'The saved guest cart could not be read, so it was not overwritten.'
        );
    }

    try {
        localStorage.setItem('cart', JSON.stringify(updatedCart));
    } catch (error) {
        throw new Error('Unable to save the guest cart in this browser.');
    }

    cart = updatedCart;
    updateCartCount();
}

function updateCartCount() {
    const cartCounts = document.querySelectorAll('.cart-count');
    let countText = String(cart.length);

    if (cartMode === 'pending') {
        countText = '...';
    } else if (cartMode === 'error') {
        countText = '!';
    }

    cartCounts.forEach(count => {
        count.textContent = countText;
        if (cartMode === 'error') {
            count.setAttribute('aria-label', 'Cart unavailable');
        } else {
            count.removeAttribute('aria-label');
        }
    });
}

function normalizeApiCartItem(item) {
    if (
        !item ||
        (typeof item.id !== 'number' && typeof item.id !== 'string') ||
        (typeof item.product_id !== 'number' &&
            typeof item.product_id !== 'string') ||
        typeof item.product_name !== 'string'
    ) {
        throw new Error('The Cart API returned an invalid cart item.');
    }

    const price = Number(item.unit_price);
    const quantity = Number(item.quantity);
    const lineTotal = Number(item.line_total);
    const availableStock = Number(item.available_stock);

    if (
        !Number.isFinite(price) ||
        !Number.isInteger(quantity) ||
        quantity < 1 ||
        !Number.isFinite(lineTotal) ||
        !Number.isInteger(availableStock)
    ) {
        throw new Error('The Cart API returned invalid cart item values.');
    }

    return {
        id: item.id,
        productId: item.product_id,
        name: item.product_name,
        price,
        quantity,
        lineTotal,
        measurement_type: item.measurement_type ?? null,
        base_unit: item.base_unit ?? null,
        currency: item.currency ?? null,
        unit_price: item.unit_price,
        line_total: item.line_total,
        package_size_quantity: item.package_size_quantity ?? null,
        package_size_unit: item.package_size_unit ?? null,
        availableStock,
        isAvailable: item.is_available === true
    };
}

function setAuthenticatedCart(payload) {
    if (
        !payload ||
        !Array.isArray(payload.items) ||
        typeof payload.subtotal !== 'string' ||
        !Number.isFinite(Number(payload.subtotal))
    ) {
        throw new Error('The Cart API returned an invalid cart.');
    }

    const items = payload.items.map(normalizeApiCartItem);
    cart = items;
    cartSnapshot = {
        mode: 'authenticated',
        id: payload.id,
        updatedAt: payload.updated_at,
        items,
        subtotal: Number(payload.subtotal).toFixed(2)
    };
    cartMode = 'authenticated';
    cartInitializationError = null;
    updateCartCount();
}

function updateAuthenticatedItems(items) {
    const subtotalCents = items.reduce(
        (total, item) => total + Math.round(item.lineTotal * 100),
        0
    );
    cart = items;
    cartSnapshot = {
        ...cartSnapshot,
        items,
        subtotal: (subtotalCents / 100).toFixed(2)
    };
    updateCartCount();
}

function replaceAuthenticatedItem(apiItem) {
    const updatedItem = normalizeApiCartItem(apiItem);
    const items = cart.slice();
    const existingIndex = items.findIndex(
        item => String(item.id) === String(updatedItem.id)
    );
    if (existingIndex === -1) {
        items.push(updatedItem);
    } else {
        items[existingIndex] = updatedItem;
    }
    updateAuthenticatedItems(items);
}

function initializeCart() {
    if (cartReady) {
        return cartReady;
    }

    cartMode = 'pending';
    updateCartCount();
    cartReady = (async () => {
        try {
            const sessionResponse = await fetch(AUTH_ME_API_URL, {
                headers: { Accept: 'application/json' },
                credentials: 'include'
            });

            if (sessionResponse.status === 403) {
                cartMode = 'guest';
                updateCartCount();
                return;
            }
            if (!sessionResponse.ok) {
                throw new Error(
                    `Session check returned ${sessionResponse.status}.`
                );
            }

            const response = await fetch(CART_API_URL, {
                headers: { Accept: 'application/json' },
                credentials: 'include'
            });
            if (!response.ok) {
                throw new Error(`Cart API returned ${response.status}.`);
            }

            setAuthenticatedCart(await response.json());
        } catch (error) {
            cartMode = 'error';
            cartInitializationError = error;
            updateCartCount();
            throw error;
        }
    })();

    return cartReady;
}

async function getCartSnapshot() {
    await initializeCart();

    if (cartMode === 'error') {
        throw cartInitializationError ||
            new Error('The cart could not be loaded.');
    }

    if (cartMode === 'authenticated') {
        return cartSnapshot;
    }

    if (guestCartLoadError) {
        throw new Error('The saved guest cart could not be read.');
    }

    const items = cart.map(item => {
        const price = Number(item.price);
        const quantity = Number(item.quantity);
        if (
            typeof item.name !== 'string' ||
            !Number.isFinite(price) ||
            !Number.isInteger(quantity) ||
            quantity < 1
        ) {
            throw new Error('The saved guest cart contains invalid item data.');
        }

        return {
            id: item.id,
            name: item.name,
            price,
            quantity,
            ...(getGuestCartMeasurementSnapshot(item) || {}),
            lineTotal: price * quantity,
            availableStock: null,
            isAvailable: null
        };
    });
    const subtotal = items.reduce(
        (total, item) => total + item.lineTotal,
        0
    );

    return {
        mode: 'guest',
        items,
        subtotal: subtotal.toFixed(2)
    };
}

function readCookie(name) {
    const cookie = document.cookie
        .split(';')
        .map(value => value.trim())
        .find(value => value.startsWith(`${name}=`));

    return cookie ? decodeURIComponent(cookie.slice(name.length + 1)) : null;
}

async function getCsrfToken() {
    const response = await fetch(CSRF_API_URL, {
        headers: { Accept: 'application/json' },
        credentials: 'include'
    });
    if (!response.ok) {
        throw new Error(`CSRF endpoint returned ${response.status}.`);
    }

    const token = readCookie('csrftoken');
    if (!token) {
        throw new Error('The CSRF cookie was not set by the server.');
    }
    return token;
}

function setLoginStatus(message, type) {
    const status = document.getElementById('loginStatus');
    if (!status) {
        return;
    }

    status.textContent = message;
    status.className = `login-status${type ? ` login-status-${type}` : ''}`;
    status.hidden = !message;
    status.setAttribute('role', type === 'error' ? 'alert' : 'status');
}

async function getLoginError(response) {
    let payload;
    try {
        payload = await response.json();
    } catch {
        return `Sign in failed (HTTP ${response.status}). Please try again.`;
    }

    if (payload && typeof payload.detail === 'string') {
        return payload.detail;
    }

    const messages = payload && typeof payload === 'object'
        ? Object.values(payload).flatMap(value =>
            Array.isArray(value) ? value : [value]
        ).filter(value => typeof value === 'string')
        : [];
    return messages.length
        ? messages.join(' ')
        : 'Sign in failed. Check your email and password.';
}

function saveRemainingGuestCart(items) {
    try {
        if (items.length === 0) {
            localStorage.removeItem('cart');
        } else {
            localStorage.setItem('cart', JSON.stringify(items));
        }
    } catch {
        throw new Error(
            'The guest cart could not be updated in this browser.'
        );
    }
}

async function syncGuestCartAfterLogin(guestItems) {
    if (guestCartLoadError) {
        return {
            success: false,
            message: 'The saved guest cart could not be read; it was left unchanged.'
        };
    }
    if (guestItems.length === 0) {
        return { success: true, itemCount: 0 };
    }

    const productIds = guestItems.map(item => String(item.id));
    if (new Set(productIds).size !== productIds.length) {
        return {
            success: false,
            message: 'Some saved items could not be merged safely. Your guest cart remains saved.'
        };
    }

    let remainingItems = guestItems.map(item => ({ ...item }));
    while (remainingItems.length > 0) {
        const guestItem = remainingItems[0];
        const productId = Number(guestItem.id);
        if (
            !Number.isSafeInteger(productId) ||
            productId < 1 ||
            !Number.isSafeInteger(guestItem.quantity) ||
            guestItem.quantity < 1
        ) {
            return {
                success: false,
                message: 'A saved item has invalid details. Your guest cart remains saved.'
            };
        }

        try {
            const apiItem = await sendCartMutation('items/', 'POST', {
                product_id: productId,
                quantity: guestItem.quantity
            });
            replaceAuthenticatedItem(apiItem);
        } catch (error) {
            return {
                success: false,
                message: `Your account is signed in, but a guest-cart item could not be added. It remains saved in this browser. ${error.message}`
            };
        }

        remainingItems = remainingItems.slice(1);
        try {
            saveRemainingGuestCart(remainingItems);
        } catch (error) {
            return {
                success: false,
                message: `Your account cart was updated, but the saved guest cart could not be cleared. Check your account cart before retrying. ${error.message}`
            };
        }
    }

    return { success: true, itemCount: guestItems.length };
}

async function loginCustomer(event) {
    event.preventDefault();
    if (loginInProgress) {
        return;
    }

    const form = event.currentTarget;
    const emailInput = document.getElementById('loginEmail');
    const passwordInput = document.getElementById('loginPassword');
    const submitButton = document.getElementById('loginButton');
    const loginPanel = document.getElementById('loginPanel');
    loginInProgress = true;
    submitButton.disabled = true;
    setLoginStatus('Signing in…', 'info');

    let loginAccepted = false;
    try {
        await initializeCart();
        if (cartMode === 'authenticated') {
            loginPanel.hidden = true;
            return;
        }
        if (cartMode !== 'guest') {
            throw cartInitializationError ||
                new Error('The cart could not be initialized.');
        }

        const guestItems = cart.map(item => ({ ...item }));
        const csrfToken = await getCsrfToken();
        const response = await fetch(AUTH_LOGIN_API_URL, {
            method: 'POST',
            headers: {
                Accept: 'application/json',
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken
            },
            credentials: 'include',
            body: JSON.stringify({
                email: emailInput.value.trim(),
                password: passwordInput.value
            })
        });
        if (!response.ok) {
            throw new Error(await getLoginError(response));
        }
        loginAccepted = true;

        cartMode = 'pending';
        cartReady = null;
        cartSnapshot = null;
        cartInitializationError = null;
        await initializeCart();
        if (cartMode !== 'authenticated') {
            throw new Error(
                'The login succeeded, but the customer session could not be verified.'
            );
        }

        const syncResult = await syncGuestCartAfterLogin(guestItems);
        form.hidden = true;
        loginPanel.hidden = false;
        setLoginStatus(
            syncResult.success
                ? syncResult.itemCount > 0
                    ? 'Signed in successfully. Your guest cart has been added to your account.'
                    : 'Signed in successfully.'
                : `Signed in, but guest cart sync was incomplete. ${syncResult.message}`,
            syncResult.success ? 'success' : 'error'
        );
        if (typeof displayCart === 'function') {
            await displayCart();
        }
    } catch (error) {
        if (loginAccepted) {
            form.hidden = true;
            loginPanel.hidden = false;
            setLoginStatus(
                `Sign in succeeded, but the account cart could not be loaded. Your guest cart was not intentionally cleared. ${error.message}`,
                'error'
            );
        } else {
            setLoginStatus(
                error.message || 'Unable to sign in. Please try again.',
                'error'
            );
        }
    } finally {
        passwordInput.value = '';
        loginInProgress = false;
        submitButton.disabled = false;
    }
}

async function getResponseError(response) {
    let payload;
    try {
        payload = await response.json();
    } catch {
        return `Cart API returned ${response.status}.`;
    }

    if (!payload || typeof payload !== 'object') {
        return `Cart API returned ${response.status}.`;
    }

    if (typeof payload.detail === 'string') {
        return payload.detail;
    }

    const messages = Object.entries(payload).flatMap(([field, value]) => {
        const values = Array.isArray(value) ? value : [value];
        return values
            .filter(message => typeof message === 'string')
            .map(message => `${field}: ${message}`);
    });
    return messages.length
        ? messages.join(' ')
        : `Cart API returned ${response.status}.`;
}

async function sendCartMutation(path, method, payload) {
    await initializeCart();
    if (cartMode !== 'authenticated') {
        throw new Error('A valid authenticated session is required.');
    }

    const headers = {
        Accept: 'application/json',
        'X-CSRFToken': await getCsrfToken()
    };
    const options = {
        method,
        headers,
        credentials: 'include'
    };
    if (payload !== undefined) {
        headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify(payload);
    }

    let response;
    try {
        response = await fetch(`${CART_API_URL}${path}`, options);
    } catch (error) {
        cartMode = 'error';
        cartInitializationError = new Error(
            'The cart request failed, so its result could not be confirmed.'
        );
        updateCartCount();
        throw cartInitializationError;
    }

    if (response.status === 403) {
        cartMode = 'error';
        cartInitializationError = new Error(
            'The cart request was rejected. Refresh the session and try again.'
        );
        updateCartCount();
        throw cartInitializationError;
    }
    if (response.status >= 500) {
        cartMode = 'error';
        cartInitializationError = new Error(
            await getResponseError(response)
        );
        updateCartCount();
        throw cartInitializationError;
    }
    if (!response.ok && response.status !== 204) {
        throw new Error(await getResponseError(response));
    }
    if (response.status === 204) {
        return null;
    }
    return response.json();
}

function getProductMeasurementSnapshot(product) {
    return getGuestCartMeasurementSnapshot(product);
}

async function addToCart(product, quantity = 1) {
    try {
        await initializeCart();
        const requestedQuantity = Number(quantity);
        if (
            !product ||
            (typeof product.id !== 'number' && typeof product.id !== 'string') ||
            typeof product.name !== 'string' ||
            !product.name ||
            !Number.isInteger(Number(product.id)) ||
            Number(product.id) < 1 ||
            !Number.isFinite(Number(product.price)) ||
            Number(product.price) <= 0 ||
            !Number.isSafeInteger(requestedQuantity) ||
            requestedQuantity < 1
        ) {
            throw new Error('The selected product is invalid.');
        }

        if (cartMode === 'guest') {
            const updatedCart = cart.map(item => ({ ...item }));
            const productId = String(product.id);
            const measurementSnapshot =
                getProductMeasurementSnapshot(product);
            const existing = updatedCart.find(
                item => String(item.id) === productId
            );
            if (existing) {
                const quantity = Number(existing.quantity);
                if (!Number.isInteger(quantity) || quantity < 1) {
                    throw new Error('The saved guest cart has an invalid quantity.');
                }
                if (!Number.isSafeInteger(quantity + requestedQuantity)) {
                    throw new Error('The selected product quantity is too large.');
                }
                const existingSnapshot =
                    getGuestCartMeasurementSnapshot(existing);
                const incomingType =
                    measurementSnapshot
                        ? measurementSnapshot.measurement_type
                        : null;
                const existingType =
                    existingSnapshot
                        ? existingSnapshot.measurement_type
                        : null;
                const incomingBaseUnit = measurementSnapshot
                    ? measurementSnapshot.base_unit
                    : null;
                if (
                    ['WEIGHT', 'VOLUME'].includes(incomingType) &&
                    (!existingSnapshot || existingType !== incomingType)
                ) {
                    throw new Error(
                        'This saved cart item has no matching measurement unit. Remove it, then add it again with a valid quantity.'
                    );
                }
                if (
                    existingSnapshot &&
                    (
                        existingType !== incomingType ||
                        existingSnapshot.base_unit !== incomingBaseUnit
                    )
                ) {
                    throw new Error(
                        'This saved cart item uses different measurement settings. Remove it, then add it again.'
                    );
                }
                existing.name = product.name;
                existing.price = Number(product.price);
                existing.quantity = quantity + requestedQuantity;
                if (measurementSnapshot) {
                    Object.assign(existing, measurementSnapshot);
                }
            } else {
                updatedCart.push({
                    id: productId,
                    name: product.name,
                    price: Number(product.price),
                    quantity: requestedQuantity,
                    ...(measurementSnapshot || {})
                });
            }
            saveGuestCart(updatedCart);
        } else if (cartMode === 'authenticated') {
            const item = await sendCartMutation('items/', 'POST', {
                product_id: product.id,
                quantity: requestedQuantity
            });
            replaceAuthenticatedItem(item);
        } else {
            throw cartInitializationError ||
                new Error('The cart is unavailable.');
        }

        showNotification(`${product.name} added to cart!`);
    } catch (error) {
        console.error('Unable to add product to cart.', error);
        showNotification(error.message || 'Unable to add product to cart.');
    }
}

async function removeFromCart(itemId) {
    await initializeCart();

    if (cartMode === 'guest') {
        const updatedCart = cart.filter(
            item => String(item.id) !== String(itemId)
        );
        saveGuestCart(updatedCart);
        return;
    }
    if (cartMode !== 'authenticated') {
        throw cartInitializationError ||
            new Error('The cart is unavailable.');
    }

    await sendCartMutation(
        `items/${encodeURIComponent(itemId)}/`,
        'DELETE'
    );
    updateAuthenticatedItems(
        cart.filter(item => String(item.id) !== String(itemId))
    );
}

async function updateQuantity(itemId, newQuantity, quantityRules = null) {
    if (newQuantity <= 0) {
        return removeFromCart(itemId);
    }
    if (!Number.isInteger(newQuantity)) {
        throw new Error('Quantity must be a positive whole number.');
    }

    await initializeCart();
    const currentItem = cart.find(
        cartItem => String(cartItem.id) === String(itemId)
    );
    const measurementType =
        currentItem?.measurement_type || quantityRules?.measurement_type;
    if (['WEIGHT', 'VOLUME'].includes(measurementType)) {
        const minimumQuantity = Number(
            quantityRules && quantityRules.minimum_quantity
        );
        const quantityStep = Number(
            quantityRules && quantityRules.quantity_step
        );
        if (
            !currentItem ||
            !quantityRules ||
            quantityRules.measurement_type !== currentItem.measurement_type ||
            quantityRules.base_unit !== currentItem.base_unit ||
            !Number.isSafeInteger(minimumQuantity) ||
            minimumQuantity < 1 ||
            !Number.isSafeInteger(quantityStep) ||
            quantityStep < 1 ||
            !Number.isSafeInteger(currentItem.quantity) ||
            currentItem.quantity < minimumQuantity ||
            (currentItem.quantity - minimumQuantity) % quantityStep !== 0 ||
            !Number.isSafeInteger(newQuantity) ||
            newQuantity < minimumQuantity ||
            (newQuantity - minimumQuantity) % quantityStep !== 0
        ) {
            throw new Error(
                'Measured quantities must follow the product minimum and step.'
            );
        }
    }

    if (cartMode === 'guest') {
        const updatedCart = cart.map(item => ({ ...item }));
        const item = updatedCart.find(
            cartItem => String(cartItem.id) === String(itemId)
        );
        if (!item) {
            return;
        }
        item.quantity = newQuantity;
        saveGuestCart(updatedCart);
        return;
    }
    if (cartMode !== 'authenticated') {
        throw cartInitializationError ||
            new Error('The cart is unavailable.');
    }

    const item = await sendCartMutation(
        `items/${encodeURIComponent(itemId)}/`,
        'PATCH',
        { quantity: newQuantity }
    );
    replaceAuthenticatedItem(item);
}

// Checkout and order processing are not available in this phase.
function checkout() {
    showNotification('Checkout is not available yet.');
}

// Show notification
function showNotification(message) {
    const notification = document.createElement('div');
    notification.style.cssText = `
        position: fixed;
        top: 80px;
        right: 20px;
        background-color: #2ecc71;
        color: white;
        padding: 15px 20px;
        border-radius: 8px;
        z-index: 1000;
        animation: slideIn 0.3s ease-out;
    `;
    notification.textContent = message;
    document.body.appendChild(notification);

    setTimeout(() => {
        notification.style.animation = 'slideOut 0.3s ease-out';
        setTimeout(() => notification.remove(), 300);
    }, 3000);
}

// Newsletter subscription
function subscribeNewsletter(event) {
    event.preventDefault();
    showNotification('Thank you for subscribing!');
    event.target.reset();
}

// Initialize on page load
document.addEventListener('DOMContentLoaded', () => {
    const loginForm = document.getElementById('loginForm');
    const loginPanel = document.getElementById('loginPanel');
    if (loginForm) {
        loginForm.addEventListener('submit', loginCustomer);
    }

    initializeCart().then(() => {
        if (loginPanel) {
            loginPanel.hidden = cartMode === 'authenticated';
        }
    }).catch(error => {
        console.error('Unable to initialize the cart.', error);
        if (loginPanel) {
            loginPanel.hidden = false;
            setLoginStatus(
                'Unable to verify your sign-in state. Please try again.',
                'error'
            );
        }
    });

    const style = document.createElement('style');
    style.textContent = `
        @keyframes slideIn {
            from {
                transform: translateX(400px);
                opacity: 0;
            }
            to {
                transform: translateX(0);
                opacity: 1;
            }
        }
        @keyframes slideOut {
            from {
                transform: translateX(0);
                opacity: 1;
            }
            to {
                transform: translateX(400px);
                opacity: 0;
            }
        }
    `;
    document.head.appendChild(style);
});
