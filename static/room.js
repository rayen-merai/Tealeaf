/* Room page: chat, YouTube in sync, voice / video / screen share (WebRTC, one connection per pair of people). */
(function () {
  'use strict';
  var cfg = JSON.parse(document.getElementById('room-config').textContent);
  var socket = io();                 // same origin; session cookie authenticates us
  var mySid = null;
  var peers = {};                    // sid -> {name, media, pc, polite, makingOffer, ignoreOffer, senders:{}, streams:{}}
  var local = { mic: null, cam: null, screen: null };
  var $ = function (id) { return document.getElementById(id); };

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;     // everything from other people goes in through textContent
    return n;
  }

  // a round picture, or the first letter on the person's own colour (same look as the server-made ones)
  function avatarEl(uid, name, url, size) {
    var a = el('span', 'av ' + (size || 'sm'));
    a.style.setProperty('--h', String(((uid || 0) * 47) % 360));
    if (url) { var img = document.createElement('img'); img.alt = ''; img.src = url; a.appendChild(img); }
    else a.appendChild(el('span', 'av-letter', (name || '?').charAt(0).toUpperCase()));
    return a;
  }

  // ------------------------------------------------------------------ theater tabs (video / screens and cameras) and the side panel
  var mainEl = $('r-main'), tv = $('room-app');
  var channels = document.querySelectorAll('.channel');
  function showView(v) {
    mainEl.setAttribute('data-view', v);
    Array.prototype.forEach.call(channels, function (c) {
      var on = c.getAttribute('data-view') === v;
      c.classList.toggle('on', on);
      if (on) c.querySelector('.ch-dot').hidden = true;
    });
  }
  Array.prototype.forEach.call(channels, function (c) { c.addEventListener('click', function () { showView(c.getAttribute('data-view')); }); });

  var sideTabs = document.querySelectorAll('.side-tab'), sideToggle = $('side-toggle');
  var sideDot = sideToggle.querySelector('.ch-dot');
  function sideOpen() { return tv.getAttribute('data-side') === 'open'; }
  function showSide(tab) {
    tv.setAttribute('data-tab', tab);
    Array.prototype.forEach.call(sideTabs, function (t) {
      var on = t.getAttribute('data-side') === tab;
      t.classList.toggle('on', on);
      if (on) t.querySelector('.ch-dot').hidden = true;
    });
    if (tab === 'chat') msgs.scrollTop = msgs.scrollHeight;
    if (sideOpen() && tab === 'chat') sideDot.hidden = true;
  }
  function setSide(open) {
    tv.setAttribute('data-side', open ? 'open' : 'closed');
    sideToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open && tv.getAttribute('data-tab') === 'chat') { sideDot.hidden = true; msgs.scrollTop = msgs.scrollHeight; }
  }
  sideToggle.addEventListener('click', function () { setSide(!sideOpen()); });
  Array.prototype.forEach.call(sideTabs, function (t) { t.addEventListener('click', function () { showSide(t.getAttribute('data-side')); }); });
  $('side-close').addEventListener('click', function () { setSide(false); });

  function ping(v) {                      // something happened where you are not looking
    if (v === 'chat') {
      if (sideOpen() && tv.getAttribute('data-tab') === 'chat') return;
      sideDot.hidden = false;
      Array.prototype.forEach.call(sideTabs, function (t) { if (t.getAttribute('data-side') === 'chat') t.querySelector('.ch-dot').hidden = false; });
      return;
    }
    if (mainEl.getAttribute('data-view') === v) return;
    Array.prototype.forEach.call(channels, function (c) { if (c.getAttribute('data-view') === v) c.querySelector('.ch-dot').hidden = false; });
  }

  // the "..." menu closes when you click elsewhere
  document.addEventListener('click', function (e) { var m = document.querySelector('.r-menu[open]'); if (m && !m.contains(e.target)) m.removeAttribute('open'); });

  // ------------------------------------------------------------------ chat
  var msgs = $('room-msgs'), roomForm = $('room-form'), roomInput = $('room-input');
  function addChat(m) {
    var row = el('div', 'rmsg'), body = el('div', 'rmsg-body');
    row.appendChild(avatarEl(m.uid, m.name, m.avatar, 'sm'));
    body.appendChild(el('b', null, m.name)); body.appendChild(document.createTextNode(' ')); body.appendChild(el('span', null, m.text));
    row.appendChild(body);
    msgs.appendChild(row);
    msgs.scrollTop = msgs.scrollHeight;
  }
  msgs.scrollTop = msgs.scrollHeight;
  function sys(text) { msgs.appendChild(el('div', 'rsys', text)); msgs.scrollTop = msgs.scrollHeight; }
  roomForm.addEventListener('submit', function (e) {
    e.preventDefault();
    var t = roomInput.value.trim();
    if (!t) return;
    socket.emit('chat', { text: t });
    roomInput.value = '';
  });
  socket.on('chat', function (m) { addChat(m); if (m.uid !== cfg.meId) ping('chat'); });
  socket.on('notice', function (m) { note(m.error); });

  var noteTimer = null;
  function note(text) {
    var n = $('call-note'); if (!n) return;
    n.textContent = text; n.classList.add('warn');
    clearTimeout(noteTimer);
    noteTimer = setTimeout(function () { n.classList.remove('warn'); }, 6000);
  }

  // ------------------------------------------------------------------ who is here
  var ICONS = {
    mic: '<svg viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>',
    cam: '<svg viewBox="0 0 24 24"><rect x="3" y="6" width="12" height="12" rx="3"/><path d="M15 10.5l6-3v9l-6-3"/></svg>',
    screen: '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg>'
  };
  function addToRoster(p) {                // somebody joined after this page was loaded: they are not in the list yet
    var list = $('roster');
    if (!p.uid || list.querySelector('li[data-uid="' + p.uid + '"]')) return;
    var li = el('li'), a = el('a', 'who-link'), wrap = el('span', 'av-wrap'), names = el('span', 'who-names');
    li.setAttribute('data-uid', p.uid);
    a.href = '/u/' + encodeURIComponent(p.username || ''); a.target = '_blank'; a.rel = 'noopener';
    wrap.appendChild(avatarEl(p.uid, p.name, p.avatar, 'sm')); wrap.appendChild(el('i', 'status'));
    names.appendChild(el('b', null, p.name)); names.appendChild(el('small', null, '@' + (p.username || '')));
    a.appendChild(wrap); a.appendChild(names); li.appendChild(a); list.appendChild(li);
    var title = $('members-count');
    if (title) title.textContent = 'Members \u2014 ' + list.children.length;
  }
  function renderPeople() {
    var box = $('people');
    box.textContent = '';
    function chip(uid, name, avatar, media, me) {
      var c = el('span', 'chip' + (me ? ' me' : ''));
      c.appendChild(avatarEl(uid, name, avatar, 'xs'));
      c.appendChild(el('span', 'chip-name', name + (me ? ' (you)' : '')));
      ['mic', 'cam', 'screen'].forEach(function (k) {
        if (media && media[k]) {
          var i = el('i', 'ico ' + k); i.innerHTML = ICONS[k];                      // fixed markup of our own, no user text
          i.appendChild(el('span', 'sr', k === 'screen' ? 'screen' : k)); c.appendChild(i);
        }
      });
      box.appendChild(c);
    }
    chip(cfg.meId, cfg.me, cfg.meAvatar, myMedia(), true);
    Object.keys(peers).forEach(function (sid) { var p = peers[sid]; chip(p.uid, p.name, p.avatar, p.media, false); });
    renderRoster();
  }
  function renderRoster() {                // green dot for everyone who has the room open right now
    var here = {}; here[cfg.meId] = true;
    Object.keys(peers).forEach(function (sid) { here[peers[sid].uid] = true; addToRoster(peers[sid]); });
    var items = document.querySelectorAll('#roster li'), online = [], offline = [];
    Array.prototype.forEach.call(items, function (li) {
      var on = !!here[li.getAttribute('data-uid')];
      li.classList.toggle('online', on);
    });
    var oc = $('online-count'); if (oc) oc.textContent = String(Object.keys(here).length) + ' here now';
  }
  function myMedia() {
    return { mic: !!local.mic, cam: !!local.cam, screen: !!local.screen,
             streams: { cam: local.cam ? local.cam.id : undefined, screen: local.screen ? local.screen.id : undefined } };
  }

  socket.on('connect', function () { socket.emit('join', { room: cfg.room }); });
  socket.on('fatal', function (m) { $('people').textContent = m.error; note(m.error); });
  showView('watch'); showSide('chat'); setSide(window.innerWidth > 900);
  socket.on('closed', function () { alert('The owner deleted this room.'); location.href = '/rooms'; });
  socket.on('joined', function (m) {
    mySid = m.sid;
    Object.keys(peers).forEach(closePeer);            // a reconnect starts from a clean slate
    peers = {};
    m.peers.forEach(function (p) { addPeer(p.sid, p.name, p.media, p.uid, p.avatar, p.username); });
    renderPeople();
    applyRemoteYT(m.yt, true);
    if (hasLocal()) Object.keys(peers).forEach(shareWith);
  });
  socket.on('peer_joined', function (p) {
    addPeer(p.sid, p.name, p.media, p.uid, p.avatar, p.username);
    renderPeople();
    if (hasLocal()) shareWith(p.sid);
    note(p.name + ' joined the room.'); sys(p.name + ' joined the room.');
  });
  socket.on('peer_left', function (m) {
    var p = peers[m.sid];
    closePeer(m.sid); delete peers[m.sid];
    renderPeople(); renderStage();
    if (p) { note(p.name + ' left the room.'); sys(p.name + ' left the room.'); }
  });
  socket.on('peer_media', function (m) {
    if (!peers[m.sid]) return;
    peers[m.sid].media = m.media;
    renderPeople(); renderStage();
  });

  function addPeer(sid, name, media, uid, avatar, username) {
    peers[sid] = { name: name, uid: uid, avatar: avatar, username: username, media: media || {}, pc: null, polite: mySid < sid, makingOffer: false,
                   ignoreOffer: false, senders: {}, streams: {} };
  }
  function hasLocal() { return !!(local.mic || local.cam || local.screen); }

  // ------------------------------------------------------------------ WebRTC ("perfect negotiation")
  function getPC(sid) {
    var p = peers[sid];
    if (p.pc) return p.pc;
    var pc = new RTCPeerConnection({ iceServers: cfg.ice });
    p.pc = pc;
    pc.onicecandidate = function (e) { if (e.candidate) socket.emit('rtc', { to: sid, data: { candidate: e.candidate } }); };
    pc.onnegotiationneeded = function () {
      p.makingOffer = true;
      Promise.resolve().then(function () { return pc.setLocalDescription(); })
        .then(function () { socket.emit('rtc', { to: sid, data: { description: pc.localDescription } }); })
        .catch(function (err) { console.warn('negotiation', err); })
        .then(function () { p.makingOffer = false; });
    };
    pc.ontrack = function (e) {
      var stream = e.streams[0];
      if (!stream) return;
      p.streams[stream.id] = stream;
      stream.onremovetrack = function () { if (!stream.getTracks().length) { delete p.streams[stream.id]; renderStage(); } };
      e.track.onended = function () { renderStage(); };
      renderStage();
    };
    pc.onconnectionstatechange = function () {
      if (pc.connectionState === 'failed') note('Could not connect to ' + p.name + '. A strict network may need a TURN server (see README).');
    };
    return pc;
  }
  function closePeer(sid) {
    var p = peers[sid];
    if (p && p.pc) { try { p.pc.close(); } catch (e) {} p.pc = null; }
  }
  socket.on('rtc', function (m) {
    var p = peers[m.from];
    if (!p) return;
    var pc = getPC(m.from), data = m.data || {};
    var work = Promise.resolve();
    if (data.description) {
      var d = data.description;
      var collision = d.type === 'offer' && (p.makingOffer || pc.signalingState !== 'stable');
      p.ignoreOffer = !p.polite && collision;
      if (p.ignoreOffer) return;
      work = pc.setRemoteDescription(d).then(function () {
        if (d.type === 'offer') {
          return pc.setLocalDescription().then(function () {
            socket.emit('rtc', { to: m.from, data: { description: pc.localDescription } });
          });
        }
      });
    } else if (data.candidate) {
      work = pc.addIceCandidate(data.candidate).catch(function (err) { if (!p.ignoreOffer) console.warn('ice', err); });
    }
    work.catch(function (err) { console.warn('signal', err); });
  });

  function addStreamTo(sid, stream) {
    var p = peers[sid], pc = getPC(sid);
    stream.getTracks().forEach(function (t) {
      if (p.senders[t.id]) return;
      p.senders[t.id] = pc.addTrack(t, stream);
    });
  }
  function removeStreamFrom(sid, stream) {
    var p = peers[sid];
    if (!p || !p.pc) return;
    stream.getTracks().forEach(function (t) {
      var s = p.senders[t.id];
      if (s) { try { p.pc.removeTrack(s); } catch (e) {} delete p.senders[t.id]; }
    });
  }
  function shareWith(sid) {
    ['mic', 'cam', 'screen'].forEach(function (k) { if (local[k]) addStreamTo(sid, local[k]); });
  }

  // ------------------------------------------------------------------ my microphone, camera, screen
  var buttons = { mic: $('btn-mic'), cam: $('btn-cam'), screen: $('btn-screen') };
  function paintButtons() {
    Object.keys(buttons).forEach(function (k) {
      var on = !!local[k];
      buttons[k].classList.toggle('on', on);
      buttons[k].setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }
  function announce() { socket.emit('media', myMedia()); paintButtons(); renderPeople(); renderStage(); }

  function stopKind(kind) {
    var s = local[kind];
    if (!s) return;
    Object.keys(peers).forEach(function (sid) { removeStreamFrom(sid, s); });
    s.getTracks().forEach(function (t) { t.onended = null; t.stop(); });
    local[kind] = null;
    announce();
  }
  function startKind(kind) {
    if (!navigator.mediaDevices) { note('Your browser blocks camera and microphone on this address. Use https:// or http://localhost.'); return; }
    var req;
    if (kind === 'mic') req = navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    else if (kind === 'cam') req = navigator.mediaDevices.getUserMedia({ video: { width: { ideal: 640 }, height: { ideal: 360 } } });
    else req = navigator.mediaDevices.getDisplayMedia({ video: true, audio: true });
    req.then(function (stream) {
      local[kind] = stream;
      if (kind !== 'mic') showView('voice');
      stream.getTracks().forEach(function (t) { t.onended = function () { if (local[kind] === stream) stopKind(kind); }; });
      Object.keys(peers).forEach(function (sid) { addStreamTo(sid, stream); });
      announce();
    }).catch(function (err) {
      var msg = { NotAllowedError: 'Permission was denied. Allow it in the address bar, then try again.',
                  NotFoundError: 'No ' + (kind === 'mic' ? 'microphone' : 'camera') + ' was found.',
                  NotReadableError: 'That device is busy in another app.' }[err.name];
      note(msg || ('Could not start: ' + err.name));
    });
  }
  Object.keys(buttons).forEach(function (k) {
    buttons[k].addEventListener('click', function () { if (local[k]) stopKind(k); else startKind(k); });
  });
  if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) buttons.screen.disabled = true;
  window.addEventListener('beforeunload', function () { ['mic', 'cam', 'screen'].forEach(function (k) { if (local[k]) local[k].getTracks().forEach(function (t) { t.stop(); }); }); });

  // ------------------------------------------------------------------ tiles
  var stage = $('stage'), tiles = {};     // key -> {box, video}
  function wantsKind(p, kind) { var m = p.media; return !m || m.cam === undefined ? true : !!m[kind]; }   // unknown yet: show
  function streamKind(p, stream) {
    var m = p.media || {}, ids = m.streams || {};
    if (ids.screen === stream.id) return 'screen';
    if (ids.cam === stream.id) return 'cam';
    return stream.getVideoTracks().length ? 'cam' : 'audio';
  }
  function tile(key, label, stream, muted) {
    var t = tiles[key];
    if (!t) {
      var box = el('figure', 'tile'), v = document.createElement('video');
      v.autoplay = true; v.playsInline = true;
      box.appendChild(v); box.appendChild(el('figcaption', null, label));
      t = tiles[key] = { box: box, video: v };
      stage.appendChild(box);
    }
    t.seen = true;
    t.box.querySelector('figcaption').textContent = label;
    if (t.video.srcObject !== stream) t.video.srcObject = stream;
    t.video.muted = !!muted;
    var pr = t.video.play(); if (pr && pr.catch) pr.catch(function () { t.box.classList.add('tap'); });
  }
  function renderStage() {
    Object.keys(tiles).forEach(function (k) { tiles[k].seen = false; });
    if (local.cam) tile('me-cam', 'You', local.cam, true);
    if (local.screen) tile('me-screen', 'Your screen', local.screen, true);
    Object.keys(peers).forEach(function (sid) {
      var p = peers[sid];
      Object.keys(p.streams).forEach(function (id) {
        var s = p.streams[id], kind = streamKind(p, s);
        var live = s.getTracks().some(function (t) { return t.readyState === 'live'; });
        if (!live) return;
        if (kind === 'audio') { tile(sid + ':' + id, p.name, s, false); tiles[sid + ':' + id].box.classList.add('audio-only'); return; }
        if (!wantsKind(p, kind)) return;
        tile(sid + ':' + id, kind === 'screen' ? p.name + "'s screen" : p.name, s, false);
        tiles[sid + ':' + id].box.classList.toggle('screen', kind === 'screen');
      });
    });
    Object.keys(tiles).forEach(function (k) {
      if (!tiles[k].seen) { tiles[k].video.srcObject = null; tiles[k].box.remove(); delete tiles[k]; }
    });
    stage.hidden = Object.keys(tiles).filter(function (k) { return !tiles[k].box.classList.contains('audio-only'); }).length === 0;
    $('stage-empty').hidden = !stage.hidden;
    if (!stage.hidden && Object.keys(tiles).some(function (k) { return k.indexOf('me-') !== 0; })) ping('voice');
  }
  document.addEventListener('click', function () {            // browsers may hold back sound until the first click
    Object.keys(tiles).forEach(function (k) { var t = tiles[k]; if (t.box.classList.contains('tap')) { t.box.classList.remove('tap'); t.video.play().catch(function () {}); } });
  });

  // ------------------------------------------------------------------ YouTube together
  var player = null, playerReady = false, pending = null, current = { video: null, playing: false };
  var ytLoading = false;
  function loadYTApi(cb) {
    if (window.YT && window.YT.Player) return cb();
    if (ytLoading) { var iv = setInterval(function () { if (window.YT && window.YT.Player) { clearInterval(iv); cb(); } }, 200); return; }
    ytLoading = true;
    var prev = window.onYouTubeIframeAPIReady;
    window.onYouTubeIframeAPIReady = function () { if (prev) prev(); cb(); };
    var s = document.createElement('script'); s.src = 'https://www.youtube.com/iframe_api'; document.head.appendChild(s);
  }
  // Our own play/pause/seek calls make the YouTube player report state changes too. We must not send those back to
  // everyone (that would be an endless echo), but a real click by the user a moment later must still go through.
  // So we only ignore the exact states our own call is about to cause, for a short time.
  var mute = {};
  function expect(states, ms) { var until = Date.now() + (ms || 1500); states.forEach(function (st) { mute[st] = until; }); }
  function muted(st) {            // each expected event is used up once, so it can never swallow a later real click
    var hit = mute[st] && Date.now() < mute[st];
    delete mute[st];
    return hit;
  }
  var lastTime = 0, lastTick = 0;
  function markTime(t) { lastTime = t; lastTick = Date.now(); }      // "the player is supposed to be at t now": our own jumps are not the user's
  function ensurePlayer(videoId, start, autoplay) {
    $('yt-frame').hidden = false;
    loadYTApi(function () {
      if (player) { markTime(start); expect(autoplay ? [1] : [1, 2]); player.loadVideoById({ videoId: videoId, startSeconds: start }); if (!autoplay) setTimeout(function () { player.pauseVideo(); }, 400); return; }
      markTime(start);
      if (autoplay) expect([1], 2500);
      player = new YT.Player('yt-player', {
        videoId: videoId, width: '100%', height: '100%',
        playerVars: { playsinline: 1, rel: 0, start: Math.floor(start), autoplay: autoplay ? 1 : 0 },
        events: {
          onReady: function () { playerReady = true; if (pending) { var s = pending; pending = null; applyRemoteYT(s, false); } },
          onStateChange: onPlayerState,
          onError: function () { $('yt-note').textContent = 'YouTube could not play this video (it may block embedding).'; }
        }
      });
    });
  }
  function ytNow() { try { return player.getCurrentTime() || 0; } catch (e) { return 0; } }
  function applyRemoteYT(s, first) {
    if (!s) return;
    if (!s.video) {
      current = { video: null, playing: false };
      if (player && playerReady) { try { player.stopVideo(); } catch (e) {} markTime(0); }
      $('yt-frame').hidden = true;
      $('yt-note').textContent = 'Nobody is watching anything yet. Everyone in the room can play, pause and skip.';
      return;
    }
    $('yt-note').textContent = s.by ? (s.by + ' controls the video right now. Everyone can play, pause and skip.') : 'Everyone can play, pause and skip.';
    if (!player) { current = { video: s.video, playing: s.playing }; ensurePlayer(s.video, s.pos, s.playing); return; }
    if (!playerReady) { pending = s; return; }
    if (s.video !== current.video) {
      current.video = s.video; current.playing = s.playing;
      markTime(s.pos); expect([1, 2]);
      player.loadVideoById({ videoId: s.video, startSeconds: s.pos });
      if (!s.playing) setTimeout(function () { player.pauseVideo(); }, 500);
      return;
    }
    if (Math.abs(ytNow() - s.pos) > 1.2) { markTime(s.pos); expect(s.playing ? [1] : [2]); player.seekTo(s.pos, true); }
    if (s.playing && !current.playing) { if (player.getPlayerState() !== 1) expect([1]); player.playVideo(); }
    if (!s.playing && current.playing) { if (player.getPlayerState() === 1) expect([2]); player.pauseVideo(); }
    current.playing = s.playing;
  }
  socket.on('yt', function (s) { if (s && s.video && s.video !== current.video) ping('watch'); applyRemoteYT(s, false); });

  function onPlayerState(e) {
    if (!window.YT) return;
    var st = e.data;
    if (muted(st)) return;
    if (st === YT.PlayerState.PLAYING && !current.playing) { current.playing = true; socket.emit('yt', { action: 'play', time: ytNow() }); }
    else if (st === YT.PlayerState.PAUSED && current.playing) { current.playing = false; socket.emit('yt', { action: 'pause', time: ytNow() }); }
  }
  setInterval(function () {                                  // the YouTube player has no "seek" event: notice jumps ourselves
    if (!player || !playerReady) { markTime(0); return; }
    var t = ytNow(), now = Date.now(), playing = false;
    try { playing = player.getPlayerState() === 1; } catch (e) {}
    var expected = lastTime + (playing ? (now - lastTick) / 1000 : 0);
    if (Math.abs(t - expected) > 2.5) socket.emit('yt', { action: 'seek', time: t });
    markTime(t);
  }, 700);
  $('yt-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var u = $('yt-url').value.trim();
    if (!u) return;
    socket.emit('yt', { action: 'load', url: u });
    $('yt-url').value = '';
  });

  // ------------------------------------------------------------------ invite link
  var copy = $('copy-invite');
  if (copy) copy.addEventListener('click', function () {
    var inp = $('invite-url');
    inp.select();
    var done = function () { copy.textContent = 'Copied'; setTimeout(function () { copy.textContent = 'Copy'; }, 1800); };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(inp.value).then(done, function () { document.execCommand('copy'); done(); });
    else { try { document.execCommand('copy'); done(); } catch (err) {} }
  });

  paintButtons();
})();