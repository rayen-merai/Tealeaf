(function () {
  'use strict';

  // Remember the browser timezone so "today" and the history use the user's own days
  try {
    var tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (tz && document.cookie.indexOf('tz=' + tz) === -1) {
      document.cookie = 'tz=' + tz + '; path=/; max-age=31536000; SameSite=Lax';
    }
  } catch (e) {}

  var shell = document.querySelector('.container');
  var contentScroll = document.querySelector('.content');
  var headerScroll = document.querySelector('#chat') || contentScroll;
  if (shell && shell.classList.contains('chatbot-header') && document.querySelector('.page-head')) {
    function updateHeaderSize() {
      shell.classList.toggle('header-compact', (headerScroll && headerScroll.scrollTop > 24) || window.scrollY > 24);
    }
    if (headerScroll) headerScroll.addEventListener('scroll', updateHeaderSize, { passive: true });
    window.addEventListener('scroll', updateHeaderSize, { passive: true });
    updateHeaderSize();
  }

  function pad(n) { return String(n).padStart(2, '0'); }

  // ---------------------------------------------------------------- big clock
  var clock = document.getElementById('bigclock');
  var dateEl = document.getElementById('bigdate');
  function tick() {
    var d = new Date();
    if (clock) clock.innerHTML = pad(d.getHours()) + ':' + pad(d.getMinutes()) + '<span class="sec">:' + pad(d.getSeconds()) + '</span>';
    if (dateEl) dateEl.textContent = d.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
  }
  if (clock) { tick(); setInterval(tick, 1000); }

  // ---------------------------------------------------------------- bell
  var beep = document.getElementById('beep');
  function beepOn() { try { return localStorage.getItem('beep') !== '0'; } catch (e) { return true; } }
  if (beep) {
    beep.checked = beepOn();
    beep.addEventListener('change', function () { try { localStorage.setItem('beep', beep.checked ? '1' : '0'); } catch (e) {} });
  }
  function bell() {
    if (!beepOn()) return;
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      var ctx = new Ctx();
      [660, 880].forEach(function (freq, i) {
        var o = ctx.createOscillator(), g = ctx.createGain();
        o.type = 'sine'; o.frequency.value = freq;
        g.gain.setValueAtTime(0.0001, ctx.currentTime + i * 0.35);
        g.gain.exponentialRampToValueAtTime(0.25, ctx.currentTime + i * 0.35 + 0.03);
        g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + i * 0.35 + 1.1);
        o.connect(g); g.connect(ctx.destination);
        o.start(ctx.currentTime + i * 0.35); o.stop(ctx.currentTime + i * 0.35 + 1.2);
      });
    } catch (e) { /* browsers may block sound until the page was clicked: that is fine */ }
  }

  // ---------------------------------------------------------------- countdown
  var ring = document.getElementById('ring');
  if (ring) {
    var countEl = document.getElementById('count');
    var total = parseFloat(ring.dataset.total);
    var phase = ring.dataset.phase === 'focus' ? 'Focus' : 'Break';
    var endAt = Date.now() + parseFloat(ring.dataset.remaining) * 1000;
    var finished = false;
    var baseTitle = document.title;
    function draw() {
      var left = Math.max(0, (endAt - Date.now()) / 1000);
      var s = Math.ceil(left);
      var text = pad(Math.floor(s / 60)) + ':' + pad(s % 60);
      countEl.textContent = text;
      ring.style.setProperty('--p', (100 * (1 - left / total)).toFixed(2));
      document.title = '(' + text + ') ' + phase + ' · ' + (document.body.dataset.app || '');
      if (left <= 0 && !finished) {
        finished = true;
        bell();
        document.title = 'Time is up · ' + (document.body.dataset.app || '');
        setTimeout(function () { location.reload(); }, 1500); // the server records it and moves to the next step
      }
    }
    draw();
    setInterval(draw, 250);
  }

  // ---------------------------------------------------------------- windows (<dialog>)
  document.querySelectorAll('[data-open]').forEach(function (b) {
    b.addEventListener('click', function () {
      var d = document.getElementById(b.dataset.open);
      if (d && d.showModal) { d.showModal(); var first = d.querySelector('input:not([type=hidden])'); if (first) first.focus(); }
    });
  });
  document.querySelectorAll('dialog.modal').forEach(function (d) {
    d.addEventListener('click', function (e) { if (e.target === d) d.close(); });          // click outside closes
    d.querySelectorAll('[data-close]').forEach(function (b) { b.addEventListener('click', function () { d.close(); }); });
  });

  // ---------------------------------------------------------------- confirm on delete
  document.querySelectorAll('form[data-confirm]').forEach(function (f) {
    f.addEventListener('submit', function (e) { if (!window.confirm(f.dataset.confirm)) e.preventDefault(); });
  });

  // ---------------------------------------------------------------- notes (autosave)
  var notes = document.getElementById('notes');
  if (notes) {
    var state = document.getElementById('notes-state'), timer = null;
    notes.addEventListener('input', function () {
      state.textContent = 'Saving...';
      clearTimeout(timer);
      timer = setTimeout(function () {
        fetch(notes.dataset.save, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ notes: notes.value }) })
          .then(function (r) { state.textContent = r.ok ? 'Saved.' : 'Could not save.'; })
          .catch(function () { state.textContent = 'Could not save.'; });
      }, 700);
    });
  }

  // ---------------------------------------------------------------- documents page: refresh while files are being read
  var busy = document.querySelector('[data-refresh]');
  if (busy) setTimeout(function () { location.reload(); }, parseInt(busy.dataset.refresh, 10));

  // ---------------------------------------------------------------- document viewer window
  var docDialog = document.getElementById('doc-dialog');
  if (docDialog) {
    var dBody = document.getElementById('doc-body'), dFind = document.getElementById('doc-find'), dCount = document.getElementById('doc-count');
    var dFrame = document.getElementById('doc-frame'), dOrig = document.getElementById('doc-original');
    var dPages = [];   // [{box, text}]
    function mk(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; }
    function paint(box, text, q) {            // textContent only: a document can never inject HTML
      box.textContent = '';
      if (!q) { box.textContent = text; return 0; }
      var low = text.toLowerCase(), i = 0, hits = 0, at;
      while ((at = low.indexOf(q, i)) !== -1) {
        box.appendChild(document.createTextNode(text.slice(i, at)));
        box.appendChild(mk('mark', null, text.slice(at, at + q.length)));
        i = at + q.length; hits++;
      }
      box.appendChild(document.createTextNode(text.slice(i)));
      return hits;
    }
    function find() {
      var q = dFind.value.trim().toLowerCase(), total = 0, first = null;
      dPages.forEach(function (p) {
        var n = paint(p.body, p.text, q);
        total += n; p.box.classList.toggle('dim', !!q && n === 0);
        if (n && !first) first = p.box;
      });
      dCount.textContent = q ? (total + (total === 1 ? ' match' : ' matches')) : '';
      if (first) first.scrollIntoView({ block: 'nearest' });
    }
    dFind.addEventListener('input', find);
    var dOrigUrl = null;
    dOrig.addEventListener('click', function () {
      var showing = !dFrame.hidden;
      if (!showing && dOrigUrl && !dFrame.getAttribute('src')) dFrame.src = dOrigUrl;
      dFrame.hidden = showing; dBody.hidden = !showing;
      dOrig.textContent = showing ? 'Show original PDF' : 'Show text';
    });
    docDialog.addEventListener('close', function () { dFrame.removeAttribute('src'); dFrame.hidden = true; dBody.hidden = false; });
    document.querySelectorAll('.doc-open').forEach(function (b) {
      b.addEventListener('click', function () {
        document.getElementById('doc-title').textContent = b.textContent;
        dBody.textContent = 'Opening...'; dFind.value = ''; dCount.textContent = ''; dPages = [];
        dOrig.hidden = true; dOrigUrl = null; dOrig.textContent = 'Show original PDF'; dFrame.removeAttribute('src'); dFrame.hidden = true; dBody.hidden = false;
        docDialog.showModal();
        fetch(b.dataset.url, { credentials: 'same-origin' })
          .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, body: j }; }); })
          .then(function (res) {
            dBody.textContent = '';
            if (!res.ok) { dBody.textContent = res.body.error || 'Could not open this document.'; return; }
            var d = res.body, many = d.pages.length > 1;
            d.pages.forEach(function (p) {
              var box = mk('section', 'doc-page');
              if (many) box.appendChild(mk('h4', null, d.unit + ' ' + p.n));
              var body = mk('div', 'doc-text'); body.textContent = p.text; box.appendChild(body);
              dBody.appendChild(box); dPages.push({ box: box, body: body, text: p.text });
            });
            if (d.truncated) dBody.appendChild(mk('p', 'hint', 'This document is very long. Only the first part is shown here; download it to read the rest.'));
            dOrigUrl = d.original; dOrig.hidden = !d.original;
            dBody.scrollTop = 0;
          })
          .catch(function () { dBody.textContent = 'The server did not answer. Try again.'; });
      });
    });
  }

  // ---------------------------------------------------------------- assistant chat
  var chat = document.getElementById('chat');
  var form = document.getElementById('chat-form');
  if (chat && form) {
    var input = document.getElementById('q'), send = document.getElementById('send');
    var searchDocuments = document.getElementById('use-documents');

    function el(tag, cls, text) {
      var n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text !== undefined) n.textContent = text;   // textContent: model output is never treated as HTML
      return n;
    }
    function addMessage(role, text, cls) {
      var empty = document.getElementById('chat-empty');
      if (empty) empty.remove();
      var box = el('div', 'msg ' + role + (cls ? ' ' + cls : ''));
      box.appendChild(el('div', 'who', role === 'user' ? 'You' : 'Assistant'));
      box.appendChild(el('div', 'text', text));
      chat.appendChild(box);
      chat.scrollTop = chat.scrollHeight;
      return box;
    }
    function addSources(box, sources) {
      if (!sources || !sources.length) return;
      var d = el('details'); d.appendChild(el('summary', null, 'Sources (' + sources.length + ')'));
      sources.forEach(function (s) {
        var c = el('div', 'src'), head = el('div', 'src-head');
        head.appendChild(el('strong', null, s.source)); head.appendChild(el('span', null, 'page ' + s.page));
        var m = el('div', 'match'), i = el('i'); i.style.width = Math.round(s.match * 100) + '%'; m.appendChild(i);
        c.appendChild(head); c.appendChild(m); c.appendChild(el('p', null, s.text));
        d.appendChild(c);
      });
      box.appendChild(d);
    }
    window.addEventListener('load', function () { chat.scrollTop = chat.scrollHeight; });

    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); }
    });
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var q = input.value.trim();
      if (!q) return;
      var useDocuments = !!(searchDocuments && searchDocuments.checked);
      if (searchDocuments) searchDocuments.checked = false;
      addMessage('user', q);
      input.value = '';
      send.disabled = true;
      var waiting = addMessage('assistant', useDocuments ? 'Searching your documents...' : 'Thinking...', 'pending');
      fetch(chat.dataset.url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ message: q, use_documents: useDocuments }) })
        .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, body: j }; }); })
        .then(function (res) {
          waiting.remove();
          if (res.ok) addSources(addMessage('assistant', res.body.answer), res.body.sources);
          else addMessage('assistant', res.body.error || 'Something went wrong.', 'error');
        })
        .catch(function () { waiting.remove(); addMessage('assistant', 'The server did not answer. Try again.', 'error'); })
        .finally(function () { send.disabled = false; input.focus(); });
    });
  }
})();
