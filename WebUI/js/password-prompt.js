// Admin password entry that phones don't mangle. window.prompt() on an iPhone is a plain
// text box that capitalises the first letter and offers spelling fixes, so a correct
// password gets changed; this box turns those off (and shows what is typed).
const PasswordPrompt = (() => {
    let open = null;     // the dialog showing (one at a time: a second ask() gets the same answer)

    // resolves to the text entered, or null if cancelled
    function ask(message) {
        if (open) return open;
        open = new Promise(resolve => {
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
                open = null;
                resolve(value);
            };
            // the dialog keeps the keyboard: Escape and Tab stay in it, Enter (not mid-IME) is OK
            const onKey = e => {
                if (e.key === 'Escape') {
                    e.preventDefault(); e.stopImmediatePropagation(); done(null);
                } else if (e.key === 'Enter' && document.activeElement === input && !e.isComposing && e.keyCode !== 229) {
                    e.preventDefault(); e.stopImmediatePropagation(); done(input.value);
                } else if (e.key === 'Tab') {
                    const stops = [input, cancel, ok];
                    const i = stops.indexOf(document.activeElement);
                    e.preventDefault(); e.stopImmediatePropagation();
                    stops[(i + (e.shiftKey ? stops.length - 1 : 1) + stops.length) % stops.length].focus();
                }
            };
            cancel.onclick = () => done(null);
            ok.onclick = () => done(input.value);
            // closed by a click on the background only (not a text selection ending there)
            let downOnOverlay = false;
            overlay.addEventListener('mousedown', e => { downOnOverlay = e.target === overlay; });
            overlay.addEventListener('click', e => { if (e.target === overlay && downOnOverlay) done(null); downOnOverlay = false; });
            document.addEventListener('keydown', onKey, true);
            document.body.appendChild(overlay);
            input.focus();
        });
        return open;
    }

    // a fetch with an admin password: the server briefly refuses every login from an address
    // after a wrong one (429), so that is waited out rather than taken as a wrong password
    async function fetchAuth(url, opts) {
        let r;
        for (let i = 0; i < 3; i++) {
            r = await fetch(url, { cache: 'no-store', ...opts });
            if (r.status !== 429) return r;
            if (i < 2) await new Promise(res => setTimeout(res, 5500));
        }
        return r;
    }

    // an event admin password: 'ok', 'bad' (wrong: forget it), or 'error' (couldn't tell: keep it)
    async function checkAdmin(eventApi, pw) {
        try {
            const r = await fetchAuth(`${eventApi}/auth/check`, { headers: { 'X-Admin-Password': pw } });
            return r.ok ? 'ok' : r.status === 401 || r.status === 403 ? 'bad' : 'error';
        } catch (e) {
            return 'error';
        }
    }

    // an eye button at the right of a password field, to show or hide what is typed
    function addEye(input) {
        if (!input || input.dataset.eye) return;
        input.dataset.eye = '1';
        const hadFocus = document.activeElement === input;     // moving it into the wrapper drops focus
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
        if (hadFocus) input.focus();
    }

    return { ask, addEye, fetchAuth, checkAdmin };
})();
