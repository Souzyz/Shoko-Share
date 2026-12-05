"""Read-only conversational rendering; dates do not imply unfinished homework."""
from zoneinfo import ZoneInfo


def agenda_brief(snapshot, *, max_events=10):
    if not snapshot.connected:
        return 'Brightspace is not connected yet. You can connect its calendar in Today.'
    if snapshot.last_sync is None:
        return 'Brightspace is connected, but I have not been able to read its calendar yet.'
    if snapshot.coverage_start is None or not snapshot.coverage_start <= snapshot.day < snapshot.coverage_end:
        return 'The saved Brightspace calendar does not cover this day. Refresh it in Today.'
    zone = ZoneInfo(snapshot.timezone)
    checked = snapshot.last_sync.astimezone(zone)
    lines = [f'Brightspace published dates for {snapshot.day:%d/%m/%Y} (last checked {checked:%d/%m %H:%M}):']
    if snapshot.stale:
        lines.append('This is an older saved copy; I could not confirm the latest dates.')
    if not snapshot.events:
        lines.append('No events for this day in the saved calendar.')
    for event in snapshot.events[:max_events]:
        when = 'All day' if event.all_day else event.starts_at.astimezone(zone).strftime('%H:%M')
        lines.append(f'• {when} — {event.title}')
    if len(snapshot.events) > max_events:
        lines.append('You can see the remaining dates in Today.')
    lines.append('The calendar does not tell me whether an assignment has already been submitted.')
    return '\n'.join(lines)
