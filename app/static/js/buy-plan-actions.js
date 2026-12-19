/* Buy plan actions on the Checkpoints page and the company page: Decide to add, Edit plan,
 * Stop here, Cancel plan, Not now, and one-click posts (Still building, Thesis holds, Raise, Keep).
 * Forms open from a [data-bp-open] button naming them in aria-controls. Every success reloads
 * the page, so the server stays the source of truth. Needs buy-plan.js for the sizing step. */
(function () {
    'use strict';

    function notify(message) {
        if (window.showToast) { window.showToast(message, 'error'); } else { window.alert(message); }
    }

    function postJson(url, body) {
        return fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify(body || {}),
        }).then(function (r) {
            var isJson = (r.headers.get('Content-Type') || '').indexOf('application/json') !== -1;
            if (!isJson) {
                throw new Error(r.redirected ? 'Your session expired. Reload the page and sign in.' : 'Something went wrong. Try again.');
            }
            return r.json();
        }).then(function (data) {
            if (!data || data.success === false) {
                throw new Error((data && (data.error || data.message)) || 'Something went wrong. Try again.');
            }
            return data;
        });
    }

    function run(buttons, request) {
        buttons.forEach(function (b) { b.disabled = true; });
        var done;
        try { done = request(); } catch (err) { done = Promise.reject(err); }
        return done.then(function () { window.location.reload(); }).catch(function (err) {
            notify(err && err.message ? err.message : 'Something went wrong. Try again.');
            buttons.forEach(function (b) { b.disabled = false; });
        });
    }

    function opener(form) {
        return document.querySelector('[data-bp-open][aria-controls="' + form.id + '"]');
    }

    function open(form) {
        form.hidden = false;
        var button = opener(form);
        if (button) { button.setAttribute('aria-expanded', 'true'); }
        form.querySelectorAll('[data-bp-sizing]').forEach(function (el) { window.BuyPlan.init(el); });
        var first = form.querySelector('textarea, select, input:not([disabled])');
        if (first) { first.focus(); }
    }

    function close(form) {
        form.hidden = true;
        var button = opener(form);
        if (button) {
            button.setAttribute('aria-expanded', 'false');
            button.focus();
        }
    }

    function submitButtons(form) {
        return Array.prototype.slice.call(form.querySelectorAll('button[type="submit"]'));
    }

    function editBody(form) {
        var body = { tranches: [], add: [], note: form.querySelector('[name="note"]').value };
        var clean = window.BuyPlan.clean;
        form.querySelectorAll('[data-bp-edit-rows] .bp-tr').forEach(function (row) {
            if (row.hasAttribute('data-locked')) { return; }
            if (row.hasAttribute('data-new')) {
                body.add.push({ amount: clean(row.querySelector('[data-bp-amount]').value),
                                limit: clean(row.querySelector('[data-bp-limit]').value) });
                return;
            }
            var skip = row.querySelector('[data-bp-skip]');
            var item = { id: Number(row.dataset.id) };
            if (skip && skip.checked) { item.skip = true; }
            else {
                item.amount = clean(row.querySelector('[data-bp-amount]').value);
                item.limit = clean(row.querySelector('[data-bp-limit]').value);
            }
            body.tranches.push(item);
        });
        return body;
    }

    document.addEventListener('click', function (e) {
        var t = e.target;
        var openBtn = t.closest('[data-bp-open]');
        if (openBtn) {
            var form = document.getElementById(openBtn.getAttribute('aria-controls'));
            if (form) { if (form.hidden) { open(form); } else { close(form); } }
            return;
        }
        var closeBtn = t.closest('[data-bp-close]');
        if (closeBtn) { close(closeBtn.closest('form')); return; }
        var addNew = t.closest('[data-bp-add-new]');
        if (addNew) {
            var editForm = addNew.closest('form');
            var rows = editForm.querySelector('[data-bp-edit-rows]');
            var active = rows.querySelectorAll('.bp-tr:not(.bp-tr--locked)').length +
                rows.querySelectorAll('.bp-tr--locked:not([data-skipped])').length;
            if (active >= Number(editForm.dataset.max || 6)) { notify('A plan has at most ' + editForm.dataset.max + ' tranches.'); return; }
            rows.appendChild(editForm.querySelector('[data-bp-new-tpl]').content.cloneNode(true));
            return;
        }
        var removeNew = t.closest('[data-bp-edit-rows] [data-bp-remove]');
        if (removeNew) { removeNew.closest('.bp-tr').remove(); return; }
        var post = t.closest('[data-bp-post]');
        if (post) {
            var body = {};
            try { body = JSON.parse(post.dataset.body || '{}'); } catch (err) { body = {}; }
            run([post], function () { return postJson(post.dataset.url, body); });
        }
    });

    document.addEventListener('submit', function (e) {
        var form = e.target;
        if (form.hasAttribute('data-bp-create')) {
            e.preventDefault();
            run(submitButtons(form), function () {
                var body = window.BuyPlan.payload(form.querySelector('[data-bp-sizing]'));
                body.company_id = Number(form.dataset.companyId);
                body.reason_kind = form.querySelector('[name="reason_kind"]').value;
                body.reason_note = form.querySelector('[name="reason_note"]').value;
                return postJson(form.dataset.url, body);
            });
        } else if (form.hasAttribute('data-bp-edit')) {
            e.preventDefault();
            run(submitButtons(form), function () { return postJson(form.dataset.url, editBody(form)); });
        } else if (form.hasAttribute('data-bp-reason')) {
            e.preventDefault();
            var reason = form.querySelector('[name="reason"]').value.trim();
            if (!reason) { notify('A reason is required.'); return; }
            var urls = JSON.parse(form.dataset.urls || '[]');
            run(submitButtons(form), function () {
                // Not now across several tranches: one post per episode, in order
                return urls.reduce(function (chain, url) {
                    return chain.then(function () { return postJson(url, { reason: reason }); });
                }, Promise.resolve());
            });
        }
    });

    // ?edit_plan=<company id> (Needs action, the company page, add transaction) opens that card's
    // Edit plan form: on the Positions tab, and with the healthy cards shown if the card is among them
    function reveal(form) {
        var pane = form.closest('.tab-pane');
        if (pane && !pane.classList.contains('active')) {
            var tab = document.querySelector('[data-bs-target="#' + pane.id + '"]');
            if (tab && window.bootstrap && window.bootstrap.Tab) {
                window.bootstrap.Tab.getOrCreateInstance(tab).show();
            } else {
                document.querySelectorAll('.tab-pane.active').forEach(function (p) { p.classList.remove('show', 'active'); });
                pane.classList.add('show', 'active');
            }
        }
        var healthy = form.closest('#cp-healthy-cards');
        if (healthy && healthy.hidden) {
            var toggle = document.querySelector('.cp-healthy-toggle[aria-controls="cp-healthy-cards"]');
            if (toggle) { toggle.click(); } else { healthy.hidden = false; }
        }
    }
    var wanted = new URLSearchParams(window.location.search).get('edit_plan');
    if (wanted) {
        var target = document.getElementById('bp-edit-' + wanted);
        if (target) {
            reveal(target);
            open(target);
            target.scrollIntoView({ block: 'center' });
        }
    }
})();
