/* Opt-in buffering of original bytes. No persistent cache, proxy or media writes. */
(function (root) {
  'use strict';
  const instances = new WeakMap();
  let active = null;
  const MiB = 1024 * 1024;
  const formatSize = n => n >= 1024 * MiB ? (n / (1024 * MiB)).toFixed(1) + ' GB' : (n / MiB).toFixed(1) + ' MB';
  const abortError = () => new DOMException('Aborted', 'AbortError');

  function attach(video, button, options = {}) {
    if (!video || !button) return null;
    if (instances.has(video)) return instances.get(video);
    const original = video.getAttribute('src') || video.currentSrc || video.src;
    const controls = (options.controls || []).filter(Boolean);
    const notify = options.notify || (() => {});
    const warnBytes = options.warnBytes ?? 256 * MiB;
    const maxBytes = options.maxBytes ?? 1024 * MiB;
    let status = 'idle', seq = 0, aborter = null, reader = null, chunks = [];
    let objectURL = null, saved = null, task = null, received = 0, expected = 0;
    let lastPaint = 0, locked = false, controlStates = [];
    const alive = id => status !== 'disposed' && seq === id && video.isConnected;
    const busy = () => ['loading', 'switching', 'restoring'].includes(status);
    const switching = () => status === 'switching' || status === 'restoring';

    function render(force = true) {
      if (status === 'disposed') return;
      if (!force && Date.now() - lastPaint < 100) return;
      lastPaint = Date.now();
      button.dataset.cacheState = status;
      button.disabled = status === 'ready' || status === 'restoring' || (status === 'idle' && video.readyState < 2);
      button.classList.toggle('on', status === 'ready');
      button.setAttribute('aria-busy', String(busy()));
      button.title = status === 'ready' ? '仅本次预览有效；关闭或切换素材后释放' : '完整读取原片后播放；仅本次预览使用，不生成缓存文件';
      button.textContent = status === 'ready' ? '已完整缓存' : status === 'restoring' ? '正在恢复播放…' : status === 'switching' ? '准备播放 · 取消' : status === 'loading' ?
        (expected ? '缓存 ' + Math.min(99, Math.floor(received / expected * 100)) + '%' : '已读取 ' + formatSize(received)) + ' · 取消' : '完整缓存';
      if (busy() !== locked) {
        locked = busy();
        if (locked) {
          controlStates = controls.map(el => [el, el.disabled, el.style.pointerEvents, el.getAttribute('aria-disabled')]);
          controls.forEach(el => { if ('disabled' in el) el.disabled = true; el.style.pointerEvents = 'none'; el.setAttribute('aria-disabled', 'true'); });
        } else unlock();
      }
    }
    function unlock() {
      controlStates.forEach(([el, disabled, pointerEvents, aria]) => {
        if ('disabled' in el) el.disabled = disabled;
        el.style.pointerEvents = pointerEvents;
        if (aria === null) el.removeAttribute('aria-disabled'); else el.setAttribute('aria-disabled', aria);
      });
      controlStates = []; locked = false;
    }
    function snapshot() { return { time: video.currentTime || 0, playing: !video.paused && !video.ended, rate: video.playbackRate }; }
    function stopRequest() {
      if (aborter) aborter.abort();
      aborter = null;
      if (reader) { reader.cancel().catch(() => {}); reader = null; }
      chunks.length = 0;
    }
    function revoke() { if (objectURL) { URL.revokeObjectURL(objectURL); objectURL = null; } }
    function resume(state) {
      video.playbackRate = state.rate;
      if (state.playing) video.play().catch(() => notify('请点击播放继续'));
      else video.pause();
    }
    function swapSource(url, state, signal) {
      return new Promise((resolve, reject) => {
        let positioned = false;
        const events = ['loadedmetadata', 'loadeddata', 'canplay', 'seeked'];
        const cleanup = () => { clearTimeout(timer); events.forEach(e => video.removeEventListener(e, ready)); video.removeEventListener('error', fail); signal.removeEventListener('abort', aborted); };
        const fail = () => { cleanup(); reject(new Error('播放器未能载入缓存')); };
        const aborted = () => { cleanup(); reject(abortError()); };
        const ready = () => {
          try {
            if (!positioned && video.readyState >= 1) {
              positioned = true;
              video.currentTime = Math.max(0, Math.min(state.time, Number.isFinite(video.duration) ? video.duration : state.time));
              video.playbackRate = state.rate;
            }
            if (positioned && video.readyState >= 2 && !video.seeking) { cleanup(); resolve(); }
          } catch (error) { cleanup(); reject(error); }
        };
        const timer = setTimeout(() => { cleanup(); reject(new Error('播放器载入超时')); }, options.loadTimeoutMs ?? 15000);
        events.forEach(e => video.addEventListener(e, ready));
        video.addEventListener('error', fail);
        signal.addEventListener('abort', aborted, { once: true });
        if (signal.aborted) return aborted();
        try { video.src = url; video.load(); } catch (error) { cleanup(); reject(error); }
      });
    }
    async function restore(state, id) {
      if (!alive(id)) return;
      status = 'restoring'; render();
      const controller = aborter = new AbortController();
      let restored = false;
      try {
        if (video.getAttribute('src') !== original || video.error || video.readyState === 0) await swapSource(original, state, controller.signal);
        if (!alive(id)) return;
        restored = true;
      } catch (error) {
        if (alive(id) && error.name !== 'AbortError') notify('普通播放恢复失败，请关闭预览后重新打开', 'err');
      } finally {
        if (alive(id)) {
          revoke(); aborter = null; saved = null; status = 'idle';
          if (active === api) active = null;
          render();
          if (restored) resume(state);
        }
      }
    }
    function approveSize(bytes) {
      if (bytes > maxBytes) throw new Error('这条素材为 ' + formatSize(bytes) + '，超过完整缓存上限 ' + formatSize(maxBytes) + '，请使用普通播放');
      return bytes <= warnBytes || (options.confirmLarge ? options.confirmLarge(bytes) : root.confirm('这条素材为 ' + formatSize(bytes) + '。完整缓存会额外占用内存，关闭预览后释放。继续缓存？'));
    }
    async function start() {
      if (status === 'disposed' || status === 'ready' || busy() || video.readyState < 2 || !video.isConnected) return;
      let approvedSize = Number(options.size) || 0;
      try { if (!approveSize(approvedSize)) return; } catch (error) { notify(error.message, 'err'); return; }
      const id = ++seq;
      saved = snapshot(); received = 0; expected = 0;
      status = 'loading'; video.pause(); render();
      const previous = active; active = api;
      if (previous && previous !== api) await previous.release();
      if (!alive(id)) return;
      const controller = aborter = new AbortController();
      const parts = chunks = [];
      let stream = null;
      try {
        const response = await fetch(original, { method: 'GET', credentials: 'same-origin', cache: 'no-store', signal: controller.signal });
        if (!alive(id)) { if (response.body) await response.body.cancel().catch(() => {}); return; }
        if (response.status !== 200 || response.headers.get('Content-Range')) throw new Error('未能读取完整原片，请稍后重试');
        expected = Number(response.headers.get('Content-Length')) || 0;
        if (expected > approvedSize && !approveSize(expected)) { await cancel(); return; }
        approvedSize = Math.max(approvedSize, expected);
        if (!response.body || !response.body.getReader) throw new Error('当前浏览器不支持完整缓存');
        stream = reader = response.body.getReader(); render();
        for (;;) {
          const { done, value } = await stream.read();
          if (!alive(id)) return;
          if (done) break;
          received += value.byteLength;
          if (received > maxBytes || (expected && received > expected)) throw new Error('原片大小超出预期，已停止完整缓存');
          if (!expected && received > approvedSize && received > warnBytes) {
            if (!approveSize(received)) { await cancel(); return; }
            approvedSize = maxBytes;
          }
          parts.push(value); render(false);
        }
        if (!received || (expected && received !== expected)) throw new Error('原片未读取完整，请重试');
        const blob = new Blob(parts, { type: response.headers.get('Content-Type') || 'video/mp4' });
        parts.length = 0;
        objectURL = URL.createObjectURL(blob);
        status = 'switching'; render();
        await swapSource(objectURL, saved, controller.signal);
        if (!alive(id)) return;
        const state = saved; saved = null; aborter = null;
        status = 'ready'; render(); resume(state);
      } catch (error) {
        if (!alive(id)) return;
        const state = saved;
        stopRequest();
        if (error.name !== 'AbortError') notify(error.message || '完整缓存失败，恢复普通播放', 'err');
        await restore(state, id);
      } finally {
        parts.length = 0;
        if (stream) { try { stream.releaseLock(); } catch (_) {} }
        if (reader === stream) reader = null;
      }
    }
    async function cancel() {
      if (status === 'disposed' || status === 'idle' || status === 'restoring') return;
      const state = saved || snapshot(), id = ++seq;
      stopRequest();
      await restore(state, id);
    }
    function dispose() {
      if (status === 'disposed') return;
      ++seq; status = 'disposed'; stopRequest();
      if (objectURL) { video.pause(); video.removeAttribute('src'); video.load(); revoke(); }
      saved = null; unlock();
      video.removeEventListener('loadeddata', refresh);
      video.removeEventListener('play', guardPlay);
      button.removeEventListener('click', click);
      button.removeEventListener('keydown', keydown);
      if (active === api) active = null;
      instances.delete(video);
    }
    const refresh = () => render();
    const guardPlay = () => { if (busy()) video.pause(); };
    const click = () => { task = busy() ? cancel() : start(); };
    const keydown = event => { if (event.key === ' ' || event.key === 'Enter') event.stopPropagation(); };
    const api = { start, cancel, dispose, release: cancel, get status() { return status; }, get task() { return task; }, isBusy: busy, isSwitching: switching };
    instances.set(video, api);
    video.addEventListener('loadeddata', refresh);
    video.addEventListener('play', guardPlay);
    button.addEventListener('click', click);
    button.addEventListener('keydown', keydown);
    render();
    return api;
  }
  root.MiyingVideoCache = { attach, dispose(video) { instances.get(video)?.dispose(); }, isBusy(video) { return !!instances.get(video)?.isBusy(); }, isSwitching(video) { return !!instances.get(video)?.isSwitching(); } };
})(globalThis);
