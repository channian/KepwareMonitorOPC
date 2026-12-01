// Kepware Monitor Web UI — Shared JS

function openModal(id) {
    var el = document.getElementById(id);
    if (el) el.classList.add('show');
}
function closeModal(id) {
    var el = document.getElementById(id);
    if (el) el.classList.remove('show');
}

function toggleAvatarMenu() {
    var menu = document.getElementById('avatarMenu');
    if (menu) menu.classList.toggle('show');
}
document.addEventListener('click', function(e) {
    var btn = document.getElementById('avatarBtn');
    var menu = document.getElementById('avatarMenu');
    if (menu && btn && !btn.contains(e.target)) {
        menu.classList.remove('show');
    }
});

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
    lucide.createIcons();
    document.querySelectorAll('.btn svg').forEach(function(s) { s.setAttribute('width','15'); s.setAttribute('height','15'); });
    document.querySelectorAll('.nav-item svg').forEach(function(s) { s.setAttribute('width','18'); s.setAttribute('height','18'); });
}
