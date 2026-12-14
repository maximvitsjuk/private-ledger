
'use strict';
// ── Язык ─────────────────────────────────────────────────────────────────────
// Перевод строк делает сервер при сборке страницы (localize_page) и ставит
// <html lang>. Сам JS знает язык только там, где перевода строк мало:
// правило множественного числа (plural) и локаль времени.
const LANG   = document.documentElement.lang === 'en' ? 'en' : 'ru';
const LOCALE = LANG === 'en' ? 'en-GB' : 'ru';
function setLang(lang) {
  document.cookie = 'lang=' + lang + '; Path=/; Max-Age=31536000; SameSite=Strict';
  location.reload();
}
// ── Константы ─────────────────────────────────────────────────────────────────
const MASK    = '•••••';
const RETURN_GRACE_MS = 120000; // мс — допуск на возврат; ушли и вернулись быстрее — без PIN (решено 2026-08-18)
// Палитра диаграмм: фиксированные 8 слотов, отдельно под тёмный/светлый режим,
// НЕ под тему (см. viewer-themes-plan.md — 10 палитр по 8 цветов никто не
// сможет ни выверить, ни поддерживать). Раньше был один цикличный список на
// 12 цветов: 9-я категория и далее красились по кругу тем же цветом, что уже
// занятый — легенда врала, что это одна категория.
const CHART_MAX_SLOTS   = 8;
const CHART_COLORS_DARK  = ['#80448d','#2873b8','#a97d00','#009698','#ae620c','#8680d8','#d97464','#1c7c3d'];
const CHART_COLORS_LIGHT = ['#0570c0','#b38000','#9a4400','#752f85','#3fac5f','#9a92fb','#ff8977','#009597'];

// H2.5, 2026-08-23 — особый случай монохрома (viewer-themes-plan.md: не более
// пяти секторов, различение светлотой, а не тоном). Восьми различимых оттенков
// серого не существует, поэтому у монохрома СВОЯ, более короткая палитра и
// свой потолок слотов — не переиспользует CHART_COLORS_*/CHART_MAX_SLOTS.
//
// Значения — не на глаз: перебором подобраны 5 серых на канал (0-255) с шагом
// 3, отдельно для mono/dark (фон #111111) и mono/light (фон #f7f7f7), из
// вариантов, где ОДНОВРЕМЕННО: соседние по списку серые различаются контрастом
// (WCAG relative luminance ratio) не менее 1.4:1, каждый серый отличим от фона
// не менее чем на 1.5:1, и хотя бы один из #fff/#111 даёт подписи на этом
// сером контраст ≥4.5:1 (порог AA для текста) — из всех таких комбинаций
// взята та, что МАКСИМИЗИРУЕТ худший из четырёх соседних контрастов (самая
// равномерно различимая последовательность). Индекс 0 — самая крупная
// категория (данные уже приходят отсортированными по убыванию) и получает
// САМЫЙ контрастный к фону оттенок, дальше контраст к фону убывает — крупная
// категория не должна теряться на фоне мелких.
const MONO_COLORS_DARK  = ['#d9d9d9', '#a6a6a6', '#7c7c7c', '#585858', '#343434'];
const MONO_COLORS_LIGHT = ['#1e1e1e', '#484848', '#6c6c6c', '#969696', '#c9c9c9'];
// Парная подпись-краска для текста ПРЯМО НА секторе (не в легенде) — тот же
// серый в разных местах ramp'а не даёт одной ink-краске одинаковый контраст
// везде, поэтому у каждого слота своя пара, посчитанная тем же перебором.
const MONO_LABEL_DARK   = ['#111111', '#111111', '#111111', '#ffffff', '#ffffff'];
const MONO_LABEL_LIGHT  = ['#ffffff', '#ffffff', '#ffffff', '#111111', '#111111'];
const MONO_MAX_SLOTS    = 5;

function isMonoTheme() {
  return document.documentElement.dataset.theme === 'mono';
}

function chartColor(i) {
  if (isMonoTheme()) {
    const pal = document.documentElement.dataset.mode === 'light' ? MONO_COLORS_LIGHT : MONO_COLORS_DARK;
    return pal[i % pal.length];
  }
  const pal = document.documentElement.dataset.mode === 'light' ? CHART_COLORS_LIGHT : CHART_COLORS_DARK;
  return pal[i % pal.length];
}

// Ink-краска для подписи ПРЯМО НА секторе в монохроме (см. drawPie) — не
// используется вне монохрома, там подписи внутри сектора красятся иначе
// (существующий приём с SVG_C.bg, не трогаем).
function monoLabelInk(i) {
  const pal = document.documentElement.dataset.mode === 'light' ? MONO_LABEL_LIGHT : MONO_LABEL_DARK;
  return pal[i % pal.length];
}

function currentChartMaxSlots() {
  return isMonoTheme() ? MONO_MAX_SLOTS : CHART_MAX_SLOTS;
}

// Последний слот — последняя реальная категория; всё, что после него,
// сворачивается в одну строку "Прочее" вместо повторного использования уже
// занятого цвета. "Прочее" красится в --ink-4 (через SVG_C), а не в один из
// цветов палитры, чтобы сборный остаток не выглядел настоящей категорией.
// maxSlots по умолчанию — обычные 8; вызовы из drawPie/drawBar передают
// currentChartMaxSlots(), чтобы в монохроме потолок был 5, не 8 (H2.5).
function capToColorSlots(list, maxSlots) {
  maxSlots = maxSlots || CHART_MAX_SLOTS;
  if (list.length <= maxSlots) return list;
  const head = list.slice(0, maxSlots - 1);
  const tail = list.slice(maxSlots - 1);
  const otherAmount = tail.reduce((s, d) => s + d.amount, 0);
  // items — исходные схлопнутые строки, чтобы легенда могла показать состав
  // "Прочего" по тапу (см. toggleOtherExpand), не только сумму.
  return [...head, { id: null, name: 'Прочее', amount: otherAmount, currency: tail[0].currency, isOther: true, items: tail }];
}

// Цвета для SVG presentation-атрибутов (fill=/stroke=), которые строит JS
// как обычные строки. var() внутри таких атрибутов (не в style="") в части
// браузеров поддерживается ненадёжно — вместо этого читаем уже вычисленные
// значения переменных :root и подставляем как обычные строки. НЕ кэш на
// загрузку страницы: переключение темы (см. applyTheme) меняет :root без
// перезагрузки, поэтому SVG_C пересчитывается через refreshSvgColors() при
// каждой смене темы — иначе диаграммы останутся в цветах старой темы.
let SVG_C = {};
function refreshSvgColors() {
  const s = getComputedStyle(document.documentElement);
  const g = (name) => s.getPropertyValue(name).trim();
  SVG_C = {
    bg: g('--bg'), surface: g('--surface'), border: g('--border'),
    ink1: g('--ink-1'), accent: g('--accent'), ink3: g('--ink-3'), ink4: g('--ink-4'),
  };
}
refreshSvgColors();

// ── Состояние ─────────────────────────────────────────────────────────────────
let currentPeriod    = 'month';
let currentChartType = 'pie';
let billsChartType   = 'bar';  // независимо от currentChartType — свой переключатель на Подписках
let cachedBillsAnnual = null;  // {total, items, unrecognized_count} — чтобы cycleBillsChartType() не дёргал сеть заново
let activeFlow       = 'expense'; // 'expense' | 'income' — что сейчас показывает график/легенда
let cachedExpense    = [];   // кэш расходов по категориям за текущий период
let cachedIncome     = [];   // кэш доходов по категориям за текущий период
let currentStart     = '';   // ISO-дата начала текущего периода
let currentEnd       = '';   // ISO-дата конца текущего периода
let allRevealed      = false; // показать все суммы без зажатия
let drilledCategory  = null;  // id категории, чей график сейчас "по местам" (или null — обычный вид)
let txQuery          = '';   // итоговый запрос к Firefly: свободный текст + модификаторы фильтров
let txFreeText       = '';   // то, что введено в поле поиска
let txFilterQuery    = '';   // то, что собрано из панели фильтров (пункт N)
let txPage           = 1;    // текущая страница пагинации
let txHasMore        = false;
let txLoading        = false;
let txSearchTimer    = null;
let txFilterTimer    = null;
let txFilterOptionsLoaded = false;

// ── Безопасность ──────────────────────────────────────────────────────────────
// Таймер простоя убран совсем (решено 2026-08-18, viewer-decisions.md): пока
// экран горит и человек читает список — выкидывать не за что, а разблокированный
// телефон без движения и так гасит экран сам. Остаётся только допуск на возврат:
// ушли и вернулись быстрее RETURN_GRACE_MS — сессия жива без PIN; позже — выход.
//
// НАЙДЕНО 2026-08-20: одного 'visibilitychange' мало — на мобильных (особенно
// в PWA, добавленном на экран «Домой») он ненадёжно фиксирует уход/возврат при
// переключении приложений, а 'pageshow' с persisted=true срабатывает только на
// восстановление из bfcache (навигация назад-вперёд), не на обычный возврат в
// уже открытую вкладку. Дублируем сигналы уходов/возвратов через 'blur'/'focus'
// окна и убираем условие persisted у 'pageshow' — checkReturn() безопасно
// ничего не делает, если hiddenAt всё равно null (см. ниже).
function lock() { location.href = '/logout'; }

let hiddenAt = null;
function markLeft() { if (hiddenAt === null) hiddenAt = Date.now(); }
function checkReturn() {
  if (hiddenAt !== null && Date.now() - hiddenAt > RETURN_GRACE_MS) lock();
  hiddenAt = null;
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) markLeft(); else checkReturn();
});
window.addEventListener('pagehide', markLeft);
window.addEventListener('blur',     markLeft);
window.addEventListener('pageshow', checkReturn);
window.addEventListener('focus',    checkReturn);

// ── Утилиты ───────────────────────────────────────────────────────────────────
function escHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function fmt(bal, cur) {
  const sign = bal >= 0 ? '+' : '';
  return sign + bal.toFixed(2) + ' ' + cur;
}

function fmtAmt(amt, cur) {
  return amt.toFixed(0) + ' ' + (cur || '');
}

// ── Вкладки ───────────────────────────────────────────────────────────────────
const TAB_NAMES = {
  accounts: 'Счета', spending: 'Баланс', tx: 'Операции', summary: 'Сводка',
  budgets: 'Бюджеты', piggy: 'Копилки', bills: 'Подписки', attention: 'Внимание'
};
// Подэкраны «Сводки»: своей кнопки в нижней панели у них нет — подсвечивается
// кнопка «Сводка», а возврат идёт по ссылке «← Сводка».
const SUMMARY_SUB = ['budgets', 'piggy', 'bills'];
// Подэкран группы счетов (пункт M) — та же логика, но подсвечивается «Счета».
const ACCOUNTS_SUB = ['account-group'];
let currentTab = 'accounts';
function switchTab(name, opts) {
  opts = opts || {};
  const prevTab = currentTab;
  currentTab = name;
  // Новая вкладка открывается сверху. Раньше этого не делали и делать было
  // нельзя: прокручивалась страница целиком, и сброс прокрутки дёргал бы всё
  // окно вместе с адресной строкой браузера — браузер и так подрезал её сам,
  // как придётся. Теперь прокручивается только область содержимого, поэтому
  // сброс дешёвый, ничего вне её не двигает и делает переход предсказуемым:
  // всегда начало новой вкладки, а не случайное место, куда пришлась
  // прокрутка предыдущей.
  if (prevTab !== name) {
    const box = document.getElementById('scroller');
    if (box) box.scrollTop = 0;
  }
  // Каждое переключение вкладки — новая запись в истории браузера, кроме
  // случая, когда сам switchTab вызван из обработчика popstate (иначе
  // кнопка «назад» плодила бы новые записи вместо навигации по ним).
  if (!opts.fromPopState) {
    history.pushState({tab: name}, '', location.href);
  }
  // Заголовок группы счетов — не фиксированная строка из TAB_NAMES, а имя
  // самой группы (пункт M, например «Revolut»).
  document.getElementById('section-title').textContent =
    name === 'account-group' ? currentAccountGroup : (TAB_NAMES[name] || '');
  // Подпись диапазона дат в шапке — только на «Балансе», где она вообще
  // имеет смысл; на остальных вкладках прошлое значение просто прячется,
  // не сбрасывается (loadSpending() перезапишет текст при следующем заходе).
  document.getElementById('period-range').style.display = (name === 'spending') ? '' : 'none';
  // Направленный въезд панели — только между вкладками верхнего уровня, где
  // порядок однозначен (SWIPE_TABS); для подэкранов «Сводки» и переходов
  // через popstate остаётся обычное затухание (panelIn из CSS).
  const fromIdx = SWIPE_TABS.indexOf(prevTab);
  const toIdx = SWIPE_TABS.indexOf(name);
  // opts.fromSwipe — панель уже приехала под пальцем (см. bindSwipe), её
  // не надо ещё раз анимировать въездом: это дало бы второй рывок сразу
  // после первого.
  //
  // 2026-08-26, жалоба Макса: «после свайпа страница исчезает и снова
  // появляется». Намерение выше было верным, а исполнение — нет. Для
  // fromSwipe здесь стояло `''`, и это НЕ «без анимации»: пустая строка
  // СНИМАЕТ инлайновое свойство, после чего вступает правило из CSS
  // (`#panel-*: animation: panelIn .18s ease`), а `animation:'none'` с
  // принудительным reflow двумя строками ниже гарантирует, что оно
  // запустится заново. Панель, только что доехавшая под пальцем, гасла до
  // opacity 0 и проявлялась снова. Замерено: 1 → 0 → 0.46 → … → 1 за ~180 мс
  // ПОСЛЕ окончания свайпа.
  //
  // 'none' — единственное значение, которое действительно означает «никакой
  // анимации»: оно перебивает правило из CSS, а не уступает ему. На обычных
  // (не свайповых) переходах по-прежнему '' — там затухание из CSS уместно
  // и является единственной анимацией перехода.
  const slideAnim = opts.fromSwipe
    ? 'none'
    : ((fromIdx !== -1 && toIdx !== -1 && fromIdx !== toIdx)
        ? (toIdx > fromIdx ? 'panelInRight .2s ease' : 'panelInLeft .2s ease')
        : '');
  let targetEl = null;
  for (const p of ['accounts','spending','tx','summary','budgets','piggy','bills','attention','account-group']) {
    const el = document.getElementById('panel-' + p);
    el.style.display = (name === p) ? '' : 'none';
    if (name === p) targetEl = el;
  }
  // Панель уже отрисована (display не none) — форсируем reflow, чтобы
  // анимация переиграла заново, включая случай, когда slideAnim совпадает со
  // значением, уже стоявшим на элементе от прошлого переключения.
  if (targetEl) {
    targetEl.style.animation = 'none';
    void targetEl.offsetWidth;
    targetEl.style.animation = slideAnim;
  }
  // Кнопка «Сводка» остаётся подсвеченной, пока открыт любой её подэкран;
  // «Счета» — то же самое, пока открыт подэкран группы счетов (пункт M).
  const lit = SUMMARY_SUB.includes(name) ? 'summary'
    : ACCOUNTS_SUB.includes(name) ? 'accounts' : name;
  for (const t of ['accounts','spending','tx','summary','attention']) {
    document.getElementById('tab-' + t).className = 'tab' + (lit === t ? ' active' : '');
  }
  if (name === 'spending' && !cachedExpense.length && !cachedIncome.length) loadSpending();
  if (name === 'tx' && !document.getElementById('tx-list').dataset.loaded) loadTx(true);
  if (name === 'summary') loadSummary();
  if (name === 'budgets' && !document.getElementById('budgets-list').dataset.loaded) loadBudgets();
  if (name === 'piggy' && !document.getElementById('piggy-list').dataset.loaded) loadPiggy();
  if (name === 'bills' && !document.getElementById('bills-list').dataset.loaded) loadBills();
  // «Внимание» — без dataset.loaded, перезагружаем каждый раз: список проблем
  // должен отражать текущее состояние, устаревшая («уже решённая») строка
  // здесь хуже лишнего запроса.
  if (name === 'attention') loadAttention();
}

function openDetail(name) {
  switchTab(name);
}

function refreshCurrent() {
  const refreshers = {
    accounts: loadAccounts,
    spending: loadSpending,
    tx: () => loadTx(true),
    summary: () => loadSummary(true),
    budgets: loadBudgets,
    piggy: loadPiggy,
    bills: loadBills,
    attention: loadAttention,
    'account-group': refreshAccountGroupDetail
  };
  const fn = refreshers[currentTab];
  if (fn) fn();
}

// ── Различение "тап/скролл" по сдвигу пальца ──────────────────────────────────
// Ничего не делаем на pointerdown (чтобы не мешать нативному скроллу страницы).
// Если палец сдвинулся больше MOVE_TOLERANCE px — это скролл, а не тап/holд,
// и жест отменяется.
const MOVE_TOLERANCE = 10; // px
const HOLD_DELAY      = 220; // ms — задержка перед раскрытием суммы (Счета)

function bindTap(el, onTap) {
  let sx = 0, sy = 0, moved = false, active = false;
  el.addEventListener('pointerdown', (e) => {
    sx = e.clientX; sy = e.clientY; moved = false; active = true;
  }, { passive: true });
  el.addEventListener('pointermove', (e) => {
    if (!active) return;
    if (Math.abs(e.clientX - sx) > MOVE_TOLERANCE || Math.abs(e.clientY - sy) > MOVE_TOLERANCE) {
      moved = true;
    }
  }, { passive: true });
  const finish = (e) => {
    if (active && !moved) onTap(e);
    active = false;
  };
  el.addEventListener('pointerup', finish, { passive: true });
  el.addEventListener('pointercancel', () => { active = false; }, { passive: true });
}

// ── Счета: hold-to-reveal ─────────────────────────────────────────────────────
function bindHold(rowEl, valEl, real) {
  valEl.dataset.real = real;
  if (allRevealed) { valEl.textContent = real; valEl.classList.remove('masked'); }
  let sx = 0, sy = 0, moved = false, timer = null;
  const reveal = () => {
    valEl.textContent = real;
    valEl.classList.remove('masked');
  };
  const hide = () => {
    if (allRevealed) return;
    valEl.textContent = MASK; valEl.classList.add('masked');
  };
  rowEl.addEventListener('pointerdown', (e) => {
    sx = e.clientX; sy = e.clientY; moved = false;
    timer = setTimeout(() => { if (!moved) reveal(); }, HOLD_DELAY);
  }, { passive: true });
  rowEl.addEventListener('pointermove', (e) => {
    if (Math.abs(e.clientX - sx) > MOVE_TOLERANCE || Math.abs(e.clientY - sy) > MOVE_TOLERANCE) {
      moved = true;
      clearTimeout(timer);
    }
  }, { passive: true });
  rowEl.addEventListener('pointerup', () => { clearTimeout(timer); hide(); }, { passive: true });
  rowEl.addEventListener('pointercancel', () => { clearTimeout(timer); hide(); }, { passive: true });
  rowEl.addEventListener('contextmenu', (e) => e.preventDefault());
}

// Комбинация bindHold (долгое нажатие показывает сумму) и тапа (короткое
// нажатие делает действие) НА ОДНОМ элементе — нужно виджету группы счетов
// (пункт M): зажать — увидеть сумму, тап — открыть список счетов группы.
// Простое сочетание bindHold+bindTap на одном элементе конфликтует: после
// удержания отпускание пальца засчиталось бы ещё и как тап (см.
// viewer-decisions.md, «Группировка счетов»). Здесь один общий жест решает,
// какой из двух исходов случился.
function bindHoldOrTap(rowEl, valEl, real, onTap) {
  valEl.dataset.real = real;
  if (allRevealed) { valEl.textContent = real; valEl.classList.remove('masked'); }
  let sx = 0, sy = 0, moved = false, timer = null, revealed = false;
  rowEl.addEventListener('pointerdown', (e) => {
    sx = e.clientX; sy = e.clientY; moved = false; revealed = false;
    timer = setTimeout(() => {
      if (moved) return;
      revealed = true;
      valEl.textContent = real; valEl.classList.remove('masked');
    }, HOLD_DELAY);
  }, { passive: true });
  rowEl.addEventListener('pointermove', (e) => {
    if (Math.abs(e.clientX - sx) > MOVE_TOLERANCE || Math.abs(e.clientY - sy) > MOVE_TOLERANCE) {
      moved = true;
      clearTimeout(timer);
    }
  }, { passive: true });
  rowEl.addEventListener('pointerup', () => {
    clearTimeout(timer);
    if (revealed) {
      if (!allRevealed) { valEl.textContent = MASK; valEl.classList.add('masked'); }
    } else if (!moved) {
      onTap();
    }
  }, { passive: true });
  rowEl.addEventListener('pointercancel', () => {
    clearTimeout(timer);
    if (revealed && !allRevealed) { valEl.textContent = MASK; valEl.classList.add('masked'); }
  }, { passive: true });
  rowEl.addEventListener('contextmenu', (e) => e.preventDefault());
}

// Маскирование для долгоживущих элементов (пункт O-3, Баланс: итоги дохода/
// расхода/сальдо) — в отличие от карточек Счетов/Копилок/Операций, эти три
// span'а не пересоздаются при каждой перерисовке, а просто меняют textContent
// при смене периода/потока (renderFlowTotals вызывается многократно за время
// жизни страницы). Обычный bindHold запомнил бы "real" ОДИН раз при первой
// привязке — после смены периода зажатие показывало бы уже устаревшую сумму.
// Решение: привязать жест один раз при загрузке страницы (см. вызов ниже),
// а reveal/hide всегда читают el.dataset.real — его обновляет каждый вызов
// setMaskedTotal(), а не сама привязка жеста.
function bindHoldFromDataset(el) {
  let sx = 0, sy = 0, moved = false, timer = null;
  const reveal = () => { el.textContent = el.dataset.real || MASK; el.classList.remove('masked'); };
  const hide = () => { if (allRevealed) return; el.textContent = MASK; el.classList.add('masked'); };
  el.addEventListener('pointerdown', (e) => {
    sx = e.clientX; sy = e.clientY; moved = false;
    timer = setTimeout(() => { if (!moved) reveal(); }, HOLD_DELAY);
  }, { passive: true });
  el.addEventListener('pointermove', (e) => {
    if (Math.abs(e.clientX - sx) > MOVE_TOLERANCE || Math.abs(e.clientY - sy) > MOVE_TOLERANCE) {
      moved = true;
      clearTimeout(timer);
    }
  }, { passive: true });
  el.addEventListener('pointerup', () => { clearTimeout(timer); hide(); }, { passive: true });
  el.addEventListener('pointercancel', () => { clearTimeout(timer); hide(); }, { passive: true });
  el.addEventListener('contextmenu', (e) => e.preventDefault());
}

// Обновляет отображаемое значение долгоживущего маскируемого элемента:
// dataset.real — всегда свежий (его же читает toggleRevealAll), видимый
// текст — в зависимости от текущего состояния (allRevealed или уже
// раскрыт вручную этот конкретный элемент).
function setMaskedTotal(el, realText) {
  el.dataset.real = realText;
  if (allRevealed || !el.classList.contains('masked')) {
    el.textContent = realText;
    el.classList.remove('masked');
  } else {
    el.textContent = MASK;
  }
}

// ── Свайп между вкладками верхнего уровня (пункт B, коммит 2) ─────────────────
// Порядок — как в нижней навигации. Подэкраны «Сводки» (бюджеты/копилки/счета
// к оплате) в свайп не входят — план требует свайп только для вкладок
// верхнего уровня, у подэкранов есть своя ссылка «← Сводка».
const SWIPE_TABS = ['accounts', 'spending', 'tx', 'summary', 'attention'];
const SWIPE_MIN_DX = 70; // px — порог, чтобы считать жест свайпом
const SWIPE_EDGE_GUARD = 24; // px — не перехватывать жест, начатый у самого
                              // края экрана: там системный "назад" на Android,
                              // его перехватывать нельзя (конфликт №3 из плана)

function anyModalOpen() {
  // 2026-08-24: раньше здесь был список из 10 id, а модалок в разметке 13.
  // Не перечислялись revolut-modal, revolut-undo-modal и
  // reconcile-help-modal — то есть горизонтальный свайп по списку сверки
  // Revolut (длинный список с чекбоксами, по которому как раз возят
  // пальцем) переключал вкладку ЗА открытой модалкой. Список руками больше
  // не ведём: спрашиваем саму разметку, тогда следующая добавленная
  // модалка учтётся сама.
  return !!document.querySelector('.modal-overlay:not(.hidden)');
}

(function bindSwipe() {
  // 2026-08-24. Раньше переключение происходило целиком на `pointerup`:
  // палец ехал через полэкрана, на экране не двигалось ничего, потом
  // панель въезжала за 0.2 с. Макс называл это «свайпы с задержкой» —
  // задержки в коде не было, не было отклика. Решение «drag-follow
  // сознательно не делаем» (2026-08-20) им же пересмотрено 2026-08-24.
  //
  // Устройство: текущая панель едет трансформом и ОСТАЁТСЯ В ПОТОКЕ (иначе
  // прыгала бы высота страницы), соседняя показывается превью через
  // `position: fixed` по замеру видимой части текущей — fixed, а не
  // absolute, чтобы превью было видно независимо от прокрутки страницы.
  // На отпускании: за порогом — доворот и коммит через switchTab, иначе
  // возврат на место.
  const SNAP_MS = 190;
  let sx = 0, sy = 0, dx = 0, active = false, dir = null; // dir: null | 'h' | 'v'
  let curEl = null, nbEl = null, nbName = null, vw = 0, animating = false;
  // Сторона соседа запоминается ОТДЕЛЬНО, а не выводится из текущего
  // смещения: при отмене свайпа доводка идёт к нулю, знак смещения там
  // теряется, и сосед уехал бы не в ту сторону — то есть пролетел бы
  // через весь экран за спиной текущей панели. Поймано симуляцией
  // арифметики доводки до первой живой проверки.
  let nbBase = 0; // +vw — сосед справа (свайп влево), -vw — сосед слева

  const panel = (name) => document.getElementById('panel-' + name);
  const neighbourOf = (sign) => {
    const idx = SWIPE_TABS.indexOf(currentTab);
    if (idx === -1) return null;
    const to = sign < 0 ? idx + 1 : idx - 1;
    return (to >= 0 && to < SWIPE_TABS.length) ? SWIPE_TABS[to] : null;
  };

  function showNeighbour(name, sign) {
    if (nbName === name) return;
    hideNeighbour();
    if (!name) return;
    nbName = name;
    nbBase = sign < 0 ? vw : -vw;
    nbEl = panel(name);
    const r = curEl.getBoundingClientRect();
    nbEl.style.animation = 'none';
    nbEl.style.display = '';
    nbEl.classList.add('panel-incoming', 'panel-swiping');
    nbEl.style.left = r.left + 'px';
    nbEl.style.width = r.width + 'px';
    // Верх — по замеру текущей панели, но не выше верхней кромки области
    // содержимого: панель, прокрученная вниз, начинается выше неё, и
    // приезжающая соседка иначе залезла бы под шапку.
    const box = document.getElementById('scroller').getBoundingClientRect();
    const top = Math.max(r.top, box.top);
    nbEl.style.top = top + 'px';
    // 2026-08-26: было `window.innerHeight - top`. С неподвижной оболочкой
    // низ окна и низ области содержимого — разные вещи: под областью лежит
    // панель вкладок. По окну соседка получалась выше нужного и заезжала
    // под вкладки. Меряем по самой области.
    nbEl.style.maxHeight = (box.bottom - top) + 'px';
  }

  function hideNeighbour() {
    if (!nbEl) return;
    nbEl.classList.remove('panel-incoming', 'panel-swiping');
    nbEl.style.cssText = '';
    nbEl.style.display = 'none';
    nbEl = null; nbName = null; nbBase = 0;
  }

  function clearCur() {
    if (!curEl) return;
    curEl.classList.remove('panel-swiping');
    curEl.style.transition = '';
    curEl.style.transform = '';
    // 2026-08-26, жалоба Макса: «когда свайпаю, но не досвайпываю до конца,
    // страница, с которой я НЕ ушёл, бликает». Здесь стояло `''` — ровно та
    // же ошибка, что была в switchTab тем же утром, только на пути отмены
    // жеста. Пустая строка не выключает анимацию, а СНИМАЕТ инлайновое
    // свойство: `animation: none`, поставленное в pointermove на время
    // свайпа, исчезает, и вступает правило из CSS
    // (`#panel-*: animation: panelIn`), которое стартует с opacity 0.
    // Панель, никуда не уезжавшая, гасла в ноль и проявлялась заново.
    // Замерено: 1 → 0 → 0.26 → … → 1 после отпускания пальца.
    //
    // 'none' — значение, которое действительно перебивает правило из CSS.
    // Оставить его инлайном безопасно: любое следующее переключение вкладки
    // задаёт animation заново в switchTab, а панели, уже находящейся на
    // экране, анимация ВЪЕЗДА не нужна ни при каком раскладе.
    curEl.style.animation = 'none';
    curEl = null;
  }

  function place(offset) {
    if (curEl) curEl.style.transform = 'translateX(' + offset + 'px)';
    if (nbEl) nbEl.style.transform = 'translateX(' + (offset + nbBase) + 'px)';
  }

  document.body.addEventListener('pointerdown', (e) => {
    active = false;
    // Конфликт №1 (свайп против панелей ввода): жест выключен, пока открыта
    // любая модалка, и вне вкладок верхнего уровня (подэкраны «Сводки»).
    if (animating || anyModalOpen() || !SWIPE_TABS.includes(currentTab)) return;
    if (e.clientX < SWIPE_EDGE_GUARD || e.clientX > window.innerWidth - SWIPE_EDGE_GUARD) return;
    sx = e.clientX; sy = e.clientY; dx = 0; dir = null; active = true;
    vw = window.innerWidth;
  }, { passive: true });

  document.body.addEventListener('pointermove', (e) => {
    if (!active) return;
    dx = e.clientX - sx;
    const dy = e.clientY - sy;
    // Захват направления по первым пикселям (конфликт №2 — против
    // удержания для показа сумм): используем тот же MOVE_TOLERANCE, что и
    // bindTap/bindHold, чтобы порог был одинаковым во всём приложении.
    // Дальше направление не пересматривается — иначе долгий диагональный
    // свайп мог бы "передумать" на середине жеста.
    if (dir === null && (Math.abs(dx) > MOVE_TOLERANCE || Math.abs(dy) > MOVE_TOLERANCE)) {
      dir = Math.abs(dx) > Math.abs(dy) ? 'h' : 'v';
      if (dir === 'h') {
        curEl = panel(currentTab);
        curEl.style.animation = 'none';
        curEl.classList.add('panel-swiping');
      }
    }
    if (dir !== 'h' || !curEl) return;
    // Сосед пересматривается прямо по ходу жеста: палец может поехать в
    // другую сторону, не отрываясь от экрана.
    const sign = Math.sign(dx) || -1;
    showNeighbour(neighbourOf(sign), sign);
    // У крайних вкладок соседа нет — тянем с сопротивлением, чтобы жест не
    // выглядел сломанным, но и не обещал перехода, которого не будет.
    place(nbEl ? dx : dx / 4);
  }, { passive: true });

  function settle(commit) {
    const target = commit ? (dx < 0 ? -vw : vw) : 0;
    const goTo = nbName;
    animating = true;
    if (curEl) curEl.style.transition = 'transform ' + SNAP_MS + 'ms cubic-bezier(.2,.9,.25,1)';
    if (nbEl) nbEl.style.transition = 'transform ' + SNAP_MS + 'ms cubic-bezier(.2,.9,.25,1)';
    // Кадр между установкой transition и новым transform — иначе браузер
    // склеит их в одно вычисление и доворот произойдёт мгновенно.
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        place(target);
        setTimeout(() => {
          hideNeighbour();
          clearCur();
          animating = false;
          if (commit && goTo) switchTab(goTo, {fromSwipe: true});
        }, SNAP_MS);
      });
    });
  }

  const finish = () => {
    // Пока идёт доворот, посторонний тап не должен разбирать состояние
    // из-под анимации: иначе hideNeighbour()/clearCur() выполнились бы
    // раньше отложенного switchTab, и тот переключил бы вкладку уже на
    // руинах. Свой setTimeout доведёт всё до конца сам.
    if (animating) { active = false; dir = null; return; }
    if (active && dir === 'h' && curEl) {
      const passed = Math.abs(dx) > SWIPE_MIN_DX && !!nbEl;
      settle(passed);
    } else {
      hideNeighbour();
      clearCur();
    }
    active = false; dir = null;
  };
  document.body.addEventListener('pointerup', finish, { passive: true });
  document.body.addEventListener('pointercancel', () => {
    if (animating) { active = false; dir = null; return; }
    if (dir === 'h' && curEl) settle(false); else { hideNeighbour(); clearCur(); }
    active = false; dir = null;
  }, { passive: true });
})();

// Итоги Баланса (пункт O-3) — привязка жеста один раз при загрузке страницы,
// см. комментарий у bindHoldFromDataset.
['income-total', 'expense-total', 'saldo-amount'].forEach(id => {
  bindHoldFromDataset(document.getElementById(id));
});

const EYE_ICON =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
  '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7z"/><circle cx="12" cy="12" r="3"/></svg>';
const EYE_OFF_ICON =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
  '<path d="M3 3l18 18"/><path d="M10.6 5.2A10.6 10.6 0 0 1 22 12s-1 2-3 3.9M6.2 6.9C4 8.6 2 12 2 12s3.6 7 10 7c1.4 0 2.7-.3 3.8-.8"/>' +
  '<path d="M9.5 10a3 3 0 0 0 4.2 4.2"/></svg>';

function toggleRevealAll() {
  allRevealed = !allRevealed;
  const btn = document.getElementById('reveal-btn');
  btn.innerHTML = allRevealed ? EYE_OFF_ICON : EYE_ICON;
  btn.classList.toggle('on', allRevealed);
  btn.title = btn.ariaLabel = allRevealed ? 'Скрыть все поля' : 'Показать все поля';
  // .piggy-amounts тут не хватало ещё до пункта O — кнопка "глаз", нажатая
  // прямо на вкладке "Копилки", не трогала уже отрисованные строки (только
  // следующая перерисовка учитывала allRevealed). .bill-amt — пункт O-1.
  // .tx-row-amt/.tx-row-eur — пункт O-2 (Операции). .flow-amount/
  // .flow-saldo-amount/.leg-amt/.tx-amt/.tx-orig — пункт O-3 (Баланс).
  // .budget-amounts — пункт O-4 (Бюджеты), этим пунктом маскирование
  // покрывает все вкладки со суммами. .bar-amt — упущенное место самого O,
  // найдено 2026-08-21 при заведении I-3 (см. drawBar выше): столбчатая
  // диаграмма «Расходов» показывала суммы в открытую всегда, без жеста.
  document.querySelectorAll(
    '.card-bal, .total-amount, .piggy-amounts, .bill-amt, .tx-row-amt, .tx-row-eur, ' +
    '.flow-amount, .flow-saldo-amount, .leg-amt, .tx-amt, .tx-orig, .budget-amounts, .bar-amt'
  ).forEach(el => {
    if (allRevealed) {
      el.textContent = el.dataset.real || MASK;
      el.classList.remove('masked');
    } else {
      el.textContent = MASK;
      el.classList.add('masked');
    }
  });
}

// ── Счета: группы как виджеты (пункт M) ────────────────────────────────────────
// Источник группы — сам текст имени счёта в Firefly, разделитель " — "
// (длинное тире с пробелами по обе стороны, конвенция viewer-accounts-plan.md).
// Общее правило для ЛЮБОЙ группы, не только Revolut: группа с одним счётом —
// обычная карточка без изменений; с двумя и более — сворачивается в один
// виджет с маскированной суммой (та же логика раскрытия, что у обычной
// карточки) и тапом открывает список счетов группы. Второй уровень (человек
// внутри группы, "Группа — Человек — Валюта") — заголовки-подытоги на
// подэкране группы, не отдельный виджет со своим тапом (см. viewer-decisions.md).
let currentAccountGroup = '';
let currentGroupMembers = [];

function groupAccounts(data) {
  const byGroup = {};
  const singles = [];
  for (const a of data) {
    const parts = a.name.split(' — ');
    if (parts.length >= 2) {
      const g = parts[0];
      (byGroup[g] = byGroup[g] || []).push({ ...a, subLabel: parts.slice(1).join(' — ') });
    } else {
      singles.push(a);
    }
  }
  const groups = {};
  for (const [g, members] of Object.entries(byGroup)) {
    if (members.length >= 2) groups[g] = members;
    else singles.push(members[0]); // группа из одного счёта — не группа
  }
  return { groups, singles };
}

function groupTotals(members) {
  const totals = {};
  for (const m of members) totals[m.currency] = (totals[m.currency] || 0) + parseFloat(m.balance);
  return totals;
}

function fmtTotalsCombined(totals) {
  return Object.entries(totals).map(([cur, sum]) => fmt(sum, cur)).join(' · ');
}

function renderAccountCard(a) {
  const bal = parseFloat(a.balance);
  const cur = a.currency;
  const cls = bal < 0 ? ' neg' : '';
  const card = document.createElement('div');
  card.className = 'card';
  card.innerHTML =
    '<span class="card-name"></span>' +
    '<span class="card-bal masked' + cls + '">' + MASK + '</span>';
  card.querySelector('.card-name').textContent = a.name;
  // 2026-08-23, ОТКАЧЕНО по прямой просьбе Макса: тап по карточке БОЛЬШЕ НЕ
  // открывает меню действий — переименование/удаление глобальны (меняют
  // Firefly для всех, включая Аню), не должны всплывать от одного случайного
  // тапа. Оба действия теперь только через «Настройки» → отдельная кнопка →
  // список счетов (openAccountPicker), см. ниже. Здесь — снова просто
  // bindHold, как было ДО пункта R.
  bindHold(card, card.querySelector('.card-bal'), fmt(bal, cur));
  return card;
}

function renderGroupCard(name, members) {
  const totals = groupTotals(members);
  const anyNeg = Object.values(totals).some(v => v < 0);
  const card = document.createElement('div');
  card.className = 'card group-card';
  card.innerHTML =
    '<span class="card-name"></span>' +
    '<div class="card-right">' +
      '<span class="card-bal masked' + (anyNeg ? ' neg' : '') + '"></span>' +
      '<span class="group-arrow">▶</span>' +
    '</div>';
  card.querySelector('.card-name').textContent = name;
  const balEl = card.querySelector('.card-bal');
  balEl.textContent = MASK;
  bindHoldOrTap(card, balEl, fmtTotalsCombined(totals), () => openAccountGroup(name, members));
  return card;
}

function renderGroupMemberRow(m) {
  const bal = parseFloat(m.balance);
  const cls = bal < 0 ? ' neg' : '';
  const card = document.createElement('div');
  card.className = 'card';
  card.innerHTML =
    '<span class="card-name"></span>' +
    '<span class="card-bal masked' + cls + '">' + MASK + '</span>';
  card.querySelector('.card-name').textContent = m.subLabel;
  // 2026-08-23, ОТКАЧЕНО вместе с renderAccountCard — см. комментарий там.
  bindHold(card, card.querySelector('.card-bal'), fmt(bal, m.currency));
  return card;
}

// Вынесено из renderAccountGroupDetail 2026-08-23: та же разбивка "по
// человеку, если у всех членов есть второй сегмент" нужна теперь в двух
// местах — на подэкране группы (как раньше) и прямо на "Счетах", когда
// фильтр видимости оставил ровно одну группу и больше ничего (см.
// loadAccounts) — тогда обёртка "открой группу, чтобы увидеть Макса/Аню"
// сама по себе лишняя, разбивка вставляется сразу.
function renderGroupMembersInto(cont, members) {
  // Если у ВСЕХ членов группы subLabel режется ещё раз (у Revolut —
  // "Макс — EUR", после первого среза уже был снят сегмент группы) — второй
  // уровень есть, рисуем заголовки-подытоги по человеку. Если хотя бы у
  // одного subLabel одного сегмента (просто "EUR") — второго уровня нет,
  // список плоский.
  const subParts = members.map(m => m.subLabel.split(' — '));
  const hasPersonLevel = subParts.every(p => p.length >= 2);
  if (hasPersonLevel) {
    const byPerson = {};
    members.forEach((m, i) => {
      const person = subParts[i][0];
      const rest = subParts[i].slice(1).join(' — ');
      (byPerson[person] = byPerson[person] || []).push({ ...m, subLabel: rest });
    });
    // 2026-08-23: сортировка (accountsSortMode) применяется и здесь — и к
    // порядку людей (по имени/по их общей сумме в pc_balance), и к порядку
    // карманов ВНУТРИ каждого человека — тот же принцип, что на верхнем
    // уровне "Счетов" (sortAccountEntries), просто с двумя уровнями вместо одного.
    const personEntries = Object.entries(byPerson).map(([person, list]) => ({
      sortName: person,
      sortAmount: list.reduce((s, m) => s + (parseFloat(m.pc_balance) || 0), 0),
      person, list,
    }));
    for (const { person, list } of sortAccountEntries(personEntries)) {
      const header = document.createElement('div');
      header.className = 'group-person-header';
      header.innerHTML =
        '<span class="group-person-name"></span>' +
        '<span class="card-bal masked"></span>';
      header.querySelector('.group-person-name').textContent = person;
      const totalsEl = header.querySelector('.card-bal');
      totalsEl.textContent = MASK;
      bindHold(header, totalsEl, fmtTotalsCombined(groupTotals(list)));
      cont.appendChild(header);
      const sortedList = sortAccountEntries(list.map(m => ({
        sortName: m.subLabel, sortAmount: parseFloat(m.pc_balance) || 0, m,
      }))).map(e => e.m);
      for (const m of sortedList) cont.appendChild(renderGroupMemberRow(m));
    }
  } else {
    const sorted = sortAccountEntries(members.map(m => ({
      sortName: m.subLabel, sortAmount: parseFloat(m.pc_balance) || 0, m,
    }))).map(e => e.m);
    for (const m of sorted) cont.appendChild(renderGroupMemberRow(m));
  }
}

function renderAccountGroupDetail(name, members) {
  const cont = document.getElementById('account-group-content');
  cont.innerHTML = '';
  renderGroupMembersInto(cont, members);
}

function openAccountGroup(name, members) {
  currentAccountGroup = name;
  currentGroupMembers = members;
  renderAccountGroupDetail(name, members);
  switchTab('account-group');
}

async function refreshAccountGroupDetail() {
  try {
    const r = await fetch('/api/accounts');
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const raw = await r.json();
    // Скрытые фильтром счета (accountsHiddenSet) не должны появляться и
    // здесь — иначе спрятанный на "Счетах" счёт "всплывёт" внутри уже
    // открытого подэкрана группы.
    const data = raw.filter(a => !accountsHiddenSet.has(a.name));
    const { groups } = groupAccounts(data);
    const members = groups[currentAccountGroup];
    if (members) {
      currentGroupMembers = members;
      renderAccountGroupDetail(currentAccountGroup, members);
    }
  } catch (e) {
    document.getElementById('account-group-content').innerHTML =
      '<div class="error">Ошибка загрузки (' + e + ')</div>';
  }
}

// ── Загрузка счетов ───────────────────────────────────────────────────────────
// accountsHiddenSet — счета, скрытые фильтром видимости текущего пользователя
// (2026-08-23, своя личность у Макса и у Ани — см. viewer-decisions.md).
// Глобальная, не локальная в loadAccounts(): её же читает
// refreshAccountGroupDetail(), чтобы скрытый счёт не "всплыл" внутри уже
// открытого подэкрана группы.
let accountsHiddenSet = new Set();
let accountsAllRaw = []; // несписанный фильтром список — из него строится чек-лист
// Сортировка "Счетов" (2026-08-23) — 'default' (порядок Firefly, как раньше),
// 'name' (А-Я) или 'amount' (по убыванию pc_balance). Глобальная, не
// параметр функций — читается и в основном списке, и внутри разбивки по
// человеку (renderGroupMembersInto), чтобы оба места сортировались одинаково.
// Дефолт — 'name', не 'default' (Y, 2026-08-23, по прямой просьбе Макса:
// "любые списки прежде всего сортируются по имени"); режим 'default' сам
// по себе НЕ убран — Q явно вводил его как один из трёх осмысленных
// вариантов просмотра, просто он больше не стартовый.
let accountsSortMode = 'name';

function sortAccountEntries(list) {
  if (accountsSortMode === 'name') {
    return [...list].sort((a, b) => a.sortName.localeCompare(b.sortName, 'ru'));
  }
  if (accountsSortMode === 'amount') {
    return [...list].sort((a, b) => b.sortAmount - a.sortAmount);
  }
  return list;
}

function cycleAccountsSort() {
  accountsSortMode = accountsSortMode === 'default' ? 'name'
                    : accountsSortMode === 'name'    ? 'amount'
                    : 'default';
  document.getElementById('acc-sort-label').textContent =
    accountsSortMode === 'name'   ? 'По имени (А-Я)' :
    accountsSortMode === 'amount' ? 'По сумме' :
    'Обычный порядок';
  loadAccounts();
}

async function loadAccounts() {
  try {
    const [r, hr] = await Promise.all([
      fetch('/api/accounts'),
      fetch('/api/accounts-visibility'),
    ]);
    if (r.status === 401 || hr.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const allData = await r.json();
    accountsAllRaw = allData;
    const hiddenNames = hr.ok ? ((await hr.json()).hidden || []) : [];
    accountsHiddenSet = new Set(hiddenNames);
    renderAccountFilterList();

    const data = allData.filter(a => !accountsHiddenSet.has(a.name));
    const cont = document.getElementById('accounts-content');
    if (!data.length) {
      cont.innerHTML = '<div class="error">Все счета скрыты фильтром — нажмите значок фильтра выше</div>';
      return;
    }
    // Итоги — перед списком карточек, не после (пункт L READINESS.md: суммы
    // по валютам уже считались, просто выводились в конец списка — теперь
    // видны сразу сверху, без прокрутки). Разметка карточек и hold-to-reveal
    // не меняются, считается то же самое — только раньше строится и раньше
    // вставляется в DOM.
    // 2026-08-23: считается только по ВИДИМЫМ (после фильтра) счетам —
    // прямой выбор Макса ("Итого = только видимые"), не по всем разом.
    const totals = {};
    for (const a of data) {
      totals[a.currency] = (totals[a.currency] || 0) + parseFloat(a.balance);
    }
    // 2026-08-23: сами валютные строки объединены в один блок "Итого"
    // (totals-group) вместо N отдельных одинаковых карточек — по просьбе
    // Макса, чисто визуальная правка поверх готового пункта L.
    cont.innerHTML = '';
    const totalsWrap = document.createElement('div');
    totalsWrap.className = 'totals-group';
    const totalsHeader = document.createElement('div');
    totalsHeader.className = 'totals-group-header';
    totalsHeader.textContent = 'Итого';
    totalsWrap.appendChild(totalsHeader);
    for (const [cur, total] of Object.entries(totals)) {
      const row = document.createElement('div');
      row.className = 'totals-group-row';
      row.innerHTML =
        '<span class="total-label"></span>' +
        '<span class="total-amount masked">' + MASK + '</span>';
      row.querySelector('.total-label').textContent = cur;
      bindHold(row, row.querySelector('.total-amount'), fmt(total, cur));
      totalsWrap.appendChild(row);
    }
    cont.appendChild(totalsWrap);
    // Группы (пункт M) — виджет рисуется один раз, в позиции первого своего
    // члена по исходному порядку Firefly; счета без группы или из группы
    // размера 1 — обычные карточки, как и было.
    const { groups, singles } = groupAccounts(data);
    const groupNames = Object.keys(groups);
    // 2026-08-23, по прямой просьбе Макса: если фильтр оставил видимым
    // РОВНО ОДНУ группу и вообще ничего больше — сама группировка "по
    // банку" теряет смысл (нечего от неё отличать), поэтому виджет с тапом
    // пропускается, и сразу разворачивается её разбивка по человеку (или
    // плоский список, если разбивки по человеку нет) — то же самое, что
    // видно на подэкране группы, только без промежуточного тапа. Правило не
    // привязано к имени "Revolut" — сработает для любой единственной
    // видимой группы.
    if (groupNames.length === 1 && singles.length === 0) {
      renderGroupMembersInto(cont, groups[groupNames[0]]);
    } else {
      // 2026-08-23: раньше просто шли по data в порядке Firefly — теперь
      // сначала собирается список "элементов верхнего уровня" (группа ИЛИ
      // одиночный счёт), к нему применяется выбранная сортировка
      // (accountsSortMode), и только потом рендерится — иначе сортировать
      // было бы нечего, порядок и есть единственный побочный эффект.
      const renderedGroups = new Set();
      const topLevel = [];
      for (const a of data) {
        const parts = a.name.split(' — ');
        const g = parts.length >= 2 ? parts[0] : null;
        if (g && groups[g]) {
          if (renderedGroups.has(g)) continue;
          renderedGroups.add(g);
          const members = groups[g];
          topLevel.push({
            sortName: g,
            sortAmount: members.reduce((s, m) => s + (parseFloat(m.pc_balance) || 0), 0),
            render: () => renderGroupCard(g, members),
          });
        } else {
          topLevel.push({
            sortName: a.name,
            sortAmount: parseFloat(a.pc_balance) || 0,
            render: () => renderAccountCard(a),
          });
        }
      }
      for (const e of sortAccountEntries(topLevel)) cont.appendChild(e.render());
    }
    document.getElementById('accounts-updated').textContent =
      'Обновлено: ' + new Date().toLocaleTimeString(LOCALE);
  } catch (e) {
    document.getElementById('accounts-content').innerHTML =
      '<div class="error">Ошибка загрузки (' + e + ')</div>';
  }
}

// ── Фильтр видимости счетов (2026-08-23) ────────────────────────────────────
function toggleAccountFilters() {
  const panel = document.getElementById('acc-filter-panel');
  const toggle = document.getElementById('acc-filter-toggle');
  const open = panel.classList.toggle('open');
  toggle.classList.toggle('active', open);
}

function renderAccountFilterList() {
  const list = document.getElementById('acc-filter-list');
  list.innerHTML = '';
  // Y, 2026-08-23: сортировка ЛОКАЛЬНОЙ копии, не самого accountsAllRaw —
  // он же используется как база для 'default' режима основного списка
  // счетов (см. sortAccountEntries), трогать его нельзя, а вот у этого
  // чек-листа своего тумблера порядка нет и не будет, ему просто всегда
  // нужен алфавитный порядок.
  const sortedAll = [...accountsAllRaw].sort((a, b) => a.name.localeCompare(b.name, 'ru'));
  for (const a of sortedAll) {
    const row = document.createElement('label');
    row.className = 'acc-filter-row';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = !accountsHiddenSet.has(a.name);
    cb.onchange = () => onAccountVisibilityToggle(a.name, cb.checked);
    row.appendChild(cb);
    const span = document.createElement('span');
    span.textContent = a.name;
    row.appendChild(span);
    list.appendChild(row);
  }
  document.getElementById('acc-filter-toggle').classList.toggle('has-filters', accountsHiddenSet.size > 0);
}

async function saveAccountVisibility() {
  try {
    await fetch('/api/accounts-visibility', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ hidden: [...accountsHiddenSet] }),
    });
  } catch (e) { /* тихо — не критично, фильтр перечитается при следующей загрузке */ }
}

function onAccountVisibilityToggle(name, visible) {
  if (visible) accountsHiddenSet.delete(name);
  else accountsHiddenSet.add(name);
  saveAccountVisibility();
  loadAccounts();
}

function showAllAccounts() {
  accountsHiddenSet = new Set();
  saveAccountVisibility();
  loadAccounts();
}

// ── Счета: добавление / переименование / удаление (2026-08-23) ──────────────
// Валюта — выпадающий список вместо ручного ввода кода (2026-08-23, по
// просьбе Макса), список тянем из реальных валют этого Firefly, а не
// зашиваем угаданный набор.
async function openAddAccountModal() {
  document.getElementById('add-account-name').value = '';
  document.getElementById('add-account-balance').value = '';
  document.getElementById('add-account-err').textContent = '';
  document.getElementById('add-account-ok').textContent = '';
  const sel = document.getElementById('add-account-currency');
  sel.innerHTML = '<option value="">Загрузка…</option>';
  document.getElementById('add-account-modal').classList.remove('hidden');
  document.getElementById('add-account-name').focus();
  try {
    const r = await fetch('/api/currencies');
    if (r.status === 401) { lock(); return; }
    const codes = await r.json().catch(() => []);
    sel.innerHTML = (codes && codes.length)
      ? codes.map(c => `<option value="${c}">${c}</option>`).join('')
      : '<option value="EUR">EUR</option>';
    if (codes && codes.includes('EUR')) sel.value = 'EUR';
  } catch (e) {
    sel.innerHTML = '<option value="EUR">EUR</option>';
  }
}
function closeAddAccountModal() {
  document.getElementById('add-account-modal').classList.add('hidden');
}
async function submitAddAccount() {
  const name = document.getElementById('add-account-name').value.trim();
  const currency = document.getElementById('add-account-currency').value.trim();
  const balance = document.getElementById('add-account-balance').value.trim() || '0';
  const err = document.getElementById('add-account-err');
  const ok  = document.getElementById('add-account-ok');
  err.textContent = ''; ok.textContent = '';
  if (!name) { err.textContent = 'Введите название'; return; }
  if (!currency) { err.textContent = 'Введите код валюты'; return; }
  try {
    const r = await fetch('/api/account', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, currency_code: currency, opening_balance: balance }),
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401) { lock(); return; }
    if (!r.ok) {
      err.textContent = body.error === 'bad_currency' ? 'Неверный код валюты (например, EUR)'
        : body.error === 'bad_balance' ? 'Неверный начальный баланс'
        : 'Не удалось создать счёт — проверьте код валюты';
      return;
    }
    ok.textContent = 'Счёт добавлен';
    setTimeout(() => { closeAddAccountModal(); loadAccounts(); }, 700);
  } catch (e) {
    err.textContent = 'Ошибка сети';
  }
}

// 2026-08-23: это меню теперь открывается ТОЛЬКО из настроек (openAccountPicker
// в режиме 'delete'), не тапом по карточке на «Счетах» — см. комментарий у
// renderAccountCard. accountActionsTarget хранит { id, name, balance } счёта,
// выбранного в пикере.
let accountActionsTarget = null;
// Счётчик запросов на проверку "пуст ли счёт" — если Макс тапнул по
// карточке, увидел меню, закрыл, тапнул по другой, старый ещё летящий
// ответ не должен переписать состояние кнопки для уже другого счёта.
let accountEmptyCheckSeq = 0;

// 2026-08-23, ПЕРЕСМОТРЕНО по прямой просьбе Макса: раньше кнопка гасла по
// балансу (без сети) — Макс явно попросил точность вместо этого: кнопка
// "Удалить" должна СОВСЕМ не показываться, если у счёта есть операции, а не
// просто выглядеть неактивной. Баланс сам по себе не то же самое, что
// "нет операций" (счёт может быть занулён пришло=ушло), поэтому теперь
// спрашивается напрямую, /api/account-empty, тот же account_transaction_count,
// что и реальная проверка на сервере при удалении — кнопка и барьер смотрят
// на одно и то же число, а не на два разных приближения.
async function openAccountActions(a) {
  accountActionsTarget = a;
  document.getElementById('account-actions-title').textContent = a.name;
  const delBtn = document.getElementById('account-delete-btn');
  const hint = document.getElementById('account-delete-hint');
  delBtn.style.display = 'none';
  hint.textContent = 'Проверка операций…';
  hint.style.display = '';
  document.getElementById('account-actions-modal').classList.remove('hidden');

  const mySeq = ++accountEmptyCheckSeq;
  let empty = false;
  try {
    const r = await fetch('/api/account-empty?id=' + encodeURIComponent(a.id));
    if (r.status === 401) { lock(); return; }
    const body = await r.json().catch(() => ({}));
    empty = r.ok && body.empty === true;
  } catch (e) {
    empty = false; // сеть подвела — трактуем как "не пусто", безопасный отказ
  }
  if (mySeq !== accountEmptyCheckSeq) return; // меню уже открыто для другого счёта
  delBtn.style.display = empty ? '' : 'none';
  hint.textContent = 'Удаление доступно только для счетов без операций';
  hint.style.display = empty ? 'none' : '';
}
function closeAccountActionsModal() {
  document.getElementById('account-actions-modal').classList.add('hidden');
}

// ── Настройки → «Переименовать счёт» / «Удалить счёт»: пикер, 2026-08-23 ──
// Оба действия — глобальные изменения (Firefly, для обоих пользователей),
// по прямой просьбе Макса вынесены из тапа по карточке в отдельные, заведомо
// осознанные кнопки настроек: жмёшь конкретную кнопку → выбираешь счёт из
// списка → и только тогда что-то происходит. Один и тот же пикер на два
// режима, чтобы не дублировать список/загрузку счетов.
let accountPickerMode = null; // 'rename' | 'delete'

async function openAccountPicker(mode) {
  accountPickerMode = mode;
  document.getElementById('account-picker-title').textContent =
    mode === 'delete' ? 'Выберите счёт для удаления' : 'Выберите счёт для переименования';
  const list = document.getElementById('account-picker-list');
  list.innerHTML = '<div class="loading">Загрузка...</div>';
  document.getElementById('account-picker-modal').classList.remove('hidden');
  try {
    // 2026-08-23, по прямой просьбе Макса: пикер для удаления не должен
    // вообще показывать счета, которые всё равно нельзя удалить — отдельный
    // эндпоинт отдаёт уже отфильтрованный список (созданные случайно, без
    // баланса и операций), не весь /api/accounts с отказом после выбора.
    // Переименование такого ограничения не имеет — там весь список.
    const url = mode === 'delete' ? '/api/accounts-deletable' : '/api/accounts';
    const r = await fetch(url);
    if (r.status === 401) { lock(); return; }
    // Y, 2026-08-23: /api/accounts-deletable уже отсортирован сервером
    // (get_deletable_accounts) — сортировка тут для него избыточна, но не
    // вредна; /api/accounts — намеренно "обычный" порядок ради тумблера на
    // "Счетах" (Q), этому пикеру своего тумблера не досталось, сортируем.
    const accounts = (await r.json()).sort((a, b) => a.name.localeCompare(b.name, 'ru'));
    list.innerHTML = '';
    if (!accounts.length) {
      list.innerHTML = mode === 'delete'
        ? '<div class="field-label">Нет счетов, которые можно удалить — у всех есть операции или баланс</div>'
        : '<div class="field-label">Счетов нет</div>';
      return;
    }
    for (const a of accounts) {
      const btn = document.createElement('button');
      btn.className = 'field-btn';
      btn.textContent = a.name;
      btn.onclick = () => selectAccountFromPicker(a);
      list.appendChild(btn);
    }
  } catch (e) {
    list.innerHTML = '<div class="field-label">Ошибка сети</div>';
  }
}
function closeAccountPicker() {
  document.getElementById('account-picker-modal').classList.add('hidden');
}
function selectAccountFromPicker(a) {
  closeAccountPicker();
  if (accountPickerMode === 'rename') {
    // openRenameAccountModal() ожидает accountActionsTarget уже
    // выставленным (обычно это делал openAccountActions) — здесь идём
    // напрямую в переименование, без промежуточного меню.
    accountActionsTarget = a;
    openRenameAccountModal();
  } else {
    // Удаление — через тот же openAccountActions, что и раньше: свежая
    // серверная проверка "пуст ли счёт" перед тем, как кнопка "Удалить"
    // вообще появится, PIN и двукратное подтверждение дальше не менялись.
    openAccountActions(a);
  }
}

function openRenameAccountModal() {
  closeAccountActionsModal();
  document.getElementById('rename-account-name').value = accountActionsTarget.name;
  document.getElementById('rename-account-pin').value = '';
  document.getElementById('rename-account-err').textContent = '';
  document.getElementById('rename-account-ok').textContent = '';
  const pinRow = document.getElementById('rename-account-pin-row');
  const hint   = document.getElementById('rename-account-nopin-hint');
  if (!accountActionsTarget.pin_required) {
    pinRow.style.display = 'none';
    hint.style.display = '';
  } else {
    pinRow.style.display = '';
    hint.style.display = 'none';
  }
  document.getElementById('rename-account-modal').classList.remove('hidden');
}
function closeRenameAccountModal() {
  document.getElementById('rename-account-modal').classList.add('hidden');
}
async function submitRenameAccount() {
  const name = document.getElementById('rename-account-name').value.trim();
  const err  = document.getElementById('rename-account-err');
  const ok   = document.getElementById('rename-account-ok');
  err.textContent = ''; ok.textContent = '';
  if (!name) { err.textContent = 'Введите название'; return; }
  let pin = '';
  if (accountActionsTarget.pin_required) {
    pin = document.getElementById('rename-account-pin').value.trim();
    if (!pin) { err.textContent = 'Введите PIN'; return; }
  }
  try {
    const r = await fetch('/api/account/' + encodeURIComponent(accountActionsTarget.id), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, confirm_pin: pin }),
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (r.status === 401) {
      err.textContent = 'Неверный PIN';
      document.getElementById('rename-account-pin').value = '';
      return;
    }
    if (r.status === 429) { err.textContent = 'Слишком много попыток. Подождите.'; return; }
    if (!r.ok) { err.textContent = 'Не удалось переименовать'; return; }
    ok.textContent = 'Сохранено';
    setTimeout(() => { closeRenameAccountModal(); loadAccounts(); }, 700);
  } catch (e) {
    err.textContent = 'Ошибка сети';
  }
}

function openDeleteAccountStep1() {
  closeAccountActionsModal();
  document.getElementById('delete-account-summary').textContent =
    'Удалить «' + accountActionsTarget.name + '»? Возможно только для счёта без единой операции.';
  document.getElementById('delete-account-step1').style.display = '';
  document.getElementById('delete-account-step2').style.display = 'none';
  document.getElementById('delete-account-pin').value = '';
  document.getElementById('delete-account-err').textContent = '';
  document.getElementById('delete-account-ok').textContent = '';
  document.getElementById('delete-account-modal').classList.remove('hidden');
}
function deleteAccountStep2() {
  document.getElementById('delete-account-step1').style.display = 'none';
  document.getElementById('delete-account-step2').style.display = '';
  document.getElementById('delete-account-pin').focus();
}
function closeDeleteAccountModal() {
  document.getElementById('delete-account-modal').classList.add('hidden');
}
async function submitDeleteAccount() {
  const pin = document.getElementById('delete-account-pin').value.trim();
  const err = document.getElementById('delete-account-err');
  const ok  = document.getElementById('delete-account-ok');
  err.textContent = ''; ok.textContent = '';
  if (!pin) { err.textContent = 'Введите PIN'; return; }
  try {
    const r = await fetch('/api/account/' + encodeURIComponent(accountActionsTarget.id), {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm_pin: pin }),
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (r.status === 401) {
      err.textContent = 'Неверный PIN';
      document.getElementById('delete-account-pin').value = '';
      return;
    }
    if (r.status === 429) { err.textContent = 'Слишком много попыток. Подождите.'; return; }
    if (body.error === 'not_empty') {
      err.textContent = 'У счёта есть операции — удаление доступно только для пустых счетов';
      return;
    }
    if (!r.ok) { err.textContent = 'Не удалось удалить'; return; }
    ok.textContent = 'Удалено';
    setTimeout(() => { closeDeleteAccountModal(); loadAccounts(); }, 700);
  } catch (e) {
    err.textContent = 'Ошибка сети';
  }
}

// ── Период ────────────────────────────────────────────────────────────────────
// isoLocal: YYYY-MM-DD в местном времени браузера (не UTC!) — иначе расхождение с сервером
function isoLocal(d) {
  return d.getFullYear() + '-' +
    String(d.getMonth() + 1).padStart(2, '0') + '-' +
    String(d.getDate()).padStart(2, '0');
}

function getPeriodDates(period) {
  if (period === 'custom') return { start: currentStart, end: currentEnd };
  const now = new Date();
  const y = now.getFullYear();
  const m = now.getMonth(); // 0-based
  let s, e;
  if (period === 'today') {
    s = e = now;
  } else if (period === 'week') {
    // Текущая неделя, понедельник — воскресенье (ISO, принято в РФ) —
    // добавлено 2026-08-21 по просьбе Макса.
    const dow = now.getDay(); // 0=вс,1=пн,...6=сб
    const mondayOffset = dow === 0 ? -6 : 1 - dow;
    s = new Date(y, m, now.getDate() + mondayOffset);
    e = new Date(s.getFullYear(), s.getMonth(), s.getDate() + 6);
  } else if (period === 'month') {
    s = new Date(y, m, 1);
    e = new Date(y, m + 1, 0);
  } else if (period === 'prev') {
    s = new Date(y, m - 1, 1);
    e = new Date(y, m, 0);
  } else if (period === 'q') {
    s = new Date(y, m - 2, 1);
    e = new Date(y, m + 1, 0);
  } else {
    s = new Date(y, 0, 1);
    e = new Date(y, 11, 31);
  }
  return { start: isoLocal(s), end: isoLocal(e) };
}

// Подпись под фильтрами периода — точные даты, о которых речь (решено
// 2026-08-21 по просьбе Макса: "Месяц"/"3 мес." и т.п. сами по себе не
// говорят, какие именно числа выбраны). Родительный падеж месяца — по
// той же логике, что и везде в интерфейсе ("до 21 августа" и т.п.).
const RU_MONTHS_GEN = ['января','февраля','марта','апреля','мая','июня',
  'июля','августа','сентября','октября','ноября','декабря'];
function formatPeriodRange(startIso, endIso) {
  if (!startIso || !endIso) return '';
  const [sy, sm, sd] = startIso.split('-').map(Number);
  const [ey, em, ed] = endIso.split('-').map(Number);
  const dayMonth = (d, mo) => d + ' ' + RU_MONTHS_GEN[mo - 1];
  if (startIso === endIso) return dayMonth(sd, sm);           // один день
  if (sy === ey && sm === em) return sd + '–' + dayMonth(ed, em); // тот же месяц
  if (sy === ey) return dayMonth(sd, sm) + ' – ' + dayMonth(ed, em); // тот же год
  return dayMonth(sd, sm) + ' ' + sy + ' – ' + dayMonth(ed, em) + ' ' + ey; // разные годы
}

function setPeriod(btn, period) {
  document.querySelectorAll('.period').forEach(b => b.className = 'period');
  btn.className = 'period active';
  currentPeriod = period;
  cachedExpense = []; cachedIncome = []; drilledCategory = null;
  document.getElementById('expense-total').textContent = '—';
  document.getElementById('income-total').textContent  = '—';
  document.getElementById('custom-row').style.display = 'none';
  loadSpending();
}

function toggleCustomPeriod() {
  const el = document.getElementById('custom-row');
  el.style.display = el.style.display === 'flex' ? 'none' : 'flex';
}

function applyCustomPeriod() {
  const s = document.getElementById('custom-start').value;
  const e = document.getElementById('custom-end').value;
  if (!s || !e || s > e) return;
  currentStart = s; currentEnd = e;
  document.querySelectorAll('.period').forEach(b => b.className = 'period');
  document.getElementById('p-custom').className = 'period active';
  currentPeriod = 'custom';
  cachedExpense = []; cachedIncome = []; drilledCategory = null;
  document.getElementById('expense-total').textContent = '—';
  document.getElementById('income-total').textContent  = '—';
  document.getElementById('custom-row').style.display = 'none';
  loadSpending();
}

// ── Расходы/Доходы — переключатель потока ───────────────────────────────────────
function activeData() { return activeFlow === 'expense' ? cachedExpense : cachedIncome; }

function setFlow(flow) {
  if (flow === activeFlow) return;
  activeFlow = flow;
  drilledCategory = null;
  document.getElementById('flow-expense').className = 'flow-cell' + (flow === 'expense' ? ' active' : '');
  document.getElementById('flow-income').className  = 'flow-cell' + (flow === 'income'  ? ' active' : '');
  renderChart(activeData());
}

// Переключатель Исходная/Основная УБРАН ЦЕЛИКОМ 2026-08-21 (второе решение
// Макса в тот же день, после C): раз конвейер курсов и pc_amount работают
// верно, "Исходная" на этом экране только путала — не добавляла информации,
// поскольку конвертация в EUR и так точна. Экран "Баланс" теперь ВСЕГДА в
// EUR, без режима. Бэкенд (_get_flow_by_category/get_income_by_source/
// get_budget_spent) тоже упрощён — отдаёт готовый EUR-итог одним числом на
// строку, разворота по валютам (by_currency) больше нет. Кому нужна именно
// нативная сумма конкретной операции — это "Операции" (см. renderTxRow):
// там добавлена приписка "≈X €" у отдельных не-EUR операций, что и было
// прямым запросом Макса взамен убранного переключателя.
function getDisplayData(raw) {
  return raw.filter(d => d.amount > 0);
}

// Считает сумму по потоку (всегда EUR после упрощения 2026-08-21)
function flowTotalText(raw) {
  if (!raw.length) return { text: '—', byCur: {} };
  const byCur = {};
  for (const d of getDisplayData(raw)) {
    byCur[d.currency] = (byCur[d.currency] || 0) + d.amount;
  }
  const text = Object.entries(byCur)
    .map(([cur, amt]) => amt.toFixed(0) + ' ' + cur)
    .join(' · ');
  return { text, byCur };
}

// Обновляет обе цифры (Расходы/Доходы) и сальдо между ними.
// Маскирование (пункт O-3) — через setMaskedTotal/bindHoldFromDataset, а не
// обычный bindHold: эти три span'а живут всю сессию и просто меняют текст
// при смене периода, см. комментарий у bindHoldFromDataset.
function renderFlowTotals() {
  const exp = flowTotalText(cachedExpense);
  const inc = flowTotalText(cachedIncome);
  setMaskedTotal(document.getElementById('expense-total'), exp.text);
  setMaskedTotal(document.getElementById('income-total'),  inc.text);

  const saldoEl = document.getElementById('saldo-amount');
  // Класс меняем, НЕ теряя masked. Раньше здесь было `saldoEl.className = …`:
  // присваивание стирало masked, setMaskedTotal видел «не замаскировано» и
  // показывал сальдо открытым ВСЕГДА — при скрытых Доходах/Расходах реальная
  // сумма стояла между ними (найдено 2026-12-14 на скриншотах для портфолио).
  const setSaldoClass = (cls) => {
    const masked = saldoEl.classList.contains('masked');
    saldoEl.className = cls;
    if (masked) saldoEl.classList.add('masked');
  };
  const currencies = new Set([...Object.keys(inc.byCur), ...Object.keys(exp.byCur)]);
  if (!currencies.size) {
    setSaldoClass('flow-saldo-amount');
    setMaskedTotal(saldoEl, '—');
    return;
  }
  let allPos = true, allNeg = true;
  const parts = [];
  for (const cur of currencies) {
    const net = (inc.byCur[cur] || 0) - (exp.byCur[cur] || 0);
    if (net < 0) allPos = false; else allNeg = false;
    parts.push((net >= 0 ? '+' : '') + net.toFixed(0) + ' ' + cur);
  }
  setSaldoClass('flow-saldo-amount' + (allNeg ? ' neg' : allPos ? ' pos' : ''));
  setMaskedTotal(saldoEl, parts.join(' · '));
}

// ── Тип графика ───────────────────────────────────────────────────────────────
function setChartType(type) {
  currentChartType = type;
  document.getElementById('ctype-toggle-icon').textContent  = type === 'pie' ? '◉' : '▬';
  document.getElementById('ctype-toggle-label').textContent = type === 'pie' ? 'Круговая' : 'Столбцы';
  if (drilledCategory) loadCategoryPlaces(drilledCategory);
  else if (activeData().length) renderChart(activeData());
}
function cycleChartType() {
  setChartType(currentChartType === 'pie' ? 'bar' : 'pie');
}

// Тот же переключатель "круговая/столбцы", что на Балансе, но для графика
// годовой стоимости подписок (I-3) — отдельное состояние (billsChartType),
// не currentChartType: это разные экраны, переключение одного не должно
// незаметно переключать другой. Данные не перезапрашиваются — уже есть
// в cachedBillsAnnual с прошлой загрузки.
function setBillsChartType(type) {
  billsChartType = type;
  document.getElementById('bills-ctype-toggle-icon').textContent  = type === 'pie' ? '◉' : '▬';
  document.getElementById('bills-ctype-toggle-label').textContent = type === 'pie' ? 'Круговая' : 'Столбцы';
  if (cachedBillsAnnual) renderBillsAnnualChart();
}
function cycleBillsChartType() {
  setBillsChartType(billsChartType === 'pie' ? 'bar' : 'pie');
}

// ── Загрузка расходов ─────────────────────────────────────────────────────────
async function loadSpending() {
  const cont = document.getElementById('chart-container');
  document.getElementById('legend-container').innerHTML = '';
  cont.innerHTML = '<div class="loading">Загрузка...</div>';
  const { start, end } = getPeriodDates(currentPeriod);
  currentStart = start; currentEnd = end;
  document.getElementById('period-range').textContent = formatPeriodRange(start, end);
  try {
    const [expRes, incRes] = await Promise.all([
      fetch('/api/spending?start=' + start + '&end=' + end),
      fetch('/api/income?start='   + start + '&end=' + end),
    ]);
    if (expRes.status === 401 || incRes.status === 401) { lock(); return; }
    if (!expRes.ok || !incRes.ok) throw new Error(expRes.status + '/' + incRes.status);
    cachedExpense = await expRes.json();
    cachedIncome  = await incRes.json();
    renderFlowTotals();
    renderChart(activeData());
    document.getElementById('spending-updated').textContent =
      'Обновлено: ' + new Date().toLocaleTimeString(LOCALE);
  } catch (e) {
    cont.innerHTML = '<div class="error">Ошибка загрузки (' + e + ')</div>';
  }
}

// ── Рендер диаграммы ──────────────────────────────────────────────────────────
function renderChart(raw) {
  const cont = document.getElementById('chart-container');
  // ОДИН расчёт на pie/bar/легенду — раньше легенда красилась и сортировалась
  // отдельно от графика (по raw, не по display), в режиме "Основная" валюта
  // порядок и id могли разъехаться. Теперь везде один и тот же массив.
  const display = capToColorSlots(getDisplayData(raw), currentChartMaxSlots());
  if (!display.length) {
    cont.innerHTML = '<div style="text-align:center;padding:32px;color:var(--ink-4);font-size:14px">Нет расходов за этот период</div>';
    document.getElementById('legend-container').innerHTML = '';
    return;
  }
  if (currentChartType === 'pie') drawPie(display, cont);
  else drawBar(display, cont);
  renderLegend(display);
}

// ── Pie chart (SVG) ───────────────────────────────────────────────────────────
function drawPie(data, cont) {
  const total = data.reduce((s, d) => s + d.amount, 0);
  const W = 220, H = 220, cx = 110, cy = 110, R = 96;
  let paths = '';
  let angle = -Math.PI / 2;

  for (let i = 0; i < data.length; i++) {
    const slice = (data[i].amount / total) * 2 * Math.PI;
    // защита от ситуации когда все расходы в одной категории
    const safeSlice = slice >= 2 * Math.PI ? 2 * Math.PI - 0.0001 : slice;
    const end = angle + safeSlice;
    const x1 = cx + R * Math.cos(angle), y1 = cy + R * Math.sin(angle);
    const x2 = cx + R * Math.cos(end),   y2 = cy + R * Math.sin(end);
    const large = safeSlice > Math.PI ? 1 : 0;
    const color = data[i].isOther ? SVG_C.ink4 : chartColor(i);
    paths += '<path data-idx="' + i + '" d="M' + cx + ',' + cy +
      ' L' + x1.toFixed(1) + ',' + y1.toFixed(1) +
      ' A' + R + ',' + R + ' 0 ' + large + ',1 ' +
      x2.toFixed(1) + ',' + y2.toFixed(1) + ' Z"' +
      ' fill="' + color + '" stroke="' + SVG_C.surface + '" stroke-width="1.5" style="cursor:pointer"/>';
    // H2.5, 2026-08-23: в монохроме цвет не несёт смысла (только светлота),
    // поэтому для реальных (не "Прочее") секторов подпись — ИМЯ категории,
    // не только процент, и обязательна не в легенде, а прямо на секторе —
    // иначе отличить сектор от соседнего можно только сравнивая оттенки
    // серого на глаз. Порог выше, чем у обычного "% в секторе" (10%, не 6%) —
    // имя шире двух-трёх цифр процента, при 6% текст физически не влезает.
    // Сектора меньше порога (и сама "Прочее") остаются на двух прежних
    // опорах — легенде и тап-подписи в центре (ниже), не новых.
    if (isMonoTheme() && !data[i].isOther && data[i].amount / total >= 0.10) {
      const mid = angle + safeSlice / 2;
      const lx = (cx + R * 0.63 * Math.cos(mid)).toFixed(1);
      const ly = (cy + R * 0.63 * Math.sin(mid)).toFixed(1);
      const pct = Math.round(data[i].amount / total * 100);
      const shortName = data[i].name.length > 8 ? data[i].name.slice(0, 7) + '…' : data[i].name;
      paths += '<text x="' + lx + '" y="' + ly + '"' +
        ' text-anchor="middle" dominant-baseline="middle" style="pointer-events:none"' +
        ' fill="' + monoLabelInk(i) + '" font-size="9" font-weight="700">' +
        escHtml(shortName) + '<tspan x="' + lx + '" dy="11">' + pct + '%</tspan></text>';
    } else if ((!isMonoTheme() || data[i].isOther) && data[i].amount / total >= 0.06) {
      // "Прочее" в монохроме — прежний приём (только %, SVG_C.bg): у него нет
      // отдельного цвета из ramp'а (красится в --ink-4 всегда, во всех темах),
      // так что новая логика на нём не нужна — этот путь не менялся вообще.
      const mid = angle + safeSlice / 2;
      const lx = (cx + R * 0.63 * Math.cos(mid)).toFixed(1);
      const ly = (cy + R * 0.63 * Math.sin(mid)).toFixed(1);
      const pct = Math.round(data[i].amount / total * 100);
      paths += '<text x="' + lx + '" y="' + ly + '"' +
        ' text-anchor="middle" dominant-baseline="middle" style="pointer-events:none"' +
        ' fill="' + SVG_C.bg + '" font-size="11" font-weight="700">' + pct + '%</text>';
    }
    angle = end;
  }

  cont.innerHTML =
    '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" style="display:block;max-width:220px;margin:0 auto" id="pie-svg">' +
    paths +
    '<g id="pie-label-g" style="display:none">' +
      '<rect id="pie-label-bg" rx="6" fill="' + SVG_C.bg + '" fill-opacity="0.94" stroke="' + SVG_C.border + '" stroke-width="1"/>' +
      '<text id="pie-label-name" x="' + cx + '" y="' + (cy - 4) + '"' +
        ' text-anchor="middle" font-size="11" font-weight="700" fill="' + SVG_C.ink1 + '" style="pointer-events:none"></text>' +
      '<text id="pie-label-amt" x="' + cx + '" y="' + (cy + 11) + '"' +
        ' text-anchor="middle" font-size="10" fill="' + SVG_C.accent + '" style="pointer-events:none"></text>' +
    '</g>' +
    '</svg>';

  // Тап по сектору — показать имя категории/места и сумму прямо на графике (в центре),
  // повторный тап по тому же сектору — убрать подпись.
  const svg       = cont.querySelector('#pie-svg');
  const labelG    = svg.querySelector('#pie-label-g');
  const labelBg   = svg.querySelector('#pie-label-bg');
  const labelName = svg.querySelector('#pie-label-name');
  const labelAmt  = svg.querySelector('#pie-label-amt');
  let selectedIdx = null;

  function showSliceLabel(i) {
    const d = data[i];
    const pct = Math.round(d.amount / total * 100);
    labelName.textContent = d.name.length > 18 ? d.name.slice(0, 17) + '…' : d.name;
    // Сумма — под той же маской, что и везде; процент — доля, не сумма, его
    // можно показывать всегда. Раньше тап по сектору показывал сумму открыто,
    // без жеста удержания (найдено 2026-12-14 вместе с сальдо).
    labelAmt.textContent  = (allRevealed ? fmtAmt(d.amount, d.currency) : MASK) + ' · ' + pct + '%';
    labelG.style.display = '';
    requestAnimationFrame(() => {
      const b1 = labelName.getBBox(), b2 = labelAmt.getBBox();
      const w = Math.max(b1.width, b2.width) + 16;
      const h = 32;
      labelBg.setAttribute('x', cx - w / 2);
      labelBg.setAttribute('y', cy - h / 2 - 2);
      labelBg.setAttribute('width', w);
      labelBg.setAttribute('height', h);
    });
  }

  svg.querySelectorAll('path[data-idx]').forEach((path) => {
    path.addEventListener('pointerdown', (e) => {
      e.preventDefault();
      const i = parseInt(path.getAttribute('data-idx'), 10);
      if (selectedIdx === i) {
        labelG.style.display = 'none';
        selectedIdx = null;
        return;
      }
      selectedIdx = i;
      showSliceLabel(i);
    });
  });
}

// ── Bar chart (горизонтальные полосы, SVG) ────────────────────────────────────
// НАЙДЕНО 2026-08-21 при заведении I-3: сумма справа рисовалась в открытую
// ВСЕГДА, без какого-либо жеста — единственное упущенное место из всего
// захода O ("По местам" в viewer-decisions.md ошибочно утверждал, что
// drawBar/drawPie вообще не выводят текст с суммами — на деле это верно
// только для drawPie, там сумма появляется лишь по тапу; drawBar сумму
// просто печатал статикой). Раскладка (bindHold на маленький вложенный
// `<text>`) — тот же приём, что уже применялся для конфликтующих тапов в O,
// хотя тут конфликтовать не с чем: у полос drawBar своего тапа нет вообще,
// поэтому bindHold вешается прямо на сам `<text>` суммы, без обёртки-строки.
function drawBar(data, cont) {
  if (!data.length) return;
  const BAR_H  = 26;
  const GAP    = 9;
  const LBL_W  = 106;   // ширина текстового столбца
  const BAR_W  = 130;   // макс ширина полосы
  const AMT_W  = 70;    // ширина суммы справа
  const SVG_W  = LBL_W + BAR_W + AMT_W;
  const SVG_H  = data.length * (BAR_H + GAP) + GAP;
  const maxAmt = Math.max(...data.map(d => d.amount));

  let rects = '';
  for (let i = 0; i < data.length; i++) {
    const y     = GAP + i * (BAR_H + GAP);
    const barW  = maxAmt > 0 ? Math.round((data[i].amount / maxAmt) * BAR_W) : 0;
    const color = data[i].isOther ? SVG_C.ink4 : chartColor(i);
    const label = data[i].name.length > 14
      ? data[i].name.slice(0, 13) + '…'
      : data[i].name;

    rects +=
      // название слева
      '<text x="' + (LBL_W - 6) + '" y="' + (y + BAR_H / 2) + '"' +
      ' text-anchor="end" dominant-baseline="middle"' +
      ' fill="' + SVG_C.ink3 + '" font-size="12" font-family="-apple-system,sans-serif">' +
      escHtml(label) + '</text>' +
      // полоса
      '<rect x="' + LBL_W + '" y="' + y + '"' +
      ' width="' + barW + '" height="' + BAR_H + '"' +
      ' rx="5" fill="' + color + '"/>' +
      // сумма справа — маскирована по умолчанию, зажатие раскрывает
      // (bindHold ниже, после вставки в DOM)
      '<text class="masked bar-amt" data-idx="' + i + '"' +
      ' x="' + (LBL_W + barW + 5) + '" y="' + (y + BAR_H / 2) + '"' +
      ' dominant-baseline="middle"' +
      ' fill="' + SVG_C.accent + '" font-size="11" font-family="-apple-system,sans-serif">' +
      MASK + '</text>';
  }

  cont.innerHTML =
    '<svg viewBox="0 0 ' + SVG_W + ' ' + SVG_H + '"' +
    ' width="100%" style="display:block;overflow:visible">' +
    rects + '</svg>';

  cont.querySelectorAll('.bar-amt').forEach((el) => {
    const i = parseInt(el.getAttribute('data-idx'), 10);
    bindHold(el, el, fmtAmt(data[i].amount, data[i].currency));
  });
}

// ── Легенда с раскрытием ──────────────────────────────────────────────────────
function renderLegend(display) {
  const cont = document.getElementById('legend-container');
  cont.innerHTML = '';
  for (let i = 0; i < display.length; i++) {
    const d      = display[i];
    const color  = d.isOther ? SVG_C.ink4 : chartColor(i);
    const catId  = d.id || '';
    // "Прочее" тоже раскрывается по тапу — не в транзакции (это не одна
    // категория), а в статичный список того, что в него схлопнулось.
    const expandable = !!catId || !!d.isOther;
    const amt    = fmtAmt(d.amount, d.currency);
    // "±N" — счётчик операций, для которых Firefly вообще не смог посчитать
    // pc_amount (нет курса для этой валюты) — сумма строки их НЕ включает,
    // и подменять нечем, честно показываем как пробел, а не молчим о нём.
    // Одинаково для категорий, источников дохода и бюджетов — все три
    // считают сумму строки в EUR через pc_amount (2026-08-21, второе решение
    // Макса в тот же день: единая валюта, без переключателя Исходная/Основная).
    const mixedNote = d.excluded_other_currency
      ? '<span class="leg-mixed" title="Ещё ' + d.excluded_other_currency +
        ' операц. без курса — не учтены в сумме">±' +
        d.excluded_other_currency + '</span>'
      : '';
    const row    = document.createElement('div');
    row.className = 'leg-row' + (expandable ? ' cat-item' : '');
    row.innerHTML =
      '<div class="leg-dot" style="background:' + color + '"></div>' +
      '<span class="leg-name">' + escHtml(d.name) + '</span>' +
      mixedNote +
      '<span class="leg-amt masked">' + MASK + '</span>' +
      (expandable ? '<span class="cat-arrow">▶</span>' : '');
    // Маскирование (пункт O-3) — зажатие висит только на самой сумме
    // (амт-спане), не на всей строке: строка целиком уже раскрывается по
    // тапу (см. bindTap ниже), а зажатие суммы не должно засчитываться
    // ещё и как тап на раскрытие категории — тот же приём, что в
    // Операциях (renderTxRow): тап на строке явно игнорирует нажатия,
    // начавшиеся внутри .leg-amt.
    const amtEl = row.querySelector('.leg-amt');
    bindHold(amtEl, amtEl, amt);
    if (catId) {
      const id = catId, nm = d.name;
      bindTap(row, (e) => {
        if (e.target.closest('.leg-amt')) return;
        toggleCatExpand(row, id, nm);
      });
    } else if (d.isOther) {
      const items = d.items || [];
      bindTap(row, (e) => {
        if (e.target.closest('.leg-amt')) return;
        toggleOtherExpand(row, items);
      });
    }
    cont.appendChild(row);
  }
}

// Раскрывает "Прочее" в список схлопнутых категорий с суммами — без похода
// на сервер (данные уже есть в capToColorSlots) и без переключения графика
// на "по местам" (у "Прочего" нет единого id категории, углубляться некуда).
// Использует ту же .cat-expand стилистику и общий clearDrillVisuals, что и
// раскрытие обычной категории — второй тап или тап по другой категории/
// "Прочему" закрывает эту же строку тем же механизмом.
function toggleOtherExpand(rowEl, items) {
  const next = rowEl.nextElementSibling;
  const isOpen = next && next.classList.contains('cat-expand');
  clearDrillVisuals();
  if (isOpen) return;
  rowEl.querySelector('.cat-arrow').textContent = '▼';
  const expDiv = document.createElement('div');
  expDiv.className = 'cat-expand';
  // Маскирование (пункт O-3) — этим строкам не с чем конфликтовать по
  // жестам (у них нет своего тапа), поэтому зажатие висит на всей строке.
  for (const it of items) {
    const item = document.createElement('div');
    item.className = 'tx-item';
    item.style.cssText = 'display:flex;justify-content:space-between;gap:8px';
    item.innerHTML = '<span></span><span class="tx-amt masked">' + MASK + '</span>';
    item.querySelector('span').textContent = it.name;
    const amtEl = item.querySelector('.tx-amt');
    bindHold(item, amtEl, fmtAmt(it.amount, it.currency));
    expDiv.appendChild(item);
  }
  rowEl.insertAdjacentElement('afterend', expDiv);
}

// Убирает визуальные следы "раскрытой" категории: список транзакций, стрелки,
// и возвращает видимость всем строкам легенды (но НЕ трогает сами элементы —
// важно, чтобы переданный извне rowEl не "протух", если функция вызвана в момент
// переключения с одной раскрытой категории на другую).
function clearDrillVisuals() {
  document.querySelectorAll('.cat-expand').forEach(el => el.remove());
  document.querySelectorAll('.cat-arrow').forEach(el => el.textContent = '▶');
  document.querySelectorAll('.leg-row').forEach(el => { el.style.display = ''; });
}

async function toggleCatExpand(rowEl, catId, catName) {
  const next = rowEl.nextElementSibling;
  const isOpen = next && next.classList.contains('cat-expand');
  if (isOpen) {
    // схлопнуть — полностью возвращаем общий график и легенду по категориям
    clearDrillVisuals();
    drilledCategory = null;
    renderChart(activeData());
    return;
  }
  // открываем категорию (возможно, вместо другой уже раскрытой) — лёгкая очистка,
  // без полной перерисовки легенды, чтобы не потерять переданный rowEl
  clearDrillVisuals();
  // график "по местам" относится только к этой категории — остальные строки легенды
  // прячем, иначе на экране одновременно старые названия категорий и новые места
  document.querySelectorAll('.leg-row').forEach(el => { if (el !== rowEl) el.style.display = 'none'; });

  rowEl.querySelector('.cat-arrow').textContent = '▼';
  const expDiv = document.createElement('div');
  expDiv.className = 'cat-expand';
  expDiv.innerHTML = '<div style="font-size:12px;color:var(--ink-4);padding:8px;text-align:center">Загрузка...</div>';
  rowEl.insertAdjacentElement('afterend', expDiv);

  drilledCategory = catId;
  loadCategoryPlaces(catId);

  const txs = await fetchCatTxs(catId, 3);
  renderCatTxs(expDiv, catId, catName, txs, false);
}

// Перерисовывает ГРАФИК в разбивку "по местам" внутри одной категории расходов.
// Остальные строки легенды на это время скрыты (см. toggleCatExpand) — остаётся
// только строка кликнутой категории и список её транзакций под графиком.
async function loadCategoryPlaces(catId) {
  const cont = document.getElementById('chart-container');
  cont.innerHTML = '<div class="loading">Загрузка...</div>';
  try {
    const url = '/api/category_places?cat_id=' + encodeURIComponent(catId) +
      '&start=' + currentStart + '&end=' + currentEnd;
    const r = await fetch(url);
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const places = await r.json();
    if (drilledCategory !== catId) return; // пока ждали ответ — успели закрыть/переключить
    if (!places.length) {
      cont.innerHTML = '<div style="text-align:center;padding:32px;color:var(--ink-4);font-size:14px">Нет данных по местам в этой категории</div>';
      return;
    }
    const displayPlaces = capToColorSlots(places, currentChartMaxSlots());
    if (currentChartType === 'pie') drawPie(displayPlaces, cont);
    else drawBar(displayPlaces, cont);
  } catch (e) {
    cont.innerHTML = '<div class="error">Ошибка загрузки (' + e + ')</div>';
  }
}

async function fetchCatTxs(catId, limit) {
  try {
    const ttype = activeFlow === 'income' ? 'deposit' : 'withdrawal';
    const url = '/api/category_transactions?cat_id=' + encodeURIComponent(catId) +
      '&start=' + currentStart + '&end=' + currentEnd + '&limit=' + limit + '&type=' + ttype;
    const r = await fetch(url);
    if (r.status === 401) { lock(); return []; }
    if (r.ok) return await r.json();
  } catch (_) {}
  return [];
}

// Маскирование сумм (пункт O-3, 2026-08-21) заставило перевести эту функцию
// со сборки строкой (innerHTML += ...) на настоящие DOM-узлы — иначе не на
// чем вешать bindHold по каждой строке. У строки нет своего тапа (в отличие
// от Операций/легенды), так что зажатие висит на всей строке целиком, и
// сумма + исходная валюта (если есть) раскрываются одним жестом вместе —
// показывать эквивалент открытым при скрытой сумме бессмысленно.
function renderCatTxs(expDiv, catId, catName, txs, showAll) {
  if (!txs.length) {
    expDiv.innerHTML = '<div class="tx-empty">Нет транзакций</div>';
    return;
  }
  expDiv.innerHTML = '';
  for (const tx of txs) {
    const dest = tx.destination
      ? ' <span class="tx-dest">· ' + escHtml(tx.destination) + '</span>' : '';
    const desc = tx.description
      ? '<span class="tx-desc">' + escHtml(tx.description) + '</span>' : '';
    // Главная сумма здесь — уже EUR (см. get_category_transactions, третий
    // заход 2026-08-21): список должен "сходиться" с итогом категории над
    // ним, тот уже в EUR. Исходная валюта — справочно рядом, мельче, только
    // когда она реально отличалась (orig_amount заполнен только тогда).
    const hasOrig = tx.orig_amount != null;
    const item = document.createElement('div');
    item.className = 'tx-item';
    item.innerHTML = '📅 ' + escHtml(tx.date) +
      '  <span class="tx-amt masked">' + MASK + '</span>' +
      (hasOrig ? ' <span class="tx-orig masked">(' + MASK + ')</span>' : '') +
      dest + desc;
    const amtEl = item.querySelector('.tx-amt');
    bindHold(item, amtEl, fmtAmt(tx.amount, tx.currency));
    if (hasOrig) {
      const origEl = item.querySelector('.tx-orig');
      bindHold(item, origEl, '(' + fmtAmt(tx.orig_amount, tx.orig_currency) + ')');
    }
    expDiv.appendChild(item);
  }
  if (!showAll) {
    const btn = document.createElement('button');
    btn.className = 'show-more-btn';
    btn.textContent = 'Показать все ▾';
    btn.dataset.catId = catId;
    btn.dataset.catName = catName;
    btn.onclick = () => showAllTxs(btn);
    expDiv.appendChild(btn);
  }
}

async function showAllTxs(btn) {
  const catId   = btn.dataset.catId;
  const catName = btn.dataset.catName;
  btn.textContent = 'Загрузка...'; btn.disabled = true;
  const txs = await fetchCatTxs(catId, 100);
  renderCatTxs(btn.parentElement, catId, catName, txs, true);
}

// ── Операции: лента + поиск ───────────────────────────────────────────────────
function onTxSearchInput() {
  clearTimeout(txSearchTimer);
  txSearchTimer = setTimeout(() => {
    txFreeText = document.getElementById('tx-search').value.trim();
    applyTxQuery();
  }, 350);
}

// ── Операции: панель фильтров (пункт N, 2026-08-20) ───────────────────────────
// Firefly-эндпоинт /api/v1/search/transactions (уже используется полем поиска
// выше) принимает не только свободный текст, но и структурные модификаторы —
// синтаксис проверен вживую на инстансе Макса 2026-08-20 (curl, не только по
// документации — она сама себе противоречила): category_is:"..." — точное
// совпадение категории; amount_more:/amount_less: — сумма от/до; date_after:/
// date_before: — период от/до; from:/to: — счёт-источник/счёт-назначение
// (направленные, в отличие от account_is:, который матчит СЧЁТ В ЛЮБОМ
// направлении — from:+to: вместе). Несколько модификаторов в одной строке
// работают через AND (сужают, не объединяют) — тоже проверено, не предположено.
function applyTxQuery() {
  txQuery = [txFreeText, txFilterQuery].filter(Boolean).join(' ').trim();
  loadTx(true);
}

function qval(s) {
  // Значения приходят из наших же <select> (категории/счета из Firefly), но
  // на всякий случай не даём кавычкам сломать структуру запроса.
  return '"' + String(s).replace(/"/g, '') + '"';
}

function buildFilterQuery() {
  const parts = [];
  const cat = document.getElementById('tx-f-category').value;
  if (cat) parts.push('category_is:' + qval(cat));

  // type="text", не type="number" — та же причина, что и у поля суммы в форме
  // добавления расхода: на части локалей числовая клавиатура даёт только
  // запятую, а type="number" её тихо не принимает.
  const amtMinRaw = document.getElementById('tx-f-amount-min').value.trim().replace(',', '.');
  if (amtMinRaw !== '' && !isNaN(parseFloat(amtMinRaw))) parts.push('amount_more:' + parseFloat(amtMinRaw));

  const amtMaxRaw = document.getElementById('tx-f-amount-max').value.trim().replace(',', '.');
  if (amtMaxRaw !== '' && !isNaN(parseFloat(amtMaxRaw))) parts.push('amount_less:' + parseFloat(amtMaxRaw));

  const dateFrom = document.getElementById('tx-f-date-from').value;
  if (dateFrom) parts.push('date_after:' + dateFrom);

  const dateTo = document.getElementById('tx-f-date-to').value;
  if (dateTo) parts.push('date_before:' + dateTo);

  const from = document.getElementById('tx-f-from').value;
  if (from) parts.push('from:' + qval(from));

  const to = document.getElementById('tx-f-to').value;
  if (to) parts.push('to:' + qval(to));

  return { query: parts.join(' '), active: parts.length > 0 };
}

function onTxFilterChange() {
  clearTimeout(txFilterTimer);
  txFilterTimer = setTimeout(() => {
    const built = buildFilterQuery();
    txFilterQuery = built.query;
    document.getElementById('tx-filter-toggle').classList.toggle('has-filters', built.active);
    applyTxQuery();
  }, 350);
}

function toggleTxFilters() {
  const panel = document.getElementById('tx-filter-panel');
  const toggle = document.getElementById('tx-filter-toggle');
  const open = panel.classList.toggle('open');
  toggle.classList.toggle('active', open);
  if (open && !txFilterOptionsLoaded) loadTxFilterOptions();
}

// Счета — только asset (свои счета Макса/Ани), не все возможные контрагенты
// Firefly. Для поиска по конкретному магазину/получателю по-прежнему служит
// поле поиска выше (текст ищется и в description, и в имени контрагента) —
// выпадающий список из сотен динамических vendor-счетов был бы бесполезен.
async function loadTxFilterOptions() {
  txFilterOptionsLoaded = true;
  try {
    const [catRes, accRes] = await Promise.all([
      fetch('/api/categories?all=1'),
      fetch('/api/accounts'),
    ]);
    if (catRes.status === 401 || accRes.status === 401) { lock(); return; }
    const categories = await catRes.json(); // /api/categories уже отсортирован сервером (Y)
    // /api/accounts — намеренно "обычный" порядок ради тумблера на "Счетах"
    // (Q); этому фильтру своего тумблера не досталось, сортируем на месте (Y).
    const accounts = (await accRes.json()).sort((a, b) => a.name.localeCompare(b.name, 'ru'));

    const catSel = document.getElementById('tx-f-category');
    catSel.innerHTML = '<option value="">Любая</option>' +
      categories.map(c => '<option value="' + escHtml(c) + '">' + escHtml(c) + '</option>').join('');

    const accOptions = '<option value="">Любой счёт</option>' +
      accounts.map(a => '<option value="' + escHtml(a.name) + '">' + escHtml(a.name) + '</option>').join('');
    document.getElementById('tx-f-from').innerHTML = accOptions;
    document.getElementById('tx-f-to').innerHTML   = accOptions;
  } catch (e) {
    txFilterOptionsLoaded = false; // сеть подвела — попробовать снова при следующем открытии
  }
}

function clearTxFilters() {
  document.getElementById('tx-f-category').value = '';
  document.getElementById('tx-f-amount-min').value = '';
  document.getElementById('tx-f-amount-max').value = '';
  document.getElementById('tx-f-date-from').value = '';
  document.getElementById('tx-f-date-to').value = '';
  document.getElementById('tx-f-from').value = '';
  document.getElementById('tx-f-to').value = '';
  txFilterQuery = '';
  document.getElementById('tx-filter-toggle').classList.remove('has-filters');
  applyTxQuery();
}

function fmtTxAmount(tx) {
  const sign = tx.type === 'withdrawal' ? '-' : tx.type === 'deposit' ? '+' : '';
  // 2026-08-24, прямая просьба Макса: строка операции показывает счёт
  // ЗАЧИСЛЕНИЯ (place = tx.destination, см. renderTxRow) — значит сумма
  // рядом с ним должна быть в ЕГО валюте (foreign_amount), а не в валюте
  // счёта-источника. Firefly у transfer всегда отдаёт "amount" со стороны
  // СПИСАНИЯ (см. addendum "Разновалютный перевод", 2026-08-24) — годится
  // для расчётов и для одновалютных переводов (там оба числа совпадают),
  // но не для того, что видно рядом со счётом зачисления при разных
  // валютах. Код валюты (не символ) — тот же выбор, что уже сделан для
  // второго поля формы создания/правки перевода: символа для ВТОРОЙ
  // (не своей) валюты в данных нет, гадать не стали.
  if (tx.type === 'transfer' && tx.foreign_currency_code) {
    return Math.abs(tx.foreign_amount).toFixed(2) + ' ' + tx.foreign_currency_code;
  }
  return sign + Math.abs(tx.amount).toFixed(2) + ' ' + tx.currency;
}

// EUR-эквивалент операции не в EUR — справочная вторая строка под суммой.
// Пусто для EUR-операций и для тех, где Firefly вообще не смог посчитать
// pc_amount (нет курса на дату операции) — тогда просто нечего показать,
// не подставляем ноль и не врём точностью. НЕ вызывается для разновалютных
// переводов (см. renderTxRow) — там уже показана ТОЧНАЯ сумма зачисления
// (fmtTxAmount выше), а не выведенная по дневному курсу оценка; если бы
// счёт назначения оказался EUR-счётом, "≈X €" рядом с уже показанным
// точным "X €" было бы не справкой, а путаницей.
function fmtEurEquiv(tx) {
  if (tx.currency_code === 'EUR' || tx.eur_amount == null) return '';
  return '≈' + tx.eur_amount.toFixed(2) + ' €';
}

function txAmtClass(tx) {
  if (tx.type === 'deposit')  return 'income';
  if (tx.type === 'transfer') return 'transfer';
  return '';
}

// Маскирование сумм (пункт O-2, 2026-08-21) — у строки операции уже есть
// тап целиком (открывает заметки, см. bindTap ниже), поэтому зажатие суммы
// нельзя вешать на весь row: пришлось бы гадать, был ли жест удержанием
// или тапом (та же проблема, что решал bindHoldOrTap для группы счетов, но
// тут наоборот — конфликт не внутри одного элемента, а между вложенным
// и внешним). Решение проще: bindHold вешается только на .tx-row-amt-col
// (сумма + EUR-эквивалент, оба маскируются и раскрываются вместе — иначе
// эквивалент в открытую выдавал бы исходную сумму), а тап на весь row
// явно игнорирует нажатия, начавшиеся внутри этой колонки (e.target.closest).
function renderTxRow(tx) {
  const row = document.createElement('div');
  row.className = 'tx-row';
  const place = tx.type === 'deposit' ? tx.source : tx.destination;
  const tagsText = (tx.tags && tx.tags.length) ? tx.tags.map(t => '#' + t).join(' ') : '';
  const meta = [tx.date, tx.category || 'Без категории', tagsText].filter(Boolean);
  row.innerHTML =
    '<div class="tx-row-top">' +
      '<span class="tx-row-place"></span>' +
      '<div class="tx-row-amt-col">' +
        '<span class="tx-row-amt masked ' + txAmtClass(tx) + '"></span>' +
        '<span class="tx-row-eur masked"></span>' +
      '</div>' +
    '</div>' +
    '<div class="tx-row-meta"></div>';
  row.querySelector('.tx-row-place').textContent = place || '(без места)';
  const amtCol = row.querySelector('.tx-row-amt-col');
  const amtEl  = row.querySelector('.tx-row-amt');
  amtEl.textContent = MASK;
  bindHold(amtCol, amtEl, fmtTxAmount(tx));
  // Разновалютный перевод — своя точная сумма уже показана (fmtTxAmount),
  // приблизительная EUR-оценка (fmtEurEquiv) тут не нужна и может вводить
  // в заблуждение, см. комментарий у fmtEurEquiv.
  const eurText = (tx.type === 'transfer' && tx.foreign_currency_code) ? '' : fmtEurEquiv(tx);
  if (eurText) {
    const eurEl = row.querySelector('.tx-row-eur');
    eurEl.textContent = MASK;
    // БАГ 2026-08-21: `style.display = ''` только снимает ИНЛАЙН-стиль, а
    // его тут никогда и не было — элемент как был, так и остаётся
    // display:none из CSS-правила `.tx-row-eur`. Нужно явно задать видимый
    // display, а не пустую строку.
    eurEl.style.display = 'block';
    bindHold(amtCol, eurEl, eurText);
  }
  row.querySelector('.tx-row-meta').textContent  = meta.join(' · ');
  bindTap(row, (e) => {
    if (e.target.closest('.tx-row-amt-col')) return; // зажатие/тап по сумме — не открывать заметки
    toggleTxNotes(row, tx);
  });
  return row;
}

// Клик по операции — разворачивает описание и заметки (notes) прямо под карточкой.
// Раскрыта может быть только одна операция одновременно.
function toggleTxNotes(rowEl, tx) {
  const next = rowEl.nextElementSibling;
  if (next && next.classList.contains('tx-notes')) {
    next.remove();
    rowEl.classList.remove('expanded');
    return;
  }
  document.querySelectorAll('.tx-notes').forEach(el => el.remove());
  document.querySelectorAll('.tx-row.expanded').forEach(el => el.classList.remove('expanded'));
  const div = document.createElement('div');
  div.className = 'tx-notes';
  const parts = [];
  // Маршрут перевода (2026-08-24, прямая просьба Макса: "при нажатии на
  // операцию он должен показать из какого счета на какой счет и доллары в
  // скобочках") — строка списка теперь показывает счёт ЗАЧИСЛЕНИЯ и сумму
  // В ЕГО валюте (fmtTxAmount выше), маршрут целиком и вторую (свою,
  // источника) сумму — только здесь, при развороте. Скобочки — точная
  // сумма списания (tx.amount/tx.currency, валюта счёта-источника), не
  // оценка по курсу — она у нас и так есть, оценивать нечего.
  if (tx.type === 'transfer') {
    let route = escHtml(tx.source) + ' → ' + escHtml(tx.destination);
    if (tx.foreign_currency_code) {
      route += ' (' + Math.abs(tx.amount).toFixed(2) + ' ' + escHtml(tx.currency) + ')';
    }
    parts.push('<div class="tx-notes-route">' + route + '</div>');
  }
  // 2026-08-24, замечено Максом на скриншоте: у перевода без своего
  // описания post_transfer() подставляет "Счёт А → Счёт Б" ЗА пользователя
  // (см. post_transfer()) — это дублирует строку маршрута выше слово в
  // слово, только не жирным. Не показываем description вторым разом,
  // когда он — именно этот автосгенерированный текст, а не то, что
  // реально ввёл пользователь; сравниваем с тем же форматом, что
  // post_transfer() использует, а не гадаем по подстроке "→".
  const isAutoTransferDesc = tx.type === 'transfer' &&
    tx.description === (tx.source + ' → ' + tx.destination);
  if (tx.description && !isAutoTransferDesc) {
    parts.push('<div class="tx-notes-desc">' + escHtml(tx.description) + '</div>');
  }
  if (tx.notes) parts.push('<div class="tx-notes-text">' + escHtml(tx.notes) + '</div>');
  div.innerHTML = parts.length ? parts.join('') : '<div class="tx-notes-empty">Нет заметок</div>';
  // Изменить/удалить можно расход (withdrawal) и перевод (transfer) — у
  // пополнений (deposit) кнопок по-прежнему нет. Переводы добавлены
  // 2026-08-24 по прямой просьбе Макса, следом за фиксом разновалютных
  // переводов («в операциях я тоже должен иметь возможность поменять или
  // удалить»); раньше (2026-08-20) было решено ограничиться withdrawal.
  if ((tx.type === 'withdrawal' || tx.type === 'transfer') && tx.id) {
    // НАЙДЕНО 2026-08-21 (Макс продолжал ловить баг даже после увеличения
    // отступа до соседней операции): визуальное разделение снизило частоту,
    // но не убрало до конца — палец иногда попадает по «Удалить»/«Изменить»
    // СРАЗУ после того, как эта же панель появилась под тапнутой строкой
    // (быстрый повторный тап/скролл с инерцией — обычная вещь при листании
    // списка одним движением). Защита независимая от точной причины смещения
    // пикселей: кнопки игнорируют клик первые GUARD_MS после появления
    // панели — обычный намеренный тап («тапнул → посмотрел → нажал») всегда
    // длиннее этого окна, а вот тап, доставшийся кнопке «в наследство» от
    // жеста, адресованного другому месту экрана, обычно укладывается в него.
    const GUARD_MS = 350;
    const openedAt = Date.now();

    const editBtn = document.createElement('button');
    editBtn.className = 'tx-edit-btn';
    editBtn.textContent = '✏️ Изменить';
    editBtn.addEventListener('click', () => {
      if (Date.now() - openedAt < GUARD_MS) return;
      openEditModal(tx);
    });
    div.appendChild(editBtn);

    const deleteBtn = document.createElement('button');
    deleteBtn.className = 'tx-edit-btn tx-delete-btn';
    deleteBtn.textContent = '🗑 Удалить';
    deleteBtn.addEventListener('click', () => {
      if (Date.now() - openedAt < GUARD_MS) return;
      openDeleteModal(tx);
    });
    div.appendChild(deleteBtn);
  }
  rowEl.classList.add('expanded');
  rowEl.insertAdjacentElement('afterend', div);
}

async function loadTx(reset) {
  if (txLoading) return;
  txLoading = true;
  const listEl = document.getElementById('tx-list');
  const moreBtn = document.getElementById('tx-more-btn');
  if (reset) { txPage = 1; listEl.innerHTML = '<div class="loading">Загрузка...</div>'; moreBtn.style.display = 'none'; }
  try {
    const url = '/api/transactions?page=' + txPage + '&q=' + encodeURIComponent(txQuery);
    const r = await fetch(url);
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const data = await r.json();
    listEl.dataset.loaded = '1';
    if (reset) listEl.innerHTML = '';
    if (!data.length && reset) {
      listEl.innerHTML = '<div class="tx-empty-big">Ничего не найдено</div>';
    } else {
      for (const tx of data) listEl.appendChild(renderTxRow(tx));
    }
    txHasMore = data.length >= 30;
    moreBtn.style.display = txHasMore ? 'block' : 'none';
    document.getElementById('tx-updated').textContent =
      'Обновлено: ' + new Date().toLocaleTimeString(LOCALE);
  } catch (e) {
    if (reset) listEl.innerHTML = '<div class="error">Ошибка загрузки (' + e + ')</div>';
  } finally {
    txLoading = false;
  }
}

function loadMoreTx() {
  txPage += 1;
  loadTx(false);
}

// ── Бюджеты ───────────────────────────────────────────────────────────────────
function fmtShortDate(iso) {
  const [, m, d] = iso.split('-');
  return d + '.' + m;
}

// Маскирование сумм (пункт O-4, 2026-08-21) — сам процент/факт превышения
// остаётся открытым (то же решение, что уже принято для графика "сгорания"
// бюджета ниже — суммы приватные, проценты и даты нет), маскируется только
// строка с абсолютными суммами. У budget-row нет своего тапа — зажатие на
// всю строку, конфликтовать не с чем.
function renderBudgetRow(b) {
  const row = document.createElement('div');
  row.className = 'budget-row';
  const periodLabel = fmtShortDate(b.period_start) + '–' + fmtShortDate(b.period_end);
  if (b.limit) {
    const pct  = Math.min(100, Math.round((b.spent / b.limit) * 100));
    const over = b.spent > b.limit;
    row.innerHTML =
      '<div class="budget-row-top">' +
        '<div><div class="budget-name"></div><div class="budget-period"></div></div>' +
        '<span class="budget-amounts masked">' + MASK + '</span>' +
      '</div>' +
      '<div class="budget-bar-bg"><div class="budget-bar-fill' + (over ? ' over' : '') +
        '" style="width:' + pct + '%"></div></div>' +
      '<div class="budget-pct"></div>' +
      '<div class="budget-chart" id="budget-chart-' + b.id + '"></div>';
    row.querySelector('.budget-name').textContent    = b.name;
    row.querySelector('.budget-period').textContent  = periodLabel;
    bindHold(row, row.querySelector('.budget-amounts'),
      fmtAmt(b.spent, b.currency) + ' / ' + fmtAmt(b.limit, b.currency));
    row.querySelector('.budget-pct').textContent = over
      ? 'превышено на ' + Math.round((b.spent / b.limit - 1) * 100) + '%'
      : pct + '%';
    loadBudgetBurndown(b);
  } else {
    row.innerHTML =
      '<div class="budget-row-top">' +
        '<div><div class="budget-name"></div><div class="budget-period"></div></div>' +
        '<span class="budget-amounts masked">' + MASK + '</span>' +
      '</div>' +
      '<div class="budget-nolimit">лимит не задан</div>';
    row.querySelector('.budget-name').textContent    = b.name;
    row.querySelector('.budget-period').textContent  = periodLabel + ' (календарный месяц)';
    bindHold(row, row.querySelector('.budget-amounts'), fmtAmt(b.spent, b.currency));
  }
  return row;
}

// «Сгорание» бюджета: накопительная сумма трат по дням vs равномерный темп.
// Проценты и даты — суммы в € на график не выводим (то же правило приватности,
// что на «Счетах»); решено 2026-08-20, отклонение от буквального текста плана
// («суммы скрыты… либо на нём только проценты и даты» — берём именно этот
// вариант) — подробности в viewer-decisions.md.
async function loadBudgetBurndown(b) {
  const cont = document.getElementById('budget-chart-' + b.id);
  if (!cont) return;
  try {
    const params = new URLSearchParams({
      id: b.id, currency: b.currency, start: b.period_start, end: b.period_end
    });
    const r = await fetch('/api/budget-burndown?' + params.toString());
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const data = await r.json();
    if (!data.days || !data.days.length) { cont.remove(); return; }
    drawBurndown(cont, data, b);
  } catch (e) {
    cont.remove(); // график необязателен — молча убираем место под него, а не показываем ошибку поверх уже видимой строки бюджета
  }
}

function drawBurndown(cont, data, b) {
  const W = 300, H = 64, PAD = 4;
  const n = data.days.length;
  if (n < 2) { cont.remove(); return; }
  const over = b.spent > b.limit;
  const maxY = Math.max(b.limit, ...data.cumulative.filter(v => v !== null));
  const x = (i) => PAD + (i / (n - 1)) * (W - PAD * 2);
  const y = (v) => H - PAD - (v / maxY) * (H - PAD * 2);

  // Прямая темпа: от (0,0) до (n-1, лимит) — всегда полная, до конца периода.
  const paceD = 'M' + x(0) + ',' + y(0) + ' L' + x(n - 1) + ',' + y(b.limit);

  // Факт: обрывается там, где cumulative становится null (будущее).
  let factD = '';
  for (let i = 0; i < n; i++) {
    if (data.cumulative[i] === null) break;
    factD += (i === 0 ? 'M' : 'L') + x(i) + ',' + y(data.cumulative[i]) + ' ';
  }

  const svgNS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(svgNS, 'svg');
  svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
  svg.setAttribute('class', 'burndown-svg');
  svg.innerHTML =
    '<path d="' + paceD + '" class="burndown-pace"/>' +
    '<path d="' + factD.trim() + '" class="burndown-fact' + (over ? ' over' : '') + '"/>' +
    '<circle class="burndown-tip" r="3" style="display:none"/>';
  cont.appendChild(svg);

  const tip = document.createElement('div');
  tip.className = 'burndown-tooltip';
  tip.style.display = 'none';
  cont.appendChild(tip);

  const dot = svg.querySelector('.burndown-tip');
  svg.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    const rect = svg.getBoundingClientRect();
    const relX = (e.clientX - rect.left) / rect.width * W;
    let idx = Math.round((relX - PAD) / (W - PAD * 2) * (n - 1));
    idx = Math.max(0, Math.min(n - 1, idx));
    const v = data.cumulative[idx];
    if (v === null) { tip.style.display = 'none'; dot.style.display = 'none'; return; }
    const pct = Math.round((v / b.limit) * 100);
    dot.setAttribute('cx', x(idx)); dot.setAttribute('cy', y(v));
    dot.style.display = '';
    tip.textContent = fmtShortDate(data.days[idx]) + ' · ' + pct + '% лимита';
    tip.style.display = '';
    tip.style.left = Math.round(x(idx) / W * 100) + '%';
  });

  if (data.excluded_other_currency) {
    const note = document.createElement('div');
    note.className = 'burndown-note';
    note.textContent = data.excluded_other_currency + ' ' +
      plural(data.excluded_other_currency, 'операция в другой валюте не учтена', 'операции в другой валюте не учтены', 'операций в другой валюте не учтены') +
      ' на графике — конвертация ждёт свежих курсов';
    cont.appendChild(note);
  }
}

// ── Сводка ────────────────────────────────────────────────────────────────────
let summaryLoaded = false;

function setSumLine(id, text, cls) {
  const el = document.getElementById(id);
  el.className = 'sum-line' + (cls ? ' ' + cls : '');
  el.textContent = text;
}

function plural(n, one, few, many) {
  if (LANG === 'en') return n === 1 ? one : many;
  const n10 = n % 10, n100 = n % 100;
  if (n10 === 1 && n100 !== 11) return one;
  if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return few;
  return many;
}

async function loadSummary(force) {
  if (summaryLoaded && !force) return;
  summaryLoaded = true;

  // Бюджеты: сколько всего и сколько превышено. Суммы не показываем.
  fetch('/api/budgets').then(r => {
    if (r.status === 401) { lock(); return null; }
    if (!r.ok) throw new Error(r.status);
    return r.json();
  }).then(data => {
    if (!data) return;
    if (!data.length) { setSumLine('sum-budgets-line', 'Нет данных за период', 'dim'); return; }
    const withLimit = data.filter(b => b.limit);
    const over = withLimit.filter(b => b.spent > b.limit).length;
    const parts = [data.length + ' ' + plural(data.length, 'бюджет', 'бюджета', 'бюджетов')];
    if (over) parts.push(over + ' ' + plural(over, 'превышен', 'превышены', 'превышено'));
    else if (withLimit.length) parts.push('все в пределах лимита');
    setSumLine('sum-budgets-line', parts.join(' · '), over ? 'warn' : null);
  }).catch(e => setSumLine('sum-budgets-line', 'Ошибка загрузки', 'warn'));

  // Подписки: ближайшее списание. Сумму не показываем, только дату и счёт.
  fetch('/api/bills').then(r => {
    if (r.status === 401) { lock(); return null; }
    if (!r.ok) throw new Error(r.status);
    return r.json();
  }).then(data => {
    if (!data) return;
    if (!data.length) { setSumLine('sum-bills-line', 'Активных подписок нет', 'dim'); return; }
    const next = data.find(b => b.next_date);
    let line = data.length + ' ' + plural(data.length, 'подписка', 'подписки', 'подписок');
    if (next) {
      const d = new Date(next.next_date + 'T00:00:00');
      const days = Math.round((d - new Date().setHours(0,0,0,0)) / 86400000);
      const when = days <= 0 ? 'сегодня' : days === 1 ? 'завтра' : 'через ' + days + ' ' + plural(days, 'день', 'дня', 'дней');
      line += ' · ближайшая ' + when + ' (' + next.name + ')';
    }
    setSumLine('sum-bills-line', line, null);
  }).catch(e => setSumLine('sum-bills-line', 'Ошибка загрузки', 'warn'));

  // Копилки: доля к цели в процентах — не деньги, показывать можно.
  fetch('/api/piggybanks').then(r => {
    if (r.status === 401) { lock(); return null; }
    if (!r.ok) throw new Error(r.status);
    return r.json();
  }).then(data => {
    if (!data) return;
    if (!data.length) { setSumLine('sum-piggy-line', 'Копилок нет', 'dim'); return; }
    const withTarget = data.filter(p => p.target);
    const done = withTarget.filter(p => p.current >= p.target).length;
    let line = data.length + ' ' + plural(data.length, 'копилка', 'копилки', 'копилок');
    if (withTarget.length) {
      const avg = Math.round(withTarget.reduce((a, p) => a + Math.min(p.current / p.target, 1), 0) / withTarget.length * 100);
      line += ' · в среднем ' + avg + '% к цели';
      if (done) line += ' · ' + done + ' ' + plural(done, 'достигнута', 'достигнуты', 'достигнуто');
    }
    setSumLine('sum-piggy-line', line, null);
  }).catch(e => setSumLine('sum-piggy-line', 'Ошибка загрузки', 'warn'));

  document.getElementById('summary-updated').textContent =
    'Обновлено: ' + new Date().toLocaleTimeString(LOCALE);
}

async function loadBudgets() {
  const cont = document.getElementById('budgets-list');
  cont.innerHTML = '<div class="loading">Загрузка...</div>';
  try {
    const r = await fetch('/api/budgets');
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const data = await r.json();
    cont.dataset.loaded = '1';
    if (!data.length) {
      cont.innerHTML = '<div class="tx-empty-big">Нет данных по бюджетам за этот период</div>';
    } else {
      cont.innerHTML = '';
      for (const b of data) cont.appendChild(renderBudgetRow(b));
    }
    document.getElementById('budgets-updated').textContent =
      'Обновлено: ' + new Date().toLocaleTimeString(LOCALE);
  } catch (e) {
    cont.innerHTML = '<div class="error">Ошибка загрузки (' + e + ')</div>';
  }
}

// ── Копилки ───────────────────────────────────────────────────────────────────
function renderPiggyRow(p) {
  const row = document.createElement('div');
  row.className = 'piggy-row';
  if (p.target) {
    const pct  = Math.min(100, Math.round((p.current / p.target) * 100));
    const done = p.current >= p.target;
    // «over» (строго больше цели) — отдельная, более заметная пометка, чем
    // просто «достигнута»: это ещё и одна из проверок «Внимания» (get_attention),
    // сигнал «может, поднять цель или снять лишнее», а не просто повод порадоваться.
    let statusCls, statusText;
    if (p.over) { statusCls = 'piggy-over'; statusText = '📈 накоплено больше цели'; }
    else if (done) { statusCls = 'piggy-done'; statusText = '🎉 цель достигнута'; }
    else { statusCls = 'piggy-pct'; statusText = pct + '%'; }
    row.innerHTML =
      '<div class="piggy-top">' +
        '<span class="piggy-name"></span>' +
        '<span class="piggy-amounts masked">' + MASK + '</span>' +
      '</div>' +
      '<div class="piggy-bar-bg"><div class="piggy-bar-fill' + (p.over ? ' over' : '') +
        '" style="width:' + pct + '%"></div></div>' +
      '<div class="' + statusCls + '"></div>';
    row.querySelector('.piggy-name').textContent = p.name;
    row.querySelector('.' + statusCls).textContent = statusText;
    const remaining = Math.max(0, p.target - p.current);
    const heldText = fmtAmt(p.current, p.currency) + ' / ' + fmtAmt(p.target, p.currency) +
      (p.over
        ? ' (сверх цели: ' + fmtAmt(p.current - p.target, p.currency) + ')'
        : done ? '' : ' (осталось: ' + fmtAmt(remaining, p.currency) + ')');
    bindHold(row, row.querySelector('.piggy-amounts'), heldText);
  } else {
    row.innerHTML =
      '<div class="piggy-top">' +
        '<span class="piggy-name"></span>' +
        '<span class="piggy-amounts masked">' + MASK + '</span>' +
      '</div>' +
      '<div class="piggy-nogoal">без фиксированной цели</div>';
    row.querySelector('.piggy-name').textContent = p.name;
    bindHold(row, row.querySelector('.piggy-amounts'), fmtAmt(p.current, p.currency));
  }
  return row;
}

async function loadPiggy() {
  const cont = document.getElementById('piggy-list');
  cont.innerHTML = '<div class="loading">Загрузка...</div>';
  try {
    const r = await fetch('/api/piggybanks');
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const data = await r.json();
    cont.dataset.loaded = '1';
    if (!data.length) {
      cont.innerHTML = '<div class="tx-empty-big">Копилок не найдено</div>';
    } else {
      cont.innerHTML = '';
      for (const p of data) cont.appendChild(renderPiggyRow(p));
    }
    document.getElementById('piggy-updated').textContent =
      'Обновлено: ' + new Date().toLocaleTimeString(LOCALE);
  } catch (e) {
    cont.innerHTML = '<div class="error">Ошибка загрузки (' + e + ')</div>';
  }
}

// ── Подписки ──────────────────────────────────────────────────────────────────
function fmtBillAmount(b) {
  if (b.amount_min && b.amount_max && b.amount_min !== b.amount_max) {
    return b.amount_min.toFixed(0) + '–' + b.amount_max.toFixed(0) + ' ' + b.currency;
  }
  const amt = b.amount_max || b.amount_min || 0;
  return amt.toFixed(0) + ' ' + b.currency;
}

// Маскирование сумм (пункт O, 2026-08-21, часть O-1: Подписки) — раньше эта
// сумма показывалась в открытую всегда, единственная вкладка без маскирования
// вообще. Тот же bindHold/MASK/allRevealed, что на Счетах/Копилках — на всю
// строку целиком (у bill-row нет своего тап-жеста, конфликтовать не с чем).
function renderBillRow(b) {
  const row = document.createElement('div');
  row.className = 'bill-row';
  const meta = [
    b.next_date ? 'ожидается: ' + b.next_date : 'дата не определена',
    b.last_paid ? 'последняя оплата: ' + b.last_paid : 'нет данных об оплате',
  ];
  row.innerHTML =
    '<div class="bill-row-top">' +
      '<span class="bill-name"></span>' +
      '<span class="bill-amt masked">' + MASK + '</span>' +
    '</div>' +
    '<div class="bill-meta"></div>';
  row.querySelector('.bill-name').textContent = b.name;
  row.querySelector('.bill-meta').textContent = meta.join(' · ');
  bindHold(row, row.querySelector('.bill-amt'), fmtBillAmount(b));
  return row;
}

async function loadBills() {
  const cont = document.getElementById('bills-list');
  cont.innerHTML = '<div class="loading">Загрузка...</div>';
  loadBillsAnnual(); // независимый запрос, отдельная секция экрана — падение одного не должно ронять другой
  try {
    const r = await fetch('/api/bills');
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const data = await r.json();
    cont.dataset.loaded = '1';
    if (!data.length) {
      cont.innerHTML = '<div class="tx-empty-big">Активных подписок не найдено</div>';
    } else {
      cont.innerHTML = '';
      for (const b of data) cont.appendChild(renderBillRow(b));
    }
    document.getElementById('bills-updated').textContent =
      'Обновлено: ' + new Date().toLocaleTimeString(LOCALE);
  } catch (e) {
    cont.innerHTML = '<div class="error">Ошибка загрузки (' + e + ')</div>';
  }
}

// ── Годовая стоимость подписок (пункт I-3) ────────────────────────────────────
// Полностью пересобирается заново при каждом вызове (как и остальные списки
// этого экрана) — не переиспользует статичные DOM-узлы между вызовами,
// поэтому bindHold можно вешать напрямую, без bindHoldFromDataset: узлы
// свежие при каждом рендере, старые вместе со своими обработчиками просто
// отбрасываются сборщиком мусора (тот же приём, что renderBillRow).
async function loadBillsAnnual() {
  const wrap  = document.getElementById('bills-annual');
  const top   = document.getElementById('bills-annual-top');
  const chart = document.getElementById('bills-annual-chart');
  const note  = document.getElementById('bills-annual-note');
  try {
    // top_n — H2.5: монохром бакетирует "прочие" по 5, не по 8 (свой,
    // более короткий список серых, см. MONO_MAX_SLOTS).
    const r = await fetch('/api/bills-annual?top_n=' + currentChartMaxSlots());
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const data = await r.json();
    if (!data.items || !data.items.length) { wrap.style.display = 'none'; return; }
    cachedBillsAnnual = data;
    wrap.style.display = '';
    top.innerHTML = '';
    const row = document.createElement('div');
    row.className = 'leg-row';
    row.style.marginBottom = '2px';
    row.innerHTML =
      '<span class="leg-name" style="font-weight:700">Итого в год</span>' +
      '<span class="leg-amt masked">' + MASK + '</span>';
    top.appendChild(row);
    const amtEl = row.querySelector('.leg-amt');
    bindHold(amtEl, amtEl, fmtAmt(data.total, '€'));

    renderBillsAnnualChart();

    if (data.unrecognized_count) {
      // Честный пробел, не молчим о нём — тот же принцип, что "±N" операций
      // без курса в других местах (excluded_other_currency): неузнанный
      // repeat_freq НЕ подставляется наугад, лучше явно сказать, что не
      // посчитано, чем показать цифру, которая может быть неверной.
      note.textContent = data.unrecognized_count === 1
        ? '1 подписка с неизвестной периодичностью не включена в сумму'
        : data.unrecognized_count + ' подписки/подписок с неизвестной периодичностью не включены в сумму';
      note.style.display = '';
    } else {
      note.style.display = 'none';
    }
  } catch (e) {
    wrap.style.display = 'none';
  }
}

// Отрисовка графика годовой стоимости — вынесена отдельно от loadBillsAnnual(),
// чтобы cycleBillsChartType() мог перерисовать по уже загруженным данным
// (cachedBillsAnnual), без повторного похода в сеть.
function renderBillsAnnualChart() {
  const chart = document.getElementById('bills-annual-chart');
  if (!cachedBillsAnnual) return;
  if (billsChartType === 'pie') drawPie(cachedBillsAnnual.items, chart);
  else drawBar(cachedBillsAnnual.items, chart);
}

// ── Настройки: тема оформления ───────────────────────────────────────────────
// Хранится на сервере (~/finance-bot/viewer-prefs.json), не в localStorage —
// решено в viewer-decisions.md, раздел «Локальное состояние вьюера и бэкапы»:
// это то же восстановимое-за-минуты состояние, что и остальные настройки.
// Текущее значение уже стоит на <html> при отдаче страницы (без мигания при
// загрузке) — сюда попадаем только чтобы прочитать его и переключить.
function openSettings() {
  document.getElementById('theme-select').value = document.documentElement.dataset.theme || 'mono';
  document.getElementById('mode-select').value  = document.documentElement.dataset.mode  || 'dark';
  document.getElementById('settings-step-main').style.display = '';
  document.getElementById('settings-step-changepin').style.display = 'none';
  document.getElementById('settings-modal').classList.remove('hidden');
}

function closeSettings() {
  document.getElementById('settings-modal').classList.add('hidden');
}

// ── Раздел помощи (W, 2026-08-23) ────────────────────────────────────────────
// Одна общая справка (см. #help-modal) — не отдельная под каждую вкладку,
// проще писать и поддерживать. "Контекстность" — не отдельный контент, а
// просто прокрутка к нужной секции при открытии: ACCOUNTS_SUB (подэкран
// группы счетов, пункт M) — единственный currentTab, у которого нет своей
// help-секции, он показывает то же, что и "accounts".
function openHelp() {
  document.getElementById('help-modal').classList.remove('hidden');
  const key = ACCOUNTS_SUB.includes(currentTab) ? 'accounts' : currentTab;
  const target = document.getElementById('help-section-' + key);
  if (target) target.scrollIntoView({ block: 'start' });
}

function closeHelp() {
  document.getElementById('help-modal').classList.add('hidden');
}

// ── Смена своего PIN (F) ─────────────────────────────────────────────────────
function openChangePin() {
  document.getElementById('cp-current').value = '';
  document.getElementById('cp-new').value = '';
  document.getElementById('cp-new2').value = '';
  document.getElementById('cp-err').textContent = '';
  document.getElementById('cp-ok').textContent = '';
  document.getElementById('settings-step-main').style.display = 'none';
  document.getElementById('settings-step-changepin').style.display = '';
}

function closeChangePin() {
  document.getElementById('settings-step-main').style.display = '';
  document.getElementById('settings-step-changepin').style.display = 'none';
}

async function submitChangePin() {
  const cur  = document.getElementById('cp-current').value.trim();
  const pin1 = document.getElementById('cp-new').value.trim();
  const pin2 = document.getElementById('cp-new2').value.trim();
  const err  = document.getElementById('cp-err');
  const ok   = document.getElementById('cp-ok');
  err.textContent = '';
  ok.textContent = '';
  if (!cur) { err.textContent = 'Введите текущий PIN'; return; }
  if (!/^\d{4,}$/.test(pin1)) { err.textContent = 'Новый PIN — минимум 4 цифры'; return; }
  if (pin1 !== pin2) { err.textContent = 'Новые PIN не совпадают'; return; }
  try {
    const r = await fetch('/api/change_pin', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ current_pin: cur, new_pin: pin1 })
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (r.status === 401) { err.textContent = 'Неверный текущий PIN'; return; }
    if (r.status === 429) { err.textContent = 'Слишком много попыток. Подождите.'; return; }
    if (!r.ok) { err.textContent = 'Не удалось сохранить'; return; }
    ok.textContent = 'PIN изменён';
    setTimeout(closeChangePin, 700);
  } catch (e) {
    err.textContent = 'Ошибка сети';
  }
}

function applyTheme(theme, mode) {
  document.documentElement.setAttribute('data-theme', theme);
  document.documentElement.setAttribute('data-mode', mode);
  refreshSvgColors(); // диаграммы читают :root сами, но не сами по себе — обновить руками
  if (currentTab === 'spending' && activeData().length) { renderChart(activeData()); } // перерисовать диаграмму новыми цветами
  // H2.5, 2026-08-23: у монохрома свой потолок слотов диаграммы (5, не 8,
  // MONO_MAX_SLOTS) — если "Подписки" уже открывались в этой сессии, кэш
  // забакетирован под СТАРЫЙ потолок. Одной перекраски мало: без переспроса
  // с новым top_n несколько разных подписок получили бы один и тот же серый
  // по кругу (i % 5) — тот же класс бага с ложным совпадением цвета, что уже
  // чинили в H2 для восьмицветной палитры. Дешёвый независимый запрос —
  // тот же принцип, что и у самого loadBillsAnnual().
  if (cachedBillsAnnual) { loadBillsAnnual(); }
  // Пункт H3 — цвет шапки браузера/статус-бара следом за темой БЕЗ перезагрузки
  // страницы. Не заводим отдельную JS-таблицу цветов (была бы третьей копией
  // тех же чисел — CSS, Python-манифест, JS) — читаем уже применённую
  // CSS-переменную --bg напрямую, один источник истины.
  const bg = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta && bg) meta.setAttribute('content', bg);
}

function initLangSelect() {
  const sel = document.getElementById('lang-select');
  if (sel) sel.value = LANG;
}
document.addEventListener('DOMContentLoaded', initLangSelect);

async function onThemeChange() {
  const theme = document.getElementById('theme-select').value;
  const mode  = document.getElementById('mode-select').value;
  applyTheme(theme, mode);
  try {
    await fetch('/api/prefs', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({theme, mode}),
    });
  } catch (e) { /* применили локально, сохранить не удалось — переживёт до следующего раза */ }
}

// ── Быстрый ввод расхода ('кнопка плюсик') ──────────────────────────────────
// Три типа записи с одной кнопки-плюсика (пункт P, 2026-08-21): расход
// (как раньше), доход, перевод между своими счетами. addType выбирает,
// какие поля видны и куда идёт сохранение; addPending — валидированные
// значения с шага "Далее", submitAddTx() их просто отправляет, не
// перечитывая форму (та же форма визуально скрыта на шаге подтверждения).
let addType = 'expense';
let addPending = null;
let addAccountsCache = [];

const ADD_TITLES = { expense: 'Новый расход', income: 'Новый доход', transfer: 'Новый перевод' };

function addSetType(type) {
  addType = type;
  document.getElementById('add-title').textContent = ADD_TITLES[type];
  document.getElementById('add-type-expense').classList.toggle('active', type === 'expense');
  document.getElementById('add-type-income').classList.toggle('active', type === 'income');
  document.getElementById('add-type-transfer').classList.toggle('active', type === 'transfer');
  document.getElementById('add-field-category').style.display = type === 'expense' ? '' : 'none';
  document.getElementById('add-field-source').style.display   = type === 'income'  ? '' : 'none';
  document.getElementById('add-field-account').style.display  =
    (type === 'expense' || type === 'income') ? '' : 'none';
  document.getElementById('add-field-from').style.display = type === 'transfer' ? '' : 'none';
  document.getElementById('add-field-to').style.display   = type === 'transfer' ? '' : 'none';
  // Счёт списания (расход) vs счёт зачисления (доход) — одно и то же поле
  // add-account, разный смысл и подпись, как в боте.
  document.getElementById('add-account-label').textContent =
    type === 'income' ? 'Счёт зачисления' : 'Счёт списания';
  document.getElementById('add-err').textContent = '';
  document.getElementById('add-fx-amount').value = '';
  if (type === 'transfer') {
    updateTransferCurrencyUI();
  } else {
    // updateTransferCurrencyUI() сама ничего не прячет для не-'transfer'
    // (ранний return) — прячем явно здесь, иначе поле "спишется" из
    // предыдущего разновалютного перевода останется висеть при переходе,
    // например, на "Расход".
    document.getElementById('add-field-fx').style.display = 'none';
    document.getElementById('add-amount-label').textContent = 'Сумма';
  }
}

function openAddModal() {
  document.getElementById('add-modal').classList.remove('hidden');
  document.getElementById('add-step-form').style.display = '';
  document.getElementById('add-step-confirm').style.display = 'none';
  document.getElementById('add-amount').value = '';
  document.getElementById('add-desc').value = '';
  document.getElementById('add-source').value = '';
  document.getElementById('add-err').textContent = '';
  document.getElementById('add-pin-err').textContent = '';
  document.getElementById('add-ok').textContent = '';
  addSetType('expense');
  loadAddCategories();
  loadAddAccounts();
  loadAddRevenueAccounts();
}

function closeAddModal() {
  document.getElementById('add-modal').classList.add('hidden');
}

async function loadAddCategories() {
  const sel = document.getElementById('add-category');
  try {
    const r = await fetch('/api/categories');
    if (r.status === 401) { lock(); return; }
    const data = await r.json();
    sel.innerHTML = data.length
      ? data.map(c => '<option value="' + escHtml(c) + '">' + escHtml(c) + '</option>').join('')
      : '<option value="">Нет категорий</option>';
  } catch (e) {
    sel.innerHTML = '<option value="">Ошибка загрузки</option>';
  }
}

// Источники дохода — просто подсказки в datalist, поле остаётся текстовым:
// новый источник (первая зарплата с новой работы и т.п.) — обычное дело,
// Firefly сам заводит revenue-счёт под любое новое имя (как в боте).
async function loadAddRevenueAccounts() {
  const dl = document.getElementById('add-source-list');
  try {
    const r = await fetch('/api/revenue-accounts');
    if (r.status === 401) { lock(); return; }
    const data = await r.json();
    dl.innerHTML = data.map(s => '<option value="' + escHtml(s) + '"></option>').join('');
  } catch (e) {
    dl.innerHTML = '';
  }
}

async function loadAddAccounts() {
  const errHtml = '<option value="">Ошибка загрузки</option>';
  try {
    const r = await fetch('/api/accounts');
    if (r.status === 401) { lock(); return; }
    // Y, 2026-08-23: /api/accounts отдаёт "обычный" (Firefly) порядок
    // намеренно — его сохраняет тумблер сортировки на "Счетах" (Q). Эта
    // форма своего тумблера не имеет, значит сортируем один раз тут же,
    // сразу в кеш — onAddFromChange() ниже строит "Куда" фильтром ИЗ
    // addAccountsCache, так что сортировка достаётся ему бесплатно.
    const data = (await r.json()).sort((a, b) => a.name.localeCompare(b.name, 'ru'));
    addAccountsCache = data;
    // Сберегательные счета не предлагаем как источник расхода/приёмник
    // дохода — как в боте. Для перевода (add-from/add-to) сберегательные
    // нужны — это единственное место, где на них вообще можно что-то
    // положить или снять через вьюер.
    const noSavings = data.filter(a => a.role !== 'savingAsset');
    const optsOf = (list) => list.length
      ? list.map(a => '<option value="' + escHtml(a.name) + '">' + escHtml(a.name) + '</option>').join('')
      : '<option value="">Нет счетов</option>';
    document.getElementById('add-account').innerHTML = optsOf(noSavings);
    document.getElementById('add-from').innerHTML     = optsOf(data);
    onAddFromChange();
  } catch (e) {
    document.getElementById('add-account').innerHTML = errHtml;
    document.getElementById('add-from').innerHTML     = errHtml;
    document.getElementById('add-to').innerHTML       = errHtml;
  }
}

// "Куда" не предлагает уже выбранный "Откуда" — то же правило, что в боте
// (telegram-bot/bot.py:_transfer_next). Перестраивается локально из уже
// загруженного addAccountsCache, без похода на сервер.
function onAddFromChange() {
  const from = document.getElementById('add-from').value;
  const toSel = document.getElementById('add-to');
  const prevTo = toSel.value;
  const opts = addAccountsCache.filter(a => a.name !== from);
  toSel.innerHTML = opts.length
    ? opts.map(a => '<option value="' + escHtml(a.name) + '">' + escHtml(a.name) + '</option>').join('')
    : '<option value="">Нет счетов</option>';
  if (opts.some(a => a.name === prevTo)) toSel.value = prevTo;
  updateTransferCurrencyUI();
}

// Разновалютный перевод (2026-08-24, прямая жалоба Макса: "перевод... в
// другую валюту не работает"). Сравниваем ПО КОДУ валюты, не по символу —
// у SEK/DKK символ одинаковый "kr" (тот же класс коллизии, что уже был у
// Revolut-счетов одной валюты, см. viewer-decisions.md, K-3). Когда валюты
// разные — показываем второе поле (add-field-fx) и меняем подпись основной
// суммы: она теперь "зачислится на Куда" (в его валюте), а не "спишется",
// как молчаливо подразумевалось раньше. Второе поле НЕ подставляется
// автоматически (курс из rates.csv может не совпасть с реальной
// конвертацией банка) — Макс вводит сам, по факту операции.
function updateTransferCurrencyUI() {
  if (addType !== 'transfer') return;
  const fromAcc = addAccountsCache.find(a => a.name === document.getElementById('add-from').value);
  const toAcc   = addAccountsCache.find(a => a.name === document.getElementById('add-to').value);
  const amountLabel = document.getElementById('add-amount-label');
  const fxField = document.getElementById('add-field-fx');
  const fxLabel = document.getElementById('add-fx-label');
  if (!fromAcc || !toAcc || fromAcc.currency_code === toAcc.currency_code) {
    fxField.style.display = 'none';
    amountLabel.textContent = 'Сумма';
    return;
  }
  fxField.style.display = '';
  amountLabel.textContent = 'Зачислится на «' + toAcc.name + '» (' + toAcc.currency + ')';
  fxLabel.textContent = 'Спишется со счёта «' + fromAcc.name + '» (' + fromAcc.currency + ')';
}

function goToConfirmStep() {
  const amount = parseFloat((document.getElementById('add-amount').value || '').replace(',', '.'));
  const description = document.getElementById('add-desc').value.trim();
  const err = document.getElementById('add-err');
  if (!amount || amount <= 0) { err.textContent = 'Укажите сумму больше нуля'; return; }

  if (addType === 'expense') {
    const category = document.getElementById('add-category').value;
    const account  = document.getElementById('add-account').value;
    if (!category) { err.textContent = 'Выберите категорию'; return; }
    if (!account)  { err.textContent = 'Выберите счёт'; return; }
    addPending = { type: 'expense', amount, category, account, description };
    document.getElementById('add-summary').textContent =
      amount.toFixed(2) + ' · ' + category + ' · ' + account;
  } else if (addType === 'income') {
    const source      = document.getElementById('add-source').value.trim();
    const destination = document.getElementById('add-account').value;
    if (!source)      { err.textContent = 'Укажите источник дохода'; return; }
    if (!destination) { err.textContent = 'Выберите счёт зачисления'; return; }
    addPending = { type: 'income', amount, source, destination, description };
    document.getElementById('add-summary').textContent =
      '+' + amount.toFixed(2) + ' · ' + source + ' → ' + destination;
  } else {
    const fromAccount = document.getElementById('add-from').value;
    const toAccount    = document.getElementById('add-to').value;
    if (!fromAccount)               { err.textContent = 'Выберите счёт списания'; return; }
    if (!toAccount)                 { err.textContent = 'Выберите счёт зачисления'; return; }
    if (fromAccount === toAccount)  { err.textContent = 'Счета должны отличаться'; return; }
    // Разновалютный перевод (2026-08-24): когда валюты различаются, поле
    // add-amount (подпись "Зачислится на Куда") — это foreign_amount на
    // бэкенде, а add-fx-amount (подпись "Спишется со счёта Откуда") — это
    // amount. При одинаковой валюте всё как раньше, второго поля нет.
    const fromAcc = addAccountsCache.find(a => a.name === fromAccount);
    const toAcc   = addAccountsCache.find(a => a.name === toAccount);
    const crossCurrency = !!(fromAcc && toAcc && fromAcc.currency_code !== toAcc.currency_code);
    let sendAmount, foreignAmount = null, summary;
    if (crossCurrency) {
      const fxAmount = parseFloat((document.getElementById('add-fx-amount').value || '').replace(',', '.'));
      if (!fxAmount || fxAmount <= 0) {
        err.textContent = 'Укажите сумму списания в ' + fromAcc.currency;
        return;
      }
      sendAmount = fxAmount;
      foreignAmount = amount;
      summary = fxAmount.toFixed(2) + ' ' + fromAcc.currency + ' → ' + amount.toFixed(2) + ' ' + toAcc.currency;
    } else {
      sendAmount = amount;
      summary = amount.toFixed(2) + ' · ' + fromAccount + ' → ' + toAccount;
    }
    addPending = { type: 'transfer', amount: sendAmount, foreignAmount, fromAccount, toAccount, description };
    document.getElementById('add-summary').textContent = summary;
  }
  err.textContent = '';
  document.getElementById('add-step-form').style.display = 'none';
  document.getElementById('add-step-confirm').style.display = '';
}

function backToForm() {
  document.getElementById('add-step-form').style.display = '';
  document.getElementById('add-step-confirm').style.display = 'none';
}

// Без PIN на всех трёх — создание записи решено не защищать повторным
// вводом (viewer-decisions.md, «Модель доступа»): валидной сессии
// достаточно, та же логика для дохода/перевода, что раньше была только
// у расхода.
async function submitAddTx() {
  if (!addPending) return;
  const p = addPending;
  const errEl = document.getElementById('add-pin-err');
  const okMsg = document.getElementById('add-ok');
  errEl.textContent = '';
  okMsg.textContent = '';

  let url, payload;
  if (p.type === 'expense') {
    url = '/api/transaction';
    payload = { amount: p.amount, category: p.category, account: p.account, description: p.description };
  } else if (p.type === 'income') {
    url = '/api/income';
    payload = { amount: p.amount, source: p.source, destination: p.destination, description: p.description };
  } else {
    url = '/api/transfer';
    payload = { amount: p.amount, from_account: p.fromAccount, to_account: p.toAccount, description: p.description };
    // Разновалютный перевод (2026-08-24) — только когда действительно есть
    // вторая сумма, чтобы не тревожить бэкенд лишним полем на обычном
    // одновалютном переводе.
    if (p.foreignAmount != null) payload.foreign_amount = p.foreignAmount;
  }

  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (!r.ok) { errEl.textContent = 'Не удалось сохранить'; return; }
    okMsg.textContent = 'Сохранено';
    setTimeout(() => {
      closeAddModal();
      loadAccounts();
      refreshAttentionBadge(); // новый расход без категории — сразу видно в счётчике
      cachedExpense = []; cachedIncome = [];
      if (currentTab === 'spending') loadSpending();
    }, 700);
  } catch (e) {
    errEl.textContent = 'Ошибка сети';
  }
}

// ── Изменить существующую операцию ('кнопка Изменить') ──────────────────────
// Те же поля, что EDIT_FIELDS в telegram-bot/bot.py (без чека — тут не фото).
// 'date' добавлена 2026-08-23 по прямой просьбе Макса — этого поля НЕТ в
// EDIT_FIELDS бота (см. EDITABLE_FIELDS в Python — тот же класс расхождения
// с bot.py, что уже есть у EXCLUDED_EXPENSE_CATEGORIES: чинить bot.py не в
// рамках этого проекта).
const EDIT_FIELDS_JS = [
  ['date',        'Дата'],
  ['amount',      'Сумма'],
  ['category',    'Категория'],
  ['destination', 'Место'],
  ['account',     'Счёт'],
  ['tags',        'Теги'],
  ['description', 'Заметка'],
];

// Поля для правки ПЕРЕВОДА (2026-08-24, следом за фиксом разновалютных
// переводов — Макс попросил и правку, и удаление для transfer в
// «Операциях»). Своё множество: нет категории, а "account"/"destination" —
// это счета списания/зачисления (выбор из списка), не место расхода.
// Должно совпадать по ключам с TRANSFER_EDITABLE_FIELDS в Python.
const TRANSFER_EDIT_FIELDS_JS = [
  ['date',        'Дата'],
  ['amount',      'Сумма'],
  ['account',     'Счёт списания'],
  ['destination', 'Счёт зачисления'],
  ['tags',        'Теги'],
  ['description', 'Заметка'],
];

let editTx = null;
let editField = null;
let editAccountsCache = [];
// "Сумма" при разновалютной правке хранит ДВЕ величины — то же зеркальное
// устройство полей, что в форме создания перевода (add-field-fx): основное
// поле "Сумма" всегда показывает, сколько ЗАЧИСЛИТСЯ (Firefly foreign_amount),
// второе — сколько СПИШЕТСЯ со счёта-источника (Firefly amount). Заполняются
// в goToEditConfirm(), читаются в submitEditTransaction().
let editSourceAmount = null;
let editForeignAmount = null;

function editFieldsDef() {
  return (editTx && editTx.type === 'transfer') ? TRANSFER_EDIT_FIELDS_JS : EDIT_FIELDS_JS;
}

function openEditModal(tx) {
  editTx = tx;
  editField = null;
  editSourceAmount = null;
  editForeignAmount = null;
  document.getElementById('edit-modal').classList.remove('hidden');
  document.getElementById('edit-step-fields').style.display = '';
  document.getElementById('edit-step-value').style.display = 'none';
  document.getElementById('edit-step-confirm').style.display = 'none';
  document.getElementById('edit-tx-summary').textContent = tx.type === 'transfer'
    ? tx.date + ' · ' + tx.amount.toFixed(2) + ' ' + tx.currency + ' · ' + tx.source + ' → ' + tx.destination
    : tx.date + ' · ' + tx.amount.toFixed(2) + ' ' + tx.currency + ' · ' + (tx.category || 'Без категории');
  const list = document.getElementById('edit-field-list');
  list.innerHTML = '';
  const current = {
    date: tx.date, amount: tx.amount.toFixed(2), category: tx.category, destination: tx.destination,
    account: tx.source, tags: (tx.tags || []).join(', '), description: tx.description,
  };
  for (const [key, label] of editFieldsDef()) {
    const btn = document.createElement('button');
    btn.className = 'field-btn';
    btn.innerHTML = escHtml(label) + '<span class="field-btn-cur">' + escHtml(current[key] || '—') + '</span>';
    btn.addEventListener('click', () => selectEditField(key));
    list.appendChild(btn);
  }
}

function closeEditModal() {
  document.getElementById('edit-modal').classList.add('hidden');
  editTx = null;
  editField = null;
}

function editBackToFields() {
  document.getElementById('edit-step-fields').style.display = '';
  document.getElementById('edit-step-value').style.display = 'none';
}

function editBackToValue() {
  document.getElementById('edit-step-value').style.display = '';
  document.getElementById('edit-step-confirm').style.display = 'none';
}

async function selectEditField(key) {
  editField = key;
  document.getElementById('edit-step-fields').style.display = 'none';
  document.getElementById('edit-step-value').style.display = '';
  document.getElementById('edit-value-err').textContent = '';
  const isTransfer = editTx.type === 'transfer';
  const label = editFieldsDef().find(f => f[0] === key)[1];
  document.getElementById('edit-value-label').textContent = label;
  const cont = document.getElementById('edit-value-container');

  // Для перевода "destination" — тоже счёт (выбор из списка), не свободный
  // текст места, как у withdrawal.
  if (key === 'category' || key === 'account' || (isTransfer && key === 'destination')) {
    cont.innerHTML = '<select id="edit-value-field"><option value="">Загрузка...</option></select>';
    const sel = document.getElementById('edit-value-field');
    try {
      if (key === 'category') {
        const r = await fetch('/api/categories');
        if (r.status === 401) { lock(); return; }
        const data = await r.json();
        sel.innerHTML = data.map(c => '<option value="' + escHtml(c) + '">' + escHtml(c) + '</option>').join('');
        sel.value = editTx.category || '';
      } else {
        const r = await fetch('/api/accounts');
        if (r.status === 401) { lock(); return; }
        // Y, 2026-08-23: /api/accounts — намеренно "обычный" (Firefly)
        // порядок ради тумблера на "Счетах" (Q); эта форма своего тумблера
        // не имеет — сортируем сразу после получения.
        const data = (await r.json()).sort((a, b) => a.name.localeCompare(b.name, 'ru'));
        editAccountsCache = data;
        // 2026-08-24: у withdrawal счёт списания не может быть сберегательным
        // (savingAsset исключён, как и раньше) — а у перевода запросто может
        // быть ЛЮБОЙ из двух концов (пример из пробника: перевод как раз НА
        // сберегательный счёт), фильтр по роли тут неуместен.
        const pool = isTransfer ? data : data.filter(a => a.role !== 'savingAsset');
        sel.innerHTML = pool.map(a => '<option value="' + escHtml(a.name) + '">' + escHtml(a.name) + '</option>').join('');
        sel.value = key === 'destination' ? (editTx.destination || '') : (editTx.source || '');
      }
    } catch (e) {
      sel.innerHTML = '<option value="">Ошибка загрузки</option>';
    }
  } else if (key === 'date') {
    cont.innerHTML = '<input type="date" id="edit-value-field">';
    document.getElementById('edit-value-field').value = editTx.date || '';
  } else if (key === 'amount') {
    // Разновалютный перевод — двойной ввод, то же зеркальное устройство,
    // что в форме создания (add-field-fx, 2026-08-24): "Сумма" (основное
    // поле, как и у остальных типов) — сколько ЗАЧИСЛИТСЯ на счёт
    // назначения, второе поле — сколько СПИШЕТСЯ со счёта-источника.
    // editTx.foreign_currency_code приходит уже готовым от /api/transactions
    // (get_transactions_page) — доп. запрос не нужен.
    if (isTransfer && editTx.foreign_currency_code) {
      document.getElementById('edit-value-label').textContent =
        'Зачислится (' + editTx.foreign_currency_code + ')';
      cont.innerHTML =
        '<input type="text" inputmode="decimal" id="edit-value-field">' +
        '<div class="field-label" style="margin-top:10px">Спишется со счёта (' +
          escHtml(editTx.currency_code || '') + ')</div>' +
        '<input type="text" inputmode="decimal" id="edit-fx-value-field">';
      document.getElementById('edit-value-field').value =
        editTx.foreign_amount != null ? editTx.foreign_amount.toFixed(2) : '';
      document.getElementById('edit-fx-value-field').value = editTx.amount.toFixed(2);
    } else {
      cont.innerHTML = '<input type="text" inputmode="decimal" id="edit-value-field">';
      document.getElementById('edit-value-field').value = editTx.amount.toFixed(2);
    }
  } else if (key === 'tags') {
    cont.innerHTML = '<input type="text" id="edit-value-field" placeholder="через запятую">';
    document.getElementById('edit-value-field').value = (editTx.tags || []).join(', ');
  } else if (key === 'destination') {
    cont.innerHTML = '<input type="text" id="edit-value-field" placeholder="Магазин, ресторан...">';
    document.getElementById('edit-value-field').value = editTx.destination || '';
  } else {
    cont.innerHTML = '<input type="text" id="edit-value-field">';
    document.getElementById('edit-value-field').value = editTx.description || '';
  }
}

function goToEditConfirm() {
  const el = document.getElementById('edit-value-field');
  const err = document.getElementById('edit-value-err');
  const value = el.value;
  let summaryValue = value || '(пусто)';
  if (editField === 'date') {
    if (!value) { err.textContent = 'Укажите дату'; return; }
  } else if (editField === 'amount') {
    const primary = parseFloat((value || '').replace(',', '.'));
    if (!primary || primary <= 0) { err.textContent = 'Укажите сумму больше нуля'; return; }
    const fxEl = document.getElementById('edit-fx-value-field');
    if (fxEl) {
      const secondary = parseFloat((fxEl.value || '').replace(',', '.'));
      if (!secondary || secondary <= 0) { err.textContent = 'Укажите обе суммы'; return; }
      editSourceAmount = secondary;
      editForeignAmount = primary;
      summaryValue = secondary.toFixed(2) + ' ' + (editTx.currency_code || '') +
        ' → ' + primary.toFixed(2) + ' ' + (editTx.foreign_currency_code || '');
    } else {
      editSourceAmount = primary;
      editForeignAmount = null;
      summaryValue = primary.toFixed(2);
    }
  } else if (editField === 'category' || editField === 'account' ||
             (editTx.type === 'transfer' && editField === 'destination')) {
    if (!value) { err.textContent = 'Выберите значение'; return; }
  }
  err.textContent = '';
  const label = editFieldsDef().find(f => f[0] === editField)[1];
  document.getElementById('edit-summary').textContent = label + ' → ' + summaryValue;
  document.getElementById('edit-step-value').style.display = 'none';
  document.getElementById('edit-step-confirm').style.display = '';
  // Пункт G (своя запись этой сессии) ИЛИ PIN-«льготное окно» (2026-08-23,
  // PIN уже вводился в этой сессии меньше часа назад) — сервер уже свёл оба
  // условия в одно поле `pin_required`, фронтенду не нужно повторять логику.
  const pinRow = document.getElementById('edit-pin-row');
  const hint   = document.getElementById('edit-nopin-hint');
  if (!editTx.pin_required) {
    pinRow.style.display = 'none';
    hint.style.display = '';
    hint.textContent = editTx.fresh
      ? 'Без PIN — запись создана в этой же сессии'
      : 'Без PIN — недавно подтверждён';
  } else {
    pinRow.style.display = '';
    hint.style.display = 'none';
    document.getElementById('edit-pin').value = '';
    document.getElementById('edit-pin').focus();
  }
}

async function submitEditTransaction() {
  // Для "amount" значения уже разобраны и провалидированы в
  // goToEditConfirm() (editSourceAmount = Firefly "amount", editForeignAmount
  // = Firefly "foreign_amount" при разновалютном переводе, иначе null) —
  // используем их напрямую, не перечитываем поля формы второй раз.
  let value = editField === 'amount'
    ? editSourceAmount
    : document.getElementById('edit-value-field').value;
  const pinErr = document.getElementById('edit-pin-err');
  const okMsg  = document.getElementById('edit-ok');
  pinErr.textContent = '';
  okMsg.textContent = '';
  // Тот же `pin_required`, что решал видимость поля выше — не спрашивали,
  // значит и отправлять как обязательное не нужно.
  let pin = '';
  if (editTx.pin_required) {
    pin = document.getElementById('edit-pin').value.trim();
    if (!pin) { pinErr.textContent = 'Введите PIN'; return; }
  }
  try {
    const r = await fetch('/api/transaction/' + encodeURIComponent(editTx.id), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        field: editField, value, confirm_pin: pin,
        foreign_amount: editField === 'amount' ? editForeignAmount : null,
      })
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (r.status === 401) {
      pinErr.textContent = 'Неверный PIN';
      document.getElementById('edit-pin').value = '';
      return;
    }
    if (r.status === 429) { pinErr.textContent = 'Слишком много попыток. Подождите.'; return; }
    if (!r.ok) {
      // 2026-08-24: пара сообщений понятнее общего "Не удалось сохранить" —
      // на случай отклонённой смены счёта у перевода (см. update_transfer())
      // или разошедшихся сумм при разновалютной правке.
      const msgs = {
        currency_change_unsupported: 'Так менять счёт нельзя — меняется валютная пара перевода. Удалите и создайте перевод заново',
        missing_foreign_amount: 'Укажите обе суммы',
        unknown_account: 'Счёт не найден',
      };
      pinErr.textContent = msgs[body.error] || 'Не удалось сохранить';
      return;
    }
    okMsg.textContent = 'Сохранено';
    setTimeout(() => {
      closeEditModal();
      document.querySelectorAll('.tx-notes').forEach(el => el.remove());
      loadTx(true);
      loadAccounts();
      // категория могла смениться — счётчик мог измениться. Если правка пришла
      // с тапа по проблеме во «Внимании» — loadAttention() сам обновит и
      // список (уберёт решённую строку), и бейдж одним запросом; иначе хватает
      // одного бейджа, полный список сейчас не на экране.
      if (currentTab === 'attention') loadAttention(); else refreshAttentionBadge();
      cachedExpense = []; cachedIncome = [];
      if (currentTab === 'spending') loadSpending();
    }, 700);
  } catch (e) {
    pinErr.textContent = 'Ошибка сети';
  }
}

// ── Удалить существующую операцию ('кнопка Удалить') ─────────────────────────
let deleteTx = null;

function openDeleteModal(tx) {
  deleteTx = tx;
  document.getElementById('delete-tx-summary').textContent =
    tx.date + ' · ' + tx.amount.toFixed(2) + ' ' + tx.currency + ' · ' + (tx.category || 'Без категории');
  document.getElementById('delete-pin').value = '';
  document.getElementById('delete-pin-err').textContent = '';
  document.getElementById('delete-ok').textContent = '';
  document.getElementById('delete-modal').classList.remove('hidden');
  document.getElementById('delete-pin').focus();
}

function closeDeleteModal() {
  document.getElementById('delete-modal').classList.add('hidden');
  deleteTx = null;
}

async function submitDeleteTransaction() {
  const pin    = document.getElementById('delete-pin').value.trim();
  const pinErr = document.getElementById('delete-pin-err');
  const okMsg  = document.getElementById('delete-ok');
  pinErr.textContent = '';
  okMsg.textContent = '';
  if (!pin) { pinErr.textContent = 'Введите PIN'; return; }
  try {
    const r = await fetch('/api/transaction/' + encodeURIComponent(deleteTx.id), {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm_pin: pin })
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (r.status === 401) {
      pinErr.textContent = 'Неверный PIN';
      document.getElementById('delete-pin').value = '';
      return;
    }
    if (r.status === 429) { pinErr.textContent = 'Слишком много попыток. Подождите.'; return; }
    if (!r.ok) { pinErr.textContent = 'Не удалось удалить'; return; }
    okMsg.textContent = 'Удалено';
    setTimeout(() => {
      closeDeleteModal();
      document.querySelectorAll('.tx-notes').forEach(el => el.remove());
      loadTx(true);
      loadAccounts();
      refreshAttentionBadge(); // удалённый расход мог быть без категории
      cachedExpense = []; cachedIncome = [];
      if (currentTab === 'spending') loadSpending();
    }, 700);
  } catch (e) {
    pinErr.textContent = 'Ошибка сети';
  }
}

// ── K-3, 2026-08-23: сверка с выпиской Revolut ───────────────────────────────
// Кнопка сверху на «Внимании» → выбор счёта (задаёт валюту) → выбор файла с
// телефона (base64 в JSON-теле, тот же принцип, что у всех POST в этом
// проекте — не multipart) → просмотр с чекбоксами (K-1.75) → подтвердить
// отмеченное или отклонить всё. Тап по уже висящему пункту «Внимания»
// (revolut_pending_review) открывает тот же экран просмотра напрямую, из
// объекта, который уже прислал /api/attention — второй запрос не нужен.
let revolutSelectedAccount = null;

// Три шага живут в одном modal-overlay (revolut-modal) — переключаем видимость
// самого шага И соответствующего ему набора кнопок вместе, одной функцией,
// чтобы никогда не рассинхронизировать их по отдельности.
function showRevolutStep(step) {
  document.getElementById('revolut-step-account').style.display = step === 'account' ? '' : 'none';
  document.getElementById('revolut-step-upload').style.display  = step === 'upload'  ? '' : 'none';
  document.getElementById('revolut-step-review').style.display  = step === 'review'  ? '' : 'none';
  document.getElementById('revolut-actions-account').style.display = step === 'account' ? '' : 'none';
  document.getElementById('revolut-actions-upload').style.display  = step === 'upload'  ? '' : 'none';
  document.getElementById('revolut-actions-review').style.display  = step === 'review'  ? '' : 'none';
}

function openRevolutModal() {
  revolutSelectedAccount = null;
  document.getElementById('revolut-err').textContent = '';
  document.getElementById('revolut-ok').textContent = '';
  showRevolutStep('account');
  document.getElementById('revolut-modal').classList.remove('hidden');
  loadRevolutAccounts();
}

function closeRevolutModal() {
  document.getElementById('revolut-modal').classList.add('hidden');
}

async function loadRevolutAccounts() {
  const list = document.getElementById('revolut-account-list');
  list.innerHTML = '<div class="loading">Загрузка...</div>';
  try {
    const r = await fetch('/api/revolut-accounts');
    if (r.status === 401) { lock(); return; }
    const accounts = await r.json();
    list.innerHTML = '';
    if (!accounts.length) {
      list.innerHTML = '<div class="field-label">Нет счетов Revolut — заведите счёт с именем «Revolut — Макс — <код валюты>», например «Revolut — Макс — EUR»</div>';
      return;
    }
    for (const name of accounts) {
      const btn = document.createElement('button');
      btn.className = 'field-btn';
      btn.textContent = name;
      btn.onclick = () => selectRevolutAccount(name);
      list.appendChild(btn);
    }
  } catch (e) {
    list.innerHTML = '<div class="field-label">Ошибка сети</div>';
  }
}

function selectRevolutAccount(name) {
  revolutSelectedAccount = name;
  document.getElementById('revolut-upload-account').textContent = 'Счёт: ' + name;
  document.getElementById('revolut-file-input').value = '';
  showRevolutStep('upload');
}

// FileReader.readAsDataURL даёт "data:<mime>;base64,<данные>" — тело запроса
// это JSON (не multipart, тот же принцип, что у всех POST в проекте), поэтому
// нужна только часть после запятой.
function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = reader.result;
      const idx = result.indexOf(',');
      resolve(idx >= 0 ? result.slice(idx + 1) : result);
    };
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

function revolutErrorText(err) {
  switch (err) {
    case 'missing_params':  return 'Выберите счёт и файл';
    case 'bad_file':        return 'Не удалось прочитать файл';
    case 'file_too_large':  return 'Файл слишком большой';
    case 'parse_error':     return 'Не удалось разобрать файл — проверьте формат';
    case 'unrecognized_file': return 'Это не похоже на выписку Revolut — проверьте, тот ли файл выбрали';
    case 'too_many_rows':   return 'Слишком много строк в файле';
    case 'unknown_account': return 'Счёт не найден — попробуйте снова';
    default:                return 'Не удалось загрузить';
  }
}

async function submitRevolutAnalyze() {
  const errEl = document.getElementById('revolut-err');
  const okMsg = document.getElementById('revolut-ok');
  errEl.textContent = ''; okMsg.textContent = '';
  const file = document.getElementById('revolut-file-input').files[0];
  if (!file) { errEl.textContent = 'Выберите файл'; return; }
  let fileB64;
  try {
    fileB64 = await readFileAsBase64(file);
  } catch (e) {
    errEl.textContent = 'Не удалось прочитать файл';
    return;
  }
  try {
    const r = await fetch('/api/revolut/analyze', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ account_name: revolutSelectedAccount, file_b64: fileB64 })
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (r.status === 409 && body.error === 'review_pending') {
      errEl.textContent = 'Уже есть непросмотренная сверка — сначала решите по ней';
      return;
    }
    if (!r.ok) { errEl.textContent = revolutErrorText(body.error); return; }
    renderRevolutReview(body.review);
  } catch (e) {
    errEl.textContent = 'Ошибка сети';
  }
}

// Открыто из уже загруженного пункта «Внимания» (revolut_pending_review) —
// объект просмотра уже есть в it.review, запрос за деталями не нужен.
function openRevolutReviewFromAttention(review) {
  document.getElementById('revolut-err').textContent = '';
  document.getElementById('revolut-ok').textContent = '';
  document.getElementById('revolut-modal').classList.remove('hidden');
  renderRevolutReview(review);
}

// missing — по умолчанию отмечена (уверенный кандидат, во всей выписке для
// неё вообще нет похожей записи); ambiguous — по умолчанию НЕ отмечена (есть
// похожая запись, возможно это она и есть) — оба default_checked приходят
// уже посчитанными с сервера (start_revolut_review), тут только отрисовка.
function renderRevolutReview(review) {
  showRevolutStep('review');
  const parts = [];
  parts.push('Совпало молча: ' + review.matched_count);
  const sk = review.skipped || {};
  const skippedTotal = (sk.income || 0) + (sk.transfer_exchange || 0) + (sk.no_amount || 0) + (sk.other || 0);
  if (skippedTotal) parts.push('Не расход (пропущено): ' + skippedTotal);
  for (const [cur, n] of Object.entries(review.other_account || {})) {
    parts.push(n + ' × ' + cur + ' — есть счёт для этой валюты, но сейчас выбран не он');
  }
  for (const [cur, n] of Object.entries(review.currency_mismatch || {})) {
    parts.push(n + ' × ' + cur + ' — счёта для этой валюты пока нет');
  }
  document.getElementById('revolut-review-summary').textContent = parts.join(' · ');

  const rowsEl = document.getElementById('revolut-review-rows');
  rowsEl.innerHTML = '';
  if (!review.rows.length) {
    rowsEl.innerHTML = '<div class="attn-empty"><span class="attn-empty-icon">✓</span>Нечего добавлять — все расходы уже учтены</div>';
    return;
  }
  for (const row of review.rows) rowsEl.appendChild(renderRevolutRow(row));
}

function renderRevolutRow(row) {
  const div = document.createElement('div');
  div.className = 'revolut-review-row';

  const checkbox = document.createElement('input');
  checkbox.type = 'checkbox';
  checkbox.className = 'revolut-row-check';
  checkbox.checked = !!row.default_checked;
  checkbox.dataset.rowId = String(row.row_id);

  const body = document.createElement('div');
  body.className = 'revolut-review-body';
  const top = document.createElement('div');
  top.className = 'tx-row-top';
  const place = document.createElement('span');
  place.className = 'tx-row-place';
  place.textContent = row.description || '(без описания)';
  const amt = document.createElement('span');
  amt.className = 'tx-row-amt masked';
  amt.textContent = MASK;
  top.appendChild(place);
  top.appendChild(amt);

  const meta = document.createElement('div');
  meta.className = 'tx-row-meta';
  let metaText = row.date;
  if (row.reason === 'ambiguous') {
    metaText += ' · похоже на уже внесённую запись';
    if (row.candidates && row.candidates.length) {
      metaText += ' (' + row.candidates.map(c => c.date).join(', ') + ')';
    }
  } else {
    metaText += ' · не найдено похожей записи';
  }
  meta.textContent = metaText;

  body.appendChild(top);
  body.appendChild(meta);
  div.appendChild(checkbox);
  div.appendChild(body);

  // Маскирование сумм (O) — держится и здесь: зажатие открывает сумму,
  // отпускание прячет обратно, чекбокс — отдельный элемент вне этой
  // области, тап по нему жест удержания не путает.
  bindHold(body, amt, row.amount.toFixed(2) + ' ' + row.currency);
  return div;
}

function collectSelectedRevolutRowIds() {
  return Array.from(document.querySelectorAll('.revolut-row-check'))
    .filter(cb => cb.checked)
    .map(cb => parseInt(cb.dataset.rowId, 10));
}

async function submitRevolutConfirm() {
  const errEl = document.getElementById('revolut-err');
  const okMsg = document.getElementById('revolut-ok');
  errEl.textContent = ''; okMsg.textContent = '';
  const selected = collectSelectedRevolutRowIds();
  try {
    const r = await fetch('/api/revolut/confirm', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ selected_row_ids: selected })
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (!r.ok) { errEl.textContent = 'Не удалось сохранить'; return; }
    let msg = 'Добавлено: ' + body.created;
    if (body.skipped_already_matched && body.skipped_already_matched.length) {
      msg += ' · пропущено (уже внесено вручную): ' + body.skipped_already_matched.length;
    }
    if (body.failed && body.failed.length) {
      msg += ' · не удалось: ' + body.failed.length;
    }
    okMsg.textContent = msg;
    setTimeout(() => {
      closeRevolutModal();
      loadAttention();
      loadAccounts();
      // Новые расходы — те же основания, что и у обычного добавления
      // (submitAddTx): без категории могли попасть в бейдж, а кэши
      // «Расходы»/«Доходы» иначе покажут старые цифры до перезахода.
      refreshAttentionBadge();
      cachedExpense = []; cachedIncome = [];
      if (currentTab === 'spending') loadSpending();
      loadTx(true);
    }, 900);
  } catch (e) {
    errEl.textContent = 'Ошибка сети';
  }
}

async function submitRevolutDismiss() {
  const errEl = document.getElementById('revolut-err');
  const okMsg = document.getElementById('revolut-ok');
  errEl.textContent = ''; okMsg.textContent = '';
  try {
    const r = await fetch('/api/revolut/dismiss', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}'
    });
    if (r.status === 401) { lock(); return; }
    okMsg.textContent = 'Отклонено';
    setTimeout(() => { closeRevolutModal(); loadAttention(); }, 500);
  } catch (e) {
    errEl.textContent = 'Ошибка сети';
  }
}

function openRevolutUndoModal(detail) {
  document.getElementById('revolut-undo-summary').textContent = detail;
  document.getElementById('revolut-undo-pin').value = '';
  document.getElementById('revolut-undo-err').textContent = '';
  document.getElementById('revolut-undo-ok').textContent = '';
  document.getElementById('revolut-undo-modal').classList.remove('hidden');
  document.getElementById('revolut-undo-pin').focus();
}

function closeRevolutUndoModal() {
  document.getElementById('revolut-undo-modal').classList.add('hidden');
}

async function submitRevolutUndo() {
  const pin    = document.getElementById('revolut-undo-pin').value.trim();
  const pinErr = document.getElementById('revolut-undo-err');
  const okMsg  = document.getElementById('revolut-undo-ok');
  pinErr.textContent = ''; okMsg.textContent = '';
  if (!pin) { pinErr.textContent = 'Введите PIN'; return; }
  try {
    const r = await fetch('/api/revolut/undo', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm_pin: pin })
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 401 && body.error === 'unauthorized') { lock(); return; }
    if (r.status === 401) {
      pinErr.textContent = 'Неверный PIN';
      document.getElementById('revolut-undo-pin').value = '';
      return;
    }
    if (r.status === 429) { pinErr.textContent = 'Слишком много попыток. Подождите.'; return; }
    if (r.status === 404 && body.error === 'no_batch') { pinErr.textContent = 'Уже отменено'; return; }
    if (body && body.ok === false && body.error === 'partial') {
      pinErr.textContent = 'Не всё удалилось (осталось ' + body.remaining + ') — попробуйте ещё раз';
      return;
    }
    if (!r.ok) { pinErr.textContent = 'Не удалось отменить'; return; }
    okMsg.textContent = 'Отменено';
    setTimeout(() => {
      closeRevolutUndoModal();
      loadAttention();
      loadAccounts();
      cachedExpense = []; cachedIncome = [];
      if (currentTab === 'spending') loadSpending();
      loadTx(true);
    }, 700);
  } catch (e) {
    pinErr.textContent = 'Ошибка сети';
  }
}

// ── Внимание (пункт E, v1) ───────────────────────────────────────────────────
// Бейдж должен обновляться при загрузке страницы и после любой записи
// (viewer-attention-plan.md) — сюда же добавлен в общий 60-секундный опрос,
// которым уже живёт loadAccounts(): бесплатно даёт свежесть и при изменениях
// из чужой сессии (например, Аня), не только своей.
function renderAttentionBadge(count) {
  const badge = document.getElementById('attention-badge');
  if (count > 0) {
    badge.textContent = count > 99 ? '99+' : String(count);
    badge.style.display = 'flex';
  } else {
    badge.style.display = 'none';
  }
}

async function refreshAttentionBadge() {
  try {
    const r = await fetch('/api/attention');
    if (!r.ok) return;
    const data = await r.json();
    renderAttentionBadge(data.count || 0);
  } catch (e) { /* бейдж не критичен, тихо пропускаем */ }
}

function attnIconSvg() {
  return '<svg class="attn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/>' +
    '<path d="M12 9v4"/><path d="M12 17h.01"/></svg>';
}

// «info» (пока только «копилка сверх цели») — не проблема, скорее приятный
// факт, поэтому не красный треугольник-предупреждение, а нейтральная зелёная
// стрелка вверх — тот же смысл, что уже есть у пометки в самих «Копилках».
function attnInfoIconSvg() {
  return '<svg class="attn-icon attn-icon-info" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M22 7 13.5 15.5 8.5 10.5 2 17"/><path d="M16 7h6v6"/></svg>';
}

// «Расход без категории» — тап открывает тот же экран «Изменить», что и в
// «Операциях» (кнопка ✏️), сразу на шаге выбора категории — тот же PIN-барьер,
// тот же submitEditTransaction(), ничего не задваивается.
//
// «Счёт без сверки» (2026-08-23, прямая просьба Макса: «при нажатии на них
// должны давать чёткую рекомендацию что сделать») — само решение по-прежнему
// не отсюда: сверка живёт в самом Firefly (см. viewer-decisions.md, «ДЕЛА
// МАКСА»), эта вкладка её не выполняет и не может — вне Firefly API. Тап
// теперь открывает короткую подсказку (openReconcileHelp) с именем ИМЕННО
// этого счёта и понятным следующим шагом, вместо того чтобы строка молчала.
//
// K-2/K-3, 2026-08-23 — первое реальное использование поля `action` (до сих
// пор всегда null): 'revolut_review' — тап сразу открывает экран просмотра
// (K-1.75) с уже присланным объектом `it.review`, второй запрос не нужен;
// 'revolut_undo' — тап открывает PIN-модалку отката последнего батча (K-1.5).
function renderAttentionRow(it) {
  const row = document.createElement('div');
  const actionable = (it.kind === 'uncategorized_expense' && it.tx) ||
                      (it.kind === 'missing_reconciliation' && it.account) ||
                      it.action === 'revolut_review' || it.action === 'revolut_undo';
  const info = it.severity === 'info';
  row.className = 'attn-row' + (actionable ? ' attn-row-tap' : '') + (info ? ' attn-row-info' : '');
  row.innerHTML =
    (info ? attnInfoIconSvg() : attnIconSvg()) +
    '<div class="attn-body">' +
      '<div class="attn-title"></div>' +
      '<div class="attn-detail"></div>' +
    '</div>' +
    (actionable ? '<span class="attn-arrow">›</span>' : '');
  row.querySelector('.attn-title').textContent  = it.title;
  row.querySelector('.attn-detail').textContent = it.detail;
  if (it.kind === 'uncategorized_expense' && it.tx) {
    bindTap(row, () => resolveUncategorized(it.tx));
  } else if (it.kind === 'missing_reconciliation' && it.account) {
    bindTap(row, () => openReconcileHelp(it.account));
  } else if (it.action === 'revolut_review') {
    bindTap(row, () => openRevolutReviewFromAttention(it.review));
  } else if (it.action === 'revolut_undo') {
    bindTap(row, () => openRevolutUndoModal(it.detail));
  }
  return row;
}

// Подсказка для «Счёт без сверки» — 2026-08-23, прямая просьба Макса.
// Чисто информационная модалка (одна кнопка «Понятно», ничего не отправляет
// на сервер) — сама сверка недоступна через API Firefly (см. viewer-
// decisions.md), поэтому единственное честное действие вьюера — сказать
// прямым текстом, что и где сделать, а не притворяться кнопкой действия.
function openReconcileHelp(accountName) {
  document.getElementById('reconcile-help-account').textContent = '«' + accountName + '»';
  document.getElementById('reconcile-help-modal').classList.remove('hidden');
}

function closeReconcileHelp() {
  document.getElementById('reconcile-help-modal').classList.add('hidden');
}

function resolveUncategorized(tx) {
  openEditModal(tx);
  selectEditField('category');
}

// 2026-08-26, жалоба Макса: «страница не должна просто исчезать и появляться
// на долю секунды; лучше плавно и только то, что поменялось, а если ничего не
// менялось — обновление не нужно».
//
// «Внимание» перезагружается при КАЖДОМ заходе на вкладку (осознанно: см.
// switchTab — устаревшая, уже решённая строка здесь хуже лишнего запроса).
// Но перезагрузка была видимой: список сразу затирался на «Загрузка...», и
// даже когда список приходил ровно тот же, экран успевал моргнуть пустотой.
//
// Теперь: содержимое собирается в открепленном узле и подменяется целиком
// ОДНОЙ операцией и ТОЛЬКО если разметка отличается от текущей. Ничего не
// изменилось — DOM не трогается вовсе, моргать нечему. Подменяются живые
// узлы, а не innerHTML-строка, поэтому обработчики, навешанные внутри
// renderAttentionRow, переезжают вместе с ними.
//
// «Загрузка...» остаётся только для ПЕРВОГО захода, когда показывать всё
// равно нечего: там это честное сообщение, а не мигание.
async function loadAttention() {
  const listEl = document.getElementById('attention-list');
  const firstLoad = !listEl.dataset.loaded;
  if (firstLoad) listEl.innerHTML = '<div class="loading">Загрузка...</div>';
  try {
    const r = await fetch('/api/attention');
    if (r.status === 401) { lock(); return; }
    if (!r.ok) throw new Error(r.status);
    const data = await r.json();
    renderAttentionBadge(data.count || 0);

    const next = document.createElement('div');
    if (!data.items || !data.items.length) {
      next.innerHTML = '<div class="attn-empty"><span class="attn-empty-icon">✓</span>Всё в порядке</div>';
    } else {
      for (const it of data.items) next.appendChild(renderAttentionRow(it));
    }
    if (next.innerHTML !== listEl.innerHTML) {
      listEl.replaceChildren(...next.childNodes);
    }
    listEl.dataset.loaded = '1';

    // Время обновления пишем всегда, даже когда список не изменился: запрос
    // ведь состоялся, и «Обновлено» отвечает на вопрос «насколько свежие
    // данные», а не «когда в последний раз что-то поменялось».
    document.getElementById('attention-updated').textContent =
      'Обновлено: ' + new Date().toLocaleTimeString(LOCALE);
  } catch (e) {
    listEl.innerHTML = '<div class="error">Ошибка загрузки (' + e + ')</div>';
    delete listEl.dataset.loaded;
  }
}

// ── Инициализация ─────────────────────────────────────────────────────────────
// Стартовая запись в истории — чтобы первый «назад» имел куда вернуться,
// а не сразу закрывал вкладку/приложение.
history.replaceState({tab: 'accounts'}, '', location.href);
window.addEventListener('popstate', (e) => {
  const tab = (e.state && e.state.tab) || 'accounts';
  switchTab(tab, {fromPopState: true});
});
// 2026-08-23, по прямой просьбе Макса: имя пользователя рядом с ⚙ в шапке
// вместо надписи "Профиль" внутри модалки настроек — читается один раз тут
// же, при загрузке, из того же data-user, что раньше читал openSettings().
document.getElementById('header-user').textContent = document.documentElement.dataset.user || '';
loadAccounts();
refreshAttentionBadge();
setInterval(() => { loadAccounts(); refreshAttentionBadge(); }, 60000);
