"""Study UI coordinator. Facade owns data and exclusion with conversation."""
import asyncio
import logging

from asuna.documents.models import PdfError

logger = logging.getLogger(__name__)

TASKS = {
    'explain': 'Explica esta página del PDF con un ejemplo sencillo.',
    'notes': 'Resume esta página del PDF en apuntes con conceptos y relaciones importantes.',
    'practice': 'Prepara tres preguntas de práctica sobre esta página del PDF. Deja las soluciones al final.',
    'review': 'Hazme un plan de estudio de veinte minutos para repasar esta página del PDF.',
}


class StudyController:
    def __init__(self, view, chat_view, facade, conversation, spawn):
        self.view, self._chat_view, self._facade = view, chat_view, facade
        self._conversation, self._spawn = conversation, spawn
        self._session = None
        self._ready = False
        self._visible = False
        self._closed = False
        self._generation = 0
        self._page_generation = 0
        self._tasks = set()
        self._operation = None
        self._read = None
        self._inventory = None
        view.visibility_changed.connect(self._visibility)
        view.create_requested.connect(lambda name: self._mutate('create_study_space', name))
        view.space_requested.connect(lambda space: self._mutate('select_study_space', space))
        view.add_requested.connect(lambda path: self._mutate('add_study_document', path))
        view.remove_requested.connect(lambda doc: self._mutate('remove_study_document', doc))
        view.page_requested.connect(self._request_page)
        view.question_requested.connect(self._question)
        view.cancel_requested.connect(self.cancel)
        chat_view.companion_snapshot.connect(self.on_snapshot)

    def _launch(self, coroutine):
        task = self._spawn(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _current(self, session, generation):
        return not self._closed and self._visible and self._session == session and self._generation == generation

    def _set_state(self):
        self.view.set_state(ready=self._ready, busy=self._operation is not None)

    def on_snapshot(self, snapshot):
        if self._closed:
            return
        changed = self._session != snapshot.session_activa
        was_ready = self._ready
        self._ready = (snapshot.puede_enviar and snapshot.document.available
                       and snapshot.confirmacion is None and not snapshot.document_busy)
        if changed:
            self._invalidate()
            self._session = snapshot.session_activa
            self.view.clear_private()
            if self._visible:
                self.refresh()
        elif self._visible and self._ready and not was_ready and self._operation is None:
            self.refresh()
        self._set_state()

    def _invalidate(self):
        self._generation += 1
        self._page_generation += 1
        for task in list(self._tasks):
            task.cancel()

    def _visibility(self, visible):
        if self._closed:
            return
        self._visible = visible
        if visible:
            self.refresh()
        else:
            self._invalidate()

    def refresh(self):
        if self._closed or not self._visible or self._session is None:
            return
        if self._inventory is not None and not self._inventory.done():
            self._inventory.cancel()
        self._inventory = self._launch(self._load(self._session, self._generation))

    async def _load(self, session, generation):
        try:
            spaces = await self._facade.list_study_spaces()
            space = await self._facade.get_study_space(session)
            documents = await self._facade.list_study_documents(session)
            if self._current(session, generation):
                self.view.render_inventory(spaces, space, documents)
                if not documents:
                    self.view.notice.setText('Añade un PDF a esta materia.' if space else
                                             'Elige o crea una materia para reunir sus PDFs.')
                self._set_state()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._error(error, session, generation)

    def _error(self, error, session, generation):
        if self._current(session, generation):
            self.view.notice.setText(error.user_message if isinstance(error, PdfError)
                                    else 'No pude actualizar la mesa de estudio. Ciérrala y vuelve a abrirla.')
        logger.warning('Estudio no completado (%s).', type(error).__name__)

    def _mutate(self, method, value):
        if not self._ready or self._operation is not None or not self._visible or self._closed:
            return
        self._operation = self._launch(self._change(method, value, self._session, self._generation))
        self.view.notice.setText('Procesando documento…' if method == 'add_study_document' else 'Actualizando materia…')
        self._set_state()

    async def _change(self, method, value, session, generation):
        try:
            await getattr(self._facade, method)(session, value)
            if self._current(session, generation):
                await self._conversation.refresh_document()
                await self._load(session, generation)
        except asyncio.CancelledError:
            # The service settles an in-flight commit before releasing its lock.
            if self._current(session, generation):
                await self._conversation.refresh_document()
                await self._load(session, generation)
                self.view.notice.setText('Carga detenida. Se ha actualizado el estado guardado.')
            raise
        except Exception as error:
            self._error(error, session, generation)
        finally:
            self._operation = None
            if not self._closed:
                self._set_state()

    def cancel(self):
        if self._operation is not None:
            self._operation.cancel()

    def _request_page(self, document_id, page):
        if self._closed or not self._visible or self._session is None:
            return
        self._page_generation += 1
        if self._read is not None and not self._read.done():
            self._read.cancel()
        self._read = self._launch(self._load_page(self._session, self._generation,
                                                 self._page_generation, document_id, page))

    async def _load_page(self, session, generation, page_generation, document_id, number):
        try:
            page = await self._facade.read_study_page(session, document_id, number)
            if self._current(session, generation) and page_generation == self._page_generation:
                self.view.render_page(page)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if page_generation == self._page_generation:
                self._error(error, session, generation)

    def _question(self, kind, document_id, page):
        if kind not in TASKS or not self._ready or self._operation is not None:
            return
        # This is the visible button request, not a language instruction. The
        # core renders the closed task in the current preferred reply language.
        text = TASKS[kind]
        if self._conversation.send(text, study_selection=(document_id, page), study_task=kind):
            self._chat_view.show_study_response()
            self._chat_view.follow_latest_on_send()

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        self._invalidate()
        pending = list(self._tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.view.clear_private()
