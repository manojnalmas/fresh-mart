// Shopping cart management
const CART_API_ORIGIN = window.location.hostname === 'localhost'
    ? 'http://localhost:8000'
    : 'http://127.0.0.1:8000';
const CART_API_URL = `${CART_API_ORIGIN}/api/v1/cart/`;
const CSRF_API_URL = `${CART_API_ORIGIN}/api/v1/auth/csrf/`;
const AUTH_ME_API_URL = `${CART_API_ORIGIN}/api/v1/auth/me/`;

let guestCartLoadError = null;
let cart = loadGuestCart();
let cartMode = 'pending';
let cartSnapshot = null;
let cartInitializationError = null;
let cartReady = null;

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
            quantity
        };
        const existingIndex = itemIndexes.get(normalizedItem.id);
        if (existingIndex === undefined) {
            itemIndexes.set(normalizedItem.id, normalizedItems.length);
            normalizedItems.push(normalizedItem);
        } else {
            normalizedItems[existingIndex].quantity += quantity;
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

async function addToCart(product) {
    try {
        await initializeCart();
        if (
            !product ||
            (typeof product.id !== 'number' && typeof product.id !== 'string') ||
            typeof product.name !== 'string' ||
            !product.name ||
            !Number.isInteger(Number(product.id)) ||
            Number(product.id) < 1 ||
            !Number.isFinite(Number(product.price)) ||
            Number(product.price) <= 0
        ) {
            throw new Error('The selected product is invalid.');
        }

        if (cartMode === 'guest') {
            const updatedCart = cart.map(item => ({ ...item }));
            const productId = String(product.id);
            const existing = updatedCart.find(
                item => String(item.id) === productId
            );
            if (existing) {
                const quantity = Number(existing.quantity);
                if (!Number.isInteger(quantity) || quantity < 1) {
                    throw new Error('The saved guest cart has an invalid quantity.');
                }
                existing.name = product.name;
                existing.price = Number(product.price);
                existing.quantity = quantity + 1;
            } else {
                updatedCart.push({
                    id: productId,
                    name: product.name,
                    price: Number(product.price),
                    quantity: 1
                });
            }
            saveGuestCart(updatedCart);
        } else if (cartMode === 'authenticated') {
            const item = await sendCartMutation('items/', 'POST', {
                product_id: product.id,
                quantity: 1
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

async function updateQuantity(itemId, newQuantity) {
    if (newQuantity <= 0) {
        return removeFromCart(itemId);
    }
    if (!Number.isInteger(newQuantity)) {
        throw new Error('Quantity must be a positive whole number.');
    }

    await initializeCart();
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
    initializeCart().catch(error => {
        console.error('Unable to initialize the cart.', error);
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
