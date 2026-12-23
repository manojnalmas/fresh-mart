function createCartTextElement(tagName, className, text) {
    const element = document.createElement(tagName);
    if (className) {
        element.className = className;
    }
    element.textContent = text;
    return element;
}

function showCartMessage(container, message, role) {
    const messageElement = createCartTextElement(
        'p',
        'empty-message',
        message
    );
    messageElement.setAttribute('role', role);
    container.replaceChildren(messageElement);
}

const CART_PRODUCTS_API_URL =
    `${window.FRESH_MART_API_ORIGIN}/api/v1/products/`;
const productMeasurementUnits = {
    WEIGHT: 'g',
    VOLUME: 'ml',
    COUNT: 'pc',
    PACKAGE: 'pack'
};
const productMeasurementFields = [
    'measurement_type',
    'base_unit',
    'price_per_base_unit',
    'minimum_quantity',
    'quantity_step',
    'package_size_quantity',
    'package_size_unit'
];

function parseCartDecimal(value) {
    const text = typeof value === 'string'
        ? value.trim()
        : typeof value === 'number' && Number.isFinite(value)
            ? String(value)
            : '';
    const match = /^(\d+)(?:\.(\d+))?$/.exec(text);
    if (!match) {
        return null;
    }

    const fraction = match[2] || '';
    return {
        coefficient: BigInt(`${match[1]}${fraction}`),
        scale: fraction.length,
        integer: match[1],
        fraction
    };
}

function cartDecimalToPaise(value, multiplier = 1) {
    const decimal = parseCartDecimal(value);
    if (
        !decimal ||
        !Number.isSafeInteger(multiplier) ||
        multiplier < 0
    ) {
        return null;
    }

    const denominator = 10n ** BigInt(decimal.scale);
    const numerator = decimal.coefficient * BigInt(multiplier) * 100n;
    return (numerator + denominator / 2n) / denominator;
}

function formatCartPaise(paise) {
    if (typeof paise !== 'bigint' || paise < 0n) {
        return 'Price unavailable';
    }

    const rupees = paise / 100n;
    const fraction = String(paise % 100n).padStart(2, '0');
    return `₹${new Intl.NumberFormat('en-IN').format(rupees)}.${fraction}`;
}

function formatCartUnitPrice(amount, multiplier = 1) {
    const decimal = parseCartDecimal(amount);
    if (!decimal || decimal.coefficient <= 0n) {
        return 'Price unavailable';
    }

    const paise = cartDecimalToPaise(amount, multiplier);
    if (paise === null) {
        return 'Price unavailable';
    }
    return formatCartPaise(paise);
}

function positiveCartInteger(value) {
    const parsed = typeof value === 'number'
        ? value
        : typeof value === 'string' && /^\d+$/.test(value)
            ? Number(value)
            : NaN;
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

function getProductMeasurementConfiguration(product) {
    const configuration = Object.fromEntries(
        [...productMeasurementFields, 'currency'].map(field => [
            field,
            product[field] ?? null
        ])
    );
    const isConfigured = productMeasurementFields.some(
        field => configuration[field] !== null
    );

    if (!isConfigured) {
        return { isConfigured: false, isValid: true, ...configuration };
    }

    const type = configuration.measurement_type;
    const price = parseCartDecimal(configuration.price_per_base_unit);
    const minimumQuantity = positiveCartInteger(
        configuration.minimum_quantity
    );
    const quantityStep = positiveCartInteger(configuration.quantity_step);
    const validPackage =
        type === 'PACKAGE'
            ? positiveCartInteger(configuration.package_size_quantity) !== null &&
                ['g', 'ml', 'pc'].includes(configuration.package_size_unit)
            : configuration.package_size_quantity === null &&
                configuration.package_size_unit === null;

    return {
        ...configuration,
        isConfigured: true,
        isValid: Boolean(
            productMeasurementUnits[type] &&
            configuration.base_unit === productMeasurementUnits[type] &&
            price &&
            price.coefficient > 0n &&
            minimumQuantity !== null &&
            quantityStep !== null &&
            configuration.currency === 'INR' &&
            validPackage
        ),
        minimumQuantity,
        quantityStep
    };
}

function isValidMeasuredCartQuantity(quantity, configuration) {
    return Number.isSafeInteger(quantity) &&
        quantity >= configuration.minimumQuantity &&
        (quantity - configuration.minimumQuantity) %
            configuration.quantityStep === 0;
}

function formatCartQuantity(item) {
    if (item.measurement_type === 'WEIGHT') {
        return item.quantity >= 1000
            ? `${item.quantity / 1000} kg`
            : `${item.quantity} g`;
    }
    if (item.measurement_type === 'VOLUME') {
        return item.quantity >= 1000
            ? `${item.quantity / 1000} L`
            : `${item.quantity} ml`;
    }
    if (item.measurement_type === 'COUNT') {
        return `${item.quantity} ${item.quantity === 1 ? 'piece' : 'pieces'}`;
    }
    if (item.measurement_type === 'PACKAGE') {
        return `${item.quantity} ${item.quantity === 1 ? 'pack' : 'packs'}`;
    }
    return `${item.quantity} each`;
}

function getCartUnitLabel(item) {
    if (item.measurement_type === 'WEIGHT') {
        return '/kg';
    }
    if (item.measurement_type === 'VOLUME') {
        return '/L';
    }
    if (item.measurement_type === 'COUNT') {
        return '/pc';
    }
    if (item.measurement_type === 'PACKAGE') {
        return '/pack';
    }
    return ' each';
}

function getCartUnitPriceMultiplier(item) {
    return ['WEIGHT', 'VOLUME'].includes(item.measurement_type) ? 1000 : 1;
}

async function loadGuestProductCatalog() {
    const response = await fetch(CART_PRODUCTS_API_URL, {
        headers: { Accept: 'application/json' }
    });
    if (!response.ok) {
        throw new Error(
            `Products API returned ${response.status} while verifying guest-cart prices.`
        );
    }

    const payload = await response.json();
    const products = Array.isArray(payload)
        ? payload
        : payload && Array.isArray(payload.results)
            ? payload.results
            : null;
    if (!products) {
        throw new Error('The Products API returned an invalid product list.');
    }

    return new Map(products
        .filter(product =>
            product &&
            (typeof product.id === 'number' || typeof product.id === 'string')
        )
        .map(product => [String(product.id), product]));
}

function makeUnpricedGuestCartItem(item, message) {
    return {
        ...item,
        requiresReAdd: true,
        staleMessage: message,
        unit_price: null,
        line_total: null,
        lineTotalPaise: null
    };
}

function reconcileGuestCartItem(item, product) {
    if (!product) {
        return makeUnpricedGuestCartItem(
            item,
            'Current product details could not be verified. Remove and re-add this product.'
        );
    }

    const configuration = getProductMeasurementConfiguration(product);
    const hasMeasurementSnapshot =
        Object.prototype.hasOwnProperty.call(item, 'measurement_type');
    const savedType = hasMeasurementSnapshot
        ? item.measurement_type
        : null;
    const quantity = Number(item.quantity);

    if (!configuration.isConfigured) {
        if (hasMeasurementSnapshot && savedType !== null) {
            return makeUnpricedGuestCartItem(
                item,
                'Product measurement settings changed. Remove and re-add this product.'
            );
        }

        const lineTotalPaise = cartDecimalToPaise(item.price, quantity);
        if (lineTotalPaise === null) {
            return makeUnpricedGuestCartItem(
                item,
                'Current price could not be verified. Remove and re-add this product.'
            );
        }

        return {
            ...item,
            measurement_type: null,
            base_unit: null,
            currency: product.currency ?? null,
            unit_price: item.price,
            line_total: formatCartPaise(lineTotalPaise),
            lineTotalPaise,
            requiresReAdd: false
        };
    }

    if (!configuration.isValid) {
        return makeUnpricedGuestCartItem(
            item,
            'Current measurement settings are invalid. Remove and re-add this product.'
        );
    }

    const type = configuration.measurement_type;
    const isWeightOrVolume = type === 'WEIGHT' || type === 'VOLUME';
    const hasUnitMismatch = isWeightOrVolume
        ? !hasMeasurementSnapshot ||
            savedType !== type ||
            item.base_unit !== configuration.base_unit
        : hasMeasurementSnapshot &&
            savedType !== null &&
            (
                savedType !== type ||
                item.base_unit !== configuration.base_unit
            );
    if (hasUnitMismatch) {
        return makeUnpricedGuestCartItem(
            item,
            isWeightOrVolume && !hasMeasurementSnapshot
                ? `This saved quantity has no recorded ${configuration.base_unit} unit. Remove and re-add this product with a valid quantity.`
                : 'Product measurement settings changed. Remove and re-add this product.'
        );
    }
    if (!isValidMeasuredCartQuantity(quantity, configuration)) {
        return makeUnpricedGuestCartItem(
            item,
            'This saved quantity does not meet the current minimum and step. Remove and re-add this product with a valid quantity.'
        );
    }

    const lineTotalPaise = cartDecimalToPaise(
        configuration.price_per_base_unit,
        quantity
    );
    if (lineTotalPaise === null) {
        return makeUnpricedGuestCartItem(
            item,
            'Current price could not be verified. Remove and re-add this product.'
        );
    }

    return {
        ...item,
        measurement_type: type,
        base_unit: configuration.base_unit,
        minimum_quantity: configuration.minimumQuantity,
        quantity_step: configuration.quantityStep,
        currency: configuration.currency,
        unit_price: configuration.price_per_base_unit,
        line_total: formatCartPaise(lineTotalPaise),
        lineTotalPaise,
        package_size_quantity: configuration.package_size_quantity,
        package_size_unit: configuration.package_size_unit,
        priceNotice: 'Price shown uses the current catalog rate.',
        requiresReAdd: false
    };
}

async function prepareCartItems(snapshot) {
    if (snapshot.mode === 'guest' && snapshot.items.length > 0) {
        let productsById;
        try {
            productsById = await loadGuestProductCatalog();
        } catch (error) {
            console.error(
                'Unable to verify guest-cart product details.',
                error
            );
            return snapshot.items.map(item =>
                makeUnpricedGuestCartItem(
                    item,
                    'Current product details could not be verified. Remove this product or try again when online.'
                )
            );
        }
        return snapshot.items.map(item =>
            reconcileGuestCartItem(
                item,
                productsById.get(String(item.id))
            )
        );
    }

    const measuredItems = snapshot.items.filter(item =>
        ['WEIGHT', 'VOLUME'].includes(item.measurement_type)
    );
    if (measuredItems.length === 0) {
        return snapshot.items.map(item => ({
            ...item,
            lineTotalPaise: cartDecimalToPaise(item.line_total)
        }));
    }

    let productsById;
    try {
        productsById = await loadGuestProductCatalog();
    } catch (error) {
        console.error(
            'Unable to verify measured-cart quantity rules.',
            error
        );
        return snapshot.items.map(item => ({
            ...item,
            lineTotalPaise: cartDecimalToPaise(item.line_total),
            ...(['WEIGHT', 'VOLUME'].includes(item.measurement_type)
                ? {
                    quantityControlError:
                        'Current quantity rules could not be verified. Try again when online.'
                }
                : {})
        }));
    }

    return snapshot.items.map(item => {
        const lineTotalPaise = cartDecimalToPaise(item.line_total);
        if (!['WEIGHT', 'VOLUME'].includes(item.measurement_type)) {
            return { ...item, lineTotalPaise };
        }

        const product = productsById.get(String(item.productId));
        const configuration = product
            ? getProductMeasurementConfiguration(product)
            : null;
        if (
            !configuration ||
            !configuration.isValid ||
            configuration.measurement_type !== item.measurement_type ||
            configuration.base_unit !== item.base_unit
        ) {
            return {
                ...item,
                lineTotalPaise,
                quantityControlError:
                    'Current quantity rules do not match this cart item. Remove and re-add this product.'
            };
        }

        return {
            ...item,
            minimum_quantity: configuration.minimumQuantity,
            quantity_step: configuration.quantityStep,
            lineTotalPaise
        };
    });
}

function createQuantityButton(label, action) {
    const button = document.createElement('button');
    button.className = 'quantity-btn';
    button.type = 'button';
    button.textContent = label;
    button.addEventListener('click', action);
    return button;
}

async function runCartMutation(button, mutation) {
    button.disabled = true;
    try {
        await mutation();
        await displayCart();
    } catch (error) {
        console.error('Unable to update the cart.', error);
        const container = document.getElementById('cartContainer');
        const message = createCartTextElement(
            'p',
            'empty-message',
            error.message || 'Unable to update the cart.'
        );
        message.setAttribute('role', 'alert');
        container.prepend(message);
        button.disabled = false;
    }
}

function createCartItemElement(item) {
    const cartItem = document.createElement('div');
    cartItem.className = 'cart-item';

    const details = document.createElement('div');
    details.className = 'item-details';
    details.append(createCartTextElement('div', 'item-name', item.name));

    if (item.requiresReAdd) {
        const staleMessage = createCartTextElement(
            'div',
            'item-price',
            item.staleMessage
        );
        staleMessage.setAttribute('role', 'alert');
        details.append(staleMessage);
    } else {
        details.append(
            createCartTextElement(
                'div',
                'item-price',
                `${formatCartUnitPrice(
                    item.unit_price,
                    getCartUnitPriceMultiplier(item)
                )}${getCartUnitLabel(item)}`
            )
        );
        if (
            item.measurement_type === 'PACKAGE' &&
            item.package_size_quantity !== null &&
            item.package_size_unit
        ) {
            details.append(
                createCartTextElement(
                    'div',
                    'item-price',
                    `Pack size: ${item.package_size_quantity} ${item.package_size_unit}`
                )
            );
        }
        if (item.priceNotice) {
            details.append(
                createCartTextElement(
                    'div',
                    'item-price',
                    item.priceNotice
                )
            );
        }
    }

    if (item.isAvailable === false) {
        details.append(
            createCartTextElement(
                'div',
                'item-price',
                'Currently unavailable'
            )
        );
    }

    const quantityControls = document.createElement('div');
    quantityControls.className = 'item-quantity';
    if (item.requiresReAdd) {
        quantityControls.append(
            createCartTextElement(
                'span',
                '',
                `Saved quantity: ${item.quantity} (unit not verified)`
            )
        );
    } else if (['WEIGHT', 'VOLUME'].includes(item.measurement_type)) {
        const minimumQuantity = positiveCartInteger(item.minimum_quantity);
        const quantityStep = positiveCartInteger(item.quantity_step);
        const hasValidRules =
            minimumQuantity !== null &&
            quantityStep !== null &&
            isValidMeasuredCartQuantity(item.quantity, {
                minimumQuantity,
                quantityStep
            });
        const quantityLabel = createCartTextElement(
            'span',
            '',
            formatCartQuantity(item)
        );

        if (hasValidRules) {
            const decreaseButton = createQuantityButton('-', event => {
                runCartMutation(event.currentTarget, () =>
                    item.quantity - quantityStep < minimumQuantity
                        ? removeFromCart(item.id)
                        : updateQuantity(
                            item.id,
                            item.quantity - quantityStep,
                            item
                        )
                );
            });
            const increaseButton = createQuantityButton('+', event => {
                runCartMutation(event.currentTarget, () =>
                    updateQuantity(
                        item.id,
                        item.quantity + quantityStep,
                        item
                    )
                );
            });
            if (!Number.isSafeInteger(item.quantity + quantityStep)) {
                increaseButton.disabled = true;
            }
            quantityControls.append(
                decreaseButton,
                quantityLabel,
                increaseButton
            );
        } else {
            quantityControls.append(quantityLabel);
            const quantityRuleMessage = createCartTextElement(
                'span',
                'item-price',
                item.quantityControlError ||
                    'This quantity does not match the current minimum and step. Remove and re-add this product.'
            );
            quantityRuleMessage.setAttribute('role', 'alert');
            details.append(quantityRuleMessage);
        }
    } else {
        quantityControls.append(
            createQuantityButton('-', event => {
                runCartMutation(event.currentTarget, () =>
                    updateQuantity(item.id, item.quantity - 1)
                );
            }),
            createCartTextElement(
                'span',
                '',
                formatCartQuantity(item)
            ),
            createQuantityButton('+', event => {
                runCartMutation(event.currentTarget, () =>
                    updateQuantity(item.id, item.quantity + 1)
                );
            })
        );
    }

    const lineTotal = createCartTextElement(
        'div',
        '',
        item.lineTotalPaise === null
            ? 'Price unavailable'
            : formatCartPaise(item.lineTotalPaise)
    );
    lineTotal.style.fontWeight = 'bold';
    lineTotal.style.color = '#2ecc71';

    const removeButton = document.createElement('button');
    removeButton.className = 'remove-btn';
    removeButton.type = 'button';
    removeButton.textContent = 'Remove';
    removeButton.addEventListener('click', event => {
        runCartMutation(event.currentTarget, () =>
            removeFromCart(item.id)
        );
    });

    cartItem.append(details, quantityControls, lineTotal, removeButton);
    return cartItem;
}

function displayCartSummary(subtotalPaise, hasValidItems) {
    if (typeof subtotalPaise !== 'bigint' || subtotalPaise < 0n) {
        throw new Error('Cart subtotal must be a non-negative paise amount.');
    }

    const shippingPaise =
        hasValidItems && subtotalPaise < 49900n ? 4000n : 0n;
    const taxPaise = 0n;
    const totalPaise = subtotalPaise + shippingPaise + taxPaise;

    document.getElementById('subtotal').textContent =
        formatCartPaise(subtotalPaise);
    document.getElementById('shipping').textContent =
        shippingPaise === 0n && hasValidItems
            ? 'Free'
            : formatCartPaise(shippingPaise);
    document.getElementById('tax').textContent = formatCartPaise(taxPaise);
    document.getElementById('total').textContent =
        formatCartPaise(totalPaise);
}

async function displayCart() {
    const cartContainer = document.getElementById('cartContainer');
    const emptyCart = document.getElementById('emptyCart');
    const checkoutButton = document.getElementById('checkoutBtn');

    emptyCart.style.display = 'none';
    checkoutButton.disabled = true;
    showCartMessage(cartContainer, 'Loading cart...', 'status');

    let snapshot;
    let items;
    try {
        snapshot = await getCartSnapshot();
        items = await prepareCartItems(snapshot);
    } catch (error) {
        console.error('Unable to load the cart.', error);
        showCartMessage(
            cartContainer,
            error.message || 'Unable to load the cart. Please try again.',
            'alert'
        );
        displayCartSummary(0n, false);
        return;
    }

    cartContainer.replaceChildren();
    if (items.length === 0) {
        emptyCart.style.display = 'block';
        displayCartSummary(0n, false);
        return;
    }

    checkoutButton.disabled = false;
    items.forEach(item => {
        cartContainer.appendChild(createCartItemElement(item));
    });
    const validItems = items.filter(
        item => typeof item.lineTotalPaise === 'bigint'
    );
    const subtotalPaise = validItems.reduce(
        (subtotal, item) =>
            subtotal + item.lineTotalPaise,
        0n
    );
    displayCartSummary(subtotalPaise, validItems.length > 0);
}

document.addEventListener('DOMContentLoaded', () => {
    displayCart();
});
