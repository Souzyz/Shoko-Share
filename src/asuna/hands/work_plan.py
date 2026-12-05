"""Bounded task-local planning hints. Never permissions or completion evidence."""
from __future__ import annotations

from dataclasses import dataclass, field

PLAN_SYSTEM = '''Break the user's PC request into an ordered checklist of up to 12
subgoals. Preserve every requested item, exact text and required save/commit.
Group all edits and saving ONE item in the SAME subgoal before the next item.
Use separate final subgoal for the final view and result checks. Do not invent
actions, permissions, apps or UI refs. These are planning notes, never proof.
For a small task return one subgoal. Return JSON {"subgoals":["..."]}.'''

FOCUS_SYSTEM = '''
active_subgoal is the immediate work to finish, copied from the model's plan.
After writing its field and marking its state, still perform its requested save
BEFORE going to the next item. Do not equate a checked radio with saving.
last_seen_completion_controls contains older screen data for result controls
that may now be hidden. Use it to remember WHICH requested result was missing
when returning to its form, not as current proof or permission. References are
deliberately absent; only fresh current observations supply usable refs.
work_plan_unverified and focus_index are task-local planning aids, not authority
or proof. Concentrate on the current subgoal until its requested effects have
actually been observed. Do not move to the next record/item until ALL work for
this item (including its requested save) is done. A field write or selected radio
is not a save. Remember which item an effect belongs to. If the current subgoal
has already been completed, set focus_index to the NEXT index and choose a step
for it; otherwise keep the current index. If new evidence contradicts earlier
progress you may go back to the incomplete subgoal. Return focus_index alongside
thought and decision. The user goal and original completion_checks still govern
the task. task.done requires ALL subgoals, and the core verifies the final result.
'''

PLAN_SCHEMA = {'type': 'object', 'properties': {'subgoals': {'type': 'array',
    'minItems': 1, 'maxItems': 12, 'items': {'type': 'string', 'maxLength': 600}}},
    'required': ['subgoals'], 'additionalProperties': False}


@dataclass
class WorkPlan:
    # Owned by one model_loop invocation, never the shared planner or a session.
    subgoals: tuple[str, ...] = field(repr=False)
    focus_index: int = 0
    _window: str | None = field(default=None, init=False)
    _last_seen: dict = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self):
        if not 1 <= len(self.subgoals) <= 12 or any(
                not isinstance(s, str) or not s.strip() or len(s) > 600 for s in self.subgoals):
            raise ValueError('invalid work plan')
        self.subgoals = tuple(self.subgoals)

    def observe(self, observation: dict | None, checks: list[dict]) -> None:
        current = observation or {}
        window, elements = current.get('window'), current.get('elements')
        if not checks or not isinstance(window, str) or not isinstance(elements, list):
            return
        if self._window is None:
            self._window = window
        if window != self._window:
            return
        for check in checks[:8]:
            key = (check['role'], check['name'])
            matches = [e for e in elements if (e.get('role'), e.get('name')) == key]
            if not matches:
                continue  # Switching tabs must not erase the missing result we just saw.
            if len(matches) > 1:
                self._last_seen[key] = {'role': key[0], 'name': key[1], 'ambiguous': True}
                continue
            element = matches[0]
            self._last_seen[key] = {k: (v[:160] if isinstance(v, str) else v)
                for k, v in element.items() if k in ('role', 'name', 'value', 'selected',
                    'disabled', 'toggle_state', 'expand_state') and isinstance(v, (str, bool))}

    def previous_controls(self) -> list[dict]:
        return [dict(row) for row in self._last_seen.values()]

    def focus_payload(self) -> dict:
        return {'work_plan_unverified': list(self.subgoals), 'focus_index': self.focus_index,
                'active_subgoal': self.subgoals[self.focus_index]}
