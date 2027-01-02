// Run the desktop status, placeholder and history render code with a small DOM.
'use strict';
const fs = require('fs'), assert = require('assert/strict');
const html = fs.readFileSync('gui/ui/shell.html', 'utf8');
const en = JSON.parse(fs.readFileSync('gui/ui/i18n/en.json', 'utf8'));
const checked = 'MP4 saved and playback verified. Recording completeness is unknown.';
const start = html.indexOf('function rxText('), stop = html.indexOf('function rxFmt(', start);
const draw = html.indexOf("const why = typeof s.fallback"), end = html.indexOf('// numbers:', draw);
assert(start > 0 && stop > start && draw > 0 && end > draw);
const render = new Function('s', '$', 'ggl', 'mk', 'I18N', html.slice(start, stop) +
    "const rec=true, phase='idle', RX_PIC=[]; let rxSrc='';\n" + html.slice(draw,end));
const file = 'first.unknown.mp4';
for (const [word, path, detail, key] of [
    ['unknown',file,checked+' coverage','verified_unknown'],
    ['unknown',file,'coverage','msg_record_unknown'],
    ['unknown','a.h264','coverage','msg_record_unknown'],
    ['unknown',file,'before recovery','msg_record_unknown'],
    ['unknown','','no file','msg_record_unknown'],
    ['incomplete','a.incomplete.mp4','loss','msg_record_incomplete'],
    ['failed','a.part','fault','msg_record_failed'],
    ['refused','','busy','msg_record_refused'],
    ['saved','a.mp4','ok','msg_saved']
]) {
    const els={}, items=[], get=id=>els[id] ||= {appendChild:x=>items.push(x.textContent)};
    const state={message:'shell.rx_msg_'+(word==='saved'?'saved':'record_'+word),detail:detail+' File: '+path,
        record_file:'second.h264',recordings:[{result:word,file:path,detail}]};
    render(state,get,{t:k=>en[k]},()=>({}),{en});
    const label=key==='verified_unknown'?checked:en['shell.rx_'+key];
    assert(label);
    for(const text of [get('rx-status').textContent,get('rx-ph').textContent,items[0]]) {
        assert(text.startsWith(label), text);
        assert.equal(text.split(checked).length,key==='verified_unknown'?2:1);
    }
    assert(items[0].includes(path) && items[0].includes(detail.replace(checked,'').trim()));
    assert.equal(get('rx-rec-file').textContent,'second.h264');
}
