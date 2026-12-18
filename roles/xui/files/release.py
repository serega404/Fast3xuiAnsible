"""Ansible передаёт этот скрипт через stdin для установки и отката 3x-ui."""
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

PANEL = Path("/usr/local/x-ui")
LEGACY = Path("/opt/fast-xui")
MARKER = ".fast-xui-version"
VERSION = r"v[0-9]+[.][0-9]+[.][0-9]+"


def inspect():
    """Опознаёт управляемую установку по маркеру или прежней ссылке."""
    if PANEL.is_symlink():
        target = PANEL.readlink()
        version = target.parent.name
        if (target != LEGACY / version / "x-ui" or target.resolve() != target
                or not (target / "x-ui").is_file()):
            raise ValueError("Неизвестная или повреждённая ссылка /usr/local/x-ui")
    elif PANEL.exists():
        marker = PANEL / MARKER
        if not marker.is_file() or marker.is_symlink():
            raise ValueError("Сторонняя установка /usr/local/x-ui без маркера Ansible")
        version = marker.read_text().strip()
    else:
        return {"version": "", "legacy": False}
    if not re.fullmatch(VERSION, version):
        raise ValueError("Некорректная версия установленной панели")
    return {"version": version, "legacy": PANEL.is_symlink()}


def switch(source, version, link=False):
    """Готовит замену на том же разделе, чтобы при ошибке сразу вернуть прежний путь."""
    PANEL.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=PANEL.parent, prefix=".x-ui-") as directory:
        new = Path(directory) / "new"
        old = Path(directory) / "old"
        if link:
            new.symlink_to(source)
        else:
            shutil.copytree(source, new, symlinks=True)
            if not (new / "x-ui").is_file() or not (new / "x-ui.sh").is_file():
                raise ValueError("Неполный комплект файлов 3x-ui")
            new.chmod(0o700)
            marker = new / MARKER
            marker.unlink(missing_ok=True)
            marker.write_text(version)
        if PANEL.exists() or PANEL.is_symlink():
            PANEL.rename(old)
        try:
            new.rename(PANEL)
        except OSError:
            if old.exists() or old.is_symlink():
                old.rename(PANEL)
            raise


def install(source, version, backup):
    """Сохраняет предыдущую версию. При миграции оригинал остаётся в /opt до проверки."""
    current = inspect()
    if current["version"] and not current["legacy"]:
        shutil.copytree(PANEL, backup, symlinks=True)
    switch(source.resolve(), version)


def archive_legacy(backup):
    """Переносит прежнее дерево целиком, сохраняя старые версии и архивы."""
    if not inspect()["version"] or PANEL.is_symlink() or LEGACY.is_symlink() or backup.exists():
        raise ValueError("Невозможно безопасно перенести старый каталог 3x-ui")
    shutil.move(LEGACY, backup)


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "inspect":
        print(json.dumps(inspect()))
    elif action == "install":
        install(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
    elif action == "rollback":
        version, backup, kind = sys.argv[2:]
        legacy = kind == "legacy"
        switch(LEGACY / version / "x-ui" if legacy else Path(backup), version, legacy)
    elif action == "archive":
        archive_legacy(Path(sys.argv[2]))
