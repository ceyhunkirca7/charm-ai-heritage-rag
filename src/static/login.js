/**
 * login.js — CHaRM-AI sign-in page: sign in, sign up, continue as guest (TR/EN)
 *
 * Uses the same saved language (charm_lang) and theme (charm_dark) as the main page.
 * The server sends a stable error code with every refusal; it is translated here.
 */
(function () {
  'use strict';

  const i18n = {
    tr: {
      title: 'CHaRM-AI — Giriş',
      sign_in: 'Giriş Yap',
      sign_up: 'Kayıt Ol',
      username: 'Kullanıcı adı',
      password: 'Şifre',
      password_again: 'Şifre (tekrar)',
      create_account: 'Hesap Oluştur',
      register_hint: 'Kullanıcı adı 3-32 karakter olabilir (harf, rakam, nokta, alt çizgi, tire). Şifre en az 8 karakter olmalı.',
      or: 'veya',
      continue_as_guest: 'Misafir olarak devam et',
      guest_hint: 'Hesap gerekmez. Misafir oturumu 24 saat sürer; süre dolduğunda ya da çıkış yaptığınızda oturum ve yüklediğiniz belgeler silinir. Devam ederek Kullanım Şartları\'nı kabul etmiş olursunuz.',
      accept_terms: 'Kullanım Şartları\'nı kabul ediyorum ve Aydınlatma Metni\'ni okudum.',
      privacy_notice: 'Aydınlatma Metni',
      terms_of_use: 'Kullanım Şartları',
      session_expired: 'Oturumunuzun süresi doldu. Lütfen tekrar giriş yapın.',
      please_wait: 'Lütfen bekleyin...',
      errors: {
        missing_fields: 'Kullanıcı adınızı ve şifrenizi girin.',
        invalid_credentials: 'Kullanıcı adı veya şifre hatalı.',
        too_many_attempts: 'Çok fazla deneme yapıldı. Lütfen {minutes} dakika sonra tekrar deneyin.',
        invalid_username: 'Kullanıcı adı 3-32 karakter olmalı ve yalnızca harf, rakam, nokta, alt çizgi ve tire içermeli.',
        reserved_username: '"guest-" ile başlayan kullanıcı adları kullanılamaz.',
        weak_password: 'Şifre en az 8 karakter olmalı ve kullanıcı adıyla aynı olmamalı.',
        password_too_long: 'Şifre en fazla 256 karakter olabilir.',
        password_mismatch: 'Şifreler eşleşmiyor.',
        terms_not_accepted: 'Kayıt olmak için Kullanım Şartları\'nı kabul edin.',
        username_taken: 'Bu kullanıcı adı alınmış.',
        registration_closed: 'Yeni kayıtlar şu an kapalı. Hesap için yöneticiye başvurun.',
        guests_closed: 'Misafir girişi şu an kapalı.',
        network: 'Sunucuya ulaşılamadı.',
        generic: 'Bir sorun oluştu. Lütfen tekrar deneyin.'
      }
    },
    en: {
      title: 'CHaRM-AI — Sign In',
      sign_in: 'Sign In',
      sign_up: 'Sign Up',
      username: 'Username',
      password: 'Password',
      password_again: 'Password (again)',
      create_account: 'Create Account',
      register_hint: 'Usernames are 3-32 characters (letters, digits, dot, underscore, hyphen). Passwords need at least 8 characters.',
      or: 'or',
      continue_as_guest: 'Continue as guest',
      guest_hint: 'No account needed. A guest session lasts 24 hours; when it ends or you log out, the session and the documents you uploaded are deleted. By continuing you accept the Terms of Use.',
      accept_terms: 'I accept the Terms of Use and have read the Privacy Notice.',
      privacy_notice: 'Privacy Notice',
      terms_of_use: 'Terms of Use',
      session_expired: 'Your session has expired. Please sign in again.',
      please_wait: 'Please wait...',
      errors: {
        missing_fields: 'Enter your username and password.',
        invalid_credentials: 'Wrong username or password.',
        too_many_attempts: 'Too many attempts. Please try again in {minutes} minute(s).',
        invalid_username: 'Usernames must be 3-32 characters and contain only letters, digits, dots, underscores and hyphens.',
        reserved_username: 'Usernames starting with "guest-" cannot be used.',
        weak_password: 'Passwords need at least 8 characters and must differ from the username.',
        password_too_long: 'Passwords can be at most 256 characters.',
        password_mismatch: 'The passwords do not match.',
        terms_not_accepted: 'Accept the Terms of Use to sign up.',
        username_taken: 'This username is already taken.',
        registration_closed: 'Sign-up is closed right now. Ask an administrator for an account.',
        guests_closed: 'Guest access is turned off right now.',
        network: 'Could not reach the server.',
        generic: 'Something went wrong. Please try again.'
      }
    }
  };

  let lang = localStorage.getItem('charm_lang') === 'en' ? 'en' : 'tr';
  if (localStorage.getItem('charm_dark') === '1') document.body.classList.add('dark');

  const langBtn = document.getElementById('auth-lang-btn');
  const loginForm = document.getElementById('login-form');
  const registerForm = document.getElementById('register-form');   // missing when sign-up is closed
  const tabLogin = document.getElementById('tab-login');
  const tabRegister = document.getElementById('tab-register');
  const guestBtn = document.getElementById('guest-btn');           // missing when guests are off
  const errorEl = document.getElementById('auth-error');
  let lastError = null;  // kept so the message can be shown again in the other language

  function applyLanguage(next) {
    lang = next;
    localStorage.setItem('charm_lang', next);
    const dict = i18n[next];
    document.documentElement.lang = next;
    document.title = dict.title;
    document.querySelectorAll('[data-i18n]').forEach(el => {
      const key = el.getAttribute('data-i18n');
      if (dict[key]) el.textContent = dict[key];
    });
    // The button names the other language, so it is clear what it switches to
    langBtn.textContent = next === 'tr' ? 'English' : 'Türkçe';
    // The privacy notice and terms open in the same language
    document.querySelectorAll('a[href*="/legal"]').forEach(a => { a.search = next === 'en' ? '?lang=en' : ''; });
    if (lastError) showError(lastError);
  }

  langBtn.addEventListener('click', () => applyLanguage(lang === 'tr' ? 'en' : 'tr'));

  // ── Messages ─────────────────────────────────
  function showError(err) {
    lastError = err;
    const messages = i18n[lang].errors;
    let text = messages[err.code] || err.message || messages.generic;
    if (err.code === 'too_many_attempts') {
      text = text.replace('{minutes}', Math.max(1, Math.ceil((err.retryAfter || 60) / 60)));
    }
    errorEl.textContent = text;
    errorEl.hidden = false;
  }

  function clearError() {
    lastError = null;
    errorEl.textContent = '';
    errorEl.hidden = true;
  }

  // ── Tabs ─────────────────────────────────────
  function showTab(which) {
    const isLogin = which === 'login';
    loginForm.hidden = !isLogin;
    if (registerForm) registerForm.hidden = isLogin;
    if (tabLogin && tabRegister) {
      tabLogin.classList.toggle('active', isLogin);
      tabRegister.classList.toggle('active', !isLogin);
      tabLogin.setAttribute('aria-selected', String(isLogin));
      tabRegister.setAttribute('aria-selected', String(!isLogin));
    }
    clearError();
    const form = isLogin ? loginForm : registerForm;
    if (form) form.querySelector('input').focus();
  }

  if (tabLogin && tabRegister) {
    tabLogin.addEventListener('click', () => showTab('login'));
    tabRegister.addEventListener('click', () => showTab('register'));
  }

  // ── Requests ─────────────────────────────────
  async function post(url, body) {
    let resp;
    try {
      resp = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {})
      });
    } catch {
      return { ok: false, code: 'network' };
    }
    let data = {};
    try { data = await resp.json(); } catch { /* not JSON */ }
    return {
      ok: resp.ok,
      code: data.code,
      message: data.error,
      retryAfter: data.retry_after || parseInt(resp.headers.get('Retry-After') || '0', 10)
    };
  }

  function setBusy(busy) {
    document.querySelectorAll('.auth-submit, .auth-guest-btn, .auth-tab').forEach(btn => { btn.disabled = busy; });
    document.body.classList.toggle('auth-busy', busy);
  }

  async function submit(url, body, onFail) {
    clearError();
    setBusy(true);
    const result = await post(url, body);
    if (result.ok) {
      window.location.replace('/');
      return;  // stays busy until the main page opens
    }
    setBusy(false);
    if (onFail) onFail();
    showError(result);
  }

  loginForm.addEventListener('submit', e => {
    e.preventDefault();
    const username = loginForm.elements.username.value.trim();
    const password = loginForm.elements.password.value;
    if (!username || !password) {
      showError({ code: 'missing_fields' });
      return;
    }
    submit('/api/auth/login', { username, password }, () => {
      loginForm.elements.password.value = '';
      loginForm.elements.password.focus();
    });
  });

  if (registerForm) {
    registerForm.addEventListener('submit', e => {
      e.preventDefault();
      const username = registerForm.elements.username.value.trim();
      const password = registerForm.elements.password.value;
      const again = registerForm.elements.password_again.value;
      if (!username || !password) {
        showError({ code: 'missing_fields' });
        return;
      }
      if (password !== again) {
        showError({ code: 'password_mismatch' });
        registerForm.elements.password_again.focus();
        return;
      }
      const acceptTerms = registerForm.elements.accept_terms.checked;
      if (!acceptTerms) {
        showError({ code: 'terms_not_accepted' });
        registerForm.elements.accept_terms.focus();
        return;
      }
      submit('/api/auth/register', { username, password, accept_terms: acceptTerms });
    });
  }

  if (guestBtn) {
    guestBtn.addEventListener('click', () => submit('/api/auth/guest', {}));
  }

  applyLanguage(lang);
  loginForm.elements.username.focus();
})();
