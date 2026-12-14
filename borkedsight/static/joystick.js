// The pop-up joystick, shared by the control page (/) and the sky page (/sky).
//
// Each page has the joystick's markup (#joy with #pad, #knob, #lblU/D/L/R, #jogstate, #top,
// #flipns, #flipew, #joyclose; and the round #joybtn), loads this before its own script,
// calls fillRates() with the status's slew_rates, and has a stopMount() that calls jogEnd()
// before it aborts. Top speed and the N/S, E/W flips are kept per phone, the same on both
// pages.
const J = id => document.getElementById(id);
const store = {
  get(k, d) { try { const v = localStorage.getItem('bs.' + k); return v === null ? d : v; } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem('bs.' + k, v); } catch (e) {} },
};
function toggleJoy(open) {
  open = open === undefined ? J('joy').hidden : open;
  if (!open) jogEnd();            // closing the panel mid-drag stops the mount
  const wasInside = J('joy').contains(document.activeElement);
  J('joy').hidden = !open;
  document.body.classList.toggle('joy-open', open);   // a page may shrink its panels meanwhile
  J('joybtn').setAttribute('aria-expanded', open ? 'true' : 'false');
  // Keyboard focus follows the panel: onto Close when it opens, back to the round button
  // when it closes (the round button is hidden while the panel is open).
  if (open) J('joyclose').focus({ preventScroll: true });
  else if (wasInside || document.activeElement === document.body) J('joybtn').focus({ preventScroll: true });
}

document.addEventListener('keydown', e => { if (e.key === 'Escape' && !J('joy').hidden) toggleJoy(false); });

let rateList = '';
function fillRates(rates) {
  if (rates.join() === rateList) return;
  rateList = rates.join();
  const sel = J('top'), want = store.get('top', '');
  sel.innerHTML = rates.map(r => `<option>${r}</option>`).join('');
  sel.value = rates.includes(want) ? want : rates[rates.length - 1] || '';
}
J('top').onchange = () => store.set('top', J('top').value);
for (const id of ['flipns', 'flipew']) {
  J(id).checked = store.get(id, '0') === '1';
  J(id).onchange = () => { store.set(id, J(id).checked ? '1' : '0'); labelPad(); };
}
function labelPad() {
  const ns = J('flipns').checked, ew = J('flipew').checked;
  J('lblU').textContent = ns ? 'S' : 'N'; J('lblD').textContent = ns ? 'N' : 'S';
  J('lblL').textContent = ew ? 'W' : 'E'; J('lblR').textContent = ew ? 'E' : 'W';
}
labelPad();

// One request in flight at a time, always carrying the latest stick position, so a
// late "move" can never arrive after the "stop".
let jog = null, jogWant = null, jogBusy = false;
async function jogPump() {
  jogBusy = true;
  while (jogWant) {
    const body = jogWant; jogWant = null;
    try {
      const j = await (await fetch('/api/joystick', { method: 'POST', body: JSON.stringify(body) })).json();
      J('jogstate').innerHTML = !j.ok ? `<span class="err">${j.error}</span>`
        : j.moving ? `${j.moving.toUpperCase()} at ${j.rate || '?'}` : '';
    } catch (e) { J('jogstate').innerHTML = '<span class="err">no connection – mount stops by itself</span>'; }
  }
  jogBusy = false;
}
function jogPush(x, y) {
  jogWant = { x, y, top: J('top').value };
  if (!jogBusy) jogPump();
}
function jogSky() {   // screen (right, down) -> sky (east, north); default is chart-like: N up, E left
  return [jog.x * (J('flipew').checked ? 1 : -1), -jog.y * (J('flipns').checked ? -1 : 1)];
}
const pad = J('pad'), knob = J('knob');
const reach = () => pad.clientWidth * 0.4;   // thumb travel for full speed
pad.addEventListener('pointerdown', e => {
  e.preventDefault();
  if (jog) return;
  pad.setPointerCapture(e.pointerId);
  pad.classList.add('active');
  jog = { id: e.pointerId, ox: e.clientX, oy: e.clientY, x: 0, y: 0, last: 0, timer: null, pending: null };
  jog.timer = setInterval(() => jog && jogPush(...jogSky()), 250);   // heartbeat while held
});
pad.addEventListener('pointermove', e => {
  if (!jog || e.pointerId !== jog.id) return;
  const R = reach();
  let dx = (e.clientX - jog.ox) / R, dy = (e.clientY - jog.oy) / R;
  const m = Math.hypot(dx, dy);
  if (m > 1) { dx /= m; dy /= m; }
  jog.x = dx; jog.y = dy;
  knob.style.transform = `translate(${dx * R}px, ${dy * R}px)`;
  const wait = 100 - (performance.now() - jog.last);   // at most ~10 updates/s
  if (!jog.pending) jog.pending = setTimeout(() => {
    if (!jog) return;
    jog.pending = null; jog.last = performance.now(); jogPush(...jogSky());
  }, Math.max(0, wait));
});
function jogEnd(e) {
  if (!jog || (e && e.pointerId !== undefined && e.pointerId !== jog.id)) return;
  clearInterval(jog.timer); clearTimeout(jog.pending);
  jog = null;
  pad.classList.remove('active');
  knob.style.transform = '';
  jogPush(0, 0);
}
for (const t of ['pointerup', 'pointercancel', 'lostpointercapture']) pad.addEventListener(t, jogEnd);
pad.addEventListener('contextmenu', e => e.preventDefault());
document.addEventListener('visibilitychange', () => { if (document.hidden) jogEnd(); });
window.addEventListener('blur', () => jogEnd());
