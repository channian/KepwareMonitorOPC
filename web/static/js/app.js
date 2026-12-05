// Kepware Monitor Web UI — Shared JS

// 彈出視窗：開啟時把焦點移進去、按 Esc 關閉、關閉後焦點回到原本的按鈕
var _modalOpener = null;
function openModal(id) {
    var el = document.getElementById(id);
    if (!el) { console.error('openModal: 找不到視窗', id); return; }
    _modalOpener = document.activeElement;
    el.classList.add('show');
    var first = el.querySelector('input:not([type=hidden]), select, textarea, button:not(.modal-close)');
    if (first) { setTimeout(function() { first.focus(); }, 0); }
}
function closeModal(id) {
    var el = document.getElementById(id);
    if (el) el.classList.remove('show');
    if (_modalOpener && document.body.contains(_modalOpener)) { _modalOpener.focus(); }
    _modalOpener = null;
}
document.addEventListener('keydown', function(e) {
    if (e.key !== 'Escape') return;
    var open = document.querySelector('.modal-overlay.show');
    if (open) { closeModal(open.id); }
});

function toggleAvatarMenu() {
    var menu = document.getElementById('avatarMenu');
    var btn = document.getElementById('avatarBtn');
    if (!menu) return;
    var show = menu.classList.toggle('show');
    if (btn) btn.setAttribute('aria-expanded', show ? 'true' : 'false');
}
document.addEventListener('click', function(e) {
    var btn = document.getElementById('avatarBtn');
    var menu = document.getElementById('avatarMenu');
    if (menu && btn && !btn.contains(e.target) && !menu.contains(e.target)) {
        menu.classList.remove('show');
        btn.setAttribute('aria-expanded', 'false');
    }
});

// 空狀態：單一線框圖示（Lucide inbox）＋一行次要文字；放在表格裡用 emptyRow
var _EMPTY_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/>' +
    '<path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>';
function emptyState(message, isError) {
    return '<div class="empty-state' + (isError ? ' is-error' : '') + '">' + _EMPTY_ICON +
           '<span class="msg">' + escapeHtml(message) + '</span></div>';
}
function emptyRow(colspan, message, isError) {
    return '<tr><td colspan="' + colspan + '" style="padding:0;">' + emptyState(message, isError) + '</td></tr>';
}

// 所有會修改資料的請求自動帶 CSRF 權杖；Session 過期（後端回 403 login_required）時導向登入頁
(function() {
    var originalFetch = window.fetch;
    window.fetch = function(input, init) {
        init = init || {};
        var method = (init.method || (input && input.method) || 'GET').toUpperCase();
        if (method !== 'GET' && method !== 'HEAD' && typeof CSRF_TOKEN !== 'undefined' && CSRF_TOKEN) {
            var headers = new Headers(init.headers || {});
            headers.set('X-CSRF-Token', CSRF_TOKEN);
            init.headers = headers;
        }
        return originalFetch.call(this, input, init).then(function(response) {
            if (response.status === 403) {
                response.clone().json().then(function(data) {
                    if (data && data.error === 'login_required') {
                        window.location.href = APP_BASE + '/login';
                    }
                }).catch(function() {});
            }
            return response;
        });
    };
})();

function logout() {
    fetch(APP_BASE + '/api/auth/logout', { method: 'POST' })
        .catch(function(err) { console.error('登出請求失敗:', err); })
        .then(function() { window.location.href = APP_BASE + '/login'; });
}

function showInlineAlert(el, type, msg) {
    el.className = 'alert-banner a-' + type + ' show';
    el.textContent = msg;
}

function showPageAlert(id, type, msg) {
    var el = document.getElementById(id);
    if (!el) return;
    el.className = 'alert-banner a-' + type + ' show';
    el.textContent = msg;
    if (type !== 'warn') {
        setTimeout(function() { el.classList.remove('show'); }, 3000);
    }
}

function escapeHtml(text) {
    var div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML.replace(/"/g, '&quot;');
}

function reinitIcons() {
    if (typeof lucide === 'undefined') return;
    try { lucide.createIcons(); } catch (e) { console.warn('Lucide 圖示重建失敗:', e); }
}
