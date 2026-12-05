"""Bounded observations of descendants of one authorized browser tab.

Chromium omits out-of-process frames from the parent's frame tree. Join only
already guarded child sessions, then bind every reference to its document.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from asuna.hands.models import HandsError
from asuna.hands.ports import WebSnapshot

MAX_FRAMES = 32
MAX_DEPTH = 12


@dataclass(frozen=True, repr=False)
class Frame:
    id: str
    sid: str
    loader: str
    parent: str | None
    url: str
    origin: str


@dataclass(frozen=True)
class Frames:
    items: tuple[Frame, ...]
    truncated: bool = False

    def get(self, identity):
        return next((f for f in self.items if f.id == identity), None)

    @property
    def root(self):
        return self.items[0]


async def inventory(browser, root_sid):
    conn = browser._require_conn()
    sessions = [root_sid]
    # Parent links originate in Target.attachedToTarget, never page content.
    for _ in range(MAX_DEPTH):
        children = [s.session_id for s in list(browser._sessions.values())
                    if s.type == "iframe" and s.parent in sessions and s.session_id not in sessions]
        if not children:
            break
        sessions.extend(children[:MAX_FRAMES - len(sessions)])
        if len(sessions) >= MAX_FRAMES:
            break
    found = {}
    root_id = None
    truncated = len(sessions) >= MAX_FRAMES
    for sid in sessions:
        if sid != root_sid:
            await browser._ready_session(sid)
            await browser._enable_page(sid)
        try:
            response = await conn.call("Page.getFrameTree", session_id=sid, timeout_s=3 if sid != root_sid else 5)
        except HandsError as exc:
            if sid != root_sid and (sid not in browser._sessions or exc.code in ("target_gone", "timeout")):
                raise HandsError("navigation_changed", "El marco está cambiando de proceso.") from None
            raise
        todo = [(response.get("frameTree") or {}, 0)]
        while todo:
            node, depth = todo.pop(0)
            raw = node.get("frame") or {}
            fid, loader = raw.get("id"), raw.get("loaderId")
            if not isinstance(fid, str) or not isinstance(loader, str):
                raise HandsError("navigation_changed", "El marco está cambiando; vuelve a observarlo.")
            if root_id is None:
                root_id = fid
            frame = Frame(fid, sid, loader, raw.get("parentId"),
                          str(raw.get("url") or "") + str(raw.get("urlFragment") or ""),
                          str(raw.get("securityOrigin") or ""))
            if fid in found and found[fid] != frame:
                raise HandsError("navigation_changed", "El marco cambió de proceso durante la observación.")
            found[fid] = frame
            children = node.get("childFrames") or []
            if depth < MAX_DEPTH and len(found) + len(todo) < MAX_FRAMES:
                todo.extend((child, depth + 1) for child in children[:MAX_FRAMES-len(found)-len(todo)])
            elif children:
                truncated = True
            if len(found) >= MAX_FRAMES:
                truncated = True
                break
        if len(found) >= MAX_FRAMES:
            break
    root = found.get(root_id)
    if root is None:
        raise HandsError("target_gone", "La pestaña ya no está disponible.")
    accepted = [root]
    for _ in range(MAX_DEPTH):
        ids = {f.id for f in accepted}
        children = [f for f in found.values() if f.id not in ids and f.parent in ids]
        if not children:
            break
        accepted.extend(children)
    return Frames(tuple(accepted), truncated or len(accepted) != len(found))


async def owner(browser, frames, frame, group):
    parent = frames.get(frame.parent)
    if parent is None:
        raise HandsError("target_gone", "El marco ya no pertenece a la pestaña.")
    result = await browser._require_conn().call("DOM.getFrameOwner", {"frameId": frame.id}, session_id=parent.sid)
    backend = result.get("backendNodeId")
    if not isinstance(backend, int):
        raise HandsError("target_gone", "El marco ya no existe.")
    context = await browser._world(parent.sid, parent.id, parent.loader)
    obj = await browser._resolve_backend(parent.sid, backend, context, group)
    return parent, backend, context, obj


async def visible(browser, frames, frame):
    """Do not read a hidden embedding, even if its own document reports visible."""
    group = "shoko-frame-visible"
    touched = set()
    try:
        while frame.parent:
            parent, _backend, _context, obj = await owner(browser, frames, frame, group)
            touched.add(parent.sid)
            yes = await browser._call_fn(parent.sid, obj, """function(){
                if(!this.isConnected || !this.getClientRects().length)return false;
                for(let e=this;e;e=e.parentElement){
                  const s=getComputedStyle(e);
                  if(s.display==='none'||s.visibility==='hidden'||s.visibility==='collapse'||Number(s.opacity)===0||e.hidden)return false;
                }
                const r=this.getBoundingClientRect();return r.width>0&&r.height>0;
            }""")
            if yes is not True:
                return False
            frame = parent
        return True
    finally:
        for sid in touched:
            browser._release(sid, group)


def readable(frame):
    return urlsplit(frame.url).scheme in ("http", "https") or frame.url in ("about:blank", "about:srcdoc")


async def checked(browser, ref):
    root_sid = browser._pages.get(ref.tab_id)
    if root_sid is None:
        raise HandsError("target_gone", "La pestaña ya no está conectada.")
    frames = await inventory(browser, root_sid)
    frame = frames.get(ref.frame_id)
    if frames.root.loader != ref.nav_id or frame is None or (
            frame.loader, frame.sid, frame.origin) != (ref.frame_loader, ref.frame_session, ref.frame_origin):
        raise HandsError("navigation_changed", "El marco cambió desde la observación.")
    if not await visible(browser, frames, frame):
        raise HandsError("target_changed", "El marco ya no está visible.", detail={"reason": "not_visible"})
    return frames, frame


async def focus_chain(browser, resolved):
    if not resolved.ref.frame_id:
        return
    # Reuse the observed parent chain while typing. The active DOM node in
    # every parent is checked each time; stale contexts fail closed on CDP.
    # Re-enumerating every tab frame per eight characters was unnecessary.
    frames = resolved.frames
    if frames is None:
        frames, frame = await checked(browser, resolved.ref)
    else:
        frame = frames.get(resolved.ref.frame_id)
    touched = set()
    try:
        while frame.parent:
            parent, backend, context, _obj = await owner(browser, frames, frame, resolved.group)
            touched.add(parent.sid)
            _active, node = await browser._deep_focus(parent.sid, context, resolved.group)
            if node is None or node.get("backendNodeId") != backend:
                raise HandsError("verification_failed", "El foco salió del marco observado.", detail={"reason": "not_focused"})
            frame = parent
    finally:
        for sid in touched - {resolved.session_id}:
            browser._release(sid, resolved.group)


async def input_point(browser, resolved, x, y):
    """Translate session-local CDP quads through OOP frame content boxes.

    Same-process descendants already use their session root's coordinates.
    Verify every embedding hit before sending input to the root session.
    """
    if not resolved.ref.frame_id:
        return resolved.session_id, x, y
    frames, frame = await checked(browser, resolved.ref)
    sid = resolved.session_id
    conn = browser._require_conn()
    touched = set()
    try:
        while sid != frames.root.sid:
            session_root = next((f for f in frames.items if f.sid == sid and
                                 (frames.get(f.parent) is None or frames.get(f.parent).sid != sid)), None)
            if session_root is None:
                raise HandsError("target_gone", "No pude ubicar el marco en la pestaña.")
            parent, backend, context, obj = await owner(browser, frames, session_root, resolved.group)
            touched.add(parent.sid)
            box = await conn.call("DOM.getBoxModel", {"backendNodeId": backend}, session_id=parent.sid)
            quad = (box.get("model") or {}).get("content") or []
            world = await browser._world(sid, session_root.id, session_root.loader)
            size = (await browser._eval(sid, world, "[innerWidth,innerHeight]" )).get("value")
            if len(quad) != 8 or not isinstance(size, list) or len(size) != 2 or min(size) <= 0:
                raise HandsError("verification_failed", "No pude medir el marco.")
            # Rotated/perspective frames require a separate transform model.
            if (any(abs(quad[a]-quad[b]) > .5 for a,b in ((1,3),(2,4),(5,7),(0,6)))
                    or quad[2] <= quad[0] or quad[5] <= quad[1]):
                raise HandsError("unsupported", "Ese marco tiene una transformación que no puedo comprobar.")
            x = quad[0] + x * (quad[2]-quad[0]) / size[0]
            y = quad[1] + y * (quad[5]-quad[1]) / size[1]
            hit = await conn.call("DOM.getNodeForLocation", {"x":int(x),"y":int(y),
                "includeUserAgentShadowDOM":False}, session_id=parent.sid)
            if hit.get("backendNodeId") != backend:
                raise HandsError("target_changed", "Otro elemento cubre el marco.", detail={"reason":"obscured"})
            sid = parent.sid
        return sid, x, y
    finally:
        for touched_sid in touched - {resolved.session_id}:
            browser._release(touched_sid, resolved.group)


async def snapshot(browser, tab_id, max_nodes):
    from asuna.hands.cdp.browser import (KEEP_ROLES, ENRICH_CONCURRENCY, VALUE_MAX_CHARS,
        HREF_MAX_CHARS, TEXT_EXCERPT_CHARS, REF_EPOCHS_KEPT, _ax_value, _FN_SNAPSHOT, _EXPR_PAGE_TEXT)
    target, sid = await browser._page(tab_id)
    browser._current = target
    frames = await inventory(browser, sid)
    browser._epoch += 1
    epoch = browser._epoch
    semaphore = asyncio.Semaphore(ENRICH_CONCURRENCY)
    conn = browser._require_conn()
    elements, refs, excerpts, observed = [], {}, [], []
    truncated = frames.truncated
    for frame in frames.items:
        group = f"shoko-snap-{epoch}-{frame.id}"
        if frame.parent and (not readable(frame) or not await visible(browser, frames, frame)):
            continue
        if len(elements) >= max_nodes:
            truncated = True
            break
        context = await browser._world(frame.sid, frame.id, frame.loader)
        tree = await conn.call("Accessibility.getFullAXTree", {"frameId":frame.id}, session_id=frame.sid, timeout_s=20)
        nodes = [n for n in tree.get("nodes") or () if isinstance(n, dict)]
        by_id = {n.get("nodeId"):n for n in nodes}
        seen, candidates = set(), []
        for node in nodes:
            role, backend = _ax_value(node.get("role")), node.get("backendDOMNodeId")
            if node.get("ignored") or role not in KEEP_ROLES or not isinstance(backend, int) or backend in seen:
                continue
            parent = by_id.get(node.get("parentId"))
            if role == "option" and parent and _ax_value(parent.get("role")) == "MenuListPopup":
                continue
            seen.add(backend); candidates.append(node)
        remaining = max_nodes-len(elements)
        truncated |= len(candidates) > remaining

        async def enrich(node):
            async with semaphore:
                try:
                    described = await browser._describe(frame.sid, backend_id=node["backendDOMNodeId"])
                    obj = await browser._resolve_backend(frame.sid, node["backendDOMNodeId"], context, group)
                    js = await browser._call_fn(frame.sid, obj, _FN_SNAPSHOT, VALUE_MAX_CHARS, HREF_MAX_CHARS)
                    return node, described, js if isinstance(js, dict) else {}
                except HandsError as exc:
                    if exc.code in ("target_gone", "internal"):
                        return None
                    raise
        try:
            enriched = await asyncio.gather(*(enrich(n) for n in candidates[:remaining]))
            text = (await browser._eval(frame.sid, context, _EXPR_PAGE_TEXT % TEXT_EXCERPT_CHARS)).get("value") or {}
        finally:
            browser._release(frame.sid, group)
        observed.append(frame)
        for item in enriched:
            if item is None:
                continue
            element, ref = browser._element_from(item, epoch, len(elements)+1, target, frames.root.loader)
            if frame.parent:
                # Rects returned by JS are frame-local; never expose them as page coordinates.
                element = replace(element, rect=None, frame_origin=frame.origin, frame_id=frame.id)
                ref = replace(ref, frame_id=frame.id, frame_loader=frame.loader,
                              frame_session=frame.sid, frame_origin=frame.origin)
            elements.append(element); refs[ref.ref] = ref
        label = f"[Marco {frame.origin or 'incrustado'}]\n" if frame.parent else ""
        excerpts.append(label + str(text.get("t") or ""))
    final = await inventory(browser, sid)
    if any(final.get(f.id) != f for f in observed):
        raise HandsError("navigation_changed", "La página o uno de sus marcos cambió durante la observación.")
    page = await browser._page_info(target)
    if page.nav_id != frames.root.loader:
        raise HandsError("navigation_changed", "La página navegó durante la observación.")
    browser._refs = {k:v for k,v in browser._refs.items() if v.epoch > epoch-REF_EPOCHS_KEPT}
    browser._refs.update(refs)
    return WebSnapshot(page, tuple(elements), "\n\n".join(excerpts)[:TEXT_EXCERPT_CHARS], truncated)


async def append_text(browser, sid, root_loader, text, more, max_chars):
    from asuna.hands.cdp.browser import _EXPR_PAGE_TEXT
    frames = await inventory(browser, sid)
    if frames.root.loader != root_loader:
        raise HandsError("navigation_changed", "La página navegó durante la lectura.")
    observed = [frames.root]
    for frame in frames.items[1:]:
        if not readable(frame) or not await visible(browser, frames, frame):
            continue
        remaining = max_chars-len(text)
        if remaining <= 0:
            more = True
            break
        context = await browser._world(frame.sid, frame.id, frame.loader)
        value = (await browser._eval(frame.sid, context, _EXPR_PAGE_TEXT % remaining)).get("value") or {}
        fragment = f"\n\n[Marco {frame.origin or 'incrustado'}]\n" + str(value.get("t") or "")
        more |= bool(value.get("more")) or len(fragment) > remaining
        text += fragment[:remaining]
        observed.append(frame)
    final = await inventory(browser, sid)
    if any(final.get(f.id) != f for f in observed):
        raise HandsError("navigation_changed", "Un marco cambió durante la lectura.")
    return text, more or frames.truncated
