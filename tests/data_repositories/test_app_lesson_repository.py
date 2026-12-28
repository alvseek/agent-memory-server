"""The ``AppLessonRepository`` contract, on both engines.

The rule worth most here is "one active row per account, place and text", because two workers
may learn the same thing at the same moment and only the database can settle that.
"""

from __future__ import annotations

import random
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from munnin.configuration.config import Config
from munnin.data_entities.app_lesson import AppLesson, SectionCount
from munnin.data_repositories.app_lesson_repository import SqliteAppLessonRepository
from munnin.data_repositories.postgres_app_lesson_repository import PostgresAppLessonRepository


def _repo(config: Config, user_id: str = "alvi"):
    if config.db_backend == "postgres":
        return PostgresAppLessonRepository(config.db_url, user_id=user_id)
    return SqliteAppLessonRepository(config.db_path, user_id=user_id)


def _lesson(uuid: str, lesson: str = "Escape leaves Play mode", *, app: str = "editor",
            access: str = "windows", section: str = "general",
            date: str = "2026-12-27T10:00:00.000000+00:00") -> AppLesson:
    return AppLesson(
        uuid=uuid, app=app, access=access, section=section, lesson=lesson, created_date=date
    )


def test_lessons_come_back_oldest_first_across_apps(two_accounts: Config) -> None:
    repo = _repo(two_accounts)
    newest = _lesson("a", "third", date="2026-12-27T10:00:02.000000+00:00")
    oldest = _lesson("c", "first", app="windows", access="shared")
    middle = _lesson("b", "second", date="2026-12-27T10:00:01.000000+00:00")
    for row in (newest, oldest, middle, _lesson("d", "other", app="blender")):
        assert repo.add(row) == (row, True)
    assert repo.active(["editor", "windows", "nowhere"]) == [oldest, middle, newest]
    assert sorted(repo.counts(), key=lambda row: row.app) == [
        SectionCount(app="blender", access="windows", section="general", count=1),
        SectionCount(app="editor", access="windows", section="general", count=2),
        SectionCount(app="windows", access="shared", section="general", count=1),
    ]


def test_a_repeat_returns_the_row_that_is_already_there(two_accounts: Config) -> None:
    repo = _repo(two_accounts)
    first = _lesson("a")
    assert repo.add(first) == (first, True)
    assert repo.add(_lesson("b", date="2026-12-28T10:00:00.000000+00:00")) == (first, False)
    assert repo.active(["editor"]) == [first]
    # The same words about another app, access or section are another lesson.
    assert repo.add(_lesson("c", app="blender"))[1] is True
    assert repo.add(_lesson("d", access="macos"))[1] is True
    assert repo.add(_lesson("e", section="play"))[1] is True


def test_a_deleted_lesson_is_gone_and_can_be_added_again(two_accounts: Config) -> None:
    repo = _repo(two_accounts)
    repo.add(_lesson("a"))
    assert repo.delete("a", "2026-12-28") is True
    assert repo.delete("a", "2026-12-29") is True  # a retry is safe
    assert repo.delete("unknown", "2026-12-28") is False
    assert repo.active(["editor"]) == []
    assert repo.counts() == []
    again = _lesson("b")
    assert repo.add(again) == (again, True)
    assert repo.delete("b", "2026-12-30") is True  # two deleted rows with one text are fine
    assert repo.active(["editor"]) == []


def test_another_account_neither_sees_nor_deletes_it(two_accounts: Config) -> None:
    mine, theirs = _repo(two_accounts), _repo(two_accounts, "roy")
    mine.add(_lesson("a"))
    assert theirs.active(["editor"]) == []
    assert theirs.counts() == []
    assert theirs.delete("a", "2026-12-28") is False
    assert theirs.add(_lesson("b"))[1] is True
    assert [row.uuid for row in mine.active(["editor"])] == ["a"]


def test_simultaneous_adds_keep_one_copy_of_each_and_lose_none(two_accounts: Config) -> None:
    """Eight connections, released together: all bring one shared lesson and one of their own."""
    workers = 8
    _repo(two_accounts).counts()  # migrate first: the subject is the insert
    barrier = Barrier(workers)

    def add(i: int):
        repo = _repo(two_accounts)
        repo.counts()
        barrier.wait(timeout=20)
        return repo.add(_lesson(f"same-{i}", "same")), repo.add(_lesson(f"own-{i}", f"own {i}"))

    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(add, range(workers)))
    assert sum(same[1] for same, _ in results) == 1
    assert len({same[0].uuid for same, _ in results}) == 1
    assert all(own[1] for _, own in results)
    assert len(_repo(two_accounts).active(["editor"])) == workers + 1


def test_the_longest_lesson_fits_the_unique_index(two_accounts: Config) -> None:
    """PostgreSQL refuses an index row above about 2,700 bytes. The limits allow 500 characters
    of four bytes each, random here because a repetitive text would be compressed."""
    rng = random.Random(1)
    text = "".join(chr(rng.randrange(0x20000, 0x2A6D0)) for _ in range(500))
    row = _lesson("a", text, app="x" * 64, access="y" * 64, section="z" * 64)
    assert _repo(two_accounts).add(row) == (row, True)


def test_a_lesson_needs_a_real_account(two_accounts: Config) -> None:
    with pytest.raises(Exception, match="(?i)foreign key"):
        _repo(two_accounts, "ghost").add(_lesson("a"))


@pytest.mark.postgres
@pytest.mark.parametrize("two_accounts", ["postgres"], indirect=True)
def test_an_add_waits_for_an_uncommitted_twin(two_accounts: Config) -> None:
    """The race itself, held open: the second add must wait and then return the first row."""
    import psycopg

    repo = _repo(two_accounts)
    repo.counts()
    with ThreadPoolExecutor(1) as pool, psycopg.connect(two_accounts.db_url) as other:
        other.execute(
            "INSERT INTO app_lesson (uuid, user_id, app, access, section, lesson, created_date) "
            "VALUES ('first', 'alvi', 'editor', 'windows', 'general', 'same', '2026-12-27')"
        )
        waiting = pool.submit(repo.add, _lesson("second", "same"))
        with pytest.raises(TimeoutError):
            waiting.result(timeout=1)
        other.commit()
        row, added = waiting.result(timeout=20)
    assert (row.uuid, added) == ("first", False)
