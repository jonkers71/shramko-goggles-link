// 181-recv: a fake window.pywebview.api for the Goggles -> PC tab of the real shell.html in headless Edge
// (tests/test_gui_181_recv_tab.py). receive.state() answers a copy of the scripted state S, which the harness changes
// step by step; every receive call is recorded with its argument. Fullscreen, document.hidden and the img src setter are
// stubbed so the harness can see them. The harness writes JSON into <pre id="rx-out">. No goggles, no network.
(function(){
  const calls = [], fsCalls = [], srcSets = [];
  const ok = o => Promise.resolve(Object.assign({ok: true}, o || {}));
  const NUL = {width: null, height: null, fps: null, mbps: null, pictures: null, dropped: null, seconds: null};
  const S = {phase: 'idle', message: 'shell.rx_msg_idle', detail: '', preview_url: '', recording: false, record_file: '',
             folder: 'C:\\Users\\x\\Videos\\Goggles', stats: Object.assign({}, NUL), can_start: true, net: 'ready',
             tile_warning: ''};
  let reply = {ok: true, message: '', detail: ''};
  const rec = (name, arg) => { calls.push(arg === undefined ? name : name + ':' + JSON.stringify(arg));
                               return Promise.resolve(Object.assign({}, reply)); };
  window.pywebview = {api: {
    home: {status: () => ok({state: 'idle', devices: [{}]}), stats: () => ok({stats: {}}), environment: () => ok({text: ''}),
           monitors: () => ok({monitors: []}), about: () => ok({version: '1.8.1'}),
           get_settings: () => ok({settings: {language: 'en'}, language: 'en', languages: [{code: 'en', name: 'English'}]}),
           set_settings: () => ok({}), start: () => ok({}), stop: () => ok({})},
    goggles: {devices: () => ok({devices: [], selected: null}), select: () => ok(), pose: () => Promise.resolve({ok: false})},
    update: {state: () => ok({newer: false})},
    report: {build: () => ok({ticked: [], groups: {}, preview: '', sha256: 'x', summary: []})},
    sim: {links: () => ok({links: {}}), state: () => ok({})},
    community: {feed: () => ok({source: 'snapshot', generated: '', author: {name: 'x', login: 'x', url: '', about: ''},
                                board: [], everyone: [], links: {}, join: []}),
                build_with_us: () => ok({prompt: '', links: {}, recv: {}}), open: url => ok({url: url})},
    receive: {state: () => { calls.push('state'); return Promise.resolve(JSON.parse(JSON.stringify(S))); },
              start: o => rec('start', o), stop: () => rec('stop'), record: on => rec('record', on),
              setup_network: () => rec('setup_network'), choose_folder: () => rec('choose_folder'),
              open_folder: () => rec('open_folder'), dismiss_tile_warning: () => rec('dismiss_tile_warning')},
  }};
  const desc = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
  Object.defineProperty(HTMLImageElement.prototype, 'src', {configurable: true, enumerable: desc.enumerable,
    get(){ return desc.get.call(this); },
    set(v){ if (this.id === 'rx-img') srcSets.push(String(v)); desc.set.call(this, v); }});
  Element.prototype.requestFullscreen = function(){ fsCalls.push(this.id); return Promise.resolve(); };
  let hiddenFlag = false;
  Object.defineProperty(document, 'hidden', {configurable: true, get: () => hiddenFlag});
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const $ = id => document.getElementById(id);
  const shown = el => !!el && el.offsetParent !== null;
  const n = name => calls.filter(c => c === name).length;
  const acts = () => calls.filter(c => c !== 'state');
  const snap = () => ({status: $('rx-status').textContent, ph: $('rx-ph').textContent, phShown: shown($('rx-ph')),
    run: $('rx-run-text').textContent, runDisabled: $('rx-run').disabled, runStop: $('rx-run').classList.contains('stop'),
    runIcon: $('rx-run-ico').getAttribute('href'), fromDisabled: $('rx-from').disabled,
    record: $('rx-record-text').textContent, recordDisabled: $('rx-record').disabled,
    recordPressed: $('rx-record').getAttribute('aria-pressed'), setup: shown($('rx-setup')), help: $('rx-help').open,
    img: $('rx-img').getAttribute('src'), imgShown: shown($('rx-img')), stats: $('rx-stats').textContent,
    quality: $('rx-quality-now').textContent, rec: shown($('rx-rec')), recFile: $('rx-rec-file').textContent,
    folder: $('rx-folder').textContent, say: $('rx-say').textContent});
  async function run(){
    const out = {};
    ggl.go('home'); await wait(1200);
    out.beforeOpen = n('state');                                   // the PC tab shows: no poll at all
    $('tab-recv').click(); await wait(300);
    out.idle = snap(); out.steps = Array.from($('rx-steps').children).map(li => li.textContent);
    out.stepsTag = $('rx-steps').tagName;
    S.can_start = false; await wait(700); out.cannot = snap();
    S.can_start = true; S.net = 'needs_setup'; S.message = 'shell.rx_msg_needs_setup'; await wait(700); out.needsSetup = snap();
    calls.length = 0; $('rx-setup').click(); await wait(300); out.setupCalls = acts();
    S.net = 'no_adapter'; S.message = 'shell.rx_msg_no_adapter'; await wait(700); out.noAdapter = snap();
    $('rx-help').open = false; await wait(700); out.helpAfterClose = $('rx-help').open;  // still no_adapter: not reopened
    S.net = 'ready'; S.message = 'shell.rx_msg_idle'; await wait(700); out.ready = snap();
    $('rx-from').checked = true; calls.length = 0;
    // 181-fixB: the first Start of the window opens the consent card; nothing reaches receive until Agree (ticked)
    const card = () => ({shown: shown($('rx-consent')), calls: acts(), yesDisabled: $('rx-consent-yes').disabled,
                         ticked: $('rx-consent-ok').checked, focus: document.activeElement ? document.activeElement.id : ''});
    $('rx-run').click(); await wait(300); out.consentOpen = card(); out.consentText = $('rx-consent').innerText;
    $('rx-consent-yes').click(); await wait(300); out.consentUnticked = card();          // disabled: no call
    $('rx-consent-no').click(); await wait(300); out.consentCancel = card();
    $('rx-run').click(); await wait(300); out.consentAgain = card();
    $('rx-consent-ok').dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true})); await wait(100);
    out.consentEsc = card();
    $('rx-run').click(); await wait(300);
    $('rx-consent-ok').click(); await wait(50); out.consentTicked = card();
    $('rx-consent-yes').click(); await wait(300); out.startCalls = acts(); out.consentAfterYes = card();
    // G8 59c28050 F1: Start's service-mode step is phase preparing, step service_mode: an enabled Stop, no Record
    S.phase = 'preparing'; S.step = 'service_mode'; S.message = 'shell.rx_msg_service_mode'; S.can_start = false;
    await wait(700); out.step = snap();
    calls.length = 0; $('rx-run').click(); await wait(300); out.stepStopCalls = acts();
    S.phase = 'stopping'; S.message = 'shell.rx_msg_service_stopping'; await wait(700); out.stepStopping = snap();
    // F2a: after a failed step the OTG path says why, first in its network step, then beside the picture's own text
    S.phase = 'preparing'; S.step = ''; S.message = 'shell.rx_msg_fallback'; S.vars = {why: 'adb does not see the goggles'};
    await wait(700); out.fbStep = snap();
    S.phase = 'waiting_picture'; S.message = 'shell.rx_msg_waiting_picture'; S.vars = {}; S.fallback = 'adb does not see the goggles';
    await wait(700); out.fbWaiting = snap();
    S.fallback = ''; S.can_start = true;
    S.phase = 'waiting_picture'; S.message = 'shell.rx_msg_waiting_picture'; S.preview_url = '/recv/live.mjpg?k=abc';
    await wait(700); out.waiting = snap();
    S.phase = 'live'; S.message = 'shell.rx_msg_live';
    S.stats = {width: 1920, height: 1080, fps: 30, mbps: 6.5, pictures: 1260, dropped: 12, seconds: 42};
    const p0 = n('state'); await wait(2000); out.polls2s = n('state') - p0;
    out.live = snap(); out.srcSets = srcSets.slice();
    S.stats = {width: null, height: null, fps: 29.97, mbps: null, pictures: null, dropped: null, seconds: 3725};
    await wait(700); out.partial = snap();
    calls.length = 0; $('rx-record').click(); await wait(300);
    S.recording = true; S.record_file = 'C:\\Users\\x\\Videos\\Goggles\\goggles-001.ts'; await wait(700);
    out.recording = snap();
    $('rx-record').click(); await wait(300); out.recordCalls = acts();
    S.recording = false; S.record_file = '';
    $('rx-full').click(); await wait(100); out.fs = fsCalls.slice();
    calls.length = 0; $('rx-run').click(); await wait(300); out.stopCalls = acts(); out.consentOnStop = card();
    S.phase = 'error'; S.message = 'shell.rx_msg_no_ffmpeg'; S.detail = 'ffmpeg.exe'; S.preview_url = ''; await wait(700);
    out.error = snap();
    S.message = 'shell.rx_no_such_key'; S.detail = ''; await wait(700); out.unknown = snap();
    S.phase = 'idle'; S.message = 'shell.rx_msg_idle'; await wait(700);
    reply = {ok: false, message: 'shell.rx_msg_busy_pc', detail: ''}; calls.length = 0;
    $('rx-run').click(); await wait(300); out.refusedCalls = acts(); out.refused = $('rx-say').textContent;
    out.consentSecond = card();                                    // agreed in this window: not asked again
    // the backend lost the yes (it refuses without consent): its words, and the next Start asks again
    reply = {ok: false, message: 'shell.rx_msg_consent_needed', detail: ''}; calls.length = 0;
    $('rx-run').click(); await wait(300); out.needCalls = acts(); out.needSay = $('rx-say').textContent;
    calls.length = 0; $('rx-run').click(); await wait(300); out.needAgain = card();
    $('rx-consent-no').click(); await wait(100);
    reply = {ok: true, message: 'shell.rx_msg_saved', detail: 'C:\\v\\a.ts'};
    calls.length = 0; $('rx-folder-change').click(); await wait(300); out.saySaved = $('rx-say').textContent;
    $('rx-folder-open').click(); await wait(300); out.folderCalls = acts();
    reply = {ok: true, message: '', detail: ''};
    S.phase = 'live'; S.message = 'shell.rx_msg_live'; S.preview_url = '/recv/live.mjpg?k=abc'; await wait(700);
    $('tab-pc').click(); await wait(100); const h0 = n('state'); await wait(2000); out.pollsHidden = n('state') - h0;
    out.imgAfterHide = $('rx-img').getAttribute('src');
    $('tab-recv').click(); await wait(1100); out.pollsBack = n('state') - h0;
    hiddenFlag = true; document.dispatchEvent(new Event('visibilitychange')); await wait(100);
    const v0 = n('state'); await wait(2000); out.pollsWinHidden = n('state') - v0;
    hiddenFlag = false; document.dispatchEvent(new Event('visibilitychange')); await wait(700); out.pollsWinBack = n('state') - v0;
    ggl.go('faq'); await wait(100); const f0 = n('state'); await wait(1500); out.pollsOffHome = n('state') - f0;
    out.panelText = $('tp-recv').innerText;
    const pre = document.createElement('pre'); pre.id = 'rx-out'; pre.textContent = JSON.stringify(out);
    document.body.appendChild(pre);
  }
  window.addEventListener('load', () => setTimeout(() => run().catch(e => {
    const pre = document.createElement('pre'); pre.id = 'rx-out'; pre.textContent = JSON.stringify({crash: String(e && e.stack || e)});
    document.body.appendChild(pre);
  }), 1500));
})();
