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

"""Errors raised by the team account platform services."""


class PlatformInputError(ValueError):
    """
    Invalid caller input. The message is safe to show to the caller.

    The JSON APIs map this error to HTTP 400.
    """


class AccountAlreadyInPoolError(PlatformInputError):
    """The account, or another file holding the same login, is already in the pool."""


class OwnerMissingError(PlatformInputError):
    """An owner login names no member, or a member that does not exist."""


class InviteUsedError(PlatformInputError):
    """The invite an account was added with is used, expired or for another member."""
