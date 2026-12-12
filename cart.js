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

function formatCartPrice(price) {
    return `$${Number(price).toFixed(2)}`;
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
    details.append(
        createCartTextElement('div', 'item-name', item.name),
        createCartTextElement(
            'div',
            'item-price',
            `${formatCartPrice(item.price)} each`
        )
    );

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
    quantityControls.append(
        createQuantityButton('-', event => {
            runCartMutation(event.currentTarget, () =>
                updateQuantity(item.id, item.quantity - 1)
            );
        }),
        createCartTextElement('span', '', String(item.quantity)),
        createQuantityButton('+', event => {
            runCartMutation(event.currentTarget, () =>
                updateQuantity(item.id, item.quantity + 1)
            );
        })
    );

    const lineTotal = createCartTextElement(
        'div',
        '',
        formatCartPrice(item.lineTotal)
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

function displayCartSummary(subtotalAmount) {
    const subtotal = Number(subtotalAmount);
    const shipping = subtotal > 0 && subtotal < 50
        ? 5.99
        : (subtotal >= 50 ? 0 : 0);
    const tax = subtotal * 0.08;
    const total = subtotal + shipping + tax;

    document.getElementById('subtotal').textContent =
        formatCartPrice(subtotal);
    document.getElementById('shipping').textContent =
        shipping === 0 ? 'Free' : formatCartPrice(shipping);
    document.getElementById('tax').textContent = formatCartPrice(tax);
    document.getElementById('total').textContent = formatCartPrice(total);
}

async function displayCart() {
    const cartContainer = document.getElementById('cartContainer');
    const emptyCart = document.getElementById('emptyCart');
    const checkoutButton = document.getElementById('checkoutBtn');

    emptyCart.style.display = 'none';
    checkoutButton.disabled = true;
    showCartMessage(cartContainer, 'Loading cart...', 'status');

    let snapshot;
    try {
        snapshot = await getCartSnapshot();
    } catch (error) {
        console.error('Unable to load the cart.', error);
        showCartMessage(
            cartContainer,
            error.message || 'Unable to load the cart. Please try again.',
            'alert'
        );
        displayCartSummary(0);
        return;
    }

    cartContainer.replaceChildren();
    if (snapshot.items.length === 0) {
        emptyCart.style.display = 'block';
        displayCartSummary(0);
        return;
    }

    checkoutButton.disabled = false;
    snapshot.items.forEach(item => {
        cartContainer.appendChild(createCartItemElement(item));
    });
    displayCartSummary(snapshot.subtotal);
}

document.addEventListener('DOMContentLoaded', () => {
    displayCart();
});
