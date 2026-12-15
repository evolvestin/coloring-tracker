async function fetchSecretValue(url) {
    const response = await fetch(url, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
        cache: "no-store",
    });
    const data = await response.json();
    if (!response.ok) {
        throw new Error(data.error || "Request failed (" + response.status + ")");
    }
    return typeof data.value === "string" ? data.value : "";
}

async function writeClipboard(text, button) {
    if (navigator.clipboard?.writeText) {
        try {
            await navigator.clipboard.writeText(text);
            return;
        } catch (error) {
            // Fall back to the selection copy path when clipboard access is denied.
        }
    }

    const input = document.createElement("textarea");
    input.value = text;
    input.setAttribute("readonly", "");
    input.style.position = "fixed";
    input.style.top = "0";
    input.style.left = "-9999px";
    input.style.opacity = "0";
    document.body.append(input);
    input.select();
    const copied = document.execCommand("copy");
    input.remove();
    button.focus({ preventScroll: true });
    if (!copied) throw new Error("Clipboard copy failed");
}

function updateValueScroller(value) {
    value.scrollLeft = 0;
    if (value.scrollWidth > value.clientWidth) {
        value.tabIndex = 0;
        value.setAttribute("role", "region");
        value.setAttribute("aria-label", value.dataset.scrollLabel);
    } else {
        value.removeAttribute("tabindex");
        value.removeAttribute("role");
        value.removeAttribute("aria-label");
    }
}

document.querySelectorAll("#result_list code[data-scroll-label]").forEach(updateValueScroller);

document.addEventListener("click", async (event) => {
    const target = event.target;
    const copyButton = target instanceof Element
        ? target.closest(".runtime-copy-button")
        : null;
    if (copyButton) {
        const icon = copyButton.querySelector(".runtime-button-icon");
        const value = copyButton.parentElement?.querySelector(
            ".runtime-setting-value, .runtime-secret-value",
        );
        if (!icon || (!copyButton.dataset.copyUrl && !value)) return;

        copyButton.disabled = true;
        icon.textContent = "hourglass_empty";
        copyButton.removeAttribute("title");
        try {
            const text = copyButton.dataset.copyUrl
                ? await fetchSecretValue(copyButton.dataset.copyUrl)
                : value.textContent;
            if (!text) throw new Error("Value is empty");
            await writeClipboard(text, copyButton);
            icon.textContent = "check";
            copyButton.setAttribute("aria-label", copyButton.dataset.copySuccessLabel);
            copyButton.title = copyButton.dataset.copySuccessLabel;
            copyButton.classList.add("is-copied");
            window.setTimeout(() => {
                if (!copyButton.isConnected) return;
                icon.textContent = "content_copy";
                copyButton.setAttribute("aria-label", copyButton.dataset.copyLabel);
                copyButton.title = copyButton.dataset.copyLabel;
                copyButton.classList.remove("is-copied");
            }, 1400);
        } catch (error) {
            icon.textContent = "refresh";
            copyButton.setAttribute("aria-label", copyButton.dataset.copyErrorLabel);
            copyButton.title = "Could not copy this value. Try again.";
        } finally {
            copyButton.disabled = false;
        }
        return;
    }

    const button = target instanceof Element
        ? target.closest(".runtime-reveal-button")
        : null;
    if (!button) return;

    const value = button.parentElement?.querySelector(".runtime-secret-value");
    const icon = button.querySelector(".runtime-button-icon");
    if (!value || !icon) return;

    if (button.dataset.revealed === "true") {
        value.textContent = "••••••••";
        updateValueScroller(value);
        value.classList.remove("is-revealing");
        void value.offsetWidth;
        value.classList.add("is-revealing");
        button.dataset.revealed = "false";
        icon.textContent = "visibility";
        button.setAttribute("aria-pressed", "false");
        button.setAttribute("aria-label", button.dataset.revealLabel);
        button.title = button.dataset.revealLabel;
        return;
    }

    button.disabled = true;
    icon.textContent = "hourglass_empty";
    button.title = button.dataset.revealLabel;
    try {
        value.textContent = await fetchSecretValue(button.dataset.revealUrl) || "Empty";
        updateValueScroller(value);
        value.classList.remove("is-revealing");
        // Restart the short reveal fade without changing the table's geometry.
        void value.offsetWidth;
        value.classList.add("is-revealing");
        button.dataset.revealed = "true";
        icon.textContent = "visibility_off";
        button.setAttribute("aria-pressed", "true");
        const hideLabel = "Hide " + button.dataset.revealLabel.replace("Reveal ", "");
        button.setAttribute("aria-label", hideLabel);
        button.title = hideLabel;
    } catch (error) {
        icon.textContent = "refresh";
        button.title = "Could not reveal this value. Try again.";
        button.setAttribute("aria-label", button.dataset.revealErrorLabel);
    } finally {
        button.disabled = false;
    }
});
