import { init } from './sessions.js';
let token = '';
let timer;
function lockPage() {
  clearTimeout(timer);
  if (token) fetch('./api/logout', {method:'POST',headers:{'X-Bridge-Session':token},keepalive:true}).catch(() => {});
  token = '';
  location.replace('./');
}
async function request(url, options = {}) {
  const res = await fetch(url, {...options, headers:{...options.headers, 'X-Bridge-Session':token}, cache:'no-store'});
  if (res.status === 401) lockPage();
  return res;
}
window.addEventListener('pageshow', e => { if (e.persisted) lockPage(); });
document.querySelector('#login').onsubmit = async e => {
  e.preventDefault();
  const input = document.querySelector('#password'), feedback = document.querySelector('#feedback');
  const button = e.target.querySelector('button');
  button.disabled = true;
  try {
    const res = await fetch('./api/login', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:input.value})});
    input.value = '';
    if (!res.ok) {
      feedback.textContent = res.status === 429 ? '尝试过多，请稍后再试。' : '解锁失败，请核对密码。'; return;
    }
    const data = await res.json();
    token = data.token;
    const view = await request('./view');
    if (!view.ok) throw Error();
    document.body.innerHTML = await view.text();
    document.body.classList.remove('locked');
    document.querySelector('#lock').onclick = lockPage;
    timer = setTimeout(lockPage,data.expiresIn*1000);
    init(request);
  } catch {feedback.textContent = '连接失败，请刷新后重试。';}
  finally {button.disabled = false;}
};
