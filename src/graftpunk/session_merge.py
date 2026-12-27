"""What a session held in memory changed since it was loaded, put into the stored one.

Several programs can hold copies of one stored session. Each write-back stores
only what its own copy changed, so a copy that has been in memory for a while does
not put old values back over newer ones (:func:`graftpunk.cache.update_session_cookies`).
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from http.cookiejar import Cookie
from typing import Any

from graftpunk.session_riders import _CACHE_ATTR, _LOADED_STATE_ATTR

_CookieKey = tuple[str, str, str]


@dataclass(frozen=True, repr=False)
class LoadedState:
    """What a copy of a stored session held when it was last in step with the store.

    Lives in memory only: a session class whose pickle holds its whole
    ``__dict__`` stores None in its place, so a replaced cookie is not stored and
    an older release needs no class it lacks. ``repr`` is the default one, so no
    log line shows a cookie's value.

    Attributes:
        slot: The slot the copy was loaded from or saved to.
        login_id: The slot's ``login_id`` at that moment.
        cookies: Every cookie's attributes, by domain, path and name.
        tokens: The cached tokens, by name.
    """

    slot: str
    login_id: str | None
    cookies: Mapping[_CookieKey, str]
    tokens: Mapping[str, Any]

    def __reduce__(self) -> tuple[type, tuple[()]]:
        return type(None), ()

    def __copy__(self) -> LoadedState:
        return self

    def __deepcopy__(self, _memo: dict[int, Any]) -> LoadedState:
        return self


def _cookie_key(cookie: Cookie) -> _CookieKey:
    return cookie.domain, cookie.path, cookie.name


def _cookie_state(cookie: Cookie) -> str:
    return repr(sorted(vars(cookie).items()))


@dataclass(frozen=True, repr=False)
class HeldState:
    """The cookies and tokens a session holds now, read once, so that what a
    write-back stores and what it remembers having stored are the same."""

    cookies: tuple[Cookie, ...]
    tokens: Mapping[str, Any] | None

    @classmethod
    def of(cls, session: Any) -> HeldState:
        tokens = getattr(session, _CACHE_ATTR, None)
        return cls(
            tuple(copy.copy(cookie) for cookie in session.cookies),
            dict(tokens) if isinstance(tokens, Mapping) else None,
        )

    def loaded_as(self, slot: str, login_id: str | None) -> LoadedState:
        return LoadedState(
            slot,
            login_id,
            {_cookie_key(cookie): _cookie_state(cookie) for cookie in self.cookies},
            dict(self.tokens or {}),
        )

    def changed_cookies(self, since: LoadedState | None) -> list[Cookie]:
        """The cookies that are new or different since *since*; all of them for None."""
        if since is None:
            return list(self.cookies)
        return [
            cookie
            for cookie in self.cookies
            if since.cookies.get(_cookie_key(cookie)) != _cookie_state(cookie)
        ]

    def merged_tokens(self, stored: Mapping[str, Any], since: LoadedState | None) -> dict[str, Any]:
        """*stored* with this session's token changes.

        A token this session dropped (the site refused it) goes from the store too,
        unless another holder has replaced it since.
        """
        if self.tokens is None:
            return dict(stored)
        if since is None:
            return dict(self.tokens)
        merged = dict(stored)
        for name, token in self.tokens.items():
            if since.tokens.get(name) != token:
                merged[name] = token
        for name, token in since.tokens.items():
            if name not in self.tokens and merged.get(name) == token:
                del merged[name]
        return merged


def loaded_state(session: Any) -> LoadedState | None:
    """What *session* held when it was last in step with a slot, or None when it
    was never loaded from or saved to one."""
    state = getattr(session, _LOADED_STATE_ATTR, None)
    return state if isinstance(state, LoadedState) else None
