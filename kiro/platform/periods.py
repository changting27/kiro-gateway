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

"""
UTC calendar-month helpers.

A member's allowance month is the calendar month in UTC; it resets on the 1st
at 00:00 UTC.
"""

import datetime


def period_of(ts: float) -> str:
    """
    Return the allowance month of a Unix time.

    Args:
        ts: Unix time in seconds.

    Returns:
        The UTC month as "YYYY-MM".
    """
    moment = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return f"{moment.year:04d}-{moment.month:02d}"


def next_reset_at(ts: float) -> float:
    """
    Return when the allowance month containing ts ends.

    Args:
        ts: Unix time in seconds.

    Returns:
        Unix time of the next 1st-of-month 00:00 UTC, strictly after ts.
    """
    moment = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    year, month = (moment.year + 1, 1) if moment.month == 12 else (moment.year, moment.month + 1)
    return datetime.datetime(year, month, 1, tzinfo=datetime.timezone.utc).timestamp()
