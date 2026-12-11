// Admin password entry that phones don't mangle. window.prompt() on an iPhone is a plain
// text box that capitalises the first letter and offers spelling fixes, so a correct
// password gets changed; this box turns those off (and shows what is typed).
const PasswordPrompt = (() => {
    // resolves to the text entered, or null if cancelled
    function ask(message) {
        return new Promise(resolve => {
            const overlay = document.createElement('div');
            overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:100000;display:flex;' +
                'align-items:center;justify-content:center;padding:16px;font-family:-apple-system,BlinkMacSystemFont,' +
                '"Segoe UI",Roboto,sans-serif';
            const box = document.createElement('div');
            box.setAttribute('role', 'dialog');
            box.setAttribute('aria-modal', 'true');
            box.style.cssText = 'background:#fff;color:#1f2d3a;border-radius:12px;padding:18px;width:100%;max-width:340px;' +
                'box-shadow:0 8px 30px rgba(0,0,0,0.3)';
            const label = document.createElement('label');
            label.textContent = message || 'Enter admin password:';
            label.style.cssText = 'display:block;font-size:16px;margin-bottom:10px';
            const input = document.createElement('input');
            input.type = 'text';
            for (const [k, v] of Object.entries({ autocapitalize: 'none', autocorrect: 'off', autocomplete: 'off',
                                                    spellcheck: 'false', enterkeyhint: 'go', 'aria-label': 'Password' })) {
                input.setAttribute(k, v);
            }
            // 16px: phones don't zoom in on it
            input.style.cssText = 'width:100%;box-sizing:border-box;font-size:16px;padding:10px;border:1px solid #b8c4ce;' +
                'border-radius:8px';
            label.appendChild(document.createElement('br'));
            label.appendChild(input);
            const row = document.createElement('div');
            row.style.cssText = 'display:flex;justify-content:flex-end;gap:10px;margin-top:14px';
            const button = (text, primary) => {
                const b = document.createElement('button');
                b.type = 'button';
                b.textContent = text;
                b.style.cssText = 'font-size:16px;padding:9px 16px;border:none;border-radius:8px;cursor:pointer;' +
                    (primary ? 'background:#2e86c1;color:#fff' : 'background:#d6dde3;color:#1f2d3a');
                return b;
            };
            const cancel = button('Cancel'), ok = button('OK', true);
            row.append(cancel, ok);
            box.append(label, row);
            overlay.appendChild(box);
            const done = value => {
                overlay.remove();
                document.removeEventListener('keydown', onKey, true);
                resolve(value);
            };
            const onKey = e => {
                if (e.key === 'Escape') { e.preventDefault(); done(null); }
                else if (e.key === 'Enter' && document.activeElement === input) { e.preventDefault(); done(input.value); }
            };
            cancel.onclick = () => done(null);
            ok.onclick = () => done(input.value);
            overlay.addEventListener('click', e => { if (e.target === overlay) done(null); });
            document.addEventListener('keydown', onKey, true);
            document.body.appendChild(overlay);
            input.focus();
        });
    }

    // an eye button at the right of a password field, to show or hide what is typed
    function addEye(input) {
        if (!input || input.dataset.eye) return;
        input.dataset.eye = '1';
        for (const [k, v] of Object.entries({ autocapitalize: 'none', autocorrect: 'off', spellcheck: 'false' })) {
            input.setAttribute(k, v);
        }
        // a full-width field stays full width once wrapped
        const parent = input.parentNode;
        const ps = getComputedStyle(parent);
        const inner = parent.clientWidth - parseFloat(ps.paddingLeft) - parseFloat(ps.paddingRight);
        const full = input.offsetWidth >= inner - 2;
        const wrap = document.createElement('span');
        wrap.style.cssText = 'position:relative;max-width:100%;' + (full ? 'display:block;width:100%' : 'display:inline-block');
        parent.insertBefore(wrap, input);
        wrap.appendChild(input);
        input.style.paddingRight = '38px';
        input.style.boxSizing = 'border-box';
        const eye = document.createElement('button');
        eye.type = 'button';
        eye.textContent = '👁';
        eye.title = 'Show password';
        eye.setAttribute('aria-label', 'Show password');
        // its own look whatever the page's button styles; centred on the field (not its margin)
        eye.style.cssText = 'position:absolute;right:4px;transform:translateY(-50%);background:none;border:none;' +
            'font-size:18px;cursor:pointer;padding:4px;margin:0;width:auto;height:auto;min-width:0;color:inherit;' +
            'box-shadow:none;opacity:0.6;line-height:1';
        eye.style.top = `${input.offsetTop + input.offsetHeight / 2}px`;
        eye.onclick = () => {
            const show = input.type === 'password';
            input.type = show ? 'text' : 'password';
            eye.style.opacity = show ? '1' : '0.6';
            eye.title = show ? 'Hide password' : 'Show password';
            eye.setAttribute('aria-label', eye.title);
            input.focus();
        };
        wrap.appendChild(eye);
    }

    return { ask, addEye };
})();
