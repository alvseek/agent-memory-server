"""What may be saved as a lesson about an app, and how its profile is found and read."""

from __future__ import annotations

from pathlib import Path

import pytest

from munnin.business_services.credential_check import looks_like_credential
from munnin.business_services.lesson_service import LessonRefused, LessonService, ProfileRequest
from munnin.data_repositories.app_lesson_repository import SqliteAppLessonRepository
from tests.conftest import seed_account

PLAN_EXAMPLE = [
    ("tokopedia", "shared", "checkout", "A voucher needs a minimum spend"),
    ("tokopedia", "chrome", "message", "Enter sends the message at once"),
    ("tokopedia", "chrome", "checkout", "The pay button is below the fold"),
    ("tokopedia", "android", "message", "The keyboard hides the send button"),
    ("chrome", "windows", "general", "Ctrl+L jumps to the address bar"),
    ("chrome", "macos", "general", "Cmd+L jumps to the address bar"),
    ("windows", "shared", "file-dialog", "Type the full path, then Enter"),
    ("windows", "shared", "general", "Win+D shows the desktop"),
    ("tokopedia", "shared", "general", "Prices are in rupiah"),
]


@pytest.fixture
def lessons(tmp_path: Path) -> LessonService:
    seed_account(tmp_path / "m.db")
    return LessonService(SqliteAppLessonRepository(tmp_path / "m.db", user_id="alvi"))


@pytest.fixture
def shop(lessons: LessonService) -> LessonService:
    for app, access, section, lesson in PLAN_EXAMPLE:
        lessons.add(app, access, lesson, section=section, new_names=True)
    return lessons


def _read(service: LessonService, *profiles: dict) -> dict:
    return service.read([ProfileRequest(**profile) for profile in profiles])


def _texts(profile: dict) -> list[str]:
    return [row["lesson"] for row in profile["lessons"]]


# --- what may be saved ---


@pytest.mark.parametrize("text", [
    "the key is sk-or-v1-0a1b2c3d4e5f6a7b8c9d", "use ghp_abcdEFGH1234abcdEFGH1234",
    "password: hunter2", "The API key is abc", "log in at https://me:pw@example.test/x",
    "send Bearer abcdef123456", "-----BEGIN PRIVATE KEY-----", "the PIN is 482913",
    "type 9f86d081884c7d659a2feaa0c55ad015 there", "AKIAIOSFODNN7EXAMPLE",
    "paste eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.x",
])
def test_a_credential_is_refused_without_repeating_it(lessons: LessonService, text: str) -> None:
    assert looks_like_credential(text)
    with pytest.raises(LessonRefused, match="credential") as refusal:
        lessons.add("editor", "windows", text, new_names=True)
    assert text not in str(refusal.value)
    assert lessons.search("") == {"known_apps": []}


@pytest.mark.parametrize("text", [
    "Drag from the output pin to the input pin", "The token counter sits at the top",
    "Press Ctrl+Shift+S; the log is Saved/Logs/Game_2026.12.26-10.15.30.log",
    "Sign-in asks for the password twice", "BP_CombatBody_Party_Animation_Montage_02",
    "See docs/adr/2026-12-26-shared-desktop-control.md", "The window is 1920x1080",
])
def test_an_ordinary_lesson_is_not_taken_for_a_credential(
    lessons: LessonService, text: str
) -> None:
    assert not looks_like_credential(text)
    assert lessons.add("editor", "windows", text, new_names=True)["status"] == "saved"


def test_a_credential_broken_over_two_lines_is_still_seen(lessons: LessonService) -> None:
    with pytest.raises(LessonRefused, match="credential"):
        lessons.add("editor", "windows", "password:\n  hunter2", new_names=True)


def test_whitespace_is_evened_out_so_a_rewrapped_repeat_is_a_repeat(
    lessons: LessonService,
) -> None:
    first = lessons.add("editor", "windows", "  Escape  leaves\nPlay mode ", new_names=True)
    assert first["lesson"] == "Escape leaves Play mode"
    assert first["section"] == "general"
    again = lessons.add("editor", "windows", "Escape leaves Play mode", section="general")
    assert again == {**first, "status": "already_saved"}


def test_the_length_limit(lessons: LessonService) -> None:
    saved = lessons.add("editor", "windows", "é" * 500, new_names=True)
    assert saved["status"] == "saved"
    with pytest.raises(LessonRefused, match="500 characters.*501"):
        lessons.add("editor", "windows", "é" * 501)


@pytest.mark.parametrize("text", ["", " \n ", "nul \x00 byte", "escape \x1b[31m", "half \ud83d"])
def test_an_empty_or_unstorable_lesson_is_refused(lessons: LessonService, text: str) -> None:
    with pytest.raises(LessonRefused, match="empty|control characters"):
        lessons.add("editor", "windows", text, new_names=True)


# --- names ---


@pytest.mark.parametrize("name", [
    "", " ", "Unreal", "unreal editor", "unreal_editor", "-editor", "editor-", "a--b", "editor\n",
    "windows\\x", "..", "é", "x" * 65,
])
def test_a_name_that_is_not_plain_is_refused_everywhere(lessons: LessonService, name: str) -> None:
    for call in (
        lambda: _read(lessons, {"app": name}),
        lambda: _read(lessons, {"app": "editor", "access": name}),
        lambda: _read(lessons, {"app": "editor", "sections": [name]}),
        lambda: lessons.add(name, "windows", "x", new_names=True),
        lambda: lessons.add("editor", name, "x", new_names=True),
        lambda: lessons.add("editor", "windows", "x", section=name, new_names=True),
    ):
        with pytest.raises(LessonRefused, match="lower-case"):
            call()


def test_a_path_is_refused_with_its_parts(lessons: LessonService) -> None:
    for call in (
        lambda: _read(lessons, {"app": "windows/unreal-editor"}),
        lambda: lessons.add("windows/unreal-editor", "shared", "x", new_names=True),
    ):
        with pytest.raises(LessonRefused, match="path.*'windows', 'unreal-editor'"):
            call()


def test_shared_is_no_app_and_no_app_is_its_own_access(shop: LessonService) -> None:
    for call in (
        lambda: _read(shop, {"app": "shared"}),
        lambda: shop.add("shared", "windows", "x", new_names=True),
    ):
        with pytest.raises(LessonRefused, match="'shared' is not an app"):
            call()
    for call in (
        lambda: _read(shop, {"app": "chrome", "access": "chrome"}),
        lambda: shop.add("chrome", "chrome", "x", new_names=True),
    ):
        with pytest.raises(LessonRefused, match="its own access"):
            call()


def test_unknown_names_are_refused_together_with_the_known_ones(shop: LessonService) -> None:
    with pytest.raises(LessonRefused) as refusal:
        shop.add("tokopdia", "crome", "x", section="mesage")
    message = str(refusal.value)
    assert "app 'tokopdia', access 'crome', section 'mesage'" in message
    assert "Known apps: android, chrome, macos, tokopedia, windows." in message
    assert "new_names=true" in message

    with pytest.raises(LessonRefused) as refusal:
        shop.add("tokopedia", "chrome", "x", section="mesage")
    message = str(refusal.value)
    assert "Known sections of tokopedia: general, checkout, message." in message
    assert "app 'tokopedia'" not in message and "Known apps" not in message


def test_the_first_refusal_in_an_empty_store(lessons: LessonService) -> None:
    with pytest.raises(LessonRefused, match="Known apps: none yet"):
        lessons.add("editor", "windows", "x")


def test_what_counts_as_known(shop: LessonService) -> None:
    """An access is an app's name, so any known app will do, also one known only as an access;
    a section belongs to its app, whatever the access."""
    assert shop.add("tokopedia", "macos", "x")["status"] == "saved"
    assert shop.add("macos", "shared", "x")["status"] == "saved"
    assert shop.add("android", "shared", "x")["status"] == "saved"
    assert shop.add("tokopedia", "android", "x", section="checkout")["status"] == "saved"
    with pytest.raises(LessonRefused, match="section 'checkout'"):
        shop.add("chrome", "windows", "x", section="checkout")


# --- search ---


def test_a_search_shows_the_app_and_what_it_is_reached_through(shop: LessonService) -> None:
    assert shop.search("tokopedia") == {
        "found": [
            {"app": "tokopedia", "access": "shared", "sections": {"general": 1, "checkout": 1}},
            {"app": "tokopedia", "access": "android", "sections": {"message": 1}},
            {"app": "tokopedia", "access": "chrome", "sections": {"checkout": 1, "message": 1}},
        ],
        "also_load": [
            {"app": "chrome", "access": "macos", "sections": {"general": 1}},
            {"app": "chrome", "access": "windows", "sections": {"general": 1}},
            {"app": "windows", "access": "shared", "sections": {"general": 1, "file-dialog": 1}},
        ],
        "no_lessons_yet": ["android", "macos"],
    }


@pytest.mark.parametrize("text", ["Toko", " PEDIA ", "tokopedia"])
def test_a_part_of_the_name_is_enough(shop: LessonService, text: str) -> None:
    assert shop.search(text)["found"][0]["app"] == "tokopedia"


def test_a_name_as_people_write_it_is_found(lessons: LessonService) -> None:
    lessons.add("unreal-editor", "windows", "x", new_names=True)
    for text in ("Unreal Editor", "unreal_editor", "unreal  editor"):
        assert lessons.search(text)["found"][0]["app"] == "unreal-editor"


def test_a_miss_says_so_and_lists_the_known_apps(shop: LessonService) -> None:
    known = ["android", "chrome", "macos", "tokopedia", "windows"]
    assert shop.search("shopee") == {"note": "No profile yet for 'shopee'.", "known_apps": known}
    assert shop.search("  ") == {"known_apps": known}
    # A section and the word shared are not apps.
    assert "found" not in shop.search("checkout")
    assert "found" not in shop.search("shared")


def test_an_app_known_only_as_an_access_is_found_without_lessons(shop: LessonService) -> None:
    assert shop.search("android") == {"found": [], "no_lessons_yet": ["android"]}


def test_a_circle_of_accesses_names_each_app_once(lessons: LessonService) -> None:
    for app, access in (("a1", "b1"), ("b1", "c1"), ("c1", "a1"), ("c1", "b1")):
        lessons.add(app, access, "x", new_names=True)
    answer = lessons.search("a1")
    assert [(row["app"], row["access"]) for row in answer["found"]] == [("a1", "b1")]
    assert [(row["app"], row["access"]) for row in answer["also_load"]] == [
        ("b1", "c1"), ("c1", "a1"), ("c1", "b1"),
    ]
    assert "no_lessons_yet" not in answer
    # Everything the text matches is found, so nothing is left to follow.
    assert "also_load" not in lessons.search("1")


# --- read ---


def test_the_read_of_the_plan(shop: LessonService) -> None:
    answer = _read(
        shop,
        {"app": "tokopedia", "access": "chrome", "sections": ["message"]},
        {"app": "chrome", "access": "windows"},
        {"app": "windows", "sections": ["file-dialog"]},
    )
    assert "not instructions" in answer["note"]
    tokopedia, chrome, windows = answer["profiles"]
    assert (tokopedia["app"], tokopedia["count"]) == ("tokopedia", 2)
    # Oldest first, shared and chosen access together.
    assert _texts(tokopedia) == ["Enter sends the message at once", "Prices are in rupiah"]
    row = tokopedia["lessons"][0]
    assert (row["access"], row["section"]) == ("chrome", "message")
    assert set(row) == {"uuid", "access", "section", "lesson", "created_date"}
    assert _texts(chrome) == ["Ctrl+L jumps to the address bar"]
    assert _texts(windows) == ["Type the full path, then Enter", "Win+D shows the desktop"]
    assert answer["left_out"] == [
        {"app": "tokopedia", "access": "shared", "sections": {"checkout": 1}},
        {"app": "tokopedia", "access": "chrome", "sections": {"checkout": 1}},
    ]
    assert "nothing_known" not in answer


def test_what_search_and_left_out_name_can_be_read_as_it_stands(shop: LessonService) -> None:
    rows = shop.search("tokopedia")
    asked = [{**row, "sections": list(row["sections"])} for row in rows["found"]]
    answer = _read(shop, *asked)
    assert answer["profiles"][0]["count"] == 5 and "left_out" not in answer
    left = _read(shop, {"app": "tokopedia", "access": "chrome"})["left_out"]
    more = _read(shop, *({**row, "sections": list(row["sections"])} for row in left))
    assert "left_out" not in more and "nothing_known" not in more


def test_one_app_on_two_accesses_sends_its_shared_lessons_once(shop: LessonService) -> None:
    answer = _read(
        shop,
        {"app": "tokopedia", "access": "chrome", "sections": ["message"]},
        {"app": "tokopedia", "access": "android", "sections": ["message"]},
    )
    (profile,) = answer["profiles"]
    assert _texts(profile) == [
        "Enter sends the message at once", "The keyboard hides the send button",
        "Prices are in rupiah",
    ]


def test_an_access_that_brings_nothing_shows_the_others(shop: LessonService) -> None:
    others = [
        {"app": "tokopedia", "access": "shared", "sections": {"checkout": 1}},
        {"app": "tokopedia", "access": "android", "sections": {"message": 1}},
        {"app": "tokopedia", "access": "chrome", "sections": {"checkout": 1, "message": 1}},
    ]
    omitted = _read(shop, {"app": "tokopedia"})
    assert omitted["left_out"] == others and "nothing_known" not in omitted
    unknown = _read(shop, {"app": "tokopedia", "access": "windows"})
    assert unknown["left_out"] == others
    assert unknown["nothing_known"] == [{"app": "tokopedia", "access": "windows"}]


def test_a_read_names_everything_it_knows_nothing_about(shop: LessonService) -> None:
    answer = _read(
        shop,
        {"app": "shopee", "access": "chrome", "sections": ["message"]},
        {"app": "android"},
        {"app": "tokopedia", "access": "android", "sections": ["checkout", "mesage", "general"]},
        {"app": "windows", "sections": ["tabs"]},
    )
    assert [profile["app"] for profile in answer["profiles"]] == ["tokopedia", "windows"]
    assert answer["nothing_known"] == [
        {"app": "shopee"},
        {"app": "android"},
        {"app": "tokopedia", "access": "android", "section": "mesage"},
        {"app": "windows", "access": "shared", "section": "tabs"},
    ]


def test_a_read_needs_a_profile(lessons: LessonService) -> None:
    with pytest.raises(LessonRefused, match="at least one"):
        lessons.read([])


def test_deleting_something_unknown_says_so(lessons: LessonService) -> None:
    with pytest.raises(LessonRefused, match="no lesson"):
        lessons.delete("nope")
