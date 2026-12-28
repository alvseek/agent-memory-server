"""One lesson about how an app works, as a tenant's agents share it."""

from __future__ import annotations

from dataclasses import dataclass

#: The access of a lesson that holds wherever the app is used. It is never an app's name.
SHARED = "shared"
#: The section of a lesson that is about no part of the app in particular.
GENERAL = "general"


@dataclass(kw_only=True)
class AppLesson:
    """An active lesson. Its tenant is the repository's, and a deleted one is never read."""

    uuid: str
    app: str
    #: The app it is reached through, or ``SHARED``.
    access: str
    #: A part of the app, or ``GENERAL``.
    section: str
    lesson: str
    created_date: str


@dataclass(kw_only=True)
class SectionCount:
    """How many active lessons one section of an app has under one access."""

    app: str
    access: str
    section: str
    count: int
