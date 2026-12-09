export function init(request) {
  const el = id => document.getElementById(id);
  const labels = {codex: 'Codex', claude: 'Claude'};
  const drafts = new Map();
  const timeFmt = new Intl.DateTimeFormat('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
  let catalog = {sessions: [], ready: [], errors: {}};
  let agent = 'codex', current = null, generation = 0;
  let after = null, before = 0, identity = '', reading = false;
  let command = null, submitting = false;
  const key = row => row ? row.agent + '/' + row.id : '';
  const title = row => row.title || row.cwd?.split('/').filter(Boolean).pop() || row.id;
  const time = ts => ts && Number.isFinite(Date.parse(ts)) ? timeFmt.format(new Date(ts)) : '';
  const status = msg => { el('status').textContent = msg; };

  function button(label, selected, action) {
    const b = document.createElement('button');
    b.textContent = label; b.classList.toggle('on', selected);
    b.setAttribute('aria-pressed', String(selected)); b.onclick = action;
    return b;
  }

  function sidebar() {
    el('agents').replaceChildren(...Object.entries(labels).map(([id, name]) => {
      const n = catalog.sessions.filter(r => r.agent === id).length;
      return button(name + ' ' + (catalog.ready.includes(id) ? n : '…'), id === agent, () => {
        if (agent === id) return;
        agent = id; select(catalog.sessions.find(r => r.agent === id) || null);
      });
    }));
    const query = el('search').value.trim().toLowerCase();
    const rows = catalog.sessions.filter(r => r.agent === agent &&
      [title(r), r.cwd, r.id].join(' ').toLowerCase().includes(query));
    el('threads').replaceChildren(...rows.map(row => {
      const b = button('', key(row) === key(current), () => {
        if (key(current) !== key(row)) select(row);
        document.body.classList.remove('menu');
      });
      b.classList.add('thread'); b.title = row.cwd || row.id;
      const name = document.createElement('span'), detail = document.createElement('small');
      name.textContent = title(row);
      detail.textContent = (row.online ? '在线 / 近期活跃' : '最近活动') + ' · ' + time(row.updated);
      b.append(name, detail); return b;
    }));
    el('index-status').textContent = catalog.errors[agent] || (!catalog.ready.includes(agent) ?
      '正在索引本机会话…' : rows.length ? '' : '没有匹配的会话');
  }

  function header() {
    el('title').textContent = current ? title(current) : '选择会话';
    el('topic').textContent = current?.cwd || '';
    el('badge').textContent = current ? labels[current.agent] : '';
    el('input').disabled = !current;
    el('send').disabled = !current || submitting || command?.state === 'running' || !el('input').value.trim();
  }

  function select(row) {
    if (current) drafts.set(key(current), el('input').value);
    generation++; current = row; reading = false; after = null; before = 0; identity = '';
    submitting = false; command = null;
    el('input').value = drafts.get(key(row)) || '';
    el('history').replaceChildren(); el('older').hidden = true;
    status(row ? '读取对话…' : ''); header(); sidebar();
    if (row) read(false);
  }

  function renderEvent(e) {
    const article = document.createElement('article');
    article.className = e.role;
    const author = document.createElement('b');
    author.textContent = ({user:'你', assistant:labels[agent], tool:'工具', system:'状态'}[e.role] || e.role)
      + ' · ' + time(e.ts);
    article.append(author);
    const p = document.createElement('p'); p.textContent = e.body;
    if (e.role === 'tool') {
      const details = document.createElement('details'), brief = document.createElement('summary');
      brief.textContent = e.body.split('\n',1)[0].slice(0,90);
      details.append(brief,p); article.append(details);
    } else article.append(p);
    return article;
  }

  async function read(older) {
    if (!current || reading || (older && !before)) return;
    reading = true;
    const previousCommand = command, version = generation, box = el('messages'), initial = after === null;
    try {
      const params = new URLSearchParams({agent:current.agent,session:current.id,identity});
      if (older) params.set('before',before);
      else if (!initial) params.set('after',after);
      const r = await request('./api/events?' + params);
      if (!r.ok) throw Error();
      const page = await r.json();
      if (version !== generation) return;
      const follow = box.scrollHeight - box.scrollTop - box.clientHeight < 64;
      const prevHeight = box.scrollHeight;
      if (page.reset) el('history').replaceChildren();
      const nodes = page.events.map(renderEvent);
      if (older && !page.reset) {
        el('history').prepend(...nodes); box.scrollTop += box.scrollHeight - prevHeight;
      } else {
        el('history').append(...nodes); after = page.after;
        if (initial || page.reset || follow) box.scrollTop = box.scrollHeight;
      }
      identity = page.identity;
      if (initial || older || page.reset) before = page.before;
      el('older').hidden = before === 0;
      if (!submitting && previousCommand === command) {
        command = page.command;
        status(command?.message || (el('history').childElementCount ? '' : '这段记录暂无消息'));
        header();
      }
    } catch {
      if (version === generation) status('读取对话失败，正在重试…');
    } finally {
      if (version === generation) reading = false;
    }
  }

  async function refresh() {
    try {
      if (document.hidden) return;
      const r = await request('./api/sessions');
      if (!r.ok) throw Error();
      catalog = await r.json();
      const previousKey = key(current);
      const row = catalog.sessions.find(r => key(r) === previousKey) || catalog.sessions.find(r => r.agent === agent);
      if (key(row) !== previousKey) select(row || null);
      else { current = row || null; header(); sidebar(); }
    } catch { el('index-status').textContent = '列表刷新失败，正在重试…'; }
    finally {setTimeout(refresh,5000);}
  }
  el('older').onclick = () => read(true);
  el('search').oninput = sidebar;
  el('input').oninput = header;
  el('open').onclick = () => document.body.classList.add('menu');
  el('close').onclick = () => document.body.classList.remove('menu');
  document.querySelector('form').onsubmit = async e => {
    e.preventDefault();
    const text = el('input').value.trim();
    if (!current || !text || el('send').disabled) return;
    const target = key(current), version = generation;
    const payload = {agent:current.agent, session:current.id, text, requestId:crypto.randomUUID()};
    submitting = true; header(); status('正在提交…');
    try {
      const r = await request('./api/commands',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
      if (!r.ok) throw Error(r.status === 409 ? '该会话正在处理上一条指令' : '提交失败');
      const result = await r.json();
      if (version !== generation) { if (drafts.get(target)?.trim() === text) drafts.delete(target); return; }
      command = result; status(result.message);
      if (el('input').value.trim() === text) el('input').value = '';
    } catch (err) {
      if (version === generation) status(err.message + '，请先查看会话记录。');
    } finally {
      if (version === generation) {submitting = false; header();}
    }
  };
  document.addEventListener('visibilitychange', () => {if (!document.hidden) read(false);});
  setInterval(() => {if (!document.hidden) read(false);},1000);
  sidebar(); refresh();
}
