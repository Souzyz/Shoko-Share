"""Controles del inventario: un homónimo no es una reserva de propuestas."""

from __future__ import annotations

import textwrap

import pytest

from _proposal_reservations_audit import reservation_calls


def calls(source: str):
    return reservation_calls(textwrap.dedent(source))


def test_distinguishes_constructor_and_import_alias_from_homonym() -> None:
    result = calls('''
        from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo as Repo
        class Allowance:
            def reserve(self): pass
        async def work(db):
            repo = Repo(db)
            alias = repo
            reservar = alias.reserve
            await reservar()
            allowance = Allowance()
            allowance.reserve()
    ''')
    assert [call.kind for call in result] == ["proposal", "other"]


def test_follows_typed_dependency_through_tuple_assignment() -> None:
    result = calls('''
        from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo as R
        class WebAllowance:
            def reserve(self): pass
        class Service:
            def __init__(self, repo: R, allowance: WebAllowance):
                self.repo, self.allowance = repo, allowance
            async def run(self):
                await self.repo.reserve()
                self.allowance.reserve()
    ''')
    assert [call.kind for call in result] == ["proposal", "other"]


@pytest.mark.parametrize("receiver", ["unknown", "factory()"])
def test_unknown_receivers_remain_auditable(receiver: str) -> None:
    result = calls(f"async def work(unknown):\n    await {receiver}.reserve()")
    assert len(result) == 1
    assert result[0].kind == "unresolved"


def test_import_module_alias_and_multiline_call() -> None:
    result = calls('''
        import asuna.storage.repos.proposal_reservations as mod
        async def work(db):
            await mod.ProposalReservationsRepo(db).reserve(
                "owner", "session")
    ''')
    assert len(result) == 1
    assert result[0].kind == "proposal"


def test_comments_literals_and_method_definitions_are_not_calls() -> None:
    assert calls('''
        # repo.reserve()
        message = "repo.reserve()"
        class Class:
            def reserve(self): pass
    ''') == []


def test_new_proposal_call_in_unrelated_module_is_not_silently_exempted() -> None:
    source = '''
        from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
        class Allowance:
            def reserve(self): pass
        async def work(allowance: Allowance, proposal: ProposalReservationsRepo):
            allowance.reserve()
    '''
    before = calls(source)
    after = calls(source + "    await proposal.reserve()\n")
    assert [call for call in before if call.kind != "other"] == []
    assert len([call for call in after if call.kind != "other"]) == 1


def test_shadowed_alias_is_not_falsely_classified_as_unrelated() -> None:
    result = calls('''
        class Allowance:
            def reserve(self): pass
        async def work(unknown):
            allowance = Allowance()
            allowance = unknown
            allowance.reserve()
    ''')
    assert result[0].kind == "unresolved"


def test_alias_inside_branch_and_merged_bound_method_still_count() -> None:
    result = calls('''
        from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo as R
        async def work(repo: R, condition):
            if condition:
                create = repo.reserve
                await create()
            await create()
    ''')
    assert [call.kind for call in result] == ["proposal", "unresolved"]
