"""Fork patch #4: a terminal- or one-shot-created chat open in the Desktop app is told files attach with MEDIA:."""
from types import SimpleNamespace

import pytest

from tests.fixtures.storage_seed import seed_session


async def _authority(tmp_path, monkeypatch, answer):
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore
    from gateway.session_authority import LiveSession, initialize_session_authority

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(_session_db=store.persistence, session_store=store, _draining=False,
                             _handle_message=answer, _adapter_for_source=lambda source: None)
    authority = await initialize_session_authority(runner, profile_id='p', instance_id='owner')
    seed_session(authority.persistence, 's', 'telegram')
    authority.sessions['s'] = LiveSession(SessionSource(platform=Platform.TELEGRAM, chat_id='c'), 's')
    return authority


@pytest.mark.asyncio
async def test_desktop_submit_into_a_terminal_created_chat_tells_the_model_where_it_renders(tmp_path, monkeypatch):
    """A one-shot / CLI chat continued in the Desktop app keeps its terminal prompt ("MEDIA: tags are
    not intercepted"), so while the app has it open each turn carries a note that files attach with
    MEDIA:. A chat created in the app, and a terminal chat the app has closed, get none."""
    from gateway import session_surface
    from gateway.session_controls import AuthorityConnection
    from gateway.session_surface import DESKTOP_VIEWER_NOTE, surface_turn_note

    seen = []
    async def answer(event):
        seen.append(surface_turn_note(SimpleNamespace(valid_tool_names=set())))
        return 'ok'
    authority = await _authority(tmp_path, monkeypatch, answer)
    platform = {'value': 'cli'}
    monkeypatch.setattr(session_surface, '_session_platform', lambda authority, live: platform['value'])
    desktop = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    terminal = AuthorityConnection(authority, object(), {'user_id': 'owner'})

    async def submit(connection, request_id):
        reply = await connection.dispatch({'id': request_id, 'method': 'prompt.submit', 'params': {
            'session_id': 's', 'submission_id': request_id, 'text': 'attach the pdf'}})
        assert reply['result']['status'] == 'queued', reply
        await authority.sessions['s'].task
    try:
        opened = await desktop.dispatch({'id': 1, 'method': 'session.resume',
                                         'params': {'session_id': 's', 'source': 'desktop'}})
        assert 'result' in opened, opened
        await terminal.dispatch({'id': 2, 'method': 'session.resume', 'params': {'session_id': 's'}})
        await submit(desktop, 'from-app')
        await submit(terminal, 'app-is-watching')
        platform['value'] = 'desktop'
        await submit(desktop, 'app-chat')
        platform['value'] = 'cli'
        await desktop.close()
        await submit(terminal, 'terminal-only')
    finally:
        await desktop.close()
        await terminal.close()

    rows = authority.persistence.admissions.list(session_id='s', pending_only=False)
    assert all('surface_v1' not in row.payload for row in rows), 'decided when the turn runs, never committed'
    assert seen == [DESKTOP_VIEWER_NOTE, DESKTOP_VIEWER_NOTE, '', '']
