"""Администратор исправляет книгу целиком после одного подтверждения."""

import re
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from doc_registry_bot.bot.context import BotConfig
from doc_registry_bot.bot.dispatcher import Dispatcher
from doc_registry_bot.bot.types import Attachment
from doc_registry_bot.db import journal
from doc_registry_bot.db.models import JournalEntry, Member, Pending
from doc_registry_bot.registry import markup, schema
from tests import books
from tests.stand import ADMIN, OWNER, REGISTRAR, Stand

pytestmark = pytest.mark.asyncio

NUMBER = "АБВГ.301121.001"
SECOND = "АБВГ.301121.002"
TARGET = "Петров Петр Петрович"
FILE = "Исправления.xlsx"
FIELDS = {
    schema.TITLE: "name",
    schema.PROJECT: "project",
    schema.FIO: "fio",
    schema.DIVISION: "division",
    schema.STATUS: "status",
    schema.ACCOUNTING: "accounting",
    schema.FIRST_USE: "first_use",
    schema.SUMMARY: "summary",
}
IMMUTABLE = ("id", "designation", "designation_key", "series", "registered_at", "registrant_id")


@pytest.fixture
async def stand(db: async_sessionmaker[AsyncSession], config: BotConfig) -> Stand:
    result = Stand(db, config)
    await result.grant(REGISTRAR)
    await result.grant(ADMIN, admin=True)
    await result.add(NUMBER, SECOND)
    async with result.db() as session, session.begin():
        for number in (NUMBER, SECOND):
            entry = await journal.find(session, number)
            assert entry is not None
            entry.division = "Архив"
            entry.accounting = "Учтен"
            entry.first_use = "Изделие"
            entry.summary = "Сталь"
            entry.registered_at = result.now - timedelta(days=10)
            entry.updated_at = entry.registered_at
            entry.registrant_id = REGISTRAR
            entry.version = 7
    return result


def book(*rows: tuple[int, dict[str, str]]) -> bytes:
    header = list(dict.fromkeys([schema.DESIGNATION, *(key for _, row in rows for key in row)]))
    return books.table(
        header, *((line, [values.get(field, "") for field in header]) for line, values in rows)
    )


async def request(
    stand: Stand,
    *rows: tuple[int, dict[str, str]],
    sender: int = ADMIN,
    caption: str = "Действие: Изменение",
) -> str:
    stand.messenger.files[(stand.message_id + 1, 7)] = Attachment(FILE, book(*rows))
    return markup.plain(await stand.say(sender, caption, [7]))


def snapshot(entries: list[JournalEntry]) -> list[tuple[object, ...]]:
    fields = (*IMMUTABLE, *FIELDS.values(), "version", "updated_at")
    return [tuple(getattr(entry, name) for name in fields) for entry in entries]


async def no_pending(stand: Stand, sender: int = ADMIN) -> None:
    async with stand.db() as session:
        assert await session.get(Pending, sender) is None


@pytest.mark.parametrize("sender", [ADMIN, OWNER])
async def test_admin_changes_eight_fields_atomically_and_keeps_registration_identity(
    stand: Stand, sender: int
) -> None:
    before = await stand.entries()
    changes = {
        schema.TITLE: "Панель",
        schema.PROJECT: "Стенд",
        schema.FIO: TARGET,
        schema.DIVISION: "Отдел разработки",
        schema.STATUS: schema.CANCELED,
        schema.ACCOUNTING: "Передан",
        schema.FIRST_USE: "Новый узел",
        schema.SUMMARY: "Алюминий",
    }
    preview = await request(
        stand,
        (3, {schema.DESIGNATION: NUMBER, schema.DATE: "не новая дата", **changes}),
        (7, {schema.DESIGNATION: SECOND, schema.PROJECT: "Вторая машина"}),
        sender=sender,
    )
    assert "Подтвердите" in preview and FILE in preview
    assert NUMBER in preview and SECOND in preview
    for field, value in changes.items():
        assert f"{getattr(before[0], FIELDS[field])} → {value}" in preview
    assert "Машина → Вторая машина" in preview
    assert snapshot(await stand.entries()) == snapshot(before)
    assert await stand.audit() == []
    async with stand.db() as session:
        pending = await session.get(Pending, sender)
        assert pending is not None and pending.kind == "file_edit"

    assert "Изменено" in await stand.say(sender, "Да")
    after = await stand.entries()
    for old, new in zip(before, after, strict=True):
        assert all(getattr(new, field) == getattr(old, field) for field in IMMUTABLE)
        assert new.version == old.version + 1
        assert new.updated_at == stand.now
    assert all(getattr(after[0], FIELDS[field]) == value for field, value in changes.items())
    assert after[1].project == "Вторая машина"
    assert all(
        getattr(after[1], attr) == getattr(before[1], attr)
        for field, attr in FIELDS.items()
        if field != schema.PROJECT
    )
    events = await stand.audit()
    assert len(events) == 2
    for event, number, line in zip(events, (NUMBER, SECOND), (3, 7), strict=True):
        assert event.action == "Изменение записи"
        assert event.actor_id == sender
        assert event.actor_fio == stand.messenger.cards[sender].fio
        assert event.at == stand.now
        assert number in event.details and FILE in event.details
        assert re.search(rf"строка:?\s*{line}\b", event.details, re.IGNORECASE)
    for field, value in changes.items():
        assert f"{getattr(before[0], FIELDS[field])} → {value}" in events[0].details
    assert await stand.say(sender, "Да", message_id=stand.message_id) == ""
    assert snapshot(await stand.entries()) == snapshot(after)
    assert len(await stand.audit()) == 2


async def test_blank_and_absent_cells_preserve_values_without_profile_overwrite(
    stand: Stand,
) -> None:
    before = await stand.entries()
    assert "Подтвердите" in await request(
        stand,
        (
            2,
            {
                schema.DESIGNATION: NUMBER,
                schema.TITLE: "Панель",
                schema.FIO: "  ",
                schema.DIVISION: "",
                schema.STATUS: " ",
                schema.ACCOUNTING: "",
                schema.FIRST_USE: "   ",
            },
        ),
    )
    assert "Изменено" in await stand.say(ADMIN, "Да")
    after = await stand.entries()
    assert after[0].name == "Панель"
    for field, attr in FIELDS.items():
        if field != schema.TITLE:
            assert getattr(after[0], attr) == getattr(before[0], attr)
    assert snapshot(after[1:]) == snapshot(before[1:])
    assert after[0].fio != stand.messenger.cards[ADMIN].fio


@pytest.mark.parametrize(
    "field", [schema.DIVISION, schema.ACCOUNTING, schema.FIRST_USE, schema.SUMMARY]
)
async def test_clear_marker_clears_only_the_selected_optional_field(
    stand: Stand, field: str
) -> None:
    before = await stand.entries()
    old = getattr(before[0], FIELDS[field])
    preview = await request(stand, (2, {schema.DESIGNATION: NUMBER, field: "  [Очистить]  "}))
    assert f"{old} → не указано" in preview
    assert snapshot(await stand.entries()) == snapshot(before)
    assert "Изменено" in await stand.say(ADMIN, "Да")
    [event] = await stand.audit()
    assert f"{old} → не указано" in event.details
    after = await stand.entries()
    assert getattr(after[0], FIELDS[field]) == ""
    for other, attr in FIELDS.items():
        if other != field:
            assert getattr(after[0], attr) == getattr(before[0], attr)
    assert snapshot(after[1:]) == snapshot(before[1:])


async def test_clear_marker_inside_text_is_not_a_command(stand: Stand) -> None:
    value = "Текст [Очистить] остается"
    assert "Подтвердите" in await request(
        stand, (2, {schema.DESIGNATION: NUMBER, schema.SUMMARY: value})
    )
    await stand.say(ADMIN, "Да")
    assert (await stand.entries())[0].summary == value


@pytest.mark.parametrize(
    "bad",
    [
        {schema.DESIGNATION: "АБВГ.301121.999", schema.PROJECT: "Стенд"},
        {schema.DESIGNATION: NUMBER, schema.PROJECT: "Стенд"},
        {schema.PROJECT: "Стенд"},
        {schema.DESIGNATION: "АБВГ.301121.ХХХ", schema.PROJECT: "Стенд"},
        {schema.DESIGNATION: SECOND, schema.FIO: "Петров П.П."},
        {schema.DESIGNATION: SECOND, schema.FIO: "Подставляется из программы"},
        {schema.DESIGNATION: SECOND, schema.DIVISION: "Подставляется из программы"},
        {schema.DESIGNATION: SECOND, schema.STATUS: "В работе"},
        {schema.DESIGNATION: SECOND, schema.TITLE: "[Очистить]"},
        {schema.DESIGNATION: SECOND, schema.PROJECT: "[Очистить]"},
        {schema.DESIGNATION: SECOND, schema.FIO: "[Очистить]"},
        {schema.DESIGNATION: SECOND, schema.STATUS: "[Очистить]"},
    ],
)
async def test_any_invalid_row_refuses_the_whole_file(stand: Stand, bad: dict[str, str]) -> None:
    before = snapshot(await stand.entries())
    answer = await request(
        stand, (2, {schema.DESIGNATION: NUMBER, schema.TITLE: "Панель"}), (5, bad)
    )
    assert "Подтвердите" not in answer
    assert "5" in answer
    assert snapshot(await stand.entries()) == before
    assert await stand.audit() == []
    await no_pending(stand)


async def test_a_regular_user_cannot_edit_a_file_even_with_only_a_project(stand: Stand) -> None:
    before = snapshot(await stand.entries())
    answer = await request(
        stand, (2, {schema.DESIGNATION: NUMBER, schema.PROJECT: "Стенд"}), sender=REGISTRAR
    )
    assert "Нет прав" in answer
    assert snapshot(await stand.entries()) == before
    assert await stand.audit() == []
    await no_pending(stand, REGISTRAR)


@pytest.mark.parametrize(
    "caption",
    ["Действие: Просмотр", "Действие: Удаление", "Действие: Опечатка", "Изменение"],
)
async def test_other_action_captions_do_not_register_the_attached_file(
    stand: Stand, caption: str
) -> None:
    data = books.create(books.Row(2))
    stand.messenger.files[(stand.message_id + 1, 7)] = Attachment(FILE, data)
    answer = await stand.say(ADMIN, caption, [7])
    assert "Зарегистрировано" not in answer and "Подтвердите" not in answer
    assert await stand.designations() == [NUMBER, SECOND]
    assert await stand.audit() == []
    await no_pending(stand)


@pytest.mark.parametrize("outcome", ["Нет", "истекло", "права сняты"])
async def test_cancel_expiry_and_lost_admin_rights_leave_the_whole_file_unchanged(
    stand: Stand, outcome: str
) -> None:
    before = snapshot(await stand.entries())
    assert "Подтвердите" in await request(
        stand,
        (2, {schema.DESIGNATION: NUMBER, schema.PROJECT: "Стенд"}),
        (3, {schema.DESIGNATION: SECOND, schema.SUMMARY: "Медь"}),
    )
    if outcome == "истекло":
        stand.later(11)
    elif outcome == "права сняты":
        async with stand.db() as session, session.begin():
            member = await session.get(Member, ADMIN)
            assert member is not None and member.has_access
            member.is_admin = False
    answer = await stand.say(ADMIN, "Нет" if outcome == "Нет" else "Да")
    assert "Изменено" not in answer
    assert snapshot(await stand.entries()) == before
    assert await stand.audit() == []
    await no_pending(stand)


async def test_file_confirmation_survives_a_dispatcher_restart(stand: Stand) -> None:
    before = snapshot(await stand.entries())
    assert "Подтвердите" in await request(
        stand, (4, {schema.DESIGNATION: SECOND, schema.PROJECT: "Стенд"})
    )
    stand.dispatcher = Dispatcher(stand.db, stand.dispatcher._config, stand.messenger)
    assert snapshot(await stand.entries()) == before
    assert "Изменено" in await stand.say(ADMIN, "Да")
    assert (await stand.entries())[1].project == "Стенд"
    assert len(await stand.audit()) == 1


@pytest.mark.parametrize("concurrent", ["изменен", "удален"])
async def test_one_changed_or_deleted_record_aborts_all_confirmed_rows(
    stand: Stand, concurrent: str
) -> None:
    assert "Подтвердите" in await request(
        stand,
        (2, {schema.DESIGNATION: NUMBER, schema.PROJECT: "Стенд"}),
        (3, {schema.DESIGNATION: SECOND, schema.SUMMARY: "Медь"}),
    )
    async with stand.db() as session, session.begin():
        entry = await journal.find(session, SECOND)
        assert entry is not None
        if concurrent == "удален":
            await session.delete(entry)
        else:
            entry.project = "Другой проект"
            entry.version += 1
    before = snapshot(await stand.entries())
    answer = markup.plain(await stand.say(ADMIN, "Да"))
    assert "Файл отклонен. Изменено: 0." in answer
    assert "изменился или удален" in answer
    assert snapshot(await stand.entries()) == before
    assert await stand.audit() == []
    await no_pending(stand)


async def test_noop_rows_are_skipped_and_an_all_noop_file_creates_no_confirmation(
    stand: Stand,
) -> None:
    before = await stand.entries()
    answer = await request(
        stand,
        (2, {schema.DESIGNATION: NUMBER, schema.TITLE: before[0].name}),
        (4, {schema.DESIGNATION: SECOND, schema.DATE: "дата не изменяется"}),
    )
    assert "изменений нет" in answer.lower()
    assert "Подтвердите" not in answer
    assert snapshot(await stand.entries()) == snapshot(before)
    assert await stand.audit() == []
    await no_pending(stand)
    assert "Подтвердите" in await request(
        stand,
        (2, {schema.DESIGNATION: NUMBER, schema.TITLE: before[0].name}),
        (4, {schema.DESIGNATION: SECOND, schema.PROJECT: "Стенд"}),
    )
    await stand.say(ADMIN, "Да")
    after = await stand.entries()
    assert snapshot(after[:1]) == snapshot(before[:1])
    assert after[1].project == "Стенд" and after[1].version == before[1].version + 1
    [event] = await stand.audit()
    assert SECOND in event.details and NUMBER not in event.details


async def test_large_preview_attaches_every_change_and_confirms_the_same_complete_values(
    stand: Stand,
) -> None:
    before = snapshot(await stand.entries())
    values = ("Подробное описание первой записи " * 240, "Описание второй записи " * 340)
    preview = await request(
        stand,
        (2, {schema.DESIGNATION: NUMBER, schema.SUMMARY: values[0]}),
        (5, {schema.DESIGNATION: SECOND, schema.SUMMARY: values[1]}),
    )
    assert "Подтвердите" in preview
    [report] = [file for reply in stand.replies for file in reply.files]
    assert report.name == "Изменения.txt"
    full = report.data.decode("utf-8")
    for number, value in zip((NUMBER, SECOND), values, strict=True):
        assert number in full and value.strip() in full
    assert snapshot(await stand.entries()) == before
    assert await stand.audit() == []
    assert "Изменено: 2" in await stand.say(ADMIN, "Да")
    assert [entry.summary for entry in await stand.entries()] == [value.strip() for value in values]
    assert len(await stand.audit()) == 2
