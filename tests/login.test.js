const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const guestItems = [{
    id: '3',
    name: 'Bananas',
    price: 2.49,
    quantity: 250,
    measurement_type: 'WEIGHT',
    base_unit: 'g',
    price_per_base_unit: '0.0400',
    minimum_quantity: 250,
    quantity_step: 250,
    package_size_quantity: null,
    package_size_unit: null,
    currency: 'INR'
}];

function response(status, payload) {
    return {
        status,
        ok: status >= 200 && status < 300,
        json: async () => payload
    };
}

function createLoginContext(options = {}) {
    const storage = new Map([['cart', JSON.stringify(guestItems)]]);
    const requests = [];
    let loggedIn = false;
    const elements = {
        loginPanel: { hidden: false },
        loginForm: { hidden: false },
        loginEmail: { value: ' customer@example.com ' },
        loginPassword: { value: 'secret-password' },
        loginButton: { disabled: false },
        loginStatus: {
            textContent: '',
            className: '',
            hidden: true,
            setAttribute(name, value) {
                this[name] = value;
            }
        }
    };
    const document = {
        cookie: options.cookie === undefined
            ? 'csrftoken=test-csrf-token'
            : options.cookie,
        getElementById: id => elements[id] || null,
        querySelectorAll: () => [],
        addEventListener() {}
    };
    const context = {
        window: { FRESH_MART_API_ORIGIN: 'https://api.example.test' },
        document,
        localStorage: {
            getItem: key => storage.has(key) ? storage.get(key) : null,
            setItem: (key, value) => storage.set(key, value),
            removeItem: key => storage.delete(key)
        },
        console: { error() {} },
        fetch: async (url, requestOptions = {}) => {
            requests.push({ url, options: requestOptions });
            if (url.endsWith('/api/v1/auth/csrf/')) {
                return response(options.csrfStatus || 200, {});
            }
            if (url.endsWith('/api/v1/auth/login/')) {
                if (options.loginStatus && options.loginStatus !== 200) {
                    return response(options.loginStatus, options.loginPayload);
                }
                loggedIn = true;
                return response(200, { message: 'Login successful.' });
            }
            if (url.endsWith('/api/v1/auth/me/')) {
                return loggedIn
                    ? response(200, { email: 'customer@example.com' })
                    : response(403, { detail: 'Authentication required.' });
            }
            if (url.endsWith('/api/v1/cart/')) {
                return response(200, {
                    id: 5,
                    items: [],
                    subtotal: '0.00'
                });
            }
            if (url.endsWith('/api/v1/cart/items/')) {
                if (options.cartStatus && options.cartStatus !== 201) {
                    return response(options.cartStatus, {
                        quantity: ['Product is no longer available.']
                    });
                }
                return response(201, {
                    id: 17,
                    product_id: 3,
                    product_name: 'Bananas',
                    unit_price: '0.0400',
                    quantity: 250,
                    line_total: '10.00',
                    measurement_type: 'WEIGHT',
                    base_unit: 'g',
                    currency: 'INR',
                    package_size_quantity: null,
                    package_size_unit: null,
                    available_stock: 9,
                    is_available: true
                });
            }
            throw new Error(`Unexpected request: ${url}`);
        }
    };

    vm.createContext(context);
    vm.runInContext(
        fs.readFileSync(path.join(__dirname, '..', 'script.js'), 'utf8'),
        context,
        { filename: 'script.js' }
    );
    context.displayCart = async () => {};
    return { context, elements, requests, storage };
}

async function submitLogin(context, elements) {
    let prevented = false;
    await context.loginCustomer({
        currentTarget: elements.loginForm,
        preventDefault() {
            prevented = true;
        }
    });
    assert.equal(prevented, true);
}

test('login uses CSRF and credentials, then syncs the guest cart', async () => {
    const { context, elements, requests, storage } = createLoginContext();
    await submitLogin(context, elements);

    const loginRequest = requests.find(request =>
        request.url.endsWith('/api/v1/auth/login/')
    );
    assert.ok(loginRequest);
    assert.equal(loginRequest.options.method, 'POST');
    assert.equal(loginRequest.options.credentials, 'include');
    assert.equal(loginRequest.options.headers['X-CSRFToken'], 'test-csrf-token');
    assert.deepEqual(
        JSON.parse(loginRequest.options.body),
        { email: 'customer@example.com', password: 'secret-password' }
    );

    const cartRequest = requests.find(request =>
        request.url.endsWith('/api/v1/cart/items/')
    );
    assert.ok(cartRequest);
    assert.deepEqual(
        JSON.parse(cartRequest.options.body),
        { product_id: 3, quantity: 250 }
    );
    assert.equal(
        vm.runInContext('cartSnapshot.items[0].quantity', context),
        250
    );
    assert.equal(storage.has('cart'), false);
    assert.equal(elements.loginForm.hidden, true);
    assert.match(elements.loginStatus.textContent, /Signed in successfully/);
    assert.equal(elements.loginPassword.value, '');
    assert.equal([...storage.values()].join(' ').includes('secret-password'), false);
});

test('invalid credentials show an error and leave the guest cart unchanged', async () => {
    const { context, elements, requests, storage } = createLoginContext({
        loginStatus: 400,
        loginPayload: {
            non_field_errors: ['Invalid email or password.']
        }
    });
    const savedCart = storage.get('cart');
    await submitLogin(context, elements);

    assert.equal(
        elements.loginStatus.textContent,
        'Invalid email or password.'
    );
    assert.equal(elements.loginStatus.role, 'alert');
    assert.equal(elements.loginForm.hidden, false);
    assert.equal(elements.loginPassword.value, '');
    assert.equal(storage.get('cart'), savedCart);
    assert.equal(
        requests.some(request => request.url.endsWith('/api/v1/cart/items/')),
        false
    );
});

test('CSRF failure prevents login and preserves the guest cart', async () => {
    const { context, elements, requests, storage } = createLoginContext({
        cookie: '',
        csrfStatus: 200
    });
    const savedCart = storage.get('cart');
    await submitLogin(context, elements);

    assert.match(elements.loginStatus.textContent, /CSRF cookie was not set/);
    assert.equal(elements.loginStatus.role, 'alert');
    assert.equal(
        requests.some(request => request.url.endsWith('/api/v1/auth/login/')),
        false
    );
    assert.equal(storage.get('cart'), savedCart);
});

test('guest items remain saved when the authenticated cart rejects a merge', async () => {
    const { context, elements, storage } = createLoginContext({
        cartStatus: 400
    });
    const savedCart = storage.get('cart');
    await submitLogin(context, elements);

    assert.equal(storage.get('cart'), savedCart);
    assert.match(elements.loginStatus.textContent, /remains saved in this browser/);
    assert.equal(elements.loginForm.hidden, true);
    assert.equal(elements.loginPassword.value, '');
});
