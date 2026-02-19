/**
 * SAS Content Digest — Manage Subscription Logic
 * Handles email lookup, subscription editing, and unsubscribe.
 */

let currentEmail = "";

document.addEventListener("DOMContentLoaded", () => {
    const lookupForm = document.getElementById("lookup-form");
    const editForm = document.getElementById("edit-form");

    lookupForm.addEventListener("submit", handleLookup);
    editForm.addEventListener("submit", handleSave);
});


async function handleLookup(e) {
    e.preventDefault();

    const emailInput = document.getElementById("lookup-email");
    const email = emailInput.value.trim().toLowerCase();
    const errorEl = document.getElementById("lookup-error");

    if (!email || !email.endsWith("@miac.com")) {
        errorEl.textContent = "Please enter a valid @miac.com email";
        return;
    }
    errorEl.textContent = "";

    // Show loading
    const btn = document.getElementById("lookup-btn");
    setButtonLoading(btn, true);

    try {
        const response = await fetch(`/api/subscription/${encodeURIComponent(email)}`);
        const data = await response.json();

        if (!data.subscribed) {
            errorEl.textContent = "No subscription found for this email. Register first!";
            setButtonLoading(btn, false);
            return;
        }

        currentEmail = email;
        showEditForm(data);
    } catch (err) {
        console.error("Lookup error:", err);
        errorEl.textContent = "Something went wrong. Please try again.";
    } finally {
        setButtonLoading(btn, false);
    }
}


function showEditForm(data) {
    // Hide lookup, show manage
    document.getElementById("lookup-card").style.display = "none";
    document.getElementById("manage-card").style.display = "block";
    document.getElementById("manage-email-display").textContent = `Subscription for ${currentEmail}`;

    // Pre-fill topics
    const topicCheckboxes = document.querySelectorAll('#manage-topics input[name="topics"]');
    topicCheckboxes.forEach((cb) => {
        cb.checked = (data.interest_topics || []).includes(cb.value);
    });

    // Pre-fill products
    const productCheckboxes = document.querySelectorAll('#manage-products input[name="products"]');
    productCheckboxes.forEach((cb) => {
        cb.checked = (data.interest_products || []).includes(cb.value);
    });

    // Pre-fill frequency
    if (data.frequency) {
        const radioBtn = document.querySelector(`input[name="frequency"][value="${data.frequency}"]`);
        if (radioBtn) radioBtn.checked = true;
    }
}


async function handleSave(e) {
    e.preventDefault();

    const topics = Array.from(
        document.querySelectorAll('#manage-topics input[name="topics"]:checked')
    ).map((cb) => cb.value);

    const products = Array.from(
        document.querySelectorAll('#manage-products input[name="products"]:checked')
    ).map((cb) => cb.value);

    const freetext = document.getElementById("manage-freetext").value.trim();
    const frequency = document.querySelector('input[name="frequency"]:checked').value;

    const btn = document.getElementById("save-btn");
    setButtonLoading(btn, true);

    try {
        const response = await fetch("/api/subscription", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                email: currentEmail,
                interest_topics: topics,
                interest_products: products,
                interest_freetext: freetext,
                frequency: frequency,
            }),
        });

        const data = await response.json();

        if (!response.ok) {
            showToast(data.detail || "Update failed");
            setButtonLoading(btn, false);
            return;
        }

        // Show success
        document.getElementById("manage-card").style.display = "none";
        document.getElementById("updated-card").style.display = "block";
        document.getElementById("updated-message").textContent = data.message;
    } catch (err) {
        console.error("Save error:", err);
        showToast("Network error. Please try again.");
        setButtonLoading(btn, false);
    }
}


async function handleUnsubscribe() {
    if (!confirm("Are you sure you want to unsubscribe? You will stop receiving digest emails.")) {
        return;
    }

    try {
        const response = await fetch("/api/unsubscribe", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email: currentEmail }),
        });

        const data = await response.json();

        if (!response.ok) {
            showToast(data.detail || "Unsubscribe failed");
            return;
        }

        // Show unsubscribed state
        document.getElementById("manage-card").style.display = "none";
        document.getElementById("unsub-card").style.display = "block";
    } catch (err) {
        console.error("Unsubscribe error:", err);
        showToast("Network error. Please try again.");
    }
}


function setButtonLoading(btn, loading) {
    btn.disabled = loading;
    btn.querySelector(".btn-text").style.display = loading ? "none" : "inline";
    btn.querySelector(".btn-loading").style.display = loading ? "inline-flex" : "none";
}


function showToast(message) {
    const existing = document.querySelector(".error-toast");
    if (existing) existing.remove();

    const toast = document.createElement("div");
    toast.className = "error-toast";
    toast.textContent = message;
    document.body.appendChild(toast);
    setTimeout(() => toast.remove(), 5000);
}
