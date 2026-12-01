"""Книга Excel вложением."""

import csv
import io
import zipfile
from typing import Any

import pytest

from doc_registry_bot.registry import schema, workbook
from doc_registry_bot.registry.workbook import WorkbookError
from tests import books

SENDER = "Иванов Иван Иванович"


@pytest.mark.parametrize("name", ["Список.xlsx", "Список.XLSX", "Список.xlsm"])
def test_the_template_keeps_fields_and_real_sheet_row_numbers(name: str) -> None:
    data = books.create(
        books.Row(2, name="Втулка", accounting="Учтен", first_use="Изделие", summary="Сталь"),
        books.Row(7, name="Вал", fio="Петров Петр Петрович", project="Второй проект"),
    )
    rows = workbook.read_message_book(data, name, SENDER)
    assert [row.line for row in rows] == [2, 7]
    assert rows[0].name == "Втулка"
    assert rows[0].designation == "АБВГ.301121.ХХХ"
    assert rows[0].accounting == "Учтен"
    assert rows[0].first_use == "Изделие"
    assert rows[0].summary == "Сталь"
    assert rows[1].project == "Второй проект"


def test_the_fio_comes_from_the_sender_not_from_the_book() -> None:
    data = books.create(books.Row(2, fio="Петров Петр Петрович"))
    [row] = workbook.read_message_book(data, "Список.xlsx", SENDER)
    assert row.fio == SENDER


def test_a_default_message_book_ignores_all_fio_values() -> None:
    data = books.create(
        books.Row(2, fio="Петров Петр Петрович"),
        books.Row(3, fio="Неполное"),
        books.Row(4, fio=""),
    )
    rows = workbook.read_message_book(data, "Список.xlsx", SENDER)
    assert [row.fio for row in rows] == [SENDER, SENDER, SENDER]


def test_the_fio_column_is_not_required_in_a_message_book() -> None:
    header = [column for column in schema.LEGACY_COLUMNS if column != schema.FIO]

    def fill(sheet: Any) -> None:
        values = ["Втулка", "АБВГ.301121.ХХХ", "", "Машина", "", "", ""]
        for index, value in enumerate(values, start=1):
            if value:
                sheet.cell(row=2, column=index, value=value)

    [row] = workbook.read_message_book(books.create_sheet(fill, header), "Список.xlsx", SENDER)
    assert row.name == "Втулка"
    assert row.designation == "АБВГ.301121.ХХХ"
    assert row.project == "Машина"
    assert row.fio == SENDER


def test_columns_are_resolved_by_name_and_extra_columns_are_skipped() -> None:
    header = [*reversed(schema.LEGACY_COLUMNS), "Своя колонка"]

    def fill(sheet: Any) -> None:
        values = [
            "Кратко",
            "Применение",
            "Учтен",
            "Машина",
            "не дата",
            SENDER,
            "АБВГ.301121.ХХХ",
            "Втулка",
            "Лишнее",
        ]
        for index, value in enumerate(values, start=1):
            sheet.cell(row=2, column=index, value=value)

    [row] = workbook.read_message_book(books.create_sheet(fill, header), "Список.xlsx", SENDER)
    assert row.name == "Втулка"
    assert row.designation == "АБВГ.301121.ХХХ"
    assert row.project == "Машина"
    assert row.first_use == "Применение"
    assert row.summary == "Кратко"


def test_a_message_book_ignores_the_fio_column_in_any_position() -> None:
    header = ["Своя колонка", *reversed(schema.LEGACY_COLUMNS)]

    def fill(sheet: Any) -> None:
        values = {
            schema.TITLE: "Втулка",
            schema.DESIGNATION: "АБВГ.301121.ХХХ",
            schema.FIO: "Петров Петр Петрович",
            schema.PROJECT: "Машина",
            schema.ACCOUNTING: "Учтен",
            schema.SUMMARY: "Сталь",
        }
        for index, name in enumerate(header, start=1):
            sheet.cell(row=4, column=index, value=values.get(schema.field_name(name), ""))

    [row] = workbook.read_message_book(books.create_sheet(fill, header), "Список.xlsx", SENDER)
    assert row.fio == SENDER
    assert row.line == 4
    assert row.name == "Втулка"
    assert row.designation == "АБВГ.301121.ХХХ"
    assert row.project == "Машина"
    assert row.accounting == "Учтен"
    assert row.summary == "Сталь"


def test_automatic_columns_and_their_duplicates_are_not_registration_input() -> None:
    automatic = [schema.FIO, schema.DATE, schema.DIVISION, schema.STATUS]
    header = [*automatic, schema.TITLE, schema.DESIGNATION, schema.PROJECT, *automatic]

    def fill(sheet: Any) -> None:
        for column in range(1, len(header) + 1):
            sheet.cell(row=2, column=column, value="Подставляется из программы")
        sheet.cell(row=2, column=5, value="Втулка")
        sheet.cell(row=2, column=6, value="АБВГ.301121.ХХХ")
        sheet.cell(row=2, column=7, value="Станок")

    data = books.create_sheet(fill, header)
    [row] = workbook.read_message_book(data, "Список.xlsx", SENDER)
    assert row.fio == SENDER
    assert row.date == ""
    assert row.division == ""
    assert row.status == schema.REGISTERED
    assert row.name == "Втулка"
    assert row.designation == "АБВГ.301121.ХХХ"
    assert row.project == "Станок"


def test_registration_needs_only_three_input_columns() -> None:
    data = journal_table(
        "xlsx",
        [schema.PROJECT, schema.TITLE, schema.DESIGNATION],
        [["Станок", "Втулка", "АБВГ.301121.ХХХ"]],
    )
    assert workbook.read_message_book(data, "Список.xlsx", SENDER) == [
        workbook.BookRow(2, "Втулка", "АБВГ.301121.ХХХ", SENDER, "", "Станок", "", "", "")
    ]


@pytest.mark.parametrize("missing", [schema.TITLE, schema.DESIGNATION, schema.PROJECT])
def test_registration_requires_each_of_the_three_input_headers(missing: str) -> None:
    header = [
        name for name in (schema.TITLE, schema.DESIGNATION, schema.PROJECT) if name != missing
    ]
    data = journal_table("xlsx", header, [["Значение", "Значение"]])
    with pytest.raises(WorkbookError, match=f"нет столбца «{missing}»"):
        workbook.read_message_book(data, "Список.xlsx", SENDER)


@pytest.mark.parametrize(
    "column",
    [
        schema.TITLE,
        schema.DESIGNATION,
        schema.PROJECT,
        schema.ACCOUNTING,
        schema.FIRST_USE,
        schema.SUMMARY,
    ],
)
def test_registration_refuses_duplicate_input_headers(column: str) -> None:
    data = journal_table("xlsx", [*schema.COLUMNS, column], [["Документ"]])
    with pytest.raises(WorkbookError, match=f"столбец «{column}» встречается несколько раз"):
        workbook.read_message_book(data, "Список.xlsx", SENDER)


def test_registration_refuses_duplicate_optional_aliases() -> None:
    header = [
        schema.TITLE,
        schema.DESIGNATION,
        schema.PROJECT,
        schema.FIRST_USE,
        schema.LEGACY_COLUMNS[-2],
    ]
    data = journal_table("xlsx", header, [["Документ"]])
    with pytest.raises(
        WorkbookError, match=f"столбец «{schema.FIRST_USE}» встречается несколько раз"
    ):
        workbook.read_message_book(data, "Список.xlsx", SENDER)


def test_registration_skips_automatic_and_unknown_rows_but_keeps_partial_input() -> None:
    header = [
        schema.TITLE,
        schema.DESIGNATION,
        schema.PROJECT,
        schema.ACCOUNTING,
        schema.DATE,
        "Свое поле",
    ]
    data = journal_table(
        "xlsx",
        header,
        [
            ["", "", "", "", "Дата", "Лишнее"],
            ["", "", "", "Учтен"],
            ["Втулка"],
            ["", "АБВГ.301121.ХХХ"],
        ],
    )
    rows = workbook.read_message_book(data, "Список.xlsx", SENDER)
    assert [(row.line, row.name, row.designation, row.project, row.accounting) for row in rows] == [
        (3, "", "", "", "Учтен"),
        (4, "Втулка", "", "", ""),
        (5, "", "АБВГ.301121.ХХХ", "", ""),
    ]


def test_registration_counts_only_input_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workbook, "MAX_ROWS", 2)
    header = [schema.TITLE, schema.DESIGNATION, schema.PROJECT, schema.DATE]
    ghost_rows = [["", "", "", "Подставляется из программы"] for _ in range(5)]
    data = journal_table("xlsx", header, [*ghost_rows, ["Втулка"], ["Вал"]])
    assert [row.line for row in workbook.read_message_book(data, "Список.xlsx", SENDER)] == [7, 8]
    too_many = journal_table("xlsx", header, [*ghost_rows, ["Втулка"], ["Вал"], ["Крышка"]])
    with pytest.raises(WorkbookError, match="не больше 2 строк"):
        workbook.read_message_book(too_many, "Список.xlsx", SENDER)


def test_registration_with_only_ignored_values_has_no_documents() -> None:
    data = journal_table(
        "xlsx",
        [
            schema.TITLE,
            schema.DESIGNATION,
            schema.PROJECT,
            schema.FIO,
            schema.DATE,
            schema.DIVISION,
            schema.STATUS,
        ],
        [["", "", "", "Подставляется из программы", "не дата", "Отдел", "не статус"]],
    )
    with pytest.raises(WorkbookError, match="нет данных для регистрации"):
        workbook.read_message_book(data, "Список.xlsx", SENDER)


@pytest.mark.parametrize("name", ["Изменения.xlsx", "Изменения.XLSX", "Изменения.xlsm"])
def test_editing_maps_all_editable_columns_and_keeps_the_clear_marker(name: str) -> None:
    header = [
        "Свое поле",
        schema.SUMMARY,
        schema.DATE,
        schema.STATUS,
        schema.DIVISION,
        schema.FIO,
        schema.PROJECT,
        schema.ACCOUNTING,
        schema.TITLE,
        schema.LEGACY_COLUMNS[-2],
        schema.DESIGNATION,
    ]
    data = journal_table(
        "xlsx",
        header,
        [
            [
                "Лишнее",
                "[Очистить]",
                "не дата",
                schema.CANCELED,
                "Отдел 2",
                "Петров Петр Петрович",
                "Новый проект",
                "Учтен",
                "Новая втулка",
                "Изделие",
                "АБВГ.301121.001",
            ]
        ],
    )
    assert workbook.read_edit_book(data, name) == [
        workbook.EditRow(
            2,
            "АБВГ.301121.001",
            {
                schema.TITLE: "Новая втулка",
                schema.PROJECT: "Новый проект",
                schema.FIO: "Петров Петр Петрович",
                schema.DIVISION: "Отдел 2",
                schema.STATUS: schema.CANCELED,
                schema.ACCOUNTING: "Учтен",
                schema.FIRST_USE: "Изделие",
                schema.SUMMARY: "[Очистить]",
            },
        )
    ]


def test_editing_skips_unchanged_rows_and_retains_changes_without_a_designation() -> None:
    header = [
        schema.DESIGNATION,
        schema.TITLE,
        schema.PROJECT,
        schema.ACCOUNTING,
        schema.DATE,
        "Свое поле",
    ]
    data = journal_table(
        "xlsx",
        header,
        [
            ["АБВГ.301121.001"],
            ["", "", "", "", "не дата", "Лишнее"],
            ["", "Втулка"],
            ["АБВГ.301121.002", " \t ", "Станок", ""],
        ],
    )
    assert workbook.read_edit_book(data, "Изменения.xlsx") == [
        workbook.EditRow(4, "", {schema.TITLE: "Втулка"}),
        workbook.EditRow(5, "АБВГ.301121.002", {schema.PROJECT: "Станок"}),
    ]


@pytest.mark.parametrize(
    "column",
    [
        schema.DESIGNATION,
        schema.TITLE,
        schema.PROJECT,
        schema.FIO,
        schema.DIVISION,
        schema.STATUS,
        schema.ACCOUNTING,
        schema.FIRST_USE,
        schema.SUMMARY,
    ],
)
def test_editing_refuses_duplicate_identifier_or_editable_headers(column: str) -> None:
    data = journal_table("xlsx", [*schema.COLUMNS, column], [["Втулка"]])
    with pytest.raises(WorkbookError, match=f"столбец «{column}» встречается несколько раз"):
        workbook.read_edit_book(data, "Изменения.xlsx")


def test_editing_ignores_duplicate_date_and_unknown_headers() -> None:
    data = journal_table(
        "xlsx",
        [schema.DATE, "Свое поле", schema.DESIGNATION, schema.TITLE, schema.DATE, "Свое поле"],
        [["не дата", "Лишнее", "АБВГ.301121.001", "Втулка", "тоже не дата", "Лишнее"]],
    )
    assert workbook.read_edit_book(data, "Изменения.xlsx") == [
        workbook.EditRow(2, "АБВГ.301121.001", {schema.TITLE: "Втулка"})
    ]


def test_editing_requires_the_designation_header() -> None:
    data = journal_table("xlsx", [schema.TITLE], [["Втулка"]])
    with pytest.raises(WorkbookError, match="нет столбца «Обозначение»"):
        workbook.read_edit_book(data, "Изменения.xlsx")


@pytest.mark.parametrize("values", [[], [["АБВГ.301121.001"]], [["", "не дата"]]])
def test_editing_without_any_input_values_is_refused(values: list[list[str]]) -> None:
    data = journal_table("xlsx", [schema.DESIGNATION, schema.DATE], values)
    with pytest.raises(WorkbookError, match="нет данных для изменения"):
        workbook.read_edit_book(data, "Изменения.xlsx")


def test_editing_counts_only_rows_with_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workbook, "MAX_ROWS", 2)
    header = [schema.DESIGNATION, schema.TITLE, schema.DATE]
    ghost_rows = [["АБВГ.301121.001", "", "не дата"] for _ in range(5)]
    data = journal_table("xlsx", header, [*ghost_rows, ["", "Втулка"], ["", "Вал"]])
    assert [row.line for row in workbook.read_edit_book(data, "Изменения.xlsx")] == [7, 8]
    too_many = journal_table(
        "xlsx", header, [*ghost_rows, ["", "Втулка"], ["", "Вал"], ["", "Крышка"]]
    )
    with pytest.raises(WorkbookError, match="не больше 2 строк"):
        workbook.read_edit_book(too_many, "Изменения.xlsx")


def test_sparse_books_keep_far_sheet_lines_without_treating_blank_rows_as_documents() -> None:
    data = books.create(books.Row(2, name="Первый документ"), books.Row(1_000_000, name="Далекий"))
    rows = workbook.read_message_book(data, "Разреженный список.xlsx", SENDER)
    assert [row.line for row in rows] == [2, 1_000_000]
    assert [row.name for row in rows] == ["Первый документ", "Далекий"]


def test_a_missing_or_duplicate_header_refuses_the_whole_book() -> None:
    def one(sheet: Any) -> None:
        books.fill(sheet, books.Row(2))

    missing = books.create_sheet(one, schema.LEGACY_COLUMNS[:7])
    duplicate = books.create_sheet(one, [*schema.LEGACY_COLUMNS, schema.PROJECT])
    with pytest.raises(WorkbookError, match=schema.SUMMARY):
        workbook.read_rows(missing, max_rows=None, sender_fio=None)
    with pytest.raises(WorkbookError, match="Проект"):
        workbook.read_message_book(duplicate, "Повтор.xlsx", SENDER)


@pytest.mark.parametrize("name", ["Список.xls", "Список.csv", "Список.zip", ""])
def test_unsupported_or_missing_names_are_refused_before_reading(name: str) -> None:
    with pytest.raises(WorkbookError):
        workbook.read_message_book(books.create(books.Row(2)), name, SENDER)


def test_empty_or_damaged_input_does_not_reach_the_workbook_reader() -> None:
    with pytest.raises(WorkbookError):
        workbook.read_message_book(b"", "Пустой.xlsx", SENDER)
    with pytest.raises(WorkbookError):
        workbook.read_message_book(bytes([1, 2, 3, 4]), "Поврежден.xlsx", SENDER)
    with pytest.raises(WorkbookError):
        workbook.read_message_book(
            books.archive(("other.txt", "это не книга")), "Не книга.xlsx", SENDER
        )
    with pytest.raises(WorkbookError):
        workbook.read_message_book(books.create_sheet(lambda _: None), "Только шапка.xlsx", SENDER)


def test_the_compressed_file_size_is_limited_before_zip_parsing() -> None:
    with pytest.raises(WorkbookError, match="МБ"):
        workbook.read_message_book(bytes(workbook.MAX_FILE_BYTES + 1), "Большой.xlsx", SENDER)


def test_a_large_expanded_part_is_refused_even_when_the_archive_is_small() -> None:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "")
        archive.writestr("xl/workbook.xml", "")
        archive.writestr("padding.bin", bytes(workbook.MAX_EXPANDED_BYTES + 1))
    assert len(data.getvalue()) < workbook.MAX_FILE_BYTES
    with pytest.raises(WorkbookError, match="Распакованная"):
        workbook.read_message_book(data.getvalue(), "Сжатый.xlsx", SENDER)


def test_a_large_sheet_is_refused_before_workbook_loading() -> None:
    cells = "<c/>" * (workbook.MAX_CELLS + 1)
    data = books.archive(
        ("[Content_Types].xml", ""),
        ("xl/workbook.xml", ""),
        (
            "xl/worksheets/sheet1.xml",
            f"<worksheet><sheetData><row>{cells}</row></sheetData></worksheet>",
        ),
    )
    with pytest.raises(WorkbookError, match="ячеек"):
        workbook.read_message_book(data, "Много ячеек.xlsx", SENDER)


def test_duplicate_internal_parts_and_entities_are_refused() -> None:
    with pytest.warns(UserWarning):
        duplicate = books.archive(
            ("[Content_Types].xml", ""), ("xl/workbook.xml", ""), ("xl/workbook.xml", "повтор")
        )
    entity = books.archive(
        ("[Content_Types].xml", ""),
        ("xl/workbook.xml", ""),
        (
            "xl/worksheets/sheet1.xml",
            "<!DOCTYPE worksheet [<!ENTITY item 'значение'>]><worksheet>&item;</worksheet>",
        ),
    )
    with pytest.raises(WorkbookError, match="повторяются"):
        workbook.read_message_book(duplicate, "Повтор частей.xlsx", SENDER)
    with pytest.raises(WorkbookError):
        workbook.read_message_book(entity, "Сущности.xlsx", SENDER)


def test_a_file_with_too_many_data_rows_is_refused_instead_of_partly_imported() -> None:
    rows = [books.Row(line) for line in range(2, workbook.MAX_ROWS + 3)]
    with pytest.raises(WorkbookError, match=str(workbook.MAX_ROWS)):
        workbook.read_message_book(books.create(*rows), "Много строк.xlsx", SENDER)


def test_a_journal_export_keeps_every_column_for_import() -> None:
    data = books.create(books.Row(2, name="Вал", fio="Петров Петр Петрович", project="Станок"))
    [row] = workbook.read_rows(data, max_rows=None, sender_fio=None)
    assert row.fio == "Петров Петр Петрович"
    assert row.date == "дата из файла не используется"


def journal_table(extension: str, header: list[str], values: list[list[str]]) -> bytes:
    """Одинаковая таблица для проверки строгого импорта CSV и книги."""
    if extension == "csv":
        text = io.StringIO(newline="")
        writer = csv.writer(text, delimiter=";")
        writer.writerow(header)
        writer.writerows(values)
        return text.getvalue().encode("utf-8-sig")

    def fill(sheet: Any) -> None:
        for number, row in enumerate(values, start=2):
            for column, value in enumerate(row, start=1):
                sheet.cell(row=number, column=column, value=value)

    return books.create_sheet(fill, header)


@pytest.mark.parametrize("extension", ["xlsx", "csv"])
def test_journal_import_still_requires_the_fio_column(extension: str) -> None:
    header = [column for column in schema.LEGACY_COLUMNS if column != schema.FIO]
    data = journal_table(
        extension, header, [["Втулка", "АБВГ.301121.001", "10.11.2026", "Станок", "", "", ""]]
    )
    with pytest.raises(WorkbookError, match="нет столбца «ФИО регистрирующего»"):
        workbook.read_table(data, f"Журнал.{extension}")


@pytest.mark.parametrize("extension", ["xlsx", "csv"])
def test_journal_import_keeps_fio_cells_and_dates_as_written(extension: str) -> None:
    values = [
        ["Втулка", "АБВГ.301121.001", "Петров Петр Петрович", "10.11.2026", "Станок", "", "", ""],
        ["Вал", "АБВГ.301121.002", "", "11.11.2026", "Станок", "", "", ""],
    ]
    data = journal_table(extension, [*schema.LEGACY_COLUMNS], values)
    rows = workbook.read_table(data, f"Журнал.{extension}")
    assert [row.fio for row in rows] == ["Петров Петр Петрович", ""]
    assert [row.date for row in rows] == ["10.11.2026", "11.11.2026"]


@pytest.mark.parametrize("extension", ["xlsx", "csv"])
def test_journal_import_still_refuses_duplicate_fio_headers(extension: str) -> None:
    data = journal_table(
        extension,
        [*schema.LEGACY_COLUMNS, schema.FIO],
        [["Втулка", "АБВГ.301121.001", SENDER, "10.11.2026", "Станок", "", "", "", SENDER]],
    )
    with pytest.raises(WorkbookError, match=r"ФИО регистрирующего.*несколько раз"):
        workbook.read_table(data, f"Журнал.{extension}")


@pytest.mark.parametrize("extension", ["xlsx", "csv"])
def test_journal_import_keeps_historical_automatic_and_optional_values(extension: str) -> None:
    values = [
        "Втулка",
        "АБВГ.301121.001",
        "Старый проект",
        "12.10.2021",
        "Петров Петр Петрович",
        "Старый отдел",
        schema.CANCELED,
        "Учтен",
        "Старая машина",
        "Прежнее описание",
    ]
    data = journal_table(extension, list(schema.COLUMNS), [values])
    assert workbook.read_table(data, f"Журнал.{extension}") == [
        workbook.BookRow(
            2,
            "Втулка",
            "АБВГ.301121.001",
            "Петров Петр Петрович",
            "12.10.2021",
            "Старый проект",
            "Учтен",
            "Старая машина",
            "Прежнее описание",
            "Старый отдел",
            schema.CANCELED,
        )
    ]


@pytest.mark.parametrize("extension", ["xlsx", "csv"])
def test_journal_import_still_requires_optional_input_headers(extension: str) -> None:
    header = [schema.TITLE, schema.DESIGNATION, schema.PROJECT, schema.DATE, schema.FIO]
    data = journal_table(
        extension, header, [["Втулка", "АБВГ.301121.001", "Станок", "12.10.2021", SENDER]]
    )
    with pytest.raises(WorkbookError, match="нет столбцов: «Отметка учета»"):
        workbook.read_table(data, f"Журнал.{extension}")


@pytest.mark.parametrize("name", ["Правки.xls", "Правки.csv", "Правки.zip", ""])
def test_editing_checks_the_attachment_name_before_reading(name: str) -> None:
    with pytest.raises(WorkbookError):
        workbook.read_edit_book(books.create(books.Row(2)), name)


@pytest.mark.parametrize("data", [b"", bytes([1, 2, 3, 4])])
def test_editing_refuses_empty_and_damaged_attachments(data: bytes) -> None:
    with pytest.raises(WorkbookError):
        workbook.read_edit_book(data, "Изменения.xlsx")


def test_editing_applies_the_same_file_archive_and_cell_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = journal_table(
        "xlsx", [schema.DESIGNATION, schema.TITLE], [["АБВГ.301121.001", "Втулка"]]
    )
    with monkeypatch.context() as limit:
        limit.setattr(workbook, "MAX_FILE_BYTES", len(data) - 1)
        with pytest.raises(WorkbookError, match="Файл больше допустимых"):
            workbook.read_edit_book(data, "Изменения.xlsx")
    with monkeypatch.context() as limit:
        limit.setattr(workbook, "MAX_EXPANDED_BYTES", 1)
        with pytest.raises(WorkbookError, match="Распакованная книга"):
            workbook.read_edit_book(data, "Изменения.xlsx")
    with monkeypatch.context() as limit:
        limit.setattr(workbook, "MAX_CELLS", 1)
        with pytest.raises(WorkbookError, match="ячеек"):
            workbook.read_edit_book(data, "Изменения.xlsx")


def test_editing_uses_real_numbers_of_sparse_rows() -> None:
    data = books.create(
        books.Row(2, name="Первая втулка"), books.Row(1_000_000, name="Далекая втулка")
    )
    rows = workbook.read_edit_book(data, "Изменения.xlsx")
    assert [row.line for row in rows] == [2, 1_000_000]
    assert [row.changes[schema.TITLE] for row in rows] == ["Первая втулка", "Далекая втулка"]


def test_only_the_first_sheet_supplies_registration_and_changes() -> None:
    def fill(sheet: Any) -> None:
        books.fill(sheet, books.Row(2, name="Первый лист"))
        second = sheet.parent.create_sheet("Другой лист")
        for column, name in enumerate(schema.COLUMNS, start=1):
            second.cell(row=1, column=column, value=name)
        books.fill(second, books.Row(3, name="Другой документ"))

    data = books.create_sheet(fill)
    assert [row.name for row in workbook.read_message_book(data, "Список.xlsx", SENDER)] == [
        "Первый лист"
    ]
    assert [
        row.changes[schema.TITLE] for row in workbook.read_edit_book(data, "Изменения.xlsx")
    ] == ["Первый лист"]


def test_an_empty_sheet_has_no_registration_or_changes() -> None:
    data = books.create_sheet(lambda _: None, [])
    with pytest.raises(WorkbookError, match="нет данных для регистрации"):
        workbook.read_message_book(data, "Список.xlsx", SENDER)
    with pytest.raises(WorkbookError, match="нет данных для изменения"):
        workbook.read_edit_book(data, "Изменения.xlsx")
