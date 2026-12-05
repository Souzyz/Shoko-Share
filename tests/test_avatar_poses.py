"""New poses reach the existing core and IPC, without another inference."""
import asyncio

import pytest

from asuna.core.avatar import AvatarCommand, AvatarGesture, AvatarReceipt, avatar_request
from test_avatar_interaction import state, acknowledge, Port
from test_desktop_avatar import ipc, packet_from
from test_presence_transaccional import db, persona_dir, build, Proveedor, NOW


CASES = [
    ("Haz una pose orgullosa", "orgullosa"),
    ("Hey Shoko, can you strike a proud pose?", "orgullosa"),
    ("Ponte pensativa", "pensar"),
    ("Please strike a thinking pose", "pensar"),
    ("Haz una pose de escuchar", "escuchar"),
    ("Could you strike a listening pose?", "escuchar"),
    ("Ponte cómoda", "descansar"),
    ("Strike a relaxed pose", "descansar"),
    ("Hey Shoko, wave at me", "saludar"),
]


@pytest.mark.parametrize("text,gesture", CASES)
async def test_pose_command_core_no_llm_and_no_replay(db, persona_dir, text, gesture):
    provider = Proveedor()
    core = build(db, persona_dir, provider)
    port = Port()
    port.result = AvatarReceipt(outcome="applied", state=state(gesture=gesture))
    core.bind_avatar(port)
    result = await core.handle("poses", text, now=NOW)
    assert port.calls == [AvatarCommand(gesture)]
    assert not result.llm_called and provider.call_count == 0
    assert result.persisted and not result.memory_evidence and not result.tool_evidence
    assert result.avatar_gesture is None  # direct receipt; UI must not repeat it


@pytest.mark.parametrize("text", [
    '"Hey Shoko, can you strike a proud pose?"',
    "Don't strike a proud pose", "No te pongas orgullosa",
    "Yesterday I asked you to strike a proud pose",
    "Strike a proud pose and open my email", "Ponte cómoda mañana",
    "If I ask you to strike a thinking pose, what happens?",
])
def test_mentions_quotes_negations_and_compound_requests_do_not_act(text):
    assert avatar_request(text) is None


@pytest.mark.parametrize("gesture", ["orgullosa", "pensar", "escuchar", "descansar"])
async def test_new_pose_v5_ipc_and_old_player_rejection(qtbot, ipc, gesture):
    client, server, _, peers = ipc
    client._protocol = 5
    task = asyncio.create_task(client.execute(AvatarCommand(gesture)))
    await asyncio.sleep(0)
    peer, packet = packet_from(qtbot, server, peers)
    assert packet["command"] == "gesture" and packet["gesture"] == gesture
    assert packet["automatic"] is False and packet["speech_level"] == 0
    acknowledge(peer, packet, changes={"gesture": gesture, "activity": "idle"})
    qtbot.waitUntil(lambda: not client._busy)
    receipt = await task
    assert receipt.outcome == "applied" and receipt.state.gesture is AvatarGesture(gesture)

    task = asyncio.create_task(client.execute(AvatarCommand(gesture)))
    await asyncio.sleep(0)
    peer, packet = packet_from(qtbot, server, peers)
    acknowledge(peer, packet, accepted=False, changes={"activity": "idle"})
    qtbot.waitUntil(lambda: not client._busy)
    assert (await task).outcome == "rejected"
