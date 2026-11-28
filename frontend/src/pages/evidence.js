import {heading, panel} from '../components/common/heading.js';
import {records} from '../components/common/records.js';
import {topic} from '../constants/project.js';
import {date, el, esc} from '../utils/dom.js';
import {submit} from '../hooks/submit.js';

function cell(value) {
  if (value === null || value === undefined) return '<span class="note">—</span>';
  return esc(value);
}

function rowsMarkup(title, rows) {
  if (!rows.length) return panel(title, '<p class="empty">该段没有记录。</p>');
  const columns = Array.from(new Set(rows.flatMap(Object.keys)));
  return panel(title, records(columns, rows.map(row=>columns.map(name=>cell(row[name]))), '该段没有记录。'));
}

export function evidencePage(state, identity) {
  const current = state.evidence.find(row=>row.id===identity) || state.evidence[0];
  if (!current) return heading(topic.modules[3]) + '<p class="empty">执行完成后，可查看、复核和导出证据。</p>';
  const metrics = current.metrics ? Object.entries(current.metrics).map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('') : '';
  const legacy = current.legacy || !current.segment_count;
  const review = current.reviewer ? `<p data-testid="reviewed">${esc(current.reviewer)} · ${esc(date(current.reviewed_at))}</p><p>${esc(current.review_note)}</p>`
    : state.session.role==='reviewer'?'<form id="review-form"><label>复核意见<textarea name="note" maxlength="500" required></textarea></label><button>签署复核</button></form>'
    : '<p class="note">待复核员签署</p>';
  const history = state.evidence.map(row=>[`<a href="#evidence/${row.id}">执行 ${row.run_id}</a>`, esc(row.summary || (row.legacy ? '旧版整份证据' : '')), esc(row.reviewer || '待复核')]);
  const tools = `<button id="verify" data-id="${current.id}" class="secondary">整份核对</button><button id="download" data-id="${current.id}">导出证据</button>`;
  const ledger = legacy ? legacyView(current) : segmentView(current);
  return `${heading(topic.modules[3], current.summary || '分段证据', tools)}
    <div class="spread evidence-top"><dl class="metrics">${metrics}</dl><aside class="brief"><h2>复核签署</h2>${review}${legacy?'<p class="note">旧版整份证据按原样打开。</p>':''}<p class="note" data-testid="integrity">${legacy?'旧版整份证据':'分段证据'} · ${visLabel(current)}</p><details><summary>结果校验码</summary><code class="digest">${esc(current.digest)}</code></details></aside></div>
    ${ledger}<details><summary>历史证据</summary>${records(['执行','结论','复核'], history)}</details>`;
}

function visLabel(current) {
  return current.state==='complete' ? '整份已核对' : current.state==='legacy' ? '旧版可读' : '待完整核对';
}

function legacyView(current) {
  const report = current.report || {sections: []};
  return (report.sections || []).map(section=>{
    const rows = section.rows || [];
    const columns = Array.from(new Set(rows.flatMap(Object.keys)));
    return panel(section.title, records(columns, rows.map(row=>columns.map(key=>cell(row[key])))));
  }).join('');
}

function segmentView(current) {
  const sections = current.sections || [];
  return `<section id="segments" data-id="${current.id}" data-count="${current.segment_count}" aria-label="逐段证据">
    <p class="note">共 ${current.segment_count} 段，按配方版本台账的原始顺序逐段载入并核对校验码。</p>
    <nav class="actions segment-nav" aria-label="证据分节">${sections.map(section=>
      `<a href="#evidence/${current.id}" data-segment="${section.segments[0]?.index ?? 0}">${esc(section.title)}（${section.row_count} 行，${section.segments.length} 段）</a>`).join('')}</nav>
    <div id="segment-body"><p class="empty">点击分节或“逐段查阅”开始核对。</p></div>
    <div class="actions"><button id="step" type="button" class="secondary" data-id="${current.id}">按顺序逐段查阅</button></div>
  </section>`;
}

export function bindEvidence(state, api, update, fail) {
  const identity = document.getElementById('segments')?.dataset.id || document.getElementById('download')?.dataset.id;
  if (!identity) return;
  const current = state.evidence.find(row=>String(row.id)===String(identity));
  const container = document.getElementById('segment-body');
  let next = 0;

  function stepper() {
    const button = document.getElementById('step');
    if (!button || !current) return;
    const done = next >= current.segment_count;
    button.textContent = done
      ? `重新逐段查阅（共 ${current.segment_count} 段）`
      : `载入下一段${next ? `（已载入 ${next} / ${current.segment_count}）` : ''}`;
  }

  async function load(index, append) {
    let body;
    try {
      body = await api(`/evidence/${identity}/segments/${index}`);
    } catch (error) {
      if (container) container.insertAdjacentHTML('beforeend', `<p class="error">${esc(error.message)}</p>`);
      else fail(error);
      return false;
    }
    const html = `<article class="segment" data-testid="segment" data-index="${body.index}">
      <p class="note">第 ${body.index + 1} 段 / 共 ${current?.segment_count ?? '?'} 段 · ${esc(body.section_title)} · 第 ${body.part + 1} 份（第 ${body.row_start + 1}–${body.row_start + body.row_count} 行）· <code>${esc(body.digest.slice(0, 16))}</code></p>
      ${rowsMarkup(body.section_title, body.rows)}</article>`;
    if (append && container) container.insertAdjacentHTML('beforeend', html);
    else if (container) container.innerHTML = html;
    next = index + 1;
    stepper();
    return true;
  }

  document.querySelectorAll('[data-segment]').forEach(link=>link.addEventListener('click', event=>{
    event.preventDefault();
    next = Number(link.dataset.segment);
    void load(next, false);
  }));
  document.getElementById('step')?.addEventListener('click', ()=>{
    if (!current) return;
    if (next >= current.segment_count) { next = 0; container.innerHTML = ''; }
    void load(next, next > 0);
  });
  document.getElementById('verify')?.addEventListener('click', async()=>{
    const message = document.getElementById('message');
    try {
      const response = await api(`/evidence/${identity}/download`, {response:true});
      const actual = await sha256(await response.arrayBuffer());
      const expected = current?.digest;
      const ok = actual === expected;
      if (message) {
        message.textContent = ok
          ? `整份核对通过：复算校验码 ${actual}，与存证一致（${response.headers.get('X-Evidence-Segments') || '1'} 段）。`
          : `整份核对未通过：复算 ${actual}，存证 ${expected}。`;
        message.className = ok ? 'note' : 'error';
      }
    } catch (error) { fail(error); }
  });
  document.getElementById('download')?.addEventListener('click', async()=>{
    try {
      const response = await api(`/evidence/${identity}/download`, {response:true});
      const url = URL.createObjectURL(await response.blob());
      const link = el('a');
      link.href = url;
      link.download = `evidence-${identity}.json`;
      link.click();
      setTimeout(()=>URL.revokeObjectURL(url), 1000);
    } catch (error) { fail(error); }
  });
  submit('review-form', async data=>{
    await api(`/evidence/${identity}/review`, {method:'POST', data:{note:data.get('note')}});
    await update();
  }, fail);
}

async function sha256(buffer) {
  const digest = await crypto.subtle.digest('SHA-256', buffer);
  return Array.from(new Uint8Array(digest)).map(byte=>byte.toString(16).padStart(2, '0')).join('');
}
