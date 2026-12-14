
  function setLang(lang) {
    document.cookie = 'lang=' + lang + '; Path=/; Max-Age=31536000; SameSite=Strict';
    location.reload();
  }
  function selectLoginUser(btn) {
    document.querySelectorAll('.user-btn').forEach(function (b) { b.classList.remove('active'); });
    btn.classList.add('active');
    document.getElementById('login-name-field').value = btn.dataset.name;
  }
  document.getElementById('login-form').addEventListener('submit', function (e) {
    if (!document.getElementById('login-name-field').value) {
      e.preventDefault();
      document.querySelector('.err').textContent = 'Выберите, кто вы';
    }
  });

  // X, 2026-08-23: быстрая трата без входа — категории и счета приходят с
  // тех же двух НЕавторизованных роутов, что раздают эти списки только для
  // этой формы (/api/preauth-expense-categories, /api/preauth-expense-accounts,
  // см. balance_viewer.py) — сам сервер решает, что тут безопасно показать
  // (только имена, без балансов), фронтенду тут ничего фильтровать не нужно.
  function qeEsc(s) {
    const d = document.createElement('div');
    d.textContent = s;
    return d.innerHTML;
  }

  function openQuickExpense() {
    document.getElementById('qe-overlay').classList.remove('hidden');
    document.getElementById('qe-amount').value = '';
    document.getElementById('qe-err').textContent = '';
    document.getElementById('qe-ok').textContent = '';
    loadQeOptions('qe-category', '/api/preauth-expense-categories', function (c) { return c; });
    // 2026-08-23, по прямой просьбе Макса: по умолчанию в этой форме должен
    // стоять счёт "Кошелёк с наличными" — тратами с него обычно и
    // пользуются на бегу, без входа. Если счёт с таким именем вдруг не
    // пришёл (переименован/удалён) — loadQeOptions просто оставит выбор
    // пустым, как раньше, никакой ошибки.
    loadQeOptions('qe-account', '/api/preauth-expense-accounts', function (a) { return a.name; }, 'Кошелёк с наличными');
    document.getElementById('qe-amount').focus();
  }

  function closeQuickExpense() {
    document.getElementById('qe-overlay').classList.add('hidden');
  }

  async function loadQeOptions(selectId, url, nameOf, defaultValue) {
    const sel = document.getElementById(selectId);
    sel.innerHTML = '<option value="">Загрузка...</option>';
    try {
      const r = await fetch(url);
      const data = await r.json();
      const names = data.map(nameOf);
      sel.innerHTML = names.length
        ? names.map(function (n) { return '<option value="' + qeEsc(n) + '">' + qeEsc(n) + '</option>'; }).join('')
        : '<option value="">Пусто</option>';
      // 2026-08-23: дефолт по имени, не по позиции — сортировка (Y) может
      // подвинуть нужный вариант куда угодно, а этот выбор должен работать
      // независимо от неё.
      if (defaultValue && names.indexOf(defaultValue) !== -1) sel.value = defaultValue;
    } catch (e) {
      sel.innerHTML = '<option value="">Ошибка загрузки</option>';
    }
  }

  async function submitQuickExpense() {
    const amount = parseFloat((document.getElementById('qe-amount').value || '').replace(',', '.'));
    const category = document.getElementById('qe-category').value;
    const account = document.getElementById('qe-account').value;
    const err = document.getElementById('qe-err');
    err.textContent = '';
    if (!amount || amount <= 0) { err.textContent = 'Укажите сумму больше нуля'; return; }
    if (!category) { err.textContent = 'Выберите категорию'; return; }
    if (!account)  { err.textContent = 'Выберите счёт'; return; }
    try {
      const r = await fetch('/api/preauth-expense', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ amount: amount, category: category, account: account })
      });
      if (!r.ok) { err.textContent = 'Не удалось сохранить'; return; }
      document.getElementById('qe-ok').textContent = 'Успешно записано';
      setTimeout(closeQuickExpense, 1000);
    } catch (e) {
      err.textContent = 'Ошибка сети';
    }
  }
