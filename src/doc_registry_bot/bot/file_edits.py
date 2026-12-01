"""Правка существующих записей из книги: весь файл одним подтверждением и транзакцией."""

import asyncio
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import select

from doc_registry_bot.bot import documents, pending
from doc_registry_bot.bot.context import Ctx
from doc_registry_bot.bot.types import Attachment
from doc_registry_bot.db.models import JournalEntry
from doc_registry_bot.registry import markup, message, schema, text, workbook
from doc_registry_bot.registry.markup import bold, escape, struck

KIND = "file_edit"
CLEAR = "[Очистить]"
CLEARABLE = (schema.DIVISION, *documents.OPTIONAL)
MAX_PREVIEW_CHARS = 12_000
_HINTS = (
    "подставляется из ",
    "подставляется автоматически",
    "заполняется из ",
    "заполняется автоматически",
    "определяется автоматически",
    "автоматически из ",
)


@dataclass(frozen=True)
class PlannedChange:
    """Строка книги, снимок найденной записи и только фактически изменяемые поля."""

    line: int
    card: documents.Card
    changes: dict[str, str]


def _changes(row: workbook.EditRow) -> tuple[dict[str, str], list[str]]:
    values: list[tuple[str, str]] = []
    problems: list[str] = []
    for field, raw in row.changes.items():
        value = raw
        if text.same_name(value, CLEAR):
            if field not in CLEARABLE:
                problems.append(f"{field}: очищать это поле нельзя")
                continue
            value = ""
        elif field in (schema.FIO, schema.DIVISION) and text.fold(text.collapse(value)).startswith(
            _HINTS
        ):
            problems.append(
                f"{field}: в ячейке подсказка шаблона. Укажите новое значение или оставьте пусто"
            )
            continue
        values.append((message.FIO_KEY if field == schema.FIO else field, value))
    if not values:
        return {}, problems
    changes, errors = documents.read_changes(values, allow_fio=True)
    return changes, [*problems, *errors]


def _reject(ctx: Ctx, file_name: str, problems: list[str]) -> None:
    heading = bold("Файл отклонен. Изменено: 0.") + f"\nФайл: {escape(file_name)}"
    details = markup.problems("\n".join(problems))
    if len(details) <= MAX_PREVIEW_CHARS:
        ctx.reply(heading + "\n\n" + details)
    else:
        ctx.reply(
            heading
            + "\nОшибки перечислены в приложенном файле. Исправьте книгу и отправьте заново.",
            [Attachment("Ошибки.txt", "\n".join(problems).encode("utf-8"))],
        )


def _preview(row: PlannedChange) -> str:
    return (
        bold(f"Строка {row.line}. Номер: {escape(row.card.number)}")
        + "\n"
        + "\n".join(
            f"{escape(field)}: {struck(escape(row.card.value(field) or documents.EMPTY))} → "
            f"{bold(escape(value or documents.EMPTY))}"
            for field, value in row.changes.items()
        )
    )


async def request(ctx: Ctx, data: bytes, file_name: str) -> None:
    """Проверить всю книгу, найти записи и показать правки. До «Да» журнал не меняется."""
    try:
        name = workbook.safe_name(file_name)
        source = await asyncio.to_thread(workbook.read_edit_book, data, name)
    except workbook.WorkbookError as error:
        _reject(ctx, file_name, [str(error)])
        return
    rows: list[tuple[workbook.EditRow, str, dict[str, str]]] = []
    seen: set[str] = set()
    problems: list[str] = []
    for row in source:
        changes, errors = _changes(row)
        number = message.exact_number(row.designation) if row.designation else None
        if not row.designation:
            errors.append("Обозначение: не указан номер существующей записи")
        elif number is None:
            errors.append(
                "Обозначение: нужен полный номер документа или исполнения, без маски ХХХ или ХХ"
            )
        elif number in seen:
            errors.append(f"Обозначение: номер {number} повторяется в файле")
        if number is not None:
            seen.add(number)
            rows.append((row, number, changes))
        problems.extend(f"Строка {row.line}: {problem}" for problem in errors)

    found = await ctx.session.scalars(
        select(JournalEntry).where(JournalEntry.designation_key.in_(seen))
    )
    entries = {entry.designation_key: entry for entry in found}
    planned: list[PlannedChange] = []
    for row, number, changes in rows:
        entry = entries.get(number)
        if entry is None:
            problems.append(f"Строка {row.line}: Обозначение: документ {number} не найден")
            continue
        before = documents.card_of(ctx, entry)
        actual = {field: value for field, value in changes.items() if before.value(field) != value}
        if actual:
            planned.append(PlannedChange(row.line, before, actual))
    if problems:
        _reject(ctx, name, problems)
        return
    if not planned:
        ctx.reply(
            bold("Изменений нет") + f"\nФайл: {escape(name)}\nВсе значения совпадают с текущими."
        )
        return
    await pending.put(
        ctx,
        KIND,
        {"file_name": name, "rows": [asdict(row) for row in planned], "total": len(source)},
    )
    heading = bold(f"Подтвердите изменение записей: {len(planned)}") + f"\nФайл: {escape(name)}"
    details = "\n\n".join(_preview(row) for row in planned)
    if len(details) <= MAX_PREVIEW_CHARS:
        ctx.reply(heading + "\n\n" + details + "\n\n" + markup.PROMPT)
    else:
        ctx.reply(
            heading + "\nВсе номера и изменения приведены в приложенном файле.\n\n" + markup.PROMPT,
            [Attachment("Изменения.txt", markup.plain(details).encode("utf-8"))],
        )


async def confirm(ctx: Ctx, payload: dict[str, Any]) -> None:
    """Заблокировать и сверить все снимки до первой правки, затем записать весь пакет."""
    rows = [
        PlannedChange(item["line"], documents.Card(**item["card"]), item["changes"])
        for item in payload["rows"]
    ]
    name = str(payload["file_name"])
    entries: dict[int, JournalEntry] = {}
    for row in sorted(rows, key=lambda item: item.card.entry_id):
        entry = await ctx.session.get(JournalEntry, row.card.entry_id, with_for_update=True)
        if entry is None or documents.card_of(ctx, entry) != row.card:
            _reject(
                ctx,
                name,
                [
                    f"Строка {row.line}: документ {row.card.number} изменился или удален после "
                    "запроса подтверждения. Отправьте файл заново"
                ],
            )
            return
        entries[row.card.entry_id] = entry
    for row in rows:
        entry = entries[row.card.entry_id]
        documents.apply_changes(ctx, entry, row.changes)
        details = "; ".join(
            f"{field}: {row.card.value(field) or documents.EMPTY} → {value or documents.EMPTY}"
            for field, value in row.changes.items()
        )
        ctx.audit(
            "Изменение записи",
            f"{row.card.number}: {details}; способ: файл; файл: {name}; строка: {row.line}",
        )
    await ctx.session.flush()
    ctx.reply(
        bold(f"Изменено: {len(rows)}")
        + f"\nФайл: {escape(name)}\nНомера, дата и время регистрации сохранены."
    )
