// Product database
const products = [
    // Fruits
    { id: 1, name: 'Fresh Apples', price: 3.99, category: 'fruits', emoji: '🍎' },
    { id: 2, name: 'Fresh Oranges', price: 4.49, category: 'fruits', emoji: '🍊' },
    { id: 3, name: 'Bananas', price: 2.49, category: 'fruits', emoji: '🍌' },
    { id: 4, name: 'Strawberries', price: 5.99, category: 'fruits', emoji: '🍓' },
    { id: 5, name: 'Blueberries', price: 6.99, category: 'fruits', emoji: '🫐' },
    { id: 6, name: 'Watermelon', price: 7.99, category: 'fruits', emoji: '🍉' },
    
    // Vegetables
    { id: 7, name: 'Organic Lettuce', price: 2.49, category: 'vegetables', emoji: '🥬' },
    { id: 8, name: 'Carrots', price: 1.99, category: 'vegetables', emoji: '🥕' },
    { id: 9, name: 'Broccoli', price: 2.99, category: 'vegetables', emoji: '🥦' },
    { id: 10, name: 'Bell Peppers', price: 3.49, category: 'vegetables', emoji: '🫑' },
    { id: 11, name: 'Tomatoes', price: 2.79, category: 'vegetables', emoji: '🍅' },
    { id: 12, name: 'Potatoes', price: 1.79, category: 'vegetables', emoji: '🥔' },
    
    // Dairy
    { id: 13, name: 'Milk (1L)', price: 3.49, category: 'dairy', emoji: '🥛' },
    { id: 14, name: 'Cheddar Cheese', price: 5.99, category: 'dairy', emoji: '🧀' },
    { id: 15, name: 'Yogurt', price: 2.49, category: 'dairy', emoji: '🥛' },
    { id: 16, name: 'Butter', price: 4.99, category: 'dairy', emoji: '🧈' },
    { id: 17, name: 'Eggs (12pc)', price: 3.99, category: 'dairy', emoji: '🥚' },
    { id: 18, name: 'Cream', price: 3.79, category: 'dairy', emoji: '🥛' },
    
    // Pantry
    { id: 19, name: 'Bread', price: 2.49, category: 'pantry', emoji: '🍞' },
    { id: 20, name: 'Pasta', price: 1.99, category: 'pantry', emoji: '🍝' },
    { id: 21, name: 'Rice', price: 2.99, category: 'pantry', emoji: '🍚' },
    { id: 22, name: 'Olive Oil', price: 8.99, category: 'pantry', emoji: '🫒' },
    { id: 23, name: 'Cereal', price: 3.49, category: 'pantry', emoji: '🥣' },
    { id: 24, name: 'Coffee', price: 9.99, category: 'pantry', emoji: '☕' }
];

let currentCategory = 'all';
let currentSearchTerm = '';

// Display products
function displayProducts(productsToDisplay = products) {
    const container = document.getElementById('productsContainer');
    container.innerHTML = '';
    
    productsToDisplay.forEach(product => {
        const card = document.createElement('div');
        card.className = 'product-card';
        card.innerHTML = `
            <div class="product-image">${product.emoji}</div>
            <h3>${product.name}</h3>
            <p>${product.category.charAt(0).toUpperCase() + product.category.slice(1)}</p>
            <div class="product-info">
                <span class="price">$${product.price.toFixed(2)}</span>
                <button class="btn btn-small" onclick="addToCart('${product.name}', ${product.price})">Add to Cart</button>
            </div>
        `;
        container.appendChild(card);
    });
}

function getFilteredProducts() {
    const categoryFiltered = currentCategory === 'all'
        ? products
        : products.filter(p => p.category === currentCategory);

    if (!currentSearchTerm) {
        return categoryFiltered;
    }

    return categoryFiltered.filter(product => {
        const nameMatch = product.name.toLowerCase().includes(currentSearchTerm);
        return nameMatch;
    });
}

// Filter products by category
function filterCategory(category, button) {
    currentCategory = category;

    // Update active button
    document.querySelectorAll('.category-btn').forEach(btn => {
        btn.classList.remove('active');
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

// Initialize on page load
document.addEventListener('DOMContentLoaded', () => {
    displayProducts();
    
    // Set first button as active by default
    const firstBtn = document.querySelector('.category-btn');
    if (firstBtn) {
        firstBtn.classList.add('active');
    }
});
