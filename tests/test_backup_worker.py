"""Настоящие функции контейнера копий с подделками внешних команд.

База, SMB и DUMP подменены локальными файлами: сеть и данные пользователя не затрагиваются.
"""

import base64
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "backup" / "backup.sh"
DUMP = b"DUMP test-snapshot"
CSV = "Наименование;Обозначение\r\nВтулка;АБВГ.301121.001\r\n".encode("utf-8-sig")
SHARES = ("//pc-one/copies", "//server-two/archive", "//server-three/reserve")
BASES = ("BACKUP_SHARE", "BACKUP_SHARE_2", "BACKUP_SHARE_3")
KEYS = ("share", "share2", "share3")

STUB = """#!/usr/bin/env python3
import base64
import json
import os
import shlex
import shutil
import stat
import sys
from pathlib import Path

args = sys.argv[1:]
tool = Path(sys.argv[0]).name

def trace(value):
    with open(os.environ["WORKER_TRACE"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"tool": tool, **value}, ensure_ascii=False) + "\\n")

if tool == "psql":
    query = sys.stdin.read()
    values = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "-v")
    trace({"query": query, "values": values})
    if "SELECT encode(csv_data" in query:
        print(os.environ["WORKER_CSV"])
elif tool == "pg_dump":
    trace({"args": args})
    Path(args[args.index("-f") + 1]).write_bytes(base64.b64decode(os.environ["WORKER_DUMP"]))
    if os.environ.get("DUMP_FAILURE"):
        sys.exit(1)
elif tool == "pg_restore":
    trace({"args": args})
    if Path(args[-1]).read_bytes() != base64.b64decode(os.environ["WORKER_DUMP"]):
        print("поврежденный DUMP", file=sys.stderr)
        sys.exit(1)
elif tool == "smbclient":
    host = args[0]
    directory = args[args.index("-D") + 1] if "-D" in args else ""
    auth_path = Path(args[args.index("-A") + 1])
    auth = dict(line.split(" = ", 1) for line in auth_path.read_text().splitlines())
    command = shlex.split(args[args.index("-c") + 1])
    trace({"args": args, "host": host, "directory": directory, "auth": auth,
           "auth_path": str(auth_path), "mode": stat.S_IMODE(auth_path.stat().st_mode),
           "command": command})
    if host == os.environ.get("OFFLINE_SHARE"):
        print("SMB error: " + str(auth), file=sys.stderr)
        sys.exit(1)
    root = Path(json.loads(os.environ["WORKER_SHARES"])[host]) / directory
    root.mkdir(parents=True, exist_ok=True)
    operation = command[0]
    if operation == "ls":
        sys.exit(0 if (root / command[1]).exists() else 1)
    if operation == "put":
        source, target = Path(command[1]), root / command[2]
        if target.suffix == os.environ.get("FAIL_UPLOAD_SUFFIX"):
            print("SMB error: " + str(auth), file=sys.stderr)
            sys.exit(1)
        shutil.copyfile(source, target)
    elif operation == "get":
        source, target = root / command[1], Path(command[2])
        if not source.exists():
            sys.exit(1)
        shutil.copyfile(source, target)
        if source.suffix == os.environ.get("CORRUPT_DOWNLOAD_SUFFIX"):
            target.write_bytes(b"corrupted file")
        if source.suffix == os.environ.get("FAIL_DOWNLOAD_SUFFIX"):
            print("SMB error after download: " + str(auth), file=sys.stderr)
            sys.exit(1)
else:
    raise AssertionError("Неожиданная внешняя команда: " + tool)
"""


@dataclass
class Worker:
    root: Path
    env: dict[str, str]

    def run(self, command: str, **settings: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", 'source "$WORKER_FUNCTIONS"\n' + command],
            env={**self.env, **settings},
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )

    def trace(self) -> list[dict[str, Any]]:
        # Подделка пишет разные поля для SQL, DUMP и SMB; формат зависит от tool.
        path = self.root / "trace.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def finished(self) -> dict[str, str]:
        rows = [
            row["values"] for row in self.trace() if row["tool"] == "psql" and "st" in row["values"]
        ]
        assert len(rows) == 1
        return rows[0]


@pytest.fixture
def worker(tmp_path: Path) -> Worker:
    commands = tmp_path / "commands"
    commands.mkdir()
    for name in ("smbclient", "pg_dump", "pg_restore", "psql"):
        path = commands / name
        path.write_text(STUB, encoding="utf-8")
        path.chmod(0o755)
    functions = tmp_path / "worker-functions.sh"
    source = SCRIPT.read_text().split('\ncase "${1:-loop}" in\n', 1)[0]
    functions.write_text(source, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("BACKUP_SHARE")}
    env.update(
        PATH=f"{commands}{os.pathsep}{os.environ['PATH']}",
        WORKER_FUNCTIONS=str(functions),
        WORKER_TRACE=str(tmp_path / "trace.jsonl"),
        WORKER_CSV=base64.b64encode(CSV).decode(),
        WORKER_DUMP=base64.b64encode(DUMP).decode(),
        WORKER_SHARES=json.dumps(
            {host: str(tmp_path / f"remote-{i}") for i, host in enumerate(SHARES)}
        ),
        WORKER_FP=hashlib.sha256(CSV).hexdigest(),
        WORKER_DSHA=hashlib.sha256(DUMP).hexdigest(),
        WORKER_PROTECT=str(tmp_path / "protect"),
    )
    for i, (base, host) in enumerate(zip(BASES, SHARES, strict=True), start=1):
        env[base] = host
        env[f"{base}_USER"] = f"test-user-{i}"
        env[f"{base}_PASSWORD"] = f"test-password-{i}"
        env[f"{base}_DOMAIN"] = f"test-domain-{i}"
    return Worker(tmp_path, env)


def backup(worker: Worker, key: str, **settings: str) -> subprocess.CompletedProcess[str]:
    return worker.run(
        'do_backup 7 "$WORKER_KEY" "" база.dump журнал.csv test-snapshot "$WORKER_FP" -1 -1',
        WORKER_KEY=key,
        **settings,
    )


def verify(worker: Worker, key: str, **settings: str) -> subprocess.CompletedProcess[str]:
    return worker.run(
        'do_verify 8 "$WORKER_KEY" "" база.dump журнал.csv "$WORKER_FP" "$WORKER_DSHA"',
        WORKER_KEY=key,
        **settings,
    )


def assert_selected_auth(worker: Worker, index: int) -> None:
    calls = [row for row in worker.trace() if row["tool"] == "smbclient"]
    assert calls
    for call in calls:
        assert call["host"] == SHARES[index]
        assert call["auth"] == {
            "username": f"test-user-{index + 1}",
            "password": f"test-password-{index + 1}",
            "domain": f"test-domain-{index + 1}",
        }
        assert call["mode"] == 0o600
        assert f"test-password-{index + 1}" not in str(call["args"])
        assert not Path(call["auth_path"]).exists()


@pytest.mark.parametrize("index", range(3))
def test_backup_routes_files_and_credentials_to_the_selected_smb(
    worker: Worker, index: int
) -> None:
    result = backup(worker, KEYS[index])
    assert result.returncode == 0, result.stderr
    job = worker.finished()
    assert (job["st"], job["dok"], job["cok"]) == ("done", "true", "true")
    assert job["hp"] == SHARES[index]
    assert job["dsha"] == hashlib.sha256(DUMP).hexdigest()
    remote = worker.root / f"remote-{index}"
    assert (remote / "база.dump").read_bytes() == DUMP
    assert (remote / "журнал.csv").read_bytes() == CSV
    assert not (remote / ".doc-registry-copies").exists()
    assert all(not (worker.root / f"remote-{i}").exists() for i in range(3) if i != index)
    [dump] = [row for row in worker.trace() if row["tool"] == "pg_dump"]
    assert "--snapshot=test-snapshot" in dump["args"]
    assert_selected_auth(worker, index)


@pytest.mark.parametrize("key,base", list(zip(KEYS, BASES, strict=True)))
def test_missing_selected_share_never_uses_another_destination(
    worker: Worker, key: str, base: str
) -> None:
    result = backup(worker, key, **{base: ""})
    assert result.returncode == 0
    assert worker.finished()["st"] == "failed"
    assert base in worker.finished()["msg"]
    assert not any(row["tool"] in {"smbclient", "pg_dump"} for row in worker.trace())


def test_extra_share_never_inherits_legacy_credentials(worker: Worker) -> None:
    result = backup(
        worker,
        "share2",
        BACKUP_SHARE_2_USER="",
        BACKUP_SHARE_2_PASSWORD="",
        BACKUP_SHARE_2_DOMAIN="",
    )
    assert result.returncode == 0
    calls = [row for row in worker.trace() if row["tool"] == "smbclient"]
    assert all(row["auth"] == {"username": "", "password": ""} for row in calls)
    assert all(row["host"] == SHARES[1] for row in calls)


def test_a_failed_dump_is_never_uploaded_as_a_successful_copy(worker: Worker) -> None:
    result = backup(worker, "share2", DUMP_FAILURE="1")
    assert result.returncode == 0
    job = worker.finished()
    assert (job["st"], job["dok"], job["cok"]) == ("failed", "false", "false")
    assert not any(
        row["tool"] == "smbclient" and row["command"][0] == "put" for row in worker.trace()
    )


def test_csv_must_match_the_fingerprint_of_the_exported_snapshot(worker: Worker) -> None:
    result = backup(worker, "share2", WORKER_CSV=base64.b64encode(b"wrong csv").decode())
    assert result.returncode == 0
    job = worker.finished()
    assert (job["st"], job["dok"], job["cok"]) == ("failed", "true", "false")
    remote = worker.root / "remote-1"
    assert (remote / "база.dump").read_bytes() == DUMP
    assert not (remote / "журнал.csv").exists()


def test_smb_subfolder_and_spaces_are_passed_as_a_directory_argument(worker: Worker) -> None:
    result = backup(worker, "share2", BACKUP_SHARE_2=f"  {SHARES[1]}/Папка копий/Архив/  ")
    assert result.returncode == 0, result.stderr
    assert worker.finished()["hp"] == f"{SHARES[1]}/Папка копий/Архив"
    remote = worker.root / "remote-1" / "Папка копий" / "Архив"
    assert (remote / "база.dump").read_bytes() == DUMP
    calls = [row for row in worker.trace() if row["tool"] == "smbclient"]
    assert all(row["directory"] == "Папка копий/Архив" for row in calls)
    assert_selected_auth(worker, 1)


@pytest.mark.parametrize("failure", ["offline", "partial"])
def test_failed_or_partial_upload_is_not_success_and_never_leaks_credentials(
    worker: Worker, failure: str
) -> None:
    settings = (
        {"OFFLINE_SHARE": SHARES[1]} if failure == "offline" else {"FAIL_UPLOAD_SUFFIX": ".csv"}
    )
    result = backup(worker, "share2", **settings)
    assert result.returncode == 0
    job = worker.finished()
    assert job["st"] == "failed"
    assert job["cok"] == "false"
    assert job["dok"] == ("false" if failure == "offline" else "true")
    assert "BACKUP_SHARE_2" in job["msg"]
    for field in ("USER", "PASSWORD", "DOMAIN"):
        value = worker.env[f"BACKUP_SHARE_2_{field}"]
        assert value not in result.stdout + result.stderr + job["msg"]
    assert_selected_auth(worker, 1)


@pytest.mark.parametrize("index", range(3))
def test_verify_downloads_both_files_only_from_the_selected_share(
    worker: Worker, index: int
) -> None:
    remote = worker.root / f"remote-{index}"
    remote.mkdir()
    (remote / "база.dump").write_bytes(DUMP)
    (remote / "журнал.csv").write_bytes(CSV)
    result = verify(worker, KEYS[index])
    assert result.returncode == 0, result.stderr
    job = worker.finished()
    assert (job["st"], job["dok"], job["cok"]) == ("done", "true", "true")
    assert job["hp"] == SHARES[index]
    assert_selected_auth(worker, index)


def test_verify_of_a_missing_share_does_not_try_the_legacy_share(worker: Worker) -> None:
    result = verify(worker, "share2", BACKUP_SHARE_2="")
    assert result.returncode == 0
    assert worker.finished()["st"] == "failed"
    assert "BACKUP_SHARE_2" in worker.finished()["msg"]
    assert not any(row["tool"] == "smbclient" for row in worker.trace())


@pytest.mark.parametrize("suffix", [".dump", ".csv"])
@pytest.mark.parametrize("failure", ["corrupt", "download"])
def test_verify_refuses_corrupted_or_failed_download_even_if_a_file_was_written(
    worker: Worker, suffix: str, failure: str
) -> None:
    remote = worker.root / "remote-2"
    remote.mkdir()
    (remote / "база.dump").write_bytes(DUMP)
    (remote / "журнал.csv").write_bytes(CSV)
    flag = "CORRUPT_DOWNLOAD_SUFFIX" if failure == "corrupt" else "FAIL_DOWNLOAD_SUFFIX"
    result = verify(worker, "share3", **{flag: suffix})
    assert result.returncode == 0
    job = worker.finished()
    assert job["st"] == "failed"
    assert job["dok"] == ("false" if suffix == ".dump" else "true")
    assert job["cok"] == ("false" if suffix == ".csv" else "true")
    assert_selected_auth(worker, 2)


@pytest.mark.parametrize("offline", ["", SHARES[0], SHARES[1]])
def test_protect_uploads_to_all_configured_shares_and_keeps_any_failure(
    worker: Worker, offline: str
) -> None:
    result = worker.run('DIR="$WORKER_PROTECT"\nprotect', OFFLINE_SHARE=offline)
    assert result.returncode == 0, result.stderr
    status = json.loads((worker.root / "protect" / "status.json").read_text())
    assert status["ok"] is True
    assert status["share_ok"] is (not offline)
    calls = [row for row in worker.trace() if row["tool"] == "smbclient"]
    assert [row["host"] for row in calls] == list(SHARES)
    for i, call in enumerate(calls, start=1):
        assert call["auth"]["username"] == f"test-user-{i}"
        assert call["auth"]["password"] == f"test-password-{i}"
        assert not Path(call["auth_path"]).exists()
        assert f"test-password-{i}" not in result.stdout + result.stderr + status["message"]
    assert (worker.root / "protect" / status["file"]).read_bytes() == DUMP


@pytest.mark.parametrize("configured", [None, 1])
def test_protect_with_no_shares_or_only_the_second_share(
    worker: Worker, configured: int | None
) -> None:
    settings = dict.fromkeys(BASES, "")
    if configured is not None:
        settings[BASES[configured]] = SHARES[configured]
    result = worker.run('DIR="$WORKER_PROTECT"\nprotect', **settings)
    assert result.returncode == 0
    status = json.loads((worker.root / "protect" / "status.json").read_text())
    assert status["ok"] is True
    assert status["share_ok"] is (configured is not None)
    calls = [row for row in worker.trace() if row["tool"] == "smbclient"]
    if configured is None:
        assert calls == []
        assert status["message"] == "сетевая папка не задана (BACKUP_SHARE)"
    else:
        assert len(calls) == 1
        assert_selected_auth(worker, configured)


def test_local_backup_still_requires_the_marker_and_points_to_recreating_the_mount(
    worker: Worker,
) -> None:
    local = worker.root / "local"
    local.mkdir()
    command = 'base_of() { printf "%s\\n" "$WORKER_LOCAL"; }\n'
    result = worker.run(command + "folder_problem 1", WORKER_LOCAL=str(local))
    assert result.returncode == 0
    assert ".doc-registry-copies" in result.stdout
    assert "docker compose up -d --force-recreate backup" in result.stdout
    (local / ".doc-registry-copies").touch()
    result = worker.run(
        command + 'do_backup 7 1 "" база.dump журнал.csv test-snapshot "$WORKER_FP" -1 -1',
        WORKER_LOCAL=str(local),
        BACKUP_DIR_1=str(local),
    )
    assert result.returncode == 0, result.stderr
    assert worker.finished()["st"] == "done"
    assert (local / "база.dump").read_bytes() == DUMP
    assert (local / "журнал.csv").read_bytes() == CSV
    assert not any(row["tool"] == "smbclient" for row in worker.trace())
