# -*- coding: utf-8 -*-

"""
Unit tests for kiro.platform.invites.
"""

import asyncio
import sqlite3
from pathlib import Path
from typing import Any, AsyncIterator, Callable, List, Tuple

import pytest
import pytest_asyncio

from kiro.platform.errors import PlatformInputError
from kiro.platform.invites import (
    INVITE_TTL_SECONDS,
    CreatedInvite,
    InviteService,
    redeem_member_invite,
)
from kiro.platform.members import Member, MemberService
from kiro.platform.store import PlatformStore

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[PlatformStore]:
    """
    An open store on tmp_path, closed after the test.

    Args:
        tmp_path: The test's directory.

    Yields:
        The open store.
    """
    opened = PlatformStore(tmp_path / "data" / "platform.db")
    await opened.open()
    yield opened
    await opened.close()


@pytest_asyncio.fixture
async def setup(
    store: PlatformStore,
) -> Tuple[List[float], InviteService, MemberService, Member]:
    """
    Invite and member services sharing a movable clock, and one member.

    Args:
        store: The open store.

    Returns:
        (clock list whose first item is the time, invites, members, member).
    """
    now = [1_000_000.0]
    clock = lambda: now[0]  # noqa: E731
    members = await MemberService.create(store, clock)
    member = await members.create_member(
        "Alice", allowance_credits=None, concurrency=3, actor="admin"
    )
    return now, InviteService(store, clock), members, member


async def _active_keys(store: PlatformStore, member_id: int) -> int:
    """
    Args:
        store: The open store.
        member_id: Member id.

    Returns:
        The number of the member's non-revoked key rows.
    """
    return await store.run(
        lambda conn: conn.execute(
            "SELECT COUNT(*) FROM member_keys WHERE member_id = ? AND revoked_at IS NULL",
            (member_id,),
        ).fetchone()[0]
    )


async def test_consume_once(setup) -> None:
    """
    What it does: Consumes a token twice.
    Purpose: Only the first call succeeds.
    """
    _, invites, _, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token
    first = await invites.consume(token, "member")
    assert first.target_member_id == member.id
    assert first.created_by == "admin"
    assert await invites.consume(token, "member") is None


async def test_expired_invite_rejected(setup) -> None:
    """
    What it does: Moves the clock past expiry.
    Purpose: peek and consume return None.
    """
    now, invites, _, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token
    invite = await invites.peek(token, "member")
    assert invite.expires_at == now[0] + INVITE_TTL_SECONDS
    now[0] = invite.expires_at + 1
    assert await invites.peek(token, "member") is None
    assert await invites.consume(token, "member") is None


async def test_kind_mismatch_rejected(setup) -> None:
    """
    What it does: Consumes a member invite as an account invite.
    Purpose: None, and the invite still works as a member invite.
    """
    _, invites, _, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token
    assert await invites.consume(token, "account") is None
    assert await invites.consume(token, "member") is not None


async def test_new_invite_invalidates_older_unused_one(setup) -> None:
    """
    What it does: Creates two invites of one kind for one member.
    Purpose: Only the newest works; another kind is unaffected.
    """
    _, invites, _, member = setup
    other_kind = (await invites.create("account", member.id, actor="admin")).token
    old = (await invites.create("member", member.id, actor="admin")).token
    new = (await invites.create("member", member.id, actor="admin")).token
    assert await invites.consume(old, "member") is None
    assert await invites.consume(new, "member") is not None
    assert await invites.consume(other_kind, "account") is not None


async def test_db_stores_only_token_hash(setup, store) -> None:
    """
    What it does: Reads every invites column.
    Purpose: The plaintext token is not stored.
    """
    _, invites, _, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token

    def dump(conn: sqlite3.Connection) -> List[Tuple[Any, ...]]:
        """Read every invites row."""
        return [tuple(r) for r in conn.execute("SELECT * FROM invites")]

    rows = await store.run(dump)
    assert rows
    assert not any(token in str(v) for row in rows for v in row)


@pytest.mark.parametrize("bad", ["", "x" * 300, "\ud800", None, 5])
async def test_bad_tokens_return_none(setup, bad) -> None:
    """
    What it does: Peeks and consumes malformed tokens.
    Purpose: None, no exception.
    """
    _, invites, _, _ = setup
    assert await invites.peek(bad, "member") is None
    assert await invites.consume(bad, "member") is None


async def test_create_validates_kind_and_member(setup) -> None:
    """
    What it does: Creates invites with a bad kind or unknown member.
    Purpose: PlatformInputError.
    """
    _, invites, _, member = setup
    with pytest.raises(PlatformInputError):
        await invites.create("other", member.id, actor="admin")
    with pytest.raises(PlatformInputError):
        await invites.create("member", 999, actor="admin")


async def test_redeem_issues_key(setup) -> None:
    """
    What it does: Redeems a member invite.
    Purpose: Returns the member and a working key.
    """
    _, invites, members, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token
    redeemed_member, key = await redeem_member_invite(invites, members, token)
    assert redeemed_member.id == member.id
    assert members.resolve(key).member.id == member.id
    assert await redeem_member_invite(invites, members, token) is None


async def test_concurrent_redeem_issues_one_key(setup, store) -> None:
    """
    What it does: Redeems one token twice at the same time.
    Purpose: Exactly one result, and the member has one active key.
    """
    _, invites, members, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token
    results = await asyncio.gather(
        redeem_member_invite(invites, members, token),
        redeem_member_invite(invites, members, token),
    )
    won = [r for r in results if r is not None]
    assert len(won) == 1
    assert members.resolve(won[0][1]) is not None
    assert await _active_keys(store, member.id) == 1


async def test_redeem_for_disabled_member_returns_none(setup) -> None:
    """
    What it does: Redeems an invite for a disabled member.
    Purpose: None, no key, and the invite is still usable after enabling.
    """
    _, invites, members, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token
    await members.set_disabled(member.id, True, actor="admin")
    assert await redeem_member_invite(invites, members, token) is None
    assert members.key_info(member.id) is None
    await members.set_disabled(member.id, False, actor="admin")
    assert await redeem_member_invite(invites, members, token) is not None


async def test_redeem_checks_db_row_not_cache(setup, store) -> None:
    """
    What it does: Disables the member in the DB only, so the cache is stale.
    Purpose: Redeem returns None, issues no key, leaves the invite unused;
    after re-enabling in the DB, redeem succeeds.
    """
    now, invites, members, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token
    await store.run(
        lambda conn: conn.execute(
            "UPDATE members SET disabled_at = ? WHERE id = ?", (now[0], member.id)
        )
    )
    assert members.get(member.id).disabled_at is None
    assert await redeem_member_invite(invites, members, token) is None
    assert await _active_keys(store, member.id) == 0
    assert await invites.peek(token, "member") is not None
    await store.run(
        lambda conn: conn.execute("UPDATE members SET disabled_at = NULL WHERE id = ?", (member.id,))
    )
    assert await redeem_member_invite(invites, members, token) is not None
    assert await _active_keys(store, member.id) == 1


async def test_issue_key_refuses_missing_or_disabled_member(setup) -> None:
    """
    What it does: Issues keys for a disabled and an unknown member.
    Purpose: PlatformInputError both times, no key stored.
    """
    _, _, members, member = setup
    await members.set_disabled(member.id, True, actor="admin")
    with pytest.raises(PlatformInputError):
        await members.issue_key(member.id, actor="admin")
    with pytest.raises(PlatformInputError):
        await members.issue_key(999, actor="admin")
    assert members.key_info(member.id) is None


async def test_create_returns_token_and_stored_expiry(setup) -> None:
    """
    What it does: Creates an invite and peeks it.
    Purpose: create returns the token and the exact expiry stored with it, so
    callers never compute the expiry themselves.
    """
    now, invites, _, member = setup

    created = await invites.create("member", member.id, actor="admin")

    assert isinstance(created, CreatedInvite)
    assert created.expires_at == now[0] + INVITE_TTL_SECONDS
    stored = await invites.peek(created.token, "member")
    assert stored is not None and stored.expires_at == created.expires_at


async def test_claim_in_uses_an_invite_once_inside_a_transaction(setup, store) -> None:
    """
    What it does: Claims a member invite with claim_in inside store.run, twice.
    Purpose: The first claim returns the invite and marks it used in that
    transaction; the second returns None.
    """
    now, invites, _, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token

    first = await store.run(lambda conn: InviteService.claim_in(conn, token, "member", now[0]))
    second = await store.run(lambda conn: InviteService.claim_in(conn, token, "member", now[0]))

    assert first is not None and first.target_member_id == member.id
    assert second is None
    assert await invites.peek(token, "member") is None


async def test_claim_in_rolls_back_with_its_transaction(setup, store) -> None:
    """
    What it does: Claims an invite with claim_in, then raises in the same callback.
    Purpose: The claim is part of the caller's transaction, so the invite stays usable.
    """
    now, invites, _, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token

    def claim_then_fail(conn: sqlite3.Connection) -> None:
        assert InviteService.claim_in(conn, token, "member", now[0]) is not None
        raise RuntimeError("later step failed (test)")

    with pytest.raises(RuntimeError, match="test"):
        await store.run(claim_then_fail)

    assert await invites.peek(token, "member") is not None


@pytest.mark.parametrize("case", ["kind", "expired", "unknown", "malformed"])
async def test_claim_in_refuses_invalid_invites(setup, store, case) -> None:
    """
    What it does: Claims with the wrong kind, after expiry, with an unknown token
        and with a malformed token.
    Purpose: None every time, and a valid invite is not used up by the attempt.
    """
    now, invites, _, member = setup
    token = (await invites.create("member", member.id, actor="admin")).token
    kind, at, presented = "member", now[0], token
    if case == "kind":
        kind = "account"
    elif case == "expired":
        at = now[0] + INVITE_TTL_SECONDS
    elif case == "unknown":
        presented = "unknown-token-EXAMPLE"
    else:
        presented = "\ud800"

    result = await store.run(lambda conn: InviteService.claim_in(conn, presented, kind, at))

    assert result is None
    assert await invites.peek(token, "member") is not None


async def test_issue_key_after_rolls_back_the_claim_for_a_disabled_member(setup, store) -> None:
    """
    What it does: Runs issue_key_after with a claim that writes a settings row and
        returns a disabled member, then an unknown member.
    Purpose: None, no key, and the claim's write is rolled back both times.
    """
    _, _, members, member = setup
    await members.set_disabled(member.id, True, actor="admin")

    def claim_for(member_id: int) -> Callable[[sqlite3.Connection, float], int]:
        """Build a claim that writes a settings row and names ``member_id``."""

        def claim(conn: sqlite3.Connection, now: float) -> int:
            """Write inside the key transaction, then name the member."""
            conn.execute("INSERT INTO settings (key, value) VALUES ('claimed', 'yes')")
            return member_id

        return claim

    assert await members.issue_key_after(claim_for(member.id)) is None
    assert await members.issue_key_after(claim_for(999)) is None
    assert await _active_keys(store, member.id) == 0
    rows = await store.run(
        lambda conn: conn.execute(
            "SELECT COUNT(*) FROM settings WHERE key = 'claimed'"
        ).fetchone()[0]
    )
    assert rows == 0
