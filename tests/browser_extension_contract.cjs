// Exercise the shipped service worker through Chrome's public event surface.
// Chrome is the test double; selection, routing and lifecycle code are real.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../integrations/shoko_browser/background.js'), 'utf8');
function event() {
  const listeners = [];
  return {addListener: fn => listeners.push(fn), emit: (...args) => listeners.map(fn => fn(...args))};
}
function harness() {
  const tabs = new Map([1, 2, 3].map(id => [id, {id, title: 'Fixture ' + id, url: 'https://example.test/' + id}]));
  const calls = [], outputs = [], waiting = new Map();
  const downloadItems = new Map([[77, {id: 77, filename: 'unrelated-user-file'}]]);
  let nextId = 10, nextRequest = 0, port;
  const chrome = {
    action: {setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {}},
    tabs: {
      get: async id => { if (!tabs.has(id)) throw Error('closed'); return {...tabs.get(id)}; },
      update: async (id, params) => { Object.assign(tabs.get(id), params); calls.push(['update', id, params]); return {...tabs.get(id)}; },
      create: async args => { const tab = {id: nextId++, ...args}; calls.push(['create', args]); tabs.set(tab.id, tab); return tab; },
      remove: async id => { calls.push(['remove', id]); tabs.delete(id); chrome.tabs.onRemoved.emit(id); },
      onRemoved: event(), onUpdated: event()
    },
    debugger: {
      getTargets: async () => [...tabs.values()].map(t => ({id: 'target-' + t.id, tabId: t.id, type: 'page'})),
      attach: async target => { calls.push(['attach', target]); },
      detach: async target => { calls.push(['detach', target]); chrome.debugger.onDetach.emit(target); },
      sendCommand: async (target, method, params) => {
        calls.push([method, target, params]);
        if (method === 'Runtime.enable') {
          chrome.debugger.onEvent.emit(target, 'Runtime.executionContextCreated', {context: {
            id: 41, auxData: {isDefault: true, frameId: 'chosen'}}});
          chrome.debugger.onEvent.emit(target, 'Runtime.executionContextCreated', {context: {
            id: 41, auxData: {isDefault: true, frameId: 'frame'}}});
        }
        if (method === 'Page.createIsolatedWorld') return {executionContextId: 42};
        if (method === 'Runtime.evaluate' && params.expression.includes('generatedDownloadCapture')) return {result: {value: {installed: true}}};
        if (method === 'DOM.resolveNode') return {object: {objectId: 'selected-button'}};
        if (method === 'Runtime.callFunctionOn' && params.functionDeclaration.includes('generatedDownloadBridge')) return {result: {value: {installed: true}}};
        if (method === 'Target.getTargetInfo') return {targetInfo: {
          targetId: 'target-' + target.tabId,
          openerId: 'target-' + (tabs.get(target.tabId).actualOpener ?? tabs.get(target.tabId).openerTabId)}};
        return {};
      },
      onEvent: event(), onDetach: event()
    },
    downloads: {
      download: async params => { calls.push(['download', params]); downloadItems.set(88, {
        id: 88, url: params.url, finalUrl: params.url, filename: '/Downloads/' + params.filename,
        state: 'complete', exists: true, fileSize: 12, mime: 'text/plain', danger: 'safe'
      }); return 88; },
      search: async ({id}) => downloadItems.has(id) ? [downloadItems.get(id)] : [],
      cancel: async id => { calls.push(['cancel', id]); },
      removeFile: async id => { calls.push(['removeFile', id]); },
      erase: async ({id}) => { calls.push(['erase', id]); downloadItems.delete(id); }
    },
    runtime: {
      id: 'fixture', getURL: file => 'chrome-extension://fixture/' + file, onMessage: event(),
      connectNative: () => {
        port = {onMessage: event(), onDisconnect: event(),
          postMessage: value => {
            outputs.push(value);
            const resolver = waiting.get(value.id);
            if (resolver) { waiting.delete(value.id); resolver(value); }
          }, disconnect: () => { calls.push(['port-disconnect']); port.onDisconnect.emit(); }};
        return port;
      }
    }
  };
  const context = vm.createContext({chrome, URL, Set, Map, Promise, setTimeout, clearTimeout, crypto: require('node:crypto').webcrypto});
  context.importScripts = file => vm.runInContext(fs.readFileSync(path.join(__dirname, '../integrations/shoko_browser', file), 'utf8'), context);
  vm.runInContext(source, context);
  const popup = (type, tabId = 1, sender = {}) => new Promise(resolve => {
    chrome.runtime.onMessage.emit({type, tabId}, {
      id: 'fixture', url: chrome.runtime.getURL('popup.html'), ...sender
    }, resolve);
  });
  const request = (method, params = {}, sid, bridge = 'task-a') => new Promise((resolve, reject) => {
    const id = ++nextRequest;
    const timer = setTimeout(() => reject(Error('No reply: ' + method)), 2000);
    waiting.set(id, value => { clearTimeout(timer); resolve(value); });
    port.onMessage.emit({id, method, params, sessionId: sid, bridge});
  });
  const connect = async () => { await popup('connect'); port.onMessage.emit({method: 'Manos.ready'}); };
  return {chrome, tabs, calls, outputs, popup, request, connect};
}
test('only selected tabs are attached and each command routes to its tab', async () => {
  const h = harness(); await h.connect(); await h.popup('add', 2);
  const result = await h.request('Manos.attach');
  assert.deepEqual(Array.from(result.result.tabs, t => t.tabId), [1, 2]);
  assert.deepEqual(h.calls.filter(c => c[0] === 'attach').map(c => c[1].tabId), [1, 2]);
  await h.request('Page.getFrameTree', {}, 'tab:2');
  assert.equal(h.calls.at(-1)[1].tabId, 2);
  const before = h.calls.length;
  assert.ok((await h.request('Page.getFrameTree', {}, 'tab:3')).error);
  assert.equal(h.calls.length, before);
});
test('popup adoption requires a shared opener and independently checks the actual CDP relationship', async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  assert.deepEqual(Array.from((await h.request('Manos.popupRoots')).result.tabs, t => t.targetId), ['target-1']);
  h.tabs.set(10, {id: 10, openerTabId: 3, actualOpener: 1, url: 'https://popup.test/', title: 'Popup'});
  h.tabs.set(11, {id: 11, openerTabId: 3, url: 'https://unrelated.test/', title: 'Private'});
  assert.ok((await h.request('Manos.adoptPopup', {targetId: 'target-11', openerTargetId: 'target-1'})).error);
  assert.ok((await h.request('Manos.adoptPopup', {targetId: 'target-10', openerTargetId: 'target-3'})).error);
  assert.ok((await h.request('Manos.adoptPopup', {targetId: 'target-10', openerTargetId: 'target-1'}, undefined, 'old-task')).error);
  const result = await h.request('Manos.adoptPopup', {targetId: 'target-10', openerTargetId: 'target-1'});
  assert.equal(result.result.tabId, 10);
  assert.deepEqual(h.calls.filter(c => c[0] === 'attach').map(c => c[1].tabId), [1, 11, 10]);
  assert.ok(h.calls.some(c => c[0] === 'detach' && c[1].tabId === 11));
  await h.request('Manos.release');
  assert.ok(h.tabs.has(1) && h.tabs.has(10) && h.tabs.has(11));
  assert.equal(h.calls.filter(c => c[0] === 'remove').length, 0);
});
test('page messages cannot add a tab or revoke a task', async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  let replied = false;
  h.chrome.runtime.onMessage.emit({type: 'add', tabId: 3}, {
    id: 'fixture', url: 'https://evil.test/', tab: {id: 1}
  }, () => { replied = true; });
  assert.equal(replied, false);
  assert.equal((await h.request('Manos.tabs')).result.tabs.length, 1);
});

test('button capture status stays responsive while the renderer waits for an HTTP response', {timeout: 2000}, async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  const job = (await h.request('Manos.captureBegin', {frame: 'chosen', backend: 101})).result;
  let finish;
  const blocked = new Promise(resolve => { finish = resolve; });
  const original = h.chrome.debugger.sendCommand;
  h.chrome.debugger.sendCommand = async (target, method, params) => {
    if (method === 'Runtime.evaluate' && params.expression.includes('.status(')) {
      await blocked;
      return {result: {value: {ready: false}}};
    }
    return original(target, method, params);
  };
  try {
    const result = await h.request('Manos.captureStatus', job);
    assert.equal(result.result.ready, false);
  } finally {
    finish();
    await h.request('Manos.captureDiscard', job);
  }
});

test('button response capture binds task, selected session, frame and new request before reading bytes', async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  const original = h.chrome.debugger.sendCommand;
  h.chrome.debugger.sendCommand = async (target, method, params) => {
    const base = await original(target, method, params);
    if (method === 'Fetch.takeResponseBodyAsStream') return {stream: 'owned-stream'};
    if (method === 'IO.read') return {data: 'fixture', eof: true};
    return base;
  };
  const job = (await h.request('Manos.captureBegin', {frame: 'chosen', backend: 101})).result;
  assert.ok(job.captureId);
  assert.ok((await h.request('Manos.captureStatus', job, 'tab:2')).error);
  assert.ok((await h.request('Manos.captureStatus', job, 'selected', 'task-b')).error);
  const response = {requestId: 'owned', networkId: 'network', frameId: 'chosen', resourceType: 'Document',
    request: {url: 'https://example.test/export', method: 'GET'}, responseStatusCode: 200,
    responseHeaders: [{name: 'Content-Disposition', value: 'attachment; filename="fixture.txt"'}]};
  // A response that began before arming is not a candidate.
  h.chrome.debugger.onEvent.emit({tabId: 1}, 'Fetch.requestPaused', {...response, requestId: 'old'});
  await new Promise(setImmediate);
  assert.equal(h.calls.filter(c => c[0] === 'Fetch.takeResponseBodyAsStream').length, 0);
  const {responseStatusCode, responseHeaders, ...request} = response;
  h.chrome.debugger.onEvent.emit({tabId: 1}, 'Fetch.requestPaused', request);
  h.chrome.debugger.onEvent.emit({tabId: 1}, 'Fetch.requestPaused', {...response, frameId: 'other-frame'});
  await new Promise(setImmediate);
  assert.equal(h.calls.filter(c => c[0] === 'Fetch.takeResponseBodyAsStream').length, 0);
  h.chrome.debugger.onEvent.emit({tabId: 1}, 'Fetch.requestPaused', response);
  await new Promise(setImmediate);
  assert.equal((await h.request('Manos.captureStatus', job)).result.ready, true);
  assert.equal((await h.request('Manos.captureRead', job)).result.data, 'fixture');
  assert.ok((await h.request('IO.read', {handle: 'other-stream'})).error);
  await h.request('Manos.captureDiscard', job);
  assert.ok((await h.request('Manos.captureRead', job)).error);
  assert.ok(h.calls.some(c => c[0] === 'IO.close' && c[2].handle === 'owned-stream'));
  assert.equal(h.calls.filter(c => c[0] === 'download').length, 0);
});
test('changing selection during a task requires stopping; new tab starts blank', async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  const popup = await h.popup('add', 2); assert.match(popup.error, /Detén/);
  const created = await h.request('Manos.newTab', {url: 'https://ignored.test/'});
  assert.equal(created.result.url, 'about:blank');
  assert.equal(h.calls.find(c => c[0] === 'create')[1].active, false);
  assert.deepEqual(h.calls.filter(c => c[0] === 'attach').map(c => c[1].tabId), [1, 10]);
});

test('late response cleanup cannot send commands into a later task attachment', {timeout: 5000}, async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  let finish, entered;
  const blocked = new Promise(resolve => { finish = resolve; });
  const started = new Promise(resolve => { entered = resolve; });
  const original = h.chrome.debugger.sendCommand;
  h.chrome.debugger.sendCommand = async (target, method, params) => {
    const base = await original(target, method, params);
    if (method === 'Fetch.takeResponseBodyAsStream') return {stream: 'old-stream'};
    if (method === 'Fetch.failRequest') { entered(); await blocked; }
    return base;
  };
  await h.request('Manos.captureBegin', {frame: 'frame', backend: 101});
  const request = {requestId: 'request', frameId: 'frame', resourceType: 'Document', request: {url: 'https://example.test/file', method: 'GET'}};
  h.chrome.debugger.onEvent.emit({tabId: 1}, 'Fetch.requestPaused', request);
  h.chrome.debugger.onEvent.emit({tabId: 1}, 'Fetch.requestPaused', {...request, responseStatusCode: 200,
    responseHeaders: [{name: 'Content-Type', value: 'application/pdf'}]});
  await new Promise(setImmediate);
  const release = h.request('Manos.release');
  await started; await release;
  await h.request('Manos.attach', {}, undefined, 'task-b');
  const before = h.calls.length;
  finish(); await new Promise(setImmediate);
  assert.equal(h.calls.length, before);
});
test('only task-created tabs can close; all others remain open after release', async () => {
  const h = harness(); await h.connect(); await h.popup('add', 2); await h.request('Manos.attach');
  assert.ok((await h.request('Manos.closeTab', {}, 'selected')).error);
  const created = await h.request('Manos.newTab');
  assert.ok((await h.request('Manos.closeTab', {}, created.result.sessionId)).result);
  assert.equal(h.tabs.has(10), false);
  await h.request('Manos.release');
  assert.deepEqual([...h.tabs.keys()], [1, 2, 3]);
  assert.deepEqual(h.calls.filter(c => c[0] === 'detach').map(c => c[1].tabId).sort((a,b) => a-b), [1, 2, 10]);
  assert.ok((await h.request('Page.getFrameTree')).error);
});
test('child targets and network guard retain the owning root tab', async () => {
  const h = harness(); await h.connect(); await h.popup('add', 2); await h.request('Manos.attach');
  h.chrome.debugger.onEvent.emit({tabId: 2}, 'Target.attachedToTarget', {sessionId: 'child', targetInfo: {type: 'iframe'}});
  await h.request('Page.getFrameTree', {}, 'child');
  assert.equal(h.calls.at(-1)[1].tabId, 2);
  assert.equal(h.calls.at(-1)[1].sessionId, 'child');
  h.chrome.debugger.onEvent.emit({tabId: 2, sessionId: 'child'}, 'Fetch.requestPaused', {
    requestId: 'post', request: {url: 'https://external.test/submit', method: 'POST'}
  });
  assert.equal(h.calls.at(-1)[0], 'Fetch.failRequest');
  assert.equal(h.calls.at(-1)[1].tabId, 2);
  const before = h.calls.length;
  h.chrome.debugger.onEvent.emit({tabId: 3}, 'Fetch.requestPaused', {requestId: 'unrelated'});
  assert.equal(h.calls.length, before);
});
test('another connection cannot acquire or release the active task', async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  assert.ok((await h.request('Manos.attach', {}, undefined, 'task-b')).error);
  await h.request('Manos.release', {}, undefined, 'task-b');
  assert.ok((await h.request('Manos.info')).result);
  assert.ok((await h.request('Manos.info', {}, undefined, 'task-b')).error);
});

test('iframe capture routes to its shared owner and rejects unowned child sessions', async () => {
  const h = harness(); await h.connect(); await h.popup('add', 2); await h.request('Manos.attach');
  assert.ok((await h.request('Manos.captureBegin', {frame:'frame',backend:101}, 'private-child')).error);
  h.chrome.debugger.onEvent.emit({tabId:2}, 'Target.attachedToTarget', {sessionId:'child',targetInfo:{type:'iframe'}});
  const job = await h.request('Manos.captureBegin', {frame:'frame',backend:101}, 'child');
  assert.ok(job.result, JSON.stringify(job));
  const commands=h.calls.filter(c=>c[0]==='Page.createIsolatedWorld');
  assert.equal(commands.at(-1)[1].tabId,2);
  assert.equal(commands.at(-1)[1].sessionId,'child');
  assert.ok((await h.request('Manos.captureStatus',job.result,'selected')).error);
  await h.request('Manos.captureDiscard',job.result,'child');
  await h.request('Manos.release');
  assert.ok((await h.request('Manos.captureBegin', {frame:'frame',backend:101}, 'child')).error);
  assert.deepEqual([...h.tabs.keys()], [1,2,3]);
});
test('selected shared tab persists across tasks without adding unrelated tabs', async () => {
  const h = harness(); await h.connect(); await h.popup('add', 2); await h.request('Manos.attach');
  assert.ok((await h.request('Manos.selectTab', {}, 'tab:3')).error);
  await h.request('Manos.selectTab', {}, 'tab:2');
  assert.equal(h.tabs.get(2).active, true);
  await h.request('Manos.release');
  const next = await h.request('Manos.attach', {}, undefined, 'task-b');
  assert.equal(next.result.tabId, 2);
  assert.equal(next.result.tabs.length, 2);
});
test('protected navigation fails at the extension boundary', async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  const before = h.calls.length;
  assert.ok((await h.request('Page.navigate', {url: 'chrome://settings'})).error);
  assert.equal(h.calls.length, before);
});
test('download is a GET into unique staging; status and cleanup are limited to its exact id', async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  assert.ok((await h.request('Manos.downloadStatus', {downloadId: 77})).error);
  const begun = await h.request('Manos.downloadBegin', {url: 'https://example.test/file.pdf', method: 'POST'});
  assert.equal(begun.result.downloadId, 88);
  const options = h.calls.find(c => c[0] === 'download')[1];
  assert.equal(options.method, 'GET');
  assert.match(options.filename, /^Shoko\/staging\/[a-f0-9-]{36}\/payload$/);
  assert.equal(options.conflictAction, 'uniquify');
  assert.equal((await h.request('Manos.downloadStatus', {downloadId: 88})).result.size, 12);
  assert.ok((await h.request('Manos.downloadDiscard', {downloadId: 77})).error);
  await h.request('Manos.release');
  assert.deepEqual(h.calls.filter(c => c[0] === 'removeFile').map(c => c[1]), [88]);
});
test('concurrent attach commands attach once; disconnect invalidates queued commands', async () => {
  const h = harness(); await h.connect();
  const [a,b] = await Promise.all([h.request('Manos.attach'), h.request('Manos.attach')]);
  assert.ok(a.result && b.result);
  assert.equal(h.calls.filter(c => c[0] === 'attach').length, 1);
  await h.popup('disconnect');
  assert.deepEqual([...h.tabs.keys()], [1,2,3]);
});

test('a suspended renderer cannot prevent revocation or detach; late cleanup cannot affect a new task', {timeout: 5000}, async () => {
  const h = harness(); await h.connect(); await h.request('Manos.attach');
  let started, finish;
  const entered = new Promise(resolve => { started = resolve; });
  const blocked = new Promise(resolve => { finish = resolve; });
  const original = h.chrome.debugger.sendCommand;
  h.chrome.debugger.sendCommand = async (target, method, params) => {
    if (method === 'Page.createIsolatedWorld') return {executionContextId: 42};
    if (method === 'Runtime.evaluate') { started(); await blocked; return {}; }
    return original(target, method, params);
  };
  await h.request('Page.createIsolatedWorld');
  const disconnect = h.popup('disconnect');
  await entered;
  assert.ok(h.calls.some(c => c[0] === 'port-disconnect'));
  await disconnect;
  assert.ok(h.calls.some(c => c[0] === 'detach' && c[1].tabId === 1));
  await h.connect(); await h.request('Manos.attach', {}, undefined, 'task-b');
  const before = h.calls.length;
  finish(); await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.calls.length, before);
  assert.ok((await h.request('Page.getFrameTree', {}, undefined, 'task-b')).result);
});
