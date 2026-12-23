const PRODUCTS_API_URL = `${window.FRESH_MART_API_ORIGIN}/api/v1/products/`;

const productEmojiFallbacks = new Map([
    ['Fresh Apples', '🍎'],
    ['Fresh Oranges', '🍊'],
    ['Bananas', '🍌'],
    ['Strawberries', '🍓'],
    ['Blueberries', '🫐'],
    ['Watermelon', '🍉'],
    ['Organic Lettuce', '🥬'],
    ['Carrots', '🥕'],
    ['Broccoli', '🥦'],
    ['Bell Peppers', '🫑'],
    ['Tomatoes', '🍅'],
    ['Potatoes', '🥔'],
    ['Milk (1L)', '🥛'],
    ['Cheddar Cheese', '🧀'],
    ['Yogurt', '🥛'],
    ['Butter', '🧈'],
    ['Eggs (12pc)', '🥚'],
    ['Cream', '🥛'],
    ['Bread', '🍞'],
    ['Pasta', '🍝'],
    ['Rice', '🍚'],
    ['Olive Oil', '🫒'],
    ['Cereal', '🥣'],
    ['Coffee', '☕']
]);

let products = [];
let currentCategory = 'all';
let currentSearchTerm = '';
const MAX_QUANTITY_OPTIONS = 4;

const measurementFieldNames = [
    'measurement_type',
    'base_unit',
    'price_per_base_unit',
    'minimum_quantity',
    'quantity_step',
    'package_size_quantity',
    'package_size_unit'
];

const measurementTypes = {
    WEIGHT: {
        baseUnit: 'g',
        quantityUnit: 'g',
        rateUnit: 'kg',
        rateMultiplier: 1000
    },
    VOLUME: {
        baseUnit: 'ml',
        quantityUnit: 'ml',
        rateUnit: 'L',
        rateMultiplier: 1000
    },
    COUNT: {
        baseUnit: 'pc',
        quantityUnit: 'pc',
        rateUnit: 'pc',
        rateMultiplier: 1
    },
    PACKAGE: {
        baseUnit: 'pack',
        quantityUnit: 'pack',
        rateUnit: 'pack',
        rateMultiplier: 1
    }
};

function positiveInteger(value) {
    const parsed = typeof value === 'number'
        ? value
        : typeof value === 'string' && /^\d+$/.test(value)
            ? Number(value)
            : NaN;
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

function parseDecimal(value) {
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
        scale: fraction.length
    };
}

function decimalToMinorUnits(value, multiplier) {
    const decimal = parseDecimal(value);
    if (!decimal || decimal.coefficient <= 0n) {
        return null;
    }

    const denominator = 10n ** BigInt(decimal.scale);
    const numerator = decimal.coefficient * BigInt(multiplier) * 100n;
    return (numerator + denominator / 2n) / denominator;
}

function formatInr(minorUnits) {
    if (minorUnits === null || minorUnits < 0n) {
        return 'Price unavailable';
    }

    const rupees = minorUnits / 100n;
    const paise = String(minorUnits % 100n).padStart(2, '0');
    return `₹${new Intl.NumberFormat('en-IN').format(rupees)}.${paise}`;
}

function isValidQuantity(product, quantity) {
    return Number.isSafeInteger(quantity) &&
        quantity >= product.minimumQuantity &&
        (quantity - product.minimumQuantity) % product.quantityStep === 0;
}

function getQuantityOptions(product) {
    const options = [];
    for (let index = 0; index < MAX_QUANTITY_OPTIONS; index += 1) {
        const quantity = product.minimumQuantity +
            product.quantityStep * index;
        if (!Number.isSafeInteger(quantity)) {
            break;
        }

        let label;
        if (product.measurement_type === 'WEIGHT') {
            label = quantity >= 1000
                ? `${quantity / 1000} kg`
                : `${quantity} g`;
        } else if (product.measurement_type === 'VOLUME') {
            label = quantity >= 1000
                ? `${quantity / 1000} L`
                : `${quantity} ml`;
        } else if (product.measurement_type === 'COUNT') {
            label = `${quantity} ${quantity === 1 ? 'piece' : 'pieces'}`;
        } else {
            label = `${quantity} ${quantity === 1 ? 'pack' : 'packs'}`;
        }

        options.push({ quantity, label });
    }

    return options;
}

function getEstimatedPriceText(product, quantity) {
    if (!isValidQuantity(product, quantity)) {
        return 'Enter a valid quantity to see the estimated price.';
    }

    const amount = decimalToMinorUnits(
        product.price_per_base_unit,
        quantity
    );
    return `Estimated price for ${quantity} ${product.quantityUnit}: ${formatInr(amount)}`;
}

function getSafeImageUrl(imageUrl) {
    if (typeof imageUrl !== 'string' || !imageUrl.trim()) {
        return null;
    }

    try {
        const url = new URL(imageUrl.trim(), PRODUCTS_API_URL);
        if (url.protocol !== 'http:' && url.protocol !== 'https:') {
            return null;
        }
        return url.href;
    } catch {
        return null;
    }
}

function normalizeProduct(apiProduct) {
    if (!apiProduct || typeof apiProduct !== 'object') {
        throw new Error('The Products API returned an invalid product.');
    }

    const id = apiProduct.id;
    if (
        (typeof id !== 'number' && typeof id !== 'string') ||
        String(id).trim() === ''
    ) {
        throw new Error('The Products API returned a product without an ID.');
    }

    if (
        typeof apiProduct.name !== 'string' ||
        typeof apiProduct.category_name !== 'string' ||
        typeof apiProduct.category_slug !== 'string'
    ) {
        throw new Error('The Products API returned incomplete product details.');
    }

    const measurementFields = Object.fromEntries([
        ...measurementFieldNames,
        'currency'
    ].map(field => [field, apiProduct[field] ?? null]));
    const isConfigured = measurementFieldNames.some(
        field => measurementFields[field] !== null
    );
    let price;

    if (isConfigured) {
        const type = measurementTypes[measurementFields.measurement_type];
        const configuredPrice = parseDecimal(
            measurementFields.price_per_base_unit
        );
        const minimumQuantity = positiveInteger(
            measurementFields.minimum_quantity
        );
        const quantityStep = positiveInteger(
            measurementFields.quantity_step
        );
        const packageQuantity = measurementFields.package_size_quantity;
        const packageUnit = measurementFields.package_size_unit;

        if (
            !type ||
            measurementFields.base_unit !== type.baseUnit ||
            !configuredPrice ||
            configuredPrice.coefficient <= 0n ||
            minimumQuantity === null ||
            quantityStep === null ||
            measurementFields.currency !== 'INR' ||
            (measurementFields.measurement_type === 'PACKAGE'
                ? positiveInteger(packageQuantity) === null ||
                    !['g', 'ml', 'pc'].includes(packageUnit)
                : packageQuantity !== null || packageUnit !== null)
        ) {
            throw new Error(
                'The Products API returned an invalid measurement configuration.'
            );
        }

        price = Number(measurementFields.price_per_base_unit);
        if (!Number.isFinite(price) || price <= 0) {
            throw new Error('The Products API returned an invalid product price.');
        }
    } else {
        const legacyPrice = parseDecimal(apiProduct.price);
        if (!legacyPrice || legacyPrice.coefficient <= 0n) {
            throw new Error('The Products API returned an invalid product price.');
        }
        price = Number(apiProduct.price);
        if (!Number.isFinite(price) || price <= 0) {
            throw new Error('The Products API returned an invalid product price.');
        }
    }

    const type = isConfigured
        ? measurementTypes[measurementFields.measurement_type]
        : null;
    return {
        id,
        name: apiProduct.name,
        price,
        isConfigured,
        ...(type ? {
            quantityUnit: type.quantityUnit,
            rateUnit: type.rateUnit,
            rateMultiplier: type.rateMultiplier,
            minimumQuantity: positiveInteger(
                measurementFields.minimum_quantity
            ),
            quantityStep: positiveInteger(
                measurementFields.quantity_step
            )
        } : {}),
        ...measurementFields,
        categoryName: apiProduct.category_name,
        categorySlug: apiProduct.category_slug,
        imageUrl: getSafeImageUrl(apiProduct.image_url),
        emoji: productEmojiFallbacks.get(apiProduct.name) || '🛒'
    };
}

function showProductsMessage(message, role) {
    const container = document.getElementById('productsContainer');
    const messageElement = document.createElement('p');
    messageElement.className = 'empty-message';
    messageElement.setAttribute('role', role);
    messageElement.textContent = message;
    container.replaceChildren(messageElement);
}

function createProductImage(product) {
    const imageContainer = document.createElement('div');
    imageContainer.className = 'product-image';

    const showEmojiFallback = () => {
        const fallback = document.createElement('span');
        fallback.textContent = product.emoji;
        imageContainer.replaceChildren(fallback);
    };

    const mappedImageUrl = window.FRESH_MART_PRODUCT_IMAGES instanceof Map
        ? window.FRESH_MART_PRODUCT_IMAGES.get(
            product.name.trim().toLowerCase()
        )
        : null;
    const imageSources = [
        product.imageUrl,
        getSafeImageUrl(mappedImageUrl)
    ].filter((url, index, sources) => (
        url && sources.indexOf(url) === index
    ));

    if (imageSources.length === 0) {
        showEmojiFallback();
        return imageContainer;
    }

    const image = document.createElement('img');
    image.alt = product.name;
    image.loading = 'lazy';
    let imageSourceIndex = 0;
    const tryNextImage = () => {
        if (imageSourceIndex < imageSources.length) {
            image.src = imageSources[imageSourceIndex];
            imageSourceIndex += 1;
        } else {
            showEmojiFallback();
        }
    };
    image.addEventListener('error', tryNextImage);
    imageContainer.appendChild(image);
    tryNextImage();
    return imageContainer;
}

function displayProducts(productsToDisplay = products) {
    const container = document.getElementById('productsContainer');
    container.replaceChildren();

    if (productsToDisplay.length === 0) {
        showProductsMessage('No products found.', 'status');
        return;
    }

    productsToDisplay.forEach(product => {
        const card = document.createElement('div');
        card.className = 'product-card';
        card.dataset.productId = String(product.id);

        const name = document.createElement('h3');
        name.textContent = product.name;

        const category = document.createElement('p');
        category.textContent = product.categoryName;

        const productInfo = document.createElement('div');
        productInfo.className = 'product-info';

        const price = document.createElement('span');
        price.className = 'price';
        if (product.isConfigured) {
            const rate = decimalToMinorUnits(
                product.price_per_base_unit,
                product.rateMultiplier
            );
            price.textContent = `${formatInr(rate)}/${product.rateUnit}`;
        } else {
            price.textContent = formatInr(
                decimalToMinorUnits(product.price, 1)
            );
        }

        const addButton = document.createElement('button');
        addButton.className = 'btn btn-small';
        addButton.type = 'button';
        addButton.dataset.productId = String(product.id);
        addButton.textContent = 'Add to Cart';
        addButton.addEventListener('click', () => {
            const selectedProduct = products.find(
                item => String(item.id) === addButton.dataset.productId
            );
            if (selectedProduct) {
                if (!selectedProduct.isConfigured) {
                    addToCart(selectedProduct);
                    return;
                }

                const quantity = Number(quantitySelect.value);
                if (!isValidQuantity(selectedProduct, quantity)) {
                    quantitySelect.setCustomValidity(
                        'Choose a quantity that meets the minimum and step.'
                    );
                    quantitySelect.reportValidity();
                    return;
                }

                addToCart(selectedProduct, quantity);
            }
        });

        let quantitySelect = null;
        if (product.isConfigured) {
            const quantityControl = document.createElement('div');
            quantityControl.className = 'product-quantity';

            const quantityLabel = document.createElement('label');
            quantityLabel.htmlFor = `product-quantity-${product.id}`;
            quantityLabel.textContent = 'Quantity';

            quantitySelect = document.createElement('select');
            quantitySelect.id = quantityLabel.htmlFor;
            quantitySelect.className = 'product-quantity-select';
            quantitySelect.required = true;
            quantitySelect.setAttribute(
                'aria-label',
                `${product.name} quantity`
            );

            const quantityOptions = getQuantityOptions(product);
            quantityOptions.forEach(optionValue => {
                const option = document.createElement('option');
                option.value = String(optionValue.quantity);
                option.textContent = optionValue.label;
                quantitySelect.appendChild(option);
            });
            quantitySelect.value = String(quantityOptions[0].quantity);

            const estimate = document.createElement('p');
            estimate.className = 'estimated-price';
            estimate.setAttribute('aria-live', 'polite');

            quantitySelect.addEventListener('change', () => {
                quantitySelect.setCustomValidity('');
                estimate.textContent = getEstimatedPriceText(
                    product,
                    Number(quantitySelect.value)
                );
            });

            quantityControl.append(quantityLabel, quantitySelect);
            if (product.measurement_type === 'PACKAGE') {
                const packageSize = document.createElement('p');
                packageSize.className = 'package-size';
                packageSize.textContent =
                    `Package size: ${product.package_size_quantity} ${product.package_size_unit}`;
                quantityControl.appendChild(packageSize);
            }
            estimate.textContent = getEstimatedPriceText(
                product,
                product.minimumQuantity
            );
            quantityControl.appendChild(estimate);
            card.append(
                createProductImage(product),
                name,
                category,
                quantityControl,
                productInfo
            );
        } else {
            card.append(
                createProductImage(product),
                name,
                category,
                productInfo
            );
        }

        productInfo.append(price, addButton);
        container.appendChild(card);
    });
}

function getFilteredProducts() {
    const categoryFiltered = currentCategory === 'all'
        ? products
        : products.filter(
            product => product.categorySlug === currentCategory
        );

    if (!currentSearchTerm) {
        return categoryFiltered;
    }

    return categoryFiltered.filter(product => (
        product.name.toLowerCase().includes(currentSearchTerm)
    ));
}

function filterCategory(category, button) {
    currentCategory = category;

    document.querySelectorAll('.category-btn').forEach(categoryButton => {
        categoryButton.classList.remove('active');
    });
    if (button) {
        button.classList.add('active');
    }

    displayProducts(getFilteredProducts());
}

function searchProducts(query) {
    currentSearchTerm = query.trim().toLowerCase();
    displayProducts(getFilteredProducts());
}

async function loadProducts() {
    showProductsMessage('Loading products...', 'status');

    try {
        const response = await fetch(PRODUCTS_API_URL, {
            headers: { Accept: 'application/json' }
        });
        if (!response.ok) {
            throw new Error(`Products API returned ${response.status}.`);
        }

        const payload = await response.json();
        const apiProducts = Array.isArray(payload)
            ? payload
            : payload && Array.isArray(payload.results)
                ? payload.results
                : null;
        if (!apiProducts) {
            throw new Error('The Products API returned an invalid response.');
        }

        products = apiProducts.map(normalizeProduct);
        displayProducts(getFilteredProducts());
    } catch (error) {
        console.error('Unable to load products from the API.', error);
        showProductsMessage(
            'Unable to load products. Please try again later.',
            'alert'
        );
    }
}

document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('.category-btn').forEach(button => {
        button.addEventListener('click', () => {
            filterCategory(button.dataset.category, button);
        });
    });

    const searchInput = document.getElementById('searchInput');
    if (searchInput) {
        searchInput.addEventListener('input', event => {
            searchProducts(event.currentTarget.value);
        });
    }

    loadProducts();
});
