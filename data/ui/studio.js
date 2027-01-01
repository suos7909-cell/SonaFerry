/* Offline desktop presentation. Python owns audio, devices and persistence. */
(() => {
  'use strict';
  const $ = (q, root = document) => root.querySelector(q);
  const $$ = (q, root = document) => [...root.querySelectorAll(q)];
  const escape = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  const icon = name => `<i data-lucide="${name}" aria-hidden="true"></i>`;
  const icons = () => globalThis.lucide?.createIcons();
  const text = (selector, value) => { const el = $(selector); if (el && el.textContent !== String(value ?? '')) el.textContent = value ?? ''; };
  const normalize = value => String(value ?? '').normalize('NFKC').toLocaleLowerCase().replace(/\s+/g, ' ').trim();
  const pages = {
    work: ['VOICE WORKSPACE', '变声工作台', '切换音色、调整延迟并试听。'],
    library: ['THE VOICE COLLECTION', '音色库', '选择本机音色，或添加你有权使用的录音和 RVC 模型。'],
    settings: ['AUDIO & PREFERENCES', '音频与设备', '管理麦克风、游戏输出和推理设置。'],
    account: ['BUILT FOR EVERYONE', '关于与开源', '许可、隐私与使用帮助。']
  };
  let bridge = null, snapshot = null, voices = new Map(), page = 'work';
  let filter = 'all', category = 'all', query = '', inspectedId = null, noteId = null, pendingNote = null;
  let libraryKey = '', quickKey = '', detailKey = '', componentKey = '';
  let sceneKey = '';
  let sceneAcknowledgement = '';
  const sceneDrafts = new Map();
  const optionKeys = new WeakMap();
  const pageScroll = new Map();
  let pendingRun = false;
  const focusDialog = $('#focus-dialog');
  let deletingFocus = false, focusStarted = false, focusNotice = '';
  let focusSlot = 'standard';
  for (const card of $$('[data-focus-card]')) {
    card.append($('#focus-template').content.cloneNode(true));
  }

  function toast(message, error = false) {
    const el = document.createElement('div');
    el.className = 'toast' + (error ? ' error' : '');
    el.setAttribute('role', error ? 'alert' : 'status');
    el.textContent = message;
    $('#toast-region').append(el);
    while ($('#toast-region').children.length > 3) $('#toast-region').firstElementChild.remove();
    setTimeout(() => el.remove(), 5200);
  }
  function send(action, extra = {}) {
    if (!bridge || !snapshot) { toast('尚未连接本地客户端，请从 SonaFerry 启动程序打开。', true); return; }
    bridge.dispatch(JSON.stringify({action, ...extra}));
  }
  // The cover is decorative. Only the meter reads the live audio level.
  const covers = new Map();
  function signalArt(voice, cover = false) {
    const id = voice.id || 'empty';
    let seed = 0;
    for (const c of id) seed = (seed*31 + c.charCodeAt(0)) >>> 0;
    const palettes = [['#ffcba1','#ff8c51','#b0554b'],['#c3e5ff','#76a8ec','#746ea9'],
                      ['#ffc7bb','#ff8877','#a76475'],['#ffe3af','#dfaa6a','#b96341']];
    const colors = palettes[cover ? (voice.gender === 'male' ? 1 : seed % 4) : 0];
    const bend = (seed%25-12)*.9;
    const paths = [];
    for (let i=0; i<37; i++) {
      const t = i / 36, v = t*2-1, d = v*19;
      const base = 130 + bend;
      const path = `M-20 ${126+d*.36} C62 ${99-d}, 68 ${180+d*2}, 144 ${126+d*.84}
       S235 ${-16+150*t}, 301 ${95+v*34}
       S395 ${275-158*t}, 461 ${base+d*.45}
       S546 ${26+165*t}, 664 ${95-d}`;
      paths.push(`<path d="${path}" stroke="${i%9===0 ? colors[0] : 'url(#thread)'}" stroke-width="${i%9===0 ? 1.4 : 1.02}" opacity="${.36+.57*Math.sin(Math.PI*t)}"/>`);
    }
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 620 252" preserveAspectRatio="none" aria-hidden="true">
      <defs><linearGradient id="thread" x1="0" x2="1" y1="0" y2=".15"><stop stop-color="${colors[2]}"/><stop offset=".38" stop-color="${colors[1]}"/><stop offset=".62" stop-color="${colors[0]}"/><stop offset="1" stop-color="${colors[2]}"/></linearGradient></defs>
      ${cover ? '<rect width="620" height="252" fill="#191b22"/>' : ''}
      <g fill="none">${paths.join('')}</g></svg>`;
  }

  function renderPerformance() {
    const q = snapshot.quality || {}, natural = snapshot.voice_engine?.selected === 'natural';
    const target = $('#latency-buttons'), profiles = q.profiles || [];
    const state = snapshot.combos.profile, pos = state?.index ?? -1;
    const current = profiles[pos], active = snapshot.run.active;
    const signature = JSON.stringify(profiles);
    if (target.dataset.signature !== signature) {
      target.dataset.signature = signature;
      target.innerHTML = profiles.map((p,i) =>
        `<button data-latency="${i}" title="${escape(p.hint)}" aria-label="${escape(p.name)} ${p.ms} 毫秒"><span>${escape(p.name)}</span><small>${p.ms} ms</small></button>`
      ).join('');
    }
    target.hidden = natural;
    $$('[data-latency]').forEach((b,i) => {
      b.disabled = active || !state?.enabled || !state?.options[i]?.enabled;
      b.setAttribute('aria-pressed',String(i === pos));
    });
    text('#latency-title',natural ? '参考音色处理' : '延迟档位');
    text('#processing-backend',natural ? 'X-VC  /  CUDA' : 'RVC  /  '+(q.component==='auto'?'自动选择':(q.component || '').toUpperCase().replace('CUDA','CUDA ')));
    const expanded = current && q.block_ms > current.ms && snapshot.run.running;
    text('#profile-hint', natural ? '固定 120 ms 处理块，另需 120 ms 语音前瞻。通话还受设备和缓冲影响。'
         : expanded ? `当前负载较高，已从 ${current.ms} ms 调整为 ${q.block_ms} ms。可停止后重新选档。`
         : snapshot.run.running ? '实测处理耗时不含设备与游戏缓冲。停止后可切换档位。'
         : `${current?.hint || '按电脑性能选择'}。启动后自动测速，实际通话延迟还包括设备缓冲。`);
    text('#actual-block',q.block_ms ? q.block_ms+' ms' : '—');
    text('#actual-compute',Number.isFinite(q.infer_ms) ? q.infer_ms.toFixed(1)+' ms' : '—');
    text('#actual-gaps',Number.isFinite(q.underruns) ? String(q.underruns) : '—');
    const drop = Number(q.dropped || 0), monitor = Number(q.monitor_underruns || 0);
    $('#actual-gaps').title = `输出缺音 ${q.underruns ?? '—'} 次，丢块 ${drop} 次，耳返缺音 ${monitor} 次`;
    const caution = snapshot.run.running && (drop || q.underruns || monitor || q.infer_ms > .9*q.block_ms);
    $('#load-advice').hidden = !caution;
    if (caution) text('#load-advice', natural ? '处理负载较高。可以降低游戏帧率上限，或改用 RVC 轻量档。'
       : `丢块 ${drop} 次，耳返缺音 ${monitor} 次。频繁断音时可停止后改用稳流或兼容档。`);
    $('#reference-setup').hidden = !natural || snapshot.voice_engine.available;
    $('#index-field').hidden = !q.has_index || natural;
  }

  let importKind = 'reference', removeId = '', submitting = false;
  const importer = $('#import-dialog');
  const picks = {reference:'选择录音', rvc:'选择模型', index:'添加检索文件（可选）'};
  function editImport() {
    const state = snapshot?.personal || {}, busy = state.phase === 'importing' || submitting;
    const input = $('#voice-name');
    $('#save-import').disabled = busy || !state.available || !state[importKind] || !input.value.trim() || !$('#voice-consent').checked;
    $('#save-import').textContent = busy ? '正在校验…' : '导入并选用';
    for (const el of $$('[data-kind], [data-pick], [data-clear-index], input, select, [data-local], [data-setup]',importer))
      el.disabled = busy || (el.dataset.pick === 'index' && !state.rvc);
    $$('[data-mode]',importer).forEach(el => el.hidden = el.dataset.mode !== importKind);
    $$('[data-kind]',importer).forEach(el => el.setAttribute('aria-pressed',String(el.dataset.kind===importKind)));
    for (const [key, label] of Object.entries(picks)) {
      const b = $(`[data-pick="${key}"]`);
      $('strong',b).textContent = state[key] || label;
      b.classList.toggle('picked',!!state[key]);
      b.title = state[key] || label;
    }
    $('[data-clear-index]').hidden = !state.index;
    text('#import-engine span', state.engine_ready ? 'X-VC 已安装 · 在本机转换' : '可先导入，转换时需要 X-VC 和 NVIDIA 显卡。');
    $('#import-engine [data-setup]').hidden = !!state.engine_ready;
    const feedback = $('#import-feedback');
    feedback.hidden = !state.message || state.phase === 'done' || state.phase === 'removed';
    feedback.textContent = state.message || '';
    feedback.classList.toggle('error',state.phase === 'error');
  }
  function chooseImportKind(kind) {
    importKind = kind;
    $('#voice-consent').checked = false;
    $('#voice-name').value = '';
    $('#voice-gender').value = 'neutral';
    editImport();
  }
  function renderPersonal(previous) {
    const state = snapshot.personal || {}, prior = previous?.personal || {};
    $$('[data-import], [data-personal-refresh], [data-remove]').forEach(el => {
      el.disabled = !state.available;
      el.title = state.available ? '' : snapshot.run.active ? '请先停止变声，再管理音色。' : '请等待当前操作完成。';
    });
    if (state.phase==='importing' || state.phase==='error') submitting=false;
    if (state.revision !== prior.revision && ['done','removed'].includes(state.phase)) {
      submitting = false;
      for (const dialog of [importer, $('#voice-dialog'), $('#remove-dialog')]) if (dialog.open) dialog.close();
      if (state.phase === 'done') $('#viewport').scrollTop = 0;
      toast(state.message);
    }
    if (importer.open) {
      if (state[importKind] && state[importKind] !== prior[importKind]) {
        const input = $('#voice-name');
        const oldName = (prior[importKind] || '').replace(/\.[^.]+$/,'').slice(0,32);
        if (!input.value.trim() || input.value===oldName)
          input.value=state[importKind].replace(/\.[^.]+$/,'').slice(0,32);
        $('#voice-consent').checked = false;
      }
      if (state.index !== prior.index) $('#voice-consent').checked = false;
      editImport();
    } else if (state.message && state.message !== prior.message && ['idle','error'].includes(state.phase)) {
      toast(state.message,state.phase==='error');
    }
  }
  function personalAction(button) {
    if (button.hasAttribute('data-import')) {
      submitting=false;
      send('personal',{operation:'reset'});
      chooseImportKind('reference');
      importer.showModal(); modalState();
    } else if (button.dataset.kind) chooseImportKind(button.dataset.kind);
    else if (button.dataset.pick) send('personal',{operation:'pick',key:button.dataset.pick});
    else if (button.hasAttribute('data-clear-index')) send('personal',{operation:'clear_index'});
    else if (button.hasAttribute('data-setup')) { $('#setup-dialog').showModal(); modalState(); }
    else if (button.id==='setup-confirm') {
      $('#setup-dialog').close();
      send('personal',{operation:'setup',confirm:true});
    } else if (button.hasAttribute('data-personal-refresh')) send('personal',{operation:'refresh'});
    else if (button.id==='save-import') {
      submitting = true;
      send('personal',{operation:'import',kind:importKind,name:$('#voice-name').value.trim(),
        gender:$('#voice-gender').value,consent:$('#voice-consent').checked});
      editImport();
    } else if (button.dataset.remove) {
      const voice = voices.get(button.dataset.remove);
      if (!voice?.personal) return true;
      removeId = voice.id;
      text('#remove-message',`移除「${voice.name}」在声渡里的文件和备注？你选择的原始文件仍会保留。`);
      $('#remove-dialog').showModal(); modalState();
    } else if (button.id === 'remove-confirm') {
      $('#remove-dialog').close();
      send('personal',{operation:'remove',id:removeId,confirm:true});
    } else return false;
    return true;
  }
  importer.addEventListener('input',editImport);
  importer.addEventListener('cancel',e=>{if(submitting || snapshot?.personal?.phase==='importing')e.preventDefault();});

  function info(voice) { return voice?.info || {}; }
  function artwork(voice) {
    if (voice && (voice.personal || !voice.avatar && !info(voice).artwork ||
        ['rvc_0b26f0d3050200b28f36','rvc_ff9290ae9a9674d23459'].includes(voice.id))) {
      if (!covers.has(voice.id)) covers.set(voice.id,'data:image/svg+xml;charset=utf-8,'+encodeURIComponent(signalArt(voice,true)));
      return covers.get(voice.id);
    }
    const path = info(voice).artwork || voice?.avatar || '../brand/sonaferry-mark.svg';
    return /^\.\.\/(?:voice-art|avatars|brand)\/[a-zA-Z0-9_.-]+\.(?:svg|png|webp|jpe?g)$/.test(path) ? path : '../brand/sonaferry-mark.svg';
  }
  function categoryOf(voice) {
    const c = info(voice).category || voice.category;
    if (['男生', '男声'].includes(c)) return '男声';
    if (['女声'].includes(c)) return '女声';
    if (['角色', '卡通'].includes(c)) return '角色';
    return '特色';
  }
  function traits(voice) {
    const metadata = info(voice), f0 = metadata.acoustic_analysis?.median_f0_hz;
    const editorial = (metadata.traits || []).filter(value => typeof value === 'string' && !/Hz|基频|频谱/i.test(value));
    const register = Number.isFinite(f0) && f0 > 0 ? (f0 < 160 ? '样本偏低音区' : f0 < 260 ? '样本中音区' : '样本偏高音区') : (info(voice).source_status === 'verified' ? '实时耳返' : '待听辨');
    return [categoryOf(voice), ...(editorial.length ? editorial : [register])].slice(0, 3);
  }
  function canPreview(voice) { return voice?.preview_available === true; }
  function previewing(voice) {
    return snapshot?.preview_state?.id === voice?.id && ['preparing', 'playing'].includes(snapshot.preview_state.phase);
  }
  function previewBlocked() { return !!snapshot?.run?.active; }
  function previewLabel(voice) {
    return previewing(voice) ? '停止试听' : canPreview(voice) ? voice.kind === 'reference' ? '听原片' : '试听' : '暂无试听';
  }
  function previewButton(voice, css = 'button small') {
    const active = previewing(voice), disabled = (!canPreview(voice) || previewBlocked()) && !active;
    return `<button class="${css}" data-action="${active ? 'stop_preview' : 'preview'}" data-id="${escape(voice.id)}" ${disabled ? 'disabled' : ''} title="${escape(disabled ? previewBlocked() ? '请先停止变声，再试听示例' : '此音色的试听尚未准备' : active ? '停止当前示例' : '播放这个音色的标准示例')}">${active ? '<span class="stop-symbol" aria-hidden="true"></span>' : icon('play')}<span>${previewLabel(voice)}</span></button>`;
  }
  function useLabel(voice) {
    if (voice.id === snapshot?.selected) return '当前音色';
    if (voice.downloaded) return snapshot?.run?.active ? '切换音色' : '使用';
    return '准备模型';
  }
  function tagsMarkup(voice) {
    const list = traits(voice);
    return (list.length ? list : [categoryOf(voice), info(voice).review_label || '声音待复核'])
      .map(tag => `<span>${escape(tag)}</span>`).join('');
  }
  function focusIdentity() {
    const el = document.activeElement, card = el?.closest('article[data-model-id]');
    return card && el.dataset.action ? {id: card.dataset.modelId, action: el.dataset.action} : null;
  }
  function restoreCardFocus(value) {
    if (!value) return;
    const card = [...$('#voice-grid').children].find(el => el.dataset.modelId === value.id);
    card?.querySelector(`[data-action="${value.action}"]`)?.focus({preventScroll:true});
  }
  function renderLibrary(force = false) {
    if (!snapshot) return;
    const key = JSON.stringify([snapshot.voices, snapshot.selected, snapshot.preview_state?.id, snapshot.preview_state?.phase, snapshot.run.active, snapshot.download, filter, category, query]);
    if (!force && key === libraryKey) return;
    libraryKey = key;
    const selectedFocus = focusIdentity();
    const matches = [...voices.values()].filter(voice => {
      if (filter === 'mine' && !voice.personal || filter === 'downloaded' && !voice.downloaded || filter === 'favorites' && !voice.fav) return false;
      if (category !== 'all' && categoryOf(voice) !== category) return false;
      const metadata = info(voice);
      const searchable = [voice.name, voice.short, voice.desc, voice.note, ...(voice.aliases || []), ...(metadata.aliases || []), ...traits(voice), metadata.source_name, categoryOf(voice)].join(' ');
      return !query || normalize(searchable).includes(query);
    });
    $('#voice-grid').innerHTML = matches.map(voice => {
      const active = previewing(voice), selected = voice.id === snapshot.selected;
      const downloading = snapshot.download?.id === voice.id && ['connecting','downloading','verifying'].includes(snapshot.download?.phase);
      const state = active ? '正在试听' : voice.downloaded ? '本机可用' : '待准备模型';
      return `<article class="voice-card${selected ? ' is-current' : ''}${active ? ' is-previewing' : ''}" data-model-id="${escape(voice.id)}">
        <div class="voice-art"><button class="art-button" data-action="inspect" data-id="${escape(voice.id)}" aria-label="查看${escape(voice.name)}详情"><img src="${escape(artwork(voice))}" loading="lazy" decoding="async" alt="${escape(voice.name)}的声纹视觉图"></button><span class="card-state${voice.downloaded ? ' ready' : ' missing'}${active ? ' playing' : ''}"><span class="status-dot"></span>${state}</span><button class="favorite-button" data-action="favorite" data-id="${escape(voice.id)}" aria-label="${voice.fav ? '取消收藏' : '收藏'}${escape(voice.name)}" aria-pressed="${!!voice.fav}">${icon('heart')}</button>${selected ? '<span class="current-marker">当前音色</span>' : ''}</div>
        <div class="voice-card-body"><div class="voice-card-title"><h3>${escape(voice.name)}</h3><button class="icon-button" data-action="inspect" data-id="${escape(voice.id)}" aria-label="${escape(voice.name)}的详细资料">${icon('arrow-up-right')}</button></div><div class="voice-tags">${tagsMarkup(voice)}</div><div class="voice-card-note">${escape(voice.note || (voice.kind==='reference' ? '本机参考录音 · X-VC' : voice.indexed ? 'RVC · 已配对索引' : canPreview(voice) ? '标准示例 · 实际效果随原声变化' : '可开耳返试听变声'))}</div><div class="voice-card-actions">${previewButton(voice)}<button class="button small use-button" data-action="use" data-id="${escape(voice.id)}" ${downloading || snapshot.run.phase === 'stopping' ? 'disabled' : ''}>${escape(downloading ? '准备中…' : useLabel(voice))}</button><button class="icon-button" data-action="note" data-id="${escape(voice.id)}" aria-label="为${escape(voice.name)}写备注" title="私人备注">${icon('bookmark')}</button></div></div></article>`;
    }).join('');
    $('#library-empty').hidden = matches.length !== 0;
    text('#search-result-count', `${matches.length} 款${query || filter !== 'all' || category !== 'all' ? ` / 共 ${voices.size} 款` : '音色'}`);
    $$('[data-filter]').forEach(el => { const active = el.dataset.filter === filter; el.classList.toggle('active', active); el.setAttribute('aria-pressed', String(active)); });
    $$('[data-category]').forEach(el => { const active = el.dataset.category === category; el.classList.toggle('active', active); el.setAttribute('aria-pressed', String(active)); });
    icons();
    restoreCardFocus(selectedFocus);
  }
  function renderQuick() {
    const list = [...voices.values()], favorites = list.filter(voice => voice.fav);
    const shown = [...favorites, ...list.filter(voice => voice.personal && !voice.fav),
      ...list.filter(voice => voice.downloaded && !voice.personal && !voice.fav)].slice(0, 4);
    const key = JSON.stringify([shown, snapshot.selected]);
    if (key === quickKey) return;
    quickKey = key;
    $('#quick-voices').innerHTML = shown.map(voice => `<button class="quick-voice${voice.id === snapshot.selected ? ' is-current' : ''}" data-action="use" data-id="${escape(voice.id)}"><img src="${escape(artwork(voice))}" alt=""><div class="quick-voice-copy"><strong>${escape(voice.short || voice.name)}</strong><small>${escape(voice.id === snapshot.selected ? '当前音色' : categoryOf(voice))}</small></div>${icon('arrow-right')}</button>`).join('') || '<p class="field-hint">在音色库收藏喜欢的声音，这里会为你留好位置。</p>';
    icons();
  }
  function imageSource(element, path) { if (element.getAttribute('src') !== path) element.src = path; }
  function renderHero() {
    const natural = snapshot.voice_engine?.selected === 'natural';
    $$('[data-library-only]').forEach(el => el.hidden = natural);
    const tabs = $('.voice-engine-tabs');
    if (tabs) tabs.hidden = !natural && !snapshot.voice_engine?.available;
    $$('[data-engine]').forEach(el => {
      const active = el.dataset.engine === (natural ? 'natural' : 'library');
      el.classList.toggle('active', active);
      el.setAttribute('aria-pressed', String(active));
      el.disabled = snapshot.run.active;
    });
    text('[data-engine=natural]', snapshot.voice_engine?.personal ? '参考录音' : '自然女声');
    if (page === 'work') {
      text('#page-title', pages.work[1]);
      text('#page-description', natural ? '开口说话，实时转换后送入游戏麦克风。' : pages.work[2]);
    }
    const personal = snapshot.voice_engine?.personal;
    const voice = voices.get(natural ? snapshot.voice_engine.reference_id : snapshot.selected) || voices.get(snapshot.selected);
    if (!voice) return;
    text('#hero-eyebrow',natural ? '参考音色' : '当前音色');
    text('#route-transform', (snapshot.speaker_focus?.enabled ? '只听我说 → ' : '') + (natural ? 'X-VC 参考转换' : 'RVC 实时变声'));
    text('#hero-name',natural ? (personal ? snapshot.voice_engine.reference : '自然女声') : voice.personal ? voice.name : voice.short || voice.name);
    const category = categoryOf(voice);
    const description = voice.desc || category;
    const notes = voice.personal ? [category==='特色'?'本机导入':category, description,voice.indexed?'已配对索引':''].filter(Boolean).join('  ·  ')
      : /Hz|基频|频谱/i.test(description) ? category : description;
    text('#hero-description',natural ? (personal ? '跟随参考录音的音色，保留说话内容和节奏。' : '糯米 · 本机参考录音') : notes);
    const ready = natural ? snapshot.voice_engine.available : voice.downloaded;
    text('#hero-state',ready ? '本机可用' : natural ? '组件待安装' : '模型待准备');
    $('#hero-state').classList.toggle('ready',ready);
    const art = $('#signal-art');
    if (art.dataset.id !== voice.id) {
      art.innerHTML = signalArt(voice);
      art.dataset.id = voice.id;
    }
    const markup = tagsMarkup(voice);
    if ($('#hero-traits').innerHTML !== markup) $('#hero-traits').innerHTML = markup;
    imageSource($('#hero-art'), artwork(voice));
    $('#hero-art').alt = voice.name + '的声纹视觉图';
    text('#hero-number', String([...voices.keys()].indexOf(voice.id) + 1).padStart(2, '0'));
    const button = $('#hero-preview'), active = previewing(voice);
    button.dataset.id = voice.id;
    button.dataset.action = active ? 'stop_preview' : 'preview';
    const html = `${active ? '<span class="stop-symbol" aria-hidden="true"></span>' : icon('play')}<span>${active ? '停止试听' : canPreview(voice) ? natural ? '听参考录音' : '试听音色' : '暂无试听'}</span>`;
    if (button.dataset.markup !== html) { button.innerHTML = html; button.dataset.markup = html; icons(); }
    button.hidden = !canPreview(voice) && !active;
    button.disabled = (!canPreview(voice) || previewBlocked()) && !active;
    button.title = button.disabled ? previewBlocked() ? '请先停止变声，再试听示例' : '此音色的试听尚未准备' : '';
  }
  function formatTime(seconds) {
    const value = Number.isFinite(seconds) ? Math.max(0, Math.floor(seconds)) : 0;
    return Math.floor(value / 60) + ':' + String(value % 60).padStart(2, '0');
  }
  function renderPlayer() {
    const p = snapshot.preview_state || {phase:'idle'}, voice = voices.get(p.id);
    $('#preview-feedback').hidden = p.phase !== 'failed';
    text('#preview-error', p.error || '');
    const active = !!voice && ['preparing', 'playing'].includes(p.phase);
    $('#preview-player').hidden = !active;
    if (!active) return;
    imageSource($('#player-art'), artwork(voice));
    text('#player-name', voice.name);
    text('#player-status', p.phase === 'preparing' ? '正在准备试听…' : '标准示例 · 独立耳机输出');
    text('#player-time', formatTime(p.position));
    const duration = Number(p.duration) || Number(info(voice).preview_duration) || 0;
    text('#player-duration', duration ? formatTime(duration) : '—');
    $('#preview-progress').max = duration || 1;
    $('#preview-progress').value = Number(p.position) || 0;
  }
  function comboLabel(key) {
    const control = snapshot.combos[key];
    return control?.options?.[control.index]?.label || '尚未选择';
  }
  function renderControls() {
    for (const el of $$('[data-combo]')) {
      const state = snapshot.combos[el.dataset.combo];
      if (!state) { el.disabled = true; continue; }
      const empty = state.index < 0 || !state.options.length;
      const signature = JSON.stringify([empty,state.options]);
      if (optionKeys.get(el) !== signature) {
        const hint = {mic:'请选择麦克风', monitor:'请选择耳机', output:'请选择输出设备',
          preview_output:'请选择试听设备', preset:'尚未保存预设', device:'自动选择设备'}[el.dataset.combo] || '尚未选择';
        el.innerHTML = (empty ? '<option value="-1" disabled>'+hint+'</option>' : '') + state.options.map((option, index) => `<option value="${index}" ${option.enabled ? '' : 'disabled'}>${escape(option.label)}</option>`).join('');
        optionKeys.set(el, signature);
      }
      el.value = empty ? '-1' : String(state.index);
      el.disabled = !state.enabled || !state.options.length;
      el.title = el.disabled ? '当前状态暂不可调整，请停止变声或完成设备检测。' : '';
    }
    for (const el of $$('[data-slider]')) {
      const state = snapshot.sliders[el.dataset.slider];
      if (!state) { el.disabled = true; continue; }
      el.min = state.min; el.max = state.max; el.step = state.step;
      if (document.activeElement !== el) el.value = state.value;
      el.disabled = !state.enabled;
      updateRange(el);
    }
    for (const el of $$('[data-check]')) {
      const state = snapshot.checks[el.dataset.check];
      el.disabled = !state?.enabled;
      el.checked = !!state?.value;
    }
    $$('[data-action=calibrate]').forEach(el => el.disabled = !snapshot.rack_measure);
    $('#gate-field').hidden = snapshot.rack_mode !== 'soft_gate';
    $('#strength-field').hidden = snapshot.rack_mode === 'soft_gate';
    text('#rack-hint', [snapshot.rack_hint, snapshot.rack_status].filter(Boolean).join(' '));
    $$('[data-action=detect]').forEach(el => el.disabled = snapshot.run.active);
    $$('[data-action=assets_location]').forEach(el => el.disabled = snapshot.run.active);
    $$('[data-action=copy]').forEach(el => el.disabled = !snapshot.receiver_ready);
    $$('[data-action=apply_preset]').forEach(el => el.disabled = !snapshot.combos.preset?.enabled || snapshot.combos.preset.index < 0);
    $$('[data-action=preset]').forEach(el => el.disabled = snapshot.run.phase === 'stopping');
    $$('[data-voice-direction]').forEach(el => el.disabled = snapshot.run.active || !snapshot.sliders.pitch?.enabled);
    text('#direction-hint',voices.get(snapshot.selected)?.personal ? '保留导入的 RVC 音色，仅调整音调。' : '切换方向后，可开耳返微调音调。');
    $$('[data-action=workstation_quality], [data-action=lightweight_quality]').forEach(el => {
      const missing = el.dataset.action==='workstation_quality' && !snapshot.components?.some(c=>c.id==='cuda13' && c.available);
      el.disabled = snapshot.run.active || missing || !snapshot.combos.component?.enabled;
      el.title = missing ? '需先安装显卡版并准备 NVIDIA 驱动。' : '';
    });
  }
  function updateRange(el) {
    const value = Number(el.value), key = el.dataset.slider;
    const unit = {pitch:' 半音',gain:' dB',noise:' %',gate:' dB',rack_strength:' %'}[key] || '';
    let formatted = ['formant','rms'].includes(key) ? value.toFixed(2) : String(Math.round(value * 10) / 10);
    if (key === 'index_rate') formatted = Math.round(value*100)+' %';
    if (key === 'pitch' && value > 0) formatted = '+' + formatted;
    text(`[data-output-value="${key}"]`, formatted + unit);
    el.style.setProperty('--fill', `${100 * (value - Number(el.min)) / (Number(el.max) - Number(el.min) || 1)}%`);
  }
  function renderReadiness() {
    const r = snapshot.readiness || {};
    const rows = [
      ['model','音色模型',r.model], ['input','输入麦克风',r.input], ['output','音频输出',r.output],
      ['runtime','本机推理环境',{ready: !!r.runtime?.ready && r.resources?.ready !== false, reason: !r.runtime?.ready ? r.runtime?.reason : r.resources?.reason}]
    ];
    text('#check-total', `${rows.filter(row => row[2]?.ready).length} / ${rows.length}`);
    const html = rows.map(([key, label, state]) => `<li class="${state?.ready ? 'ready' : 'pending'}" title="${escape(state?.reason || '')}"><span class="readiness-symbol">${state?.ready ? icon('check') : '<span></span>'}</span><span>${label}</span>${state?.ready ? '<small>就绪</small>' : `<button class="text-button" ${key === 'model' ? 'data-open="library"' : 'data-open="settings"'}>去设置</button>`}</li>`).join('');
    if ($('#readiness-list').dataset.markup !== html) {
      $('#readiness-list').innerHTML = html;
      $('#readiness-list').dataset.markup = html;
      icons();
    }
    text('#run-reason', snapshot.run.reason || snapshot.message || '选择设备后即可开始。');
    text('#route-mic', comboLabel('mic'));
    const mic = $('.route-select');
    mic.title = comboLabel('mic');
    const monitorOnly = snapshot.ear_return?.monitor_only || snapshot.voice_engine?.monitor_only;
    text('#route-output', monitorOnly ? '仅本机耳返' : comboLabel('output'));
    text('#route-receiver', monitorOnly ? '未发送到游戏或 OBS' : snapshot.receiver);
    if (monitorOnly) $$('[data-action=copy]').forEach(el => el.disabled = true);
    text('#settings-receiver', snapshot.receiver);
    $('#input-dot').classList.toggle('ready', !!r.input?.ready);
    $('#output-dot').classList.toggle('ready', monitorOnly || !!r.output?.ready);
    text('#route-hint', snapshot.route_hint);
  }
  function renderRun() {
    const run = snapshot.run, phase = run.phase || (run.running ? 'running' : run.active ? 'loading' : 'idle');
    const button = $('[data-action=run]');
    button.disabled = !run.enabled || pendingRun;
    button.title = run.reason || snapshot.message || '';
    button.classList.toggle('danger', !!run.active);
    button.classList.toggle('is-stopping', phase === 'stopping');
    button.setAttribute('aria-pressed', String(!!run.active));
    const label = run.text || (run.active ? '停止变声' : '开始变声');
    const html = `${run.active ? '<span class="stop-symbol" aria-hidden="true"></span>' : icon('play')}<span>${escape(label)}</span>`;
    if (button.dataset.markup !== html) { button.innerHTML = html; button.dataset.markup = html; icons(); }
    const state = $('#engine-state');
    state.className = 'engine-state ' + (run.running ? 'running' : phase === 'error' ? 'error' : run.active ? 'busy' : run.enabled ? 'ready' : '');
    const captions = {running:'正在变声',stopping:'正在停止',resources:'准备环境',probing:'检测设备',checking:'检查线路',loading:'加载音色',error:'需要处理'};
    text('#engine-state > span:last-child', snapshot.speaker_focus?.busy ? '录入声纹' :
         captions[phase] || (run.enabled ? '准备就绪' : '尚未就绪'));
    const previewError = snapshot.preview_state?.phase === 'failed' ? snapshot.preview_state.error : '';
    text('#status-message', previewError || snapshot.message || run.reason || snapshot.footer || '在本机处理你的声音');
    text('#output-state', run.running ? '运行中' : '待机');
    $('#output-state').classList.toggle('lime', run.running);
    const level = run.running ? Math.max(0, Math.min(100, Number(snapshot.level) || 0)) : 0;
    const db = level ? Math.max(-60,20*Math.log10(level/100)) : -60;
    $$('#meter-bars b').forEach((el, index) => el.classList.toggle('on', index < (db+60)/60*36));
    text('#health-status', run.running ? snapshot.health || '' : '');
    $('#health-status').hidden = !run.running || !snapshot.health;
    const ear = snapshot.ear_return || {enabled:false, text:'开启耳返'};
    $$('[data-action=ear_return]').forEach(el => {
      el.disabled = !ear.enabled;
      el.textContent = ear.text;
      el.title = ear.message || '只返听变声后的声音，不保存录音';
      el.setAttribute('aria-pressed', String(!!ear.active));
    });
    text('#ear-return-hint', ear.message || '只返听变声后的声音，不保存录音。');
  }
  function hasReading(state, slot) {
    if (state?.readings?.length) return state.readings.includes(slot);
    return slot === 'standard' && !!state?.registered;
  }
  function renderFocus() {
    const state = snapshot.speaker_focus || {};
    const {enabled, registered, locked, busy, invalid} = state;
    const phase = state.slot && state.slot !== focusSlot ? 'idle' : state.phase;
    const dual = state.readings?.length === 2;
    for (const card of $$('[data-focus-card]')) {
      card.hidden = !state.visible;
      if (card.hidden) continue;
      const toggle = $('[data-focus-toggle]', card);
      toggle.closest('label').hidden = !registered || invalid;
      toggle.checked = !!enabled;
      toggle.disabled = locked || busy || (!enabled && !state.available);
      toggle.title = locked ? '停止变声后可调整' : enabled ? '关闭只听我说' : '开启只听我说';
      for (const button of $$('.focus-readings button', card)) {
        const dialect = button.dataset.focusOp === 'dialect';
        const stored = hasReading(state, dialect ? 'dialect' : 'standard');
        button.classList.toggle('registered', stored);
        $('span',button).textContent = stored ? (invalid ? '重新录入' : '已录 · 重录') : '＋ 录入';
        button.title = stored ? '重新录入或删除这份声纹' : dialect ? '用自己的方言说 9 秒，不限地区' : '用普通话说 9 秒';
        button.disabled = !!busy || (dialect && !!invalid);
      }
      $('[data-focus-count]',card).textContent = dual ? (enabled ? '双声纹自动匹配' : '已录两份') :
        registered ? '可补录另一种说法' : '每份 9 秒';
      card.classList.toggle('focus-enabled', !!enabled);
      const activity = enabled && snapshot.run.running ? state.activity : null;
      const status = {quiet:'等待说话', muted:'本段已过滤', reduced:'已压低音量', passed:'语音通过'}[activity];
      card.classList.toggle('focus-muted', activity === 'muted');
      card.classList.toggle('focus-quiet', activity === 'quiet');
      $('[data-focus-state]', card).textContent = busy ? '录入中' : invalid ? '需重新录入' :
        enabled ? (snapshot.run.running ? status || '正在过滤' : '已开启') : registered ? '已关闭' : '未录入';
      $('.focus-modes', card).hidden = !enabled || invalid;
      for (const button of $$('[data-focus-mode]', card)) {
        button.setAttribute('aria-pressed', String(button.dataset.focusMode === state.mode));
        button.disabled = !state.can_change_mode;
      }
      $('[data-focus-caption]', card).textContent = invalid ? state.message : enabled ?
        (state.mode === 'strict' ? '更强地过滤旁人，轻声和句尾可能被截断。' : '优先保留整句话，可能听到少量旁音。') :
        '可分别录入普通话和自己的方言，减少旁人干扰。';
    }
    const noise = $('[data-check=input_noise]');
    if (noise) {
      const hint = $('small', noise.closest('label'));
      hint.textContent = enabled ? '只听我说已接管，关闭后恢复' : '减少输入端的环境杂音';
      if (enabled) noise.checked = false;
    }
    if (!focusDialog.open) return;
    const op = name => $(`[data-focus-op="${name}"]`, focusDialog);
    const capturing = phase === 'capturing';
    const succeeded = phase === 'success' && focusStarted && !busy;
    const dialect = focusSlot === 'dialect';
    const label = dialect ? '方言' : '普通话';
    const stored = hasReading(state, focusSlot);
    const deleting = deletingFocus && stored && !busy;
    text('#focus-title', deleting ? '管理声纹' : succeeded ? label+'已录入' : (stored ? '重新录入' : '录入') + label);
    text('#focus-delete h3', invalid ? '删除无法读取的声纹文件？' : '删除'+label+'声纹？');
    text('#focus-delete p', dual ? '仅删除这份声纹，另一份仍可使用。' : '删除后会关闭只听我说。下次使用需要重新录入。');
    text('#focus-device', state.device || '尚未选择实体麦克风');
    text('#focus-guidance', dialect ? '请独自用平时的方言聊 9 秒。川渝话或其他地区的说法都可以，不用照着念。' :
      '请找个安静的地方，独自用平时打游戏的音量朗读 9 秒。');
    text('#focus-reading', dialect ? '用家乡话说说今天做了什么，再像平时打游戏一样，喊队友过来帮忙。' :
      '现在是我的声音。平时和朋友一起打游戏，我会用这样的音量说话。等大家准备好，我们就一起出发。');
    $('#focus-enrollment').hidden = deleting || succeeded;
    $('#focus-delete').hidden = !deleting;
    $('#focus-meter').hidden = !capturing;
    $('#focus-meter meter').value = state.level || 0;
    $('#focus-progress').hidden = !busy;
    $('#focus-progress').value = state.progress || 0;
    text('#focus-cue', {releasing:'正在停止变声，等待麦克风释放', preparing:'正在准备，请稍等', capturing:dialect ? '现在请说方言' : '现在请朗读', checking:'正在核对声纹', cancelling:'正在取消'}[phase] || '点击开始后再说话');
    text('#focus-time', capturing ? `剩余 ${Math.ceil((100-state.progress)*.09)} 秒` : busy ? '' : '9 秒');
    $('.focus-prompt', focusDialog).classList.toggle('capturing', capturing);
    const notice = focusNotice || (!busy && !deleting && (state.reason || (succeeded ? (dual ? '已开启只听我说，普通话和方言会自动匹配。' : state.message) + ' 现在可以开启耳返。' :
      state.can_stop_enroll ? '虚拟麦仍在变声。点击后将停止变声，麦克风释放后自动开始录入。' :
      phase === 'error' || phase === 'cancelled' || invalid ? state.message :
      stored ? '成功后只替换'+label+'这份声纹。取消或失败会保留原设置。' :
      registered ? '会保留已录的声音。请确保两份都是你本人，录完后自动匹配。' : '录入成功后会自动开启过滤。')));
    $('#focus-message').hidden = !notice;
    $('#focus-message').classList.toggle('warning', !!focusNotice || !!state.reason || phase === 'error' || invalid);
    text('#focus-message', notice || '');
    op('close').hidden = !!busy;
    op('forget').hidden = !stored || busy || deleting || succeeded;
    op('forget').disabled = !!locked;
    op('delete').hidden = !deleting;
    op('delete').disabled = !!locked;
    op('enroll').hidden = busy || deleting || succeeded;
    op('enroll').disabled = !(state.can_enroll || state.can_stop_enroll);
    op('enroll').textContent = state.can_stop_enroll ? (stored ? '停止变声并重新录入' : '停止变声并录入') :
      phase === 'error' ? '重试录入 · 9 秒' : stored ? '重新录入 · 9 秒' : '开始录入 · 9 秒';
    op('back').textContent = deleting ? '返回' : busy ? '取消录入' : succeeded ? '完成' : '关闭';
    op('back').disabled = phase === 'cancelling';
    op('back').classList.toggle('primary', !!succeeded);
  }
  function focusAction(operation) {
    focusNotice = '';
    if (operation === 'open' || operation === 'dialect') {
      focusSlot = operation === 'dialect' ? 'dialect' : 'standard';
      deletingFocus = focusStarted = false;
      if (!focusDialog.open) focusDialog.showModal();
      renderFocus(); modalState();
    } else if (operation === 'back' || operation === 'close') {
      if (snapshot?.speaker_focus?.busy) send('speaker_focus', {value:'cancel'});
      else if (deletingFocus) { deletingFocus = false; renderFocus(); }
      else focusDialog.close();
    } else if (operation === 'forget') {
      deletingFocus = true; renderFocus();
    } else if (operation === 'enroll' || operation === 'delete') {
      if (operation === 'delete' && !deletingFocus) return;
      focusStarted = operation === 'enroll';
      $(`[data-focus-op="${operation}"]`, focusDialog).disabled = true;
      const value = focusStarted && snapshot.speaker_focus.can_stop_enroll ? 'stop_enroll' : operation;
      send('speaker_focus', {value:focusSlot === 'dialect' ? value+'_dialect' : value});
    }
  }
  focusDialog.addEventListener('cancel', event => {
    event.preventDefault(); focusAction('back');
  });
  focusDialog.addEventListener('close', () => {
    // A queued close from the previous opening must not reset the new session.
    if (focusDialog.open) return;
    // Escape or a backdrop click can arrive before Qt's first busy snapshot.
    // Cancellation is ordered behind the request and idle cancellation is safe.
    if (focusStarted || snapshot?.speaker_focus?.busy) send('speaker_focus', {value:'cancel'});
    focusStarted = deletingFocus = false;
    focusNotice = '';
  });
  function renderSettings() {
    renderAudioScenes();
    $('#local-listen-output').hidden = !snapshot.local_listen;
    text('#execution-status', snapshot.execution);
    text('#gpu-status', snapshot.gpu);
    const quality = snapshot.quality;
    text('#quality-summary', quality ? `当前参数：${quality.component.toUpperCase()} · ${quality.precision === 'float32' ? 'FP32' : 'FP16'} · 上下文 ${quality.context} 秒` : '');
    const key = JSON.stringify([snapshot.components, snapshot.run.active]);
    if (key !== componentKey) {
      componentKey = key;
      $('#component-list').innerHTML = (snapshot.components || []).map(component => `<div><span><strong>${escape(component.name)}</strong><small>${component.available ? '本机已准备' : '尚未准备'}</small></span><button class="text-button" data-action="component_location" data-component-id="${escape(component.id)}" ${snapshot.run.active ? 'disabled' : ''}>定位组件</button></div>`).join('');
    }
    const appearance = snapshot.appearance;
    document.documentElement.dataset.theme = appearance.mode;
    document.documentElement.classList.toggle('reduced-motion', appearance.reduced);
    document.documentElement.classList.toggle('solid', appearance.solid);
    $$('[data-theme-mode]').forEach(el => el.setAttribute('aria-pressed', String(el.dataset.themeMode === appearance.mode)));
    $$('[data-appearance]').forEach(el => el.checked = !!appearance[el.dataset.appearance === 'reduced_motion' ? 'reduced' : 'solid']);
  }
  function renderAudioScenes() {
    const state = snapshot.audio_scenes || {};
    if (state.last_applied && JSON.stringify(state.last_applied) !== sceneAcknowledgement) {
      sceneAcknowledgement = JSON.stringify(state.last_applied);
      sceneDrafts.delete(state.last_applied.scene);
      sceneKey = '';
    }
    const busy = !!(state.busy || snapshot.run.active);
    text('#audio-scenes-status', state.message || (state.can_restore ? '已保留使用前的声音设置，可随时恢复。' : state.loaded ? '选择设备后，保存并应用场景。' : '点击“检测设备”，设置你的两套声音设备。'));
    const restore = $('[data-scene-operation=restore]');
    restore.disabled = busy || !state.can_restore;
    const legacy = $('#restore-route-button');
    legacy.hidden = !state.legacy_restore;
    legacy.disabled = busy;
    $('[data-scene-operation=refresh]').disabled = busy;
    const key = JSON.stringify([state.scenes, state.inputs, state.outputs, busy]);
    if (sceneKey === key) return;
    sceneKey = key;
    const rows = new Map((state.scenes || []).map(scene => [scene.id, scene]));
    const options = (devices, selected, placeholder) => `<option value="">${placeholder}</option>` +
      (selected && !(devices || []).some(d => d.id === selected) ? `<option selected disabled value="${escape(selected)}">先前设备未连接，请重新连接或选择</option>` : '') +
      (devices || []).map(d => `<option value="${escape(d.id)}"${d.id === selected ? ' selected' : ''}>${escape(d.name)}</option>`).join('');
    $('#audio-scenes').innerHTML = [['game', '游戏耳机', '游戏、语音通话'], ['daily', '日常扬声器', '显示器、音箱、播放器']].map(([id, title, subtitle]) => {
      const row = rows.get(id) || {};
      const draft = sceneDrafts.get(id) || row;
      return `<article class="audio-scene"><div class="scene-heading"><strong>${title}</strong><span class="chip${row.available ? ' ready' : ''}">${state.active_scene === id ? '已应用' : row.saved ? row.available ? '已保存' : '设备未连接' : '待设置'}</span></div><p class="field-hint">${subtitle}</p><label class="select-field">播放设备<select data-scene-id="${id}" data-scene-field="playback_endpoint_id" ${busy ? 'disabled' : ''}>${options(state.outputs, draft.playback_endpoint_id, '选择耳机 / 音箱')}</select></label><label class="select-field">实体麦克风<select data-scene-id="${id}" data-scene-field="input_endpoint_id" ${busy ? 'disabled' : ''}>${options(state.inputs, draft.input_endpoint_id, '选择原声麦克风')}</select></label><div class="button-row"><button class="button" data-scene-save="${id}" ${busy ? 'disabled' : ''}>保存并应用</button><button class="text-button" data-scene-apply="${id}" ${busy || !row.available ? 'disabled' : ''}>切换到此场景</button></div></article>`;
    }).join('');
  }
  function showPage(nextPage) {
    if (!(nextPage in pages)) nextPage = 'work';
    if (page !== nextPage) {
      pageScroll.set(page, $('#viewport').scrollTop);
      page = nextPage;
      $('#viewport').scrollTop = pageScroll.get(page) || 0;
    }
    const [eyebrow, title, description] = pages[nextPage];
    text('#page-eyebrow', eyebrow); text('#page-title', title); text('#page-description', description);
    $$('[data-page]').forEach(el => el.hidden = el.dataset.page !== nextPage);
    $$('[data-page-nav]').forEach(el => {
      const active = el.dataset.pageNav === nextPage;
      el.classList.toggle('selected', active);
      if (active) el.setAttribute('aria-current', 'page'); else el.removeAttribute('aria-current');
    });
  }
  function renderDetail(force = false) {
    const voice = voices.get(inspectedId);
    if (!voice || !$('#voice-dialog').open) return;
    const key = JSON.stringify([voice, snapshot.selected, snapshot.preview_state?.id, snapshot.preview_state?.phase, snapshot.run.active]);
    if (!force && key === detailKey) return;
    detailKey = key;
    const metadata = info(voice);
    $('#voice-detail').innerHTML = `<img class="detail-art" src="${escape(artwork(voice))}" alt="${escape(voice.name)}声纹图"><div class="detail-copy"><div class="detail-tags"><span class="chip">${escape(categoryOf(voice))}</span><span class="chip${voice.downloaded ? ' ready' : ''}">${voice.downloaded ? '本机可用' : '模型待准备'}</span></div><h2>${escape(voice.name)}</h2><p>${escape(metadata.description || voice.desc)}</p><div class="voice-tags">${tagsMarkup(voice)}</div><div class="detail-actions">${previewButton(voice, 'button')}<button class="primary" data-action="use" data-id="${escape(voice.id)}">${escape(useLabel(voice))}</button><button class="icon-button favorite-button" data-action="favorite" data-id="${escape(voice.id)}" aria-pressed="${!!voice.fav}" aria-label="${voice.fav ? '取消收藏' : '加入收藏'}">${icon('heart')}</button><button class="button" data-action="note" data-id="${escape(voice.id)}">私人备注</button>${voice.personal ? '<button class="text-button remove-voice" data-remove="'+escape(voice.id)+'">移除音色</button>' : ''}</div><p class="field-hint">${voice.kind==='reference' ? '试听播放你导入的参考录音。请打开耳返听实际转换结果。' : canPreview(voice) ? '试听是标准示例，实际效果随你的原声和调音变化。' : '此音色没有预录样本。选择音色后，戴上耳机开启耳返即可试听。'}</p><div class="detail-sources"><h3>音色资料与来源</h3><dl><div><dt>原始名称线索</dt><dd>${escape(metadata.source_name || (voice.aliases || [])[0] || '待补充')}</dd></div><div><dt>作者 / 上游项目</dt><dd>${escape(metadata.author || metadata.source_url || '尚待核实')}</dd></div><div><dt>音色许可记录</dt><dd>${escape(metadata.license || '尚待补充')}</dd></div><div><dt>资料状态</dt><dd>${escape(metadata.review_label || metadata.review_status || '待复核')}</dd></div><div><dt>配图</dt><dd>原创声纹视觉 · 对声音的抽象表达</dd></div></dl><p class="field-hint">原始归档名是查找来源的线索，不代表已确认的作者、人物身份或许可。</p></div></div>`;
    if (voice.personal) {
      const panel = $('#voice-detail .detail-sources');
      panel.innerHTML = '<h3>本机音色</h3><p>仅在这台电脑保存。移除时会删除应用中的副本，保留你选择的原文件。</p>';
    }
    icons();
  }
  function modalState() { send('modal_state', {value: $$('dialog[open]').length > 0}); }
  function inspectVoice(id) {
    if (!voices.has(id)) return;
    inspectedId = id;
    if (!$('#voice-dialog').open) $('#voice-dialog').showModal();
    renderDetail(true); modalState();
  }
  function editNote(id) {
    const voice = voices.get(id);
    if (!voice) return;
    noteId = id; pendingNote = null;
    text('#note-voice-name', voice.name);
    $('#voice-note').value = voice.note || '';
    text('#note-counter', `${$('#voice-note').value.length} / 160`);
    $('#save-note').disabled = false;
    $('#save-note').textContent = '保存备注';
    $('#note-dialog').showModal(); modalState();
    $('#voice-note').focus();
  }
  function acknowledgeNote() {
    if (!pendingNote) return;
    const voice = voices.get(pendingNote.id);
    if (voice?.note === pendingNote.value) {
      pendingNote = null; $('#note-dialog').close(); toast('备注已保存在本机。');
    }
  }
  function update(raw) {
    let data;
    try { data = typeof raw === 'string' ? JSON.parse(raw) : raw; } catch { toast('客户端状态无法读取，请重新打开。', true); return; }
    if (!data?.run || !Array.isArray(data.voices)) return;
    const previous = snapshot;
    snapshot = data; pendingRun = false;
    voices = new Map(data.voices.map(voice => [voice.id, voice]));
    showPage(data.page);
    text('#nav-voice-count', voices.size);
    text('#library-total', voices.size);
    text('#library-installed', data.voices.filter(voice => voice.downloaded).length);
    text('#library-status', data.model_status || '');
    $('#library-status').hidden = !data.model_status;
    $$('[data-version]').forEach(el => { if (el.textContent !== data.version) el.textContent = data.version; });
    renderHero(); renderControls(); renderReadiness(); renderRun(); renderSettings(); renderFocus(); renderPlayer();
    if (deletingFocus && hasReading(previous?.speaker_focus,focusSlot) && !hasReading(data.speaker_focus,focusSlot)) {
      deletingFocus = false; focusDialog.close(); toast(data.speaker_focus.message || '已删除这份声纹。');
    }
    if (page === 'library') renderLibrary();
    renderQuick(); renderDetail(); acknowledgeNote(); renderPerformance(); renderPersonal(previous);
    if (data.preview_state?.phase === 'failed' && (previous?.preview_state?.phase !== 'failed' || previous?.preview_state?.error !== data.preview_state.error)) toast(data.preview_state.error || '试听失败，请检查试听输出设备。', true);
    $('#boot-screen').hidden = true;
    window.sonaferryReady = true;
    if (bridge && !bridge.renderedOnce) { bridge.renderedOnce = true; bridge.rendered(); }
  }
  window.sonaferryReceive = update;

  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (personalAction(button)) return;
    if (button.hasAttribute('data-latency')) { send('combo',{key:'profile',value:Number(button.dataset.latency)}); return; }
    if (button.dataset.focusOp) { focusAction(button.dataset.focusOp); return; }
    if (button.dataset.focusMode) { send('speaker_focus', {value:button.dataset.focusMode}); return; }
    if (button.dataset.window) { send('window', {value:button.dataset.window}); return; }
    if (button.dataset.pageNav || button.dataset.open) {
      if ($('#voice-dialog').open) $('#voice-dialog').close();
      send('page', {value:button.dataset.pageNav || button.dataset.open}); return;
    }
    if (button.dataset.filter) { filter = button.dataset.filter; renderLibrary(); return; }
    if (button.dataset.category) { category = button.dataset.category; renderLibrary(); return; }
    if (button.dataset.themeMode) { send('appearance', {key:'mode', value:button.dataset.themeMode}); return; }
    if (button.dataset.voiceDirection) { send('voice_direction', {value:button.dataset.voiceDirection}); return; }
    if (button.dataset.engine) { send('voice_engine', {value:button.dataset.engine}); return; }
    if (button.dataset.sceneOperation) { send('audio_scene', {operation:button.dataset.sceneOperation}); return; }
    if (button.dataset.sceneApply) { send('audio_scene', {operation:'apply', scene:button.dataset.sceneApply}); return; }
    if (button.dataset.sceneSave) {
      const id = button.dataset.sceneSave, card = button.closest('.audio-scene');
      const values = Object.fromEntries($$('select[data-scene-field]', card).map(el => [el.dataset.sceneField, el.value]));
      if (!values.input_endpoint_id || !values.playback_endpoint_id) { toast('请先选择播放设备和实体麦克风。', true); return; }
      send('audio_scene', {operation:'save_apply', scene:id, ...values}); return;
    }
    if (button.dataset.local === 'close-dialog') { button.closest('dialog')?.close(); return; }
    if (button.dataset.local === 'clear-filters') { query = ''; filter = 'all'; category = 'all'; $('input[type=search]').value = ''; renderLibrary(); $('input[type=search]').focus(); return; }
    const action = button.dataset.action, id = button.dataset.id;
    if (!action) return;
    if (action === 'inspect') { inspectVoice(id); return; }
    if (action === 'note') { editNote(id); return; }
    if (action === 'favorite') { const voice = voices.get(id); if (voice) send('favorite', {id, value:!voice.fav}); return; }
    if (action === 'component_location') { send(action, {value:button.dataset.componentId}); return; }
    if (['use','preview','download'].includes(action)) {
      if (!voices.has(id)) return;
      if (action === 'use' && $('#voice-dialog').open) $('#voice-dialog').close();
      send(action, {id}); return;
    }
    if (action === 'run') {
      if (pendingRun) return;
      pendingRun = true; button.disabled = true;
      send(action);
      setTimeout(() => { if (pendingRun && snapshot) { pendingRun = false; renderRun(); } }, 1800);
      return;
    }
    send(action);
  });
  document.addEventListener('input', event => {
    const el = event.target;
    if (el.matches('input[type=search]')) { query = normalize(el.value); renderLibrary(); }
    if (el.dataset.slider) { updateRange(el); send('slider', {key:el.dataset.slider, value:Number(el.value)}); }
    if (el.id === 'voice-note') text('#note-counter', `${el.value.length} / 160`);
  });
  document.addEventListener('change', event => {
    const el = event.target;
    if (el.hasAttribute('data-focus-toggle')) {
      send('speaker_focus', {value:el.checked ? 'enable' : 'disable'}); return;
    }
    if (el.dataset.sceneField) {
      const card = el.closest('.audio-scene');
      sceneDrafts.set(el.dataset.sceneId, Object.fromEntries($$('select[data-scene-field]', card).map(select => [select.dataset.sceneField, select.value])));
    }
    if (el.dataset.combo) send('combo', {key:el.dataset.combo, value:Number(el.value)});
    if (el.dataset.check) send('check', {key:el.dataset.check, value:el.checked});
    if (el.dataset.appearance) send('appearance', {key:el.dataset.appearance, value:el.checked});
  });
  document.addEventListener('focusout', event => { if (event.target.dataset.slider && snapshot) renderControls(); });
  document.addEventListener('keydown', event => {
    if (event.key === '/' && page === 'library' && !event.target.matches('input,textarea,select') && !$$('dialog[open]').length) { event.preventDefault(); $('input[type=search]').focus(); }
  });
  $('#note-dialog form').addEventListener('submit', event => {
    if (event.submitter?.value !== 'save') return;
    event.preventDefault();
    const value = $('#voice-note').value.trim();
    if (value.length > 160) return;
    if (voices.get(noteId)?.note === value) { $('#note-dialog').close(); return; }
    pendingNote = {id:noteId, value};
    $('#save-note').disabled = true; $('#save-note').textContent = '正在保存…';
    send('note', pendingNote);
  });
  for (const dialog of $$('dialog')) {
    dialog.addEventListener('close', () => { modalState(); if (dialog.id === 'note-dialog') pendingNote = null; });
    dialog.addEventListener('click', event => {
      if (event.target !== dialog) return;
      const r = dialog.getBoundingClientRect();
      if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) {
        if (dialog === focusDialog && snapshot?.speaker_focus?.busy) return;
        if (dialog === importer && (submitting || snapshot?.personal?.phase === 'importing')) return;
        dialog.close();
      }
    });
  }
  const titlebar = $('#titlebar');
  titlebar.addEventListener('pointerdown', event => { if (event.button === 0 && !event.target.closest('button')) send('window', {value:'drag'}); });
  titlebar.addEventListener('dblclick', event => { if (!event.target.closest('button')) send('window', {value:'maximize'}); });
  document.addEventListener('pointerdown', event => {
    if (event.button !== 0 || $$('dialog[open]').length || snapshot?.maximized) return;
    const vertical = event.clientY < 5 ? 'top' : event.clientY > innerHeight - 5 ? 'bottom' : '';
    const horizontal = event.clientX < 5 ? 'left' : event.clientX > innerWidth - 5 ? 'right' : '';
    if (vertical || horizontal) { event.preventDefault(); event.stopPropagation(); send('resize', {value:[vertical,horizontal].filter(Boolean).join('_')}); }
  }, true);
  $('#meter-bars').innerHTML = Array.from({length:36}, (_, i) => `<b class="${i > 32 ? 'peak' : i > 27 ? 'warn' : ''}"></b>`).join('');
  icons();
  if (globalThis.qt?.webChannelTransport && globalThis.QWebChannel) {
    new QWebChannel(qt.webChannelTransport, channel => {
      bridge = channel.objects.studio;
      bridge.stateChanged.connect(update);
      bridge.notice.connect(message => {
        if (focusDialog.open) {
          focusNotice = message;
          renderFocus();
          return;
        }
        if (importer.open) {
          submitting=false;
          editImport();
          $('#import-feedback').hidden = false;
          $('#import-feedback').classList.add('error');
          text('#import-feedback',message);
          return;
        }
        if (pendingNote) {
          pendingNote = null; $('#save-note').disabled = false; $('#save-note').textContent = '重试保存';
          text('#note-counter', message);
        }
        toast(message, /失败|无效|不可|无法|错误|请先|未保存|超出/.test(message));
      });
      bridge.initialize();
    });
  } else {
    text('#boot-status', '请从 SonaFerry 桌面客户端打开。此页面需要本机音频服务。');
  }
})();
