# -*- coding: utf-8 -*-

# Kiro Gateway
# https://github.com/jwadow/kiro-gateway
# Copyright (C) 2025 Jwadow
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Append-only audit trail for the team account platform."""

import json
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    from kiro.platform.store import PlatformStore


@dataclass(frozen=True)
class AuditEvent:
    """
    One audit row.

    Attributes:
        id: Row id.
        ts: Unix time of the event.
        actor: "admin", "member:<id>" or "system".
        action: Action name such as "member.create".
        target: What the action touched, if anything.
        detail: Extra fields; never holds a key, token, code or secret.
    """

    id: int
    ts: float
    actor: str
    action: str
    target: Optional[str]
    detail: Dict[str, Any]


def record_audit(
    conn: sqlite3.Connection,
    ts: float,
    actor: str,
    action: str,
    target: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Insert an audit row inside the caller's transaction.

    Args:
        conn: Connection inside a PlatformStore.run callback.
        ts: Unix time of the event.
        actor: "admin", "member:<id>" or "system".
        action: Action name.
        target: What the action touched.
        detail: JSON-serializable fields; must not contain secrets.
    """
    conn.execute(
        "INSERT INTO audit (ts, actor, action, target, detail_json) VALUES (?, ?, ?, ?, ?)",
        (ts, actor, action, target, json.dumps(detail) if detail else None),
    )


async def list_audit(
    store: "PlatformStore", limit: int = 100, before_id: Optional[int] = None
) -> List[AuditEvent]:
    """
    Read audit events, newest first.

    Args:
        store: Open platform store.
        limit: Maximum number of events.
        before_id: Only events with a smaller id (for paging).

    Returns:
        Events ordered by id descending.
    """

    def read(conn: sqlite3.Connection) -> List[AuditEvent]:
        sql = "SELECT id, ts, actor, action, target, detail_json FROM audit"
        params: List[Any] = []
        if before_id is not None:
            sql += " WHERE id < ?"
            params.append(before_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(0, limit))
        return [
            AuditEvent(r[0], r[1], r[2], r[3], r[4], json.loads(r[5]) if r[5] else {})
            for r in conn.execute(sql, params)
        ]

    return await store.run(read)
