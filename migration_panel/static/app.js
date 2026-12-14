(() => {
const q = new URLSearchParams(location.search);
if (q.get('token')) { sessionStorage.tok = q.get('token'); history.replaceState(null, '', '/'); }
const TOK = sessionStorage.tok || '';
if (!TOK) document.getElementById('logout').hidden = false;
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let filter = 'all', busy = false;

const log = (m, lvl='info', ts) => { const c=$('console'); c.textContent += `[${(ts ? new Date(ts*1000) : new Date()).toLocaleTimeString()}] ${m}\n`; c.scrollTop=c.scrollHeight; };

async function api(path, body) {
  const r = await fetch('/api/' + path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: {'X-Token': TOK, 'Content-Type': 'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { log('Ошибка: ' + (d.detail || r.status)); throw new Error(d.detail); }
  return d;
}
const act = (id, fn) => $(id).addEventListener('click', async () => { try { await fn(); } catch (e) {} });

const CARDS = [['total','Всего участников'],['profiles','Получено профилей'],['in_target','Уже в целевой'],
  ['added','Успешно добавлены'],['unavailable','Недоступные'],['errors','Ошибки API']];

function render(s) {
  const c = s.connection, st = s.stats;
  const pill = (el, text, cls) => { el.textContent = text; el.className = 'pill ' + cls; };
  pill($('pill-tg'), c.authorized ? 'Telegram: подключён' : c.connected ? 'Telegram: нужна авторизация' : 'Telegram: отключён',
       c.authorized ? 'ok' : c.connected ? 'warn' : 'bad');
  for (const [role, el] of [['source','pill-src'],['target','pill-tgt']]) {
    const g = s.groups[role];
    pill($(el), (role==='source'?'Source: ':'Target: ') + (g ? (g.ok ? 'OK' : 'ошибка') : '—'), g ? (g.ok ? 'ok' : 'bad') : '');
  }
  $('cards').innerHTML = CARDS.map(([k,l]) => `<div class="card"><div class="n">${(st[k]??0).toLocaleString('ru')}</div><div class="l">${l}</div></div>`).join('');
  $('login-box').hidden = !(c.connected && !c.authorized);
  $('account').textContent = c.account ? `Аккаунт: ${c.account.name}${c.account.username ? ' @'+c.account.username : ''}` : '';
  busy = s.state !== 'idle';
  $('btn-analysis').disabled = busy || !c.authorized;
  $('btn-dry').disabled = busy || !c.authorized;
  $('btn-migrate').disabled = busy || !c.authorized;
  if (s.settings && document.activeElement.tagName !== 'INPUT') {
    $('set-limit').value = s.settings.daily_limit; $('set-dmin').value = s.settings.delay_min; $('set-dmax').value = s.settings.delay_max;
  }
  $('today').textContent = s.settings ? `Добавлено сегодня (UTC): ${s.added_today} из ${s.settings.daily_limit}` : '';
  const p = s.progress, pb = $('progress-box');
  pb.hidden = !busy;
  if (busy) {
    $('prog-phase').textContent = p.phase || s.state;
    $('prog-num').textContent = p.total ? `${p.done} / ${p.total}` : p.done;
    $('prog-bar').style.width = p.total ? Math.min(100, p.done / p.total * 100) + '%' : '30%';
  }
  $('groups').innerHTML = ['source','target'].map(r => {
    const g = s.groups[r]; if (!g) return '';
    if (!g.ok) return `<div class="g"><b>${r}</b><span class="e">${esc(g.error || 'не проверена')}</span></div>`;
    return `<div class="g"><b>${esc(g.title)} ${g.username ? '(@'+esc(g.username)+')' : ''}</b>
      Тип: ${esc(g.type)}<br>Участников: ${g.members ?? 'н/д'}<br>Доступ: ${esc(g.access)}<br>
      Админ: ${g.is_admin ? 'да' : 'нет'} · Добавление участников: ${g.can_invite ? 'да' : 'нет'}
      ${g.warning ? `<br><span class="w">${esc(g.warning)}</span>` : ''}</div>`;
  }).join('');
}

async function loadRows() {
  const d = await api('members?status=' + filter + '&limit=300');
  $('rows').innerHTML = d.rows.map(r => `<tr><td>${r.tg_id}</td><td>${r.username ? '@'+esc(r.username) : '—'}</td>
    <td>${esc(r.status)}</td><td>${esc(r.reason || '')}</td><td>${new Date(r.updated_at*1000).toLocaleString('ru')}</td></tr>`).join('');
  $('total').textContent = `Показано ${d.rows.length} из ${d.total}`;
}

function openWS() {
  const ws = new WebSocket(`${location.protocol==='https:'?'wss':'ws'}://${location.host}/ws?token=${encodeURIComponent(TOK)}`);
  let last = 0;
  ws.onmessage = e => {
    const m = JSON.parse(e.data);
    if (m.type === 'state') { render(m); if (Date.now() - last > 2000) { last = Date.now(); loadRows(); } }
    else if (m.type === 'log') log(m.msg, m.level, m.ts);
    else if (m.type === 'logs') { $('console').textContent = ''; m.items.forEach(i => log(i.msg, i.level, i.ts)); }
  };
  ws.onclose = () => setTimeout(openWS, 2000);
}

act('btn-connect', async () => {
  const id = $('api_id').value.trim(), h = $('api_hash').value.trim();
  const r = await api('connect', id && h ? {api_id: +id, api_hash: h} : {});
  $('api_hash').value = '';
  log(r.authorized ? 'Telegram подключён' : 'Введите телефон и код для входа');
});
act('btn-code', async () => { await api('send_code', {phone: $('phone').value}); log('Код отправлен в Telegram'); });
act('btn-signin', async () => {
  const r = await api('sign_in', {code: $('code').value || null, password: $('pwd').value || null});
  if (r.need_password) log('Требуется пароль 2FA'); else { $('code').value = $('pwd').value = ''; log('Вход выполнен'); }
});
act('btn-check', async () => {
  await api('check_groups', {source: $('source').value, target: $('target').value});
});
act('btn-analysis', async () => {
  if (!confirm('Запустить анализ участников? Только чтение, участники не добавляются.')) return;
  await api('analysis/start', {confirm: true});
});
act('btn-dry', async () => { await api('dry_run', {}); });
act('btn-migrate', async () => {
  const lim = +$('set-limit').value, dmin = +$('set-dmin').value, dmax = +$('set-dmax').value;
  if (!confirm(`Запустить ПРЯМОЕ ДОБАВЛЕНИЕ участников в целевую группу?\n\nЛимит: ${lim} в сутки, пауза ${dmin}–${dmax} с.\nПроцесс остановится при FloodWait/PeerFlood или по кнопке Stop.`)) return;
  await api('migration/start', {confirm: true, daily_limit: lim, delay_min: dmin, delay_max: dmax});
});
act('btn-stop', async () => { await api('stop', {}); log('Остановка запрошена'); });
$('tabs').addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  filter = b.dataset.f; [...$('tabs').children].forEach(x => x.classList.toggle('on', x === b)); loadRows();
});
$('csv').addEventListener('click', async e => {
  e.preventDefault();
  const r = await fetch('/api/export.csv?status=' + filter, {headers: {'X-Token': TOK}});
  const a = document.createElement('a'); a.href = URL.createObjectURL(await r.blob()); a.download = 'members.csv'; a.click();
});

api('state').then(s => { render(s); loadRows(); });
openWS();
})();
