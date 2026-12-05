"""Identidades efímeras de pestañas y archivos; nunca contenido ni permisos."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import ntpath
import re

from asuna.hands.journal import redact_text
from asuna.hands.models import StepStatus, TaskIntent, TaskSpec
from asuna.hands.ports import PageInfo


@dataclass(frozen=True, repr=False)
class FileReference:
    root: str
    path: str
    sha256: str


@dataclass(repr=False)
class References:
    task_id: str
    at: datetime
    items: dict = field(default_factory=dict)


class ResourceContext:
    def __init__(self, ttl: timedelta, capacity: int):
        self.ttl, self.capacity = ttl, capacity
        self.tabs: OrderedDict[str, References] = OrderedDict()
        self.files: OrderedDict[str, References] = OrderedDict()
        self.page_images: OrderedDict[str, References] = OrderedDict()

    def _add(self, table, session, task, key, value, now):
        row = table.get(session)
        if row is None or row.task_id != task:
            row = References(task, now)
            table[session] = row
        row.at = now
        row.items[key] = value
        table.move_to_end(session)
        while len(table) > self.capacity:
            table.popitem(last=False)

    def _row(self, table, session, now):
        row = table.get(session)
        if row is not None and not timedelta(0) <= now - row.at <= self.ttl:
            table.pop(session, None)
            return None
        return row

    def unique(self, kind, session, now):
        row = self._row(self.tabs if kind == "tab" else self.files, session, now)
        return next(iter(row.items.values())) if row and len(row.items) == 1 else None

    def observe(self, session, task, ctx, action, outcome, now):
        if not session:
            return
        if action.tool.startswith("browser."):
            if action.tool == "browser.close_tab" or outcome.error_code in (
                    "navigation_changed", "target_changed", "target_gone", "browser_unavailable"):
                self.tabs.pop(session, None)
                self.page_images.pop(session, None)
            elif action.tool != "browser.tabs" and outcome.status in (StepStatus.OBSERVED, StepStatus.VERIFIED):
                page = ctx.page
                if page is not None and page.tab_id and page.nav_id:
                    self._add(self.tabs, session, task, page.tab_id, page, now)
                    if action.tool == "browser.describe":
                        self._add(self.page_images, session, task, page.tab_id, page, now)
        if action.tool in ("files.read", "files.inspect", "files.describe", "files.write", "code.edit") \
                and outcome.status in (StepStatus.OBSERVED, StepStatus.VERIFIED):
            data = outcome.observation or outcome.detail or {}
            digest = data.get("sha256")
            path = action.params.get("path")
            index = action.params.get("workspace", 1)
            if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) and isinstance(path, str) \
                    and path and isinstance(index, int) and 1 <= index <= len(ctx.scope.workspaces):
                root = ctx.scope.workspaces[index - 1].root
                ref = FileReference(root, path, digest)
                self._add(self.files, session, task, (root.casefold(), path.casefold()), ref, now)
        elif action.tool in ("files.move", "files.rename", "files.trash") and outcome.attempted:
            self.files.pop(session, None)
        elif action.tool == "browser.download" and outcome.status is StepStatus.VERIFIED:
            download = ctx.last_download
            # El rótulo del informe está abreviado/tachado; no es una ruta.
            if ctx.scope.downloads_dir and download is not None:
                ref = FileReference(ctx.scope.downloads_dir, download.final_name, download.sha256)
                self._add(self.files, session, task, (ref.root.casefold(), ref.path.casefold()), ref, now)

    def projection(self, session, task, now):
        labels, times = [], []
        for table, singular, plural in ((self.tabs, "Pestaña", "pestañas"), (self.files, "Archivo", "archivos")):
            row = self._row(table, session, now)
            if not row or row.task_id != task:
                continue
            if len(row.items) == 1:
                ref = next(iter(row.items.values()))
                name = ref.title or ref.url if isinstance(ref, PageInfo) else ntpath.basename(ref.path)
                labels.append(f"{singular}: «{redact_text(name).replace(chr(10), ' ')[:120]}»")
            else:
                labels.append(f"{len(row.items)} {plural} " + ("observadas" if table is self.tabs else "observados"))
            times.append(row.at)
        return " · ".join(labels), max(times) if times else None


def parse_resource_followup(text: str) -> TaskSpec | None:
    from asuna.hands.intent import normalize, _strip_prefix
    body, _ = _strip_prefix(normalize(text))
    body = re.sub(r"(?:[,\s]+(?:por favor|please|for me))+$", "", body)
    page = None
    if match := re.match(r"^(?:lee|read)\s+(?:la\s+)?(?:pagina|page)\s+(\d{1,3})\s+(?:de|of)\s+", body):
        page = int(match[1])
        body = "lee " + body[match.end():]
    read = r"(?:lee|mira|revisa|describe|read|look at|describe|check)"
    if re.fullmatch(read + r"\s+(?:esa|esta|la misma|that|this|the same)\s+(?:pestana|pagina|tab|page)", body):
        intent, params = TaskIntent.OBSERVE_BROWSER, {"reference": "last_tab"}
    elif re.fullmatch(read + r"\s+(?:ese|este|el mismo|that|this|the same)\s+(?:archivo|documento|file|document)", body):
        intent, params = TaskIntent.READ_FILE, {"reference": "last_file"}
    elif re.fullmatch(read + r"\s+(?:esa|esta|la misma|that|this|the same)\s+(?:imagen|foto|image|picture|photo)", body):
        intent, params = TaskIntent.READ_FILE, {"reference": "last_image"}
    elif re.fullmatch(r"(?:adjunta|attach)\s+(?:ese|este|el mismo|that|this|the same)\s+(?:archivo|documento|file|document)(?:\s+(?:a|en|to|in)\s+(?:esta|la|the|this)\s+(?:pagina|pestana|page|tab))?", body):
        intent, params = TaskIntent.ATTACH_FILE, {"reference": "last_file"}
    else:
        return None
    if page is not None:
        if intent is not TaskIntent.READ_FILE or page < 1:
            return None
        params["page"] = page
    return TaskSpec(goal=text[:2000], intents=(intent,), params=(params,))


def bind_resource(service, session, spec, lang):
    params = []
    intents = list(spec.intents)
    for index, p in enumerate(spec.params):
        reference = p.get("reference")
        if reference not in ("last_tab", "last_file", "last_image"):
            params.append(p)
            continue
        kind = "tab" if reference == "last_tab" else "file"
        ref = service.context.resources.unique(kind, session, service.now())
        if reference == "last_image":
            window, captured_at = service.context.window_image(session, service.now())
            file_row = service.context.resources._row(service.context.resources.files, session, service.now())
            images = service.context.resources._row(service.context.resources.page_images, session, service.now())
            if images is not None and (file_row is None or images.at > file_row.at) \
                    and (captured_at is None or images.at > captured_at):
                ref = next(iter(images.items.values())) if len(images.items) == 1 else None
                kind = "tab"
                p = {**p, "reference": "last_tab", "visual": True}
                intents[index] = TaskIntent.OBSERVE_BROWSER
            elif window is not None and (file_row is None or captured_at > file_row.at) \
                    and (images is None or captured_at > images.at):
                intents[index] = TaskIntent.OBSERVE_WINDOW
                params.append({**p, "reference": "last_window"})
                continue
        if ref is None:
            return None, ("No tengo una referencia reciente y única. Indica la pestaña o la ruta del archivo."
                          if lang == "es" else "I don't have a recent, unambiguous reference. Name the tab or file path.")
        if kind == "tab":
            params.append({**p, "tab_id": ref.tab_id, "nav_id": ref.nav_id, "url": ref.url,
                           "reference_label": redact_text(ref.title or ref.url)[:140]})
        else:
            if reference == "last_image" and ntpath.splitext(ref.path)[1].lower() not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                return None, ("El último archivo observado no era una imagen. Indica su ruta."
                              if lang == "es" else "The last observed file wasn't an image. Give me its path.")
            params.append({**p, "folder": ref.root, "path": ref.path, "expected_sha256": ref.sha256,
                           "kind": "folder", "reference_label": ntpath.basename(ref.path)})
    return spec.model_copy(update={"intents": tuple(intents), "params": tuple(params)}), ""
