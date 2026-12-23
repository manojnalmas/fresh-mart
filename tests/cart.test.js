const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

class MockElement {
    constructor(tagName) {
        this.tagName = tagName;
        this.children = [];
        this.listeners = {};
        this.attributes = {};
        this.style = {};
        this.textContent = '';
        this.className = '';
        this.disabled = false;
    }

    append(...elements) {
        this.children.push(...elements);
    }

    appendChild(element) {
        this.children.push(element);
        return element;
    }

    addEventListener(name, callback) {
        this.listeners[name] = callback;
    }

    setAttribute(name, value) {
        this.attributes[name] = value;
    }

    replaceChildren(...elements) {
        this.children = elements;
    }

    prepend(element) {
        this.children.unshift(element);
    }
}

function createCartContext(products = [], includeSharedScript = false) {
    const elements = {
        subtotal: new MockElement('span'),
        shipping: new MockElement('span'),
        tax: new MockElement('span'),
        total: new MockElement('span'),
        cartContainer: new MockElement('div'),
        emptyCart: new MockElement('div'),
        checkoutBtn: new MockElement('button')
    };
    const document = {
        createElement: tagName => new MockElement(tagName),
        getElementById: id => elements[id],
        querySelectorAll: () => [],
        addEventListener() {}
    };
    const context = {
        window: { FRESH_MART_API_ORIGIN: 'https://api.example.test' },
        document,
        localStorage: {
            getItem: () => '[]',
            setItem() {}
        },
        fetch: async () => ({
            ok: true,
            json: async () => products
        }),
        console: { error() {} }
    };
    vm.createContext(context);
    if (includeSharedScript) {
        vm.runInContext(
            fs.readFileSync(path.join(__dirname, '..', 'script.js'), 'utf8'),
            context,
            { filename: 'script.js' }
        );
    }
    vm.runInContext(
        fs.readFileSync(path.join(__dirname, '..', 'cart.js'), 'utf8'),
        context,
        { filename: 'cart.js' }
    );
    return { context, elements };
}

function createMeasurementProduct(id, type, unit, minimum, step) {
    return {
        id,
        measurement_type: type,
        base_unit: unit,
        price_per_base_unit: '0.50',
        minimum_quantity: minimum,
        quantity_step: step,
        package_size_quantity: null,
        package_size_unit: null,
        currency: 'INR'
    };
}

function createAuthenticatedItem(type, unit, productId, quantity) {
    return {
        id: `cart-${productId}`,
        productId,
        name: 'Test product',
        quantity,
        measurement_type: type,
        base_unit: unit,
        unit_price: '0.50',
        line_total: (quantity * 0.5).toFixed(2),
        package_size_quantity: null,
        package_size_unit: null,
        isAvailable: true
    };
}

function createScriptContext() {
    const context = {
        window: { FRESH_MART_API_ORIGIN: 'https://api.example.test' },
        document: { addEventListener() {}, querySelectorAll: () => [] },
        localStorage: {
            getItem: () => '[]',
            setItem() {}
        },
        fetch: async () => {
            throw new Error('Unexpected fetch in updateQuantity test.');
        }
    };
    vm.createContext(context);
    vm.runInContext(
        fs.readFileSync(path.join(__dirname, '..', 'script.js'), 'utf8'),
        context,
        { filename: 'script.js' }
    );
    return context;
}

test('cart page loads one cache-busted copy of each runtime script in order', () => {
    const html = fs.readFileSync(
        path.join(__dirname, '..', 'cart.html'),
        'utf8'
    );
    const scriptSources = [...html.matchAll(/<script\s+src="([^"]+)"/g)]
        .map(match => match[1]);

    assert.deepEqual(scriptSources, [
        'runtime-config.js?v=20261215-1',
        'script.js?v=20261216-1',
        'cart.js?v=20261215-1'
    ]);
});

for (const scenario of [
    { type: 'WEIGHT', unit: 'g', minimum: 250, step: 250, initial: 500 },
    { type: 'VOLUME', unit: 'ml', minimum: 100, step: 250, initial: 350 }
]) {
    test(`${scenario.type} controls increment by the configured step`, async () => {
        const product = createMeasurementProduct(
            7,
            scenario.type,
            scenario.unit,
            scenario.minimum,
            scenario.step
        );
        const { context } = createCartContext([product]);
        const [item] = await context.prepareCartItems({
            mode: 'authenticated',
            items: [
                createAuthenticatedItem(
                    scenario.type,
                    scenario.unit,
                    product.id,
                    scenario.initial
                )
            ]
        });
        const cartItemElement = context.createCartItemElement(item);
        const controls = cartItemElement.children.find(
            element => element.className === 'item-quantity'
        );
        const [decreaseButton, quantityLabel, increaseButton] =
            controls.children;
        const updates = [];
        context.updateQuantity = (...args) => updates.push(args);
        context.removeFromCart = () => assert.fail('Unexpected item removal.');
        context.runCartMutation = (_button, mutation) => mutation();

        assert.equal(quantityLabel.textContent, `${scenario.initial} ${scenario.unit}`);
        assert.equal(
            cartItemElement.children[2].textContent,
            `₹${(scenario.initial * 0.5).toFixed(2)}`
        );
        increaseButton.listeners.click({ currentTarget: increaseButton });
        assert.equal(updates[0][0], item.id);
        assert.equal(
            updates[0][1],
            scenario.initial + scenario.step
        );
        assert.equal(updates[0][2].minimum_quantity, scenario.minimum);
        assert.equal(updates[0][2].quantity_step, scenario.step);

        decreaseButton.listeners.click({ currentTarget: decreaseButton });
        assert.equal(updates[1][1], scenario.initial - scenario.step);

        const [refreshedItem] = await context.prepareCartItems({
            mode: 'authenticated',
            items: [
                createAuthenticatedItem(
                    scenario.type,
                    scenario.unit,
                    product.id,
                    scenario.initial + scenario.step
                )
            ]
        });
        const refreshedElement = context.createCartItemElement(refreshedItem);
        const refreshedControls = refreshedElement.children.find(
            element => element.className === 'item-quantity'
        );
        assert.equal(
            refreshedControls.children[1].textContent,
            `${scenario.initial + scenario.step} ${scenario.unit}`
        );
        assert.equal(
            refreshedElement.children[2].textContent,
            `₹${((scenario.initial + scenario.step) * 0.5).toFixed(2)}`
        );
    });
}

test('measured decrement at minimum removes rather than sending an invalid quantity', async () => {
    const product = createMeasurementProduct(8, 'WEIGHT', 'g', 250, 250);
    const { context } = createCartContext([product]);
    const [item] = await context.prepareCartItems({
        mode: 'authenticated',
        items: [createAuthenticatedItem('WEIGHT', 'g', product.id, 250)]
    });
    const cartItemElement = context.createCartItemElement(item);
    const controls = cartItemElement.children.find(
        element => element.className === 'item-quantity'
    );
    const removed = [];
    context.updateQuantity = () => assert.fail('Invalid quantity was sent.');
    context.removeFromCart = id => removed.push(id);
    context.runCartMutation = (_button, mutation) => mutation();

    controls.children[0].listeners.click({ currentTarget: controls.children[0] });
    assert.deepEqual(removed, [item.id]);
});

test('COUNT and PACKAGE controls retain one-unit increments', () => {
    const { context } = createCartContext();
    const updates = [];
    context.updateQuantity = (...args) => updates.push(args);
    context.removeFromCart = () => assert.fail('Unexpected item removal.');
    context.runCartMutation = (_button, mutation) => mutation();

    for (const type of ['COUNT', 'PACKAGE']) {
        const item = {
            id: type,
            name: 'Test product',
            quantity: 2,
            measurement_type: type,
            unit_price: '1.00',
            lineTotalPaise: 200n,
            isAvailable: true
        };
        const controls = context.createCartItemElement(item).children.find(
            element => element.className === 'item-quantity'
        );
        controls.children[0].listeners.click({
            currentTarget: controls.children[0]
        });
        controls.children[2].listeners.click({
            currentTarget: controls.children[2]
        });
    }

    assert.deepEqual(updates.map(update => update[1]), [1, 3, 1, 3]);
});

test('cart unit rates use INR and the correct measurement rate unit', () => {
    const { context } = createCartContext();
    const scenarios = [
        { type: 'WEIGHT', price: '0.04', expected: '₹40.00/kg' },
        { type: 'VOLUME', price: '0.025', expected: '₹25.00/L' },
        { type: 'COUNT', price: '12.50', expected: '₹12.50/pc' },
        { type: 'PACKAGE', price: '80', expected: '₹80.00/pack' }
    ];

    scenarios.forEach((scenario, index) => {
        const element = context.createCartItemElement({
            id: index,
            name: 'Test product',
            quantity: 1,
            measurement_type: scenario.type,
            unit_price: scenario.price,
            lineTotalPaise: 100n,
            isAvailable: true
        });
        const displayedRate = element.children[0].children[1].textContent;
        assert.equal(displayedRate, scenario.expected);
        assert.equal(displayedRate.includes('$'), false);
    });
});

test('weight item unit price converts per-gram rate and preserves line total', () => {
    const { context } = createCartContext();
    const element = context.createCartItemElement({
        id: 'banana',
        name: 'Bananas',
        quantity: 250,
        measurement_type: 'WEIGHT',
        unit_price: '0.04',
        lineTotalPaise: 1000n,
        isAvailable: true
    });

    assert.equal(element.children[0].children[1].textContent, '₹40.00/kg');
    assert.equal(element.children[2].textContent, '₹10.00');
});

test('authenticated 250g + updates to 500g with INR pricing and summary', async () => {
    const product = createMeasurementProduct(3, 'WEIGHT', 'g', 250, 250);
    product.price_per_base_unit = '0.0400';
    const { context, elements } = createCartContext([product], true);
    const apiItem = (quantity, lineTotal) => ({
        id: 101,
        product_id: 3,
        product_name: 'Bananas',
        measurement_type: 'WEIGHT',
        base_unit: 'g',
        currency: 'INR',
        package_size_quantity: null,
        package_size_unit: null,
        unit_price: '0.0400',
        quantity,
        line_total: lineTotal,
        available_stock: 9,
        is_available: true
    });
    const initialItem = context.normalizeApiCartItem(apiItem(250, '10.00'));
    context.testCartItem = initialItem;
    vm.runInContext(
        `cartMode = 'authenticated';
         cartReady = Promise.resolve();
         cart = [testCartItem];
         cartSnapshot = { mode: 'authenticated', items: cart };`,
        context
    );
    const requests = [];
    context.sendCartMutation = async (...args) => {
        requests.push(args);
        return apiItem(500, '20.00');
    };
    const pendingMutations = [];
    context.runCartMutation = (_button, mutation) => {
        pendingMutations.push(mutation());
    };

    await context.displayCart();
    const initialElement = elements.cartContainer.children[0];
    const initialControls = initialElement.children.find(
        element => element.className === 'item-quantity'
    );
    assert.equal(initialControls.children[1].textContent, '250 g');
    assert.equal(initialElement.children[0].children[1].textContent, '₹40.00/kg');
    assert.equal(initialElement.children[2].textContent, '₹10.00');
    assert.equal(elements.subtotal.textContent, '₹10.00');
    assert.equal(elements.shipping.textContent, '₹40.00');
    assert.equal(elements.tax.textContent, '₹0.00');
    assert.equal(elements.total.textContent, '₹50.00');

    initialControls.children[2].listeners.click({
        currentTarget: initialControls.children[2]
    });
    await pendingMutations[0];
    assert.equal(requests[0][0], 'items/101/');
    assert.equal(requests[0][1], 'PATCH');
    assert.equal(requests[0][2].quantity, 500);

    await context.displayCart();
    const updatedElement = elements.cartContainer.children[0];
    const updatedControls = updatedElement.children.find(
        element => element.className === 'item-quantity'
    );
    assert.equal(updatedControls.children[1].textContent, '500 g');
    assert.equal(updatedElement.children[0].children[1].textContent, '₹40.00/kg');
    assert.equal(updatedElement.children[2].textContent, '₹20.00');
    assert.equal(elements.subtotal.textContent, '₹20.00');
    assert.equal(elements.shipping.textContent, '₹40.00');
    assert.equal(elements.tax.textContent, '₹0.00');
    assert.equal(elements.total.textContent, '₹60.00');
});

test('updateQuantity rejects off-step measured values before sending them', async () => {
    const context = createScriptContext();
    const sent = [];
    context.sendCartMutation = async (...args) => {
        sent.push(args);
        return {};
    };
    context.replaceAuthenticatedItem = () => {};
    vm.runInContext(
        `cartMode = 'authenticated';
         cartReady = Promise.resolve();
         cart = [{
             id: 'cart-7',
             measurement_type: 'WEIGHT',
             base_unit: 'g',
             quantity: 250
         }];`,
        context
    );
    const rules = {
        measurement_type: 'WEIGHT',
        base_unit: 'g',
        minimum_quantity: 250,
        quantity_step: 250
    };

    await assert.rejects(
        context.updateQuantity('cart-7', 251, rules),
        /minimum and step/
    );
    assert.equal(sent.length, 0);

    await context.updateQuantity('cart-7', 500, rules);
    assert.equal(sent[0][0], 'items/cart-7/');
    assert.equal(sent[0][1], 'PATCH');
    assert.equal(sent[0][2].quantity, 500);
});

test('COUNT and PACKAGE updateQuantity calls keep their existing unit steps', async () => {
    for (const type of ['COUNT', 'PACKAGE']) {
        const context = createScriptContext();
        const sent = [];
        context.sendCartMutation = async (...args) => {
            sent.push(args);
            return {};
        };
        context.replaceAuthenticatedItem = () => {};
        vm.runInContext(
            `cartMode = 'authenticated';
             cartReady = Promise.resolve();
             cart = [{
                 id: 'cart-1',
                 measurement_type: '${type}',
                 quantity: 1
             }];`,
            context
        );
        await context.updateQuantity('cart-1', 2);
        assert.equal(sent[0][2].quantity, 2);
    }
});

test('empty or wholly invalid carts show zero for every summary amount', async () => {
    const { context, elements } = createCartContext();
    context.getCartSnapshot = async () => ({
        mode: 'authenticated',
        items: []
    });
    await context.displayCart();
    for (const id of ['subtotal', 'shipping', 'tax', 'total']) {
        assert.equal(elements[id].textContent, '₹0.00');
    }

    context.getCartSnapshot = async () => ({
        mode: 'authenticated',
        items: [{
            id: 'cart-invalid',
            name: 'Invalid price',
            quantity: 1,
            unit_price: '1.00',
            line_total: 'invalid',
            isAvailable: true
        }]
    });
    await context.displayCart();
    for (const id of ['subtotal', 'shipping', 'tax', 'total']) {
        assert.equal(elements[id].textContent, '₹0.00');
    }
});

test('valid carts retain the shipping threshold and zero tax', () => {
    const { context, elements } = createCartContext();
    context.displayCartSummary(49899n, true);
    assert.equal(elements.shipping.textContent, '₹40.00');
    assert.equal(elements.tax.textContent, '₹0.00');
    assert.equal(elements.total.textContent, '₹538.99');

    context.displayCartSummary(49900n, true);
    assert.equal(elements.shipping.textContent, 'Free');
    assert.equal(elements.tax.textContent, '₹0.00');
    assert.equal(elements.total.textContent, '₹499.00');
});
