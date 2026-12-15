(() => {
    const fetchSecret = async (wrap) => {
        const response = await fetch(wrap.dataset.revealUrl, {
            credentials: 'same-origin',
            cache: 'no-store',
            headers: { Accept: 'application/json' },
        });
        if (!response.ok) throw new Error('Не удалось получить секрет.');
        const payload = await response.json();
        if (typeof payload.value !== 'string') throw new Error('Сервер вернул неверный ответ.');
        return payload.value;
    };

    document.addEventListener('click', async (event) => {
        const revealButton = event.target.closest('.runtime-reveal-button');
        const copyButton = event.target.closest('.runtime-copy-button');
        const button = revealButton || copyButton;
        if (!button) return;

        const wrap = button.closest('.runtime-setting-value-wrap');
        if (!wrap) return;
        const value = wrap.querySelector('.runtime-setting-value');
        if (!value) return;

        button.disabled = true;
        try {
            if (revealButton) {
                if (revealButton.getAttribute('aria-pressed') === 'true') {
                    value.textContent = '••••••••';
                    revealButton.setAttribute('aria-pressed', 'false');
                    revealButton.textContent = 'Показать';
                } else {
                    value.textContent = await fetchSecret(wrap);
                    revealButton.setAttribute('aria-pressed', 'true');
                    revealButton.textContent = 'Скрыть';
                }
                return;
            }

            const text = wrap.dataset.secret === 'true' ? await fetchSecret(wrap) : value.textContent;
            await navigator.clipboard.writeText(text);
            copyButton.textContent = 'Скопировано';
            window.setTimeout(() => { copyButton.textContent = 'Копировать'; }, 1400);
        } catch (error) {
            button.textContent = error.message || 'Ошибка';
            window.setTimeout(() => {
                button.textContent = revealButton ? 'Показать' : 'Копировать';
            }, 1800);
        } finally {
            button.disabled = false;
        }
    });
})();
