"""Выбор общей папки ПК и сетевого архива без подмены локальной папкой."""

import pytest

from doc_registry_bot import backups
from doc_registry_bot.db.models import BackupJob
from doc_registry_bot.registry.folders import Choice, Folder, choose

FOLDERS = [
    Folder("share", "На ПК", "//desktop/Копии"),
    Folder("share2", "Архив", "//fileserver/Архив"),
    Folder("share3", "Резерв", "//reserve/Копии"),
]


@pytest.mark.parametrize(
    ("answer", "index"),
    [
        ("1", 0),
        ("На ПК", 0),
        ("//DESKTOP/копии/", 0),
        ("2", 1),
        ("архив", 1),
        ("\\\\FILESERVER\\Архив", 1),
        ("3", 2),
        ("Резерв", 2),
        ("\\\\reserve\\Копии", 2),
    ],
)
def test_each_share_can_be_selected_as_the_backup_destination(answer: str, index: int) -> None:
    assert choose(FOLDERS, answer) == Choice(FOLDERS[index])


def test_a_missing_unc_is_not_treated_as_a_local_linux_path() -> None:
    folders = [Folder("1", "Локальная", "/unknown/Копии"), *FOLDERS]
    assert isinstance(choose(folders, "//unknown/Копии"), str)
    assert choose(folders, "/unknown/Копии") == Choice(folders[0])


@pytest.mark.parametrize("key", ["share", "share2", "share3"])
def test_the_report_names_the_actual_smb_target_if_settings_differ(key: str) -> None:
    job = BackupJob(
        folder_key=key,
        folder_label="Архив (//fileserver/Старые)",
        host_path="//fileserver/Новые",
        subdir="",
    )
    assert backups.where(job) == (
        "Архив (//fileserver/Старые); контейнер копий записал в //fileserver/Новые"
    )
