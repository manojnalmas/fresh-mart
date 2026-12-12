const PRODUCTS_API_URL = 'http://127.0.0.1:8000/api/v1/products/';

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

    const priceValue = apiProduct.price;
    const price = typeof priceValue === 'number'
        ? priceValue
        : typeof priceValue === 'string' && priceValue.trim()
            ? Number(priceValue)
            : NaN;
    if (!Number.isFinite(price) || price <= 0) {
        throw new Error('The Products API returned an invalid product price.');
    }

    if (
        typeof apiProduct.name !== 'string' ||
        typeof apiProduct.category_name !== 'string' ||
        typeof apiProduct.category_slug !== 'string'
    ) {
        throw new Error('The Products API returned incomplete product details.');
    }

    return {
        id,
        name: apiProduct.name,
        price,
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

    if (!product.imageUrl) {
        showEmojiFallback();
        return imageContainer;
    }

    const image = document.createElement('img');
    image.alt = product.name;
    image.loading = 'lazy';
    image.addEventListener('error', showEmojiFallback, { once: true });
    image.src = product.imageUrl;
    imageContainer.appendChild(image);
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
        price.textContent = `$${product.price.toFixed(2)}`;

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
                addToCart(selectedProduct);
            }
        });

        productInfo.append(price, addButton);
        card.append(
            createProductImage(product),
            name,
            category,
            productInfo
        );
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
