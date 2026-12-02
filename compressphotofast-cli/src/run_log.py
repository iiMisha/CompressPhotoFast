"""
Журнал запуска в файл: настройки, результат по каждому файлу, итоговые таблицы
и предупреждения воркеров — чтобы итог большого прогона не приходилось копировать
из окна консоли.
"""

import logging
import os
from datetime import datetime
from typing import Optional, TextIO

from rich.console import Console

from .constants import APP_DIRECTORY

# Воркеры (spawn) узнают путь журнала через окружение основного процесса
LOG_FILE_ENV = "COMPRESSPHOTOFAST_LOG_FILE"

_LINE_FORMAT = "%(asctime)s %(levelname)s %(message)s"


def default_log_path(target_path: str, command: str) -> str:
    """`<папка>/CompressPhotoFast/logs/<команда>_<дата_время>.log`.

    Папка `CompressPhotoFast` исключена из скана, поэтому журнал никогда не
    попадает в обработку. Для одиночного файла — папка рядом с ним.
    """
    base = target_path if os.path.isdir(target_path) else os.path.dirname(
        os.path.abspath(target_path))
    folder = os.path.join(base, APP_DIRECTORY, "logs")
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return os.path.join(folder, f"{command}_{stamp}.log")


def configure_worker_logging() -> None:
    """Предупреждения модулей пакета (src.*) — в общий журнал запуска."""
    path = os.environ.get(LOG_FILE_ENV)
    if not path:
        return
    package_logger = logging.getLogger(__name__.rsplit(".", 1)[0])
    target = os.path.abspath(path)
    for existing in package_logger.handlers:
        if isinstance(existing, logging.FileHandler) and existing.baseFilename == target:
            return
    handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter(_LINE_FORMAT, "%H:%M:%S"))
    package_logger.addHandler(handler)
    package_logger.setLevel(logging.INFO)


class RunLog:
    """Открытый на всё время запуска текстовый журнал (UTF-8, дозапись)."""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._file: TextIO = open(self.path, "a", encoding="utf-8")
        # Широкая таблица без управляющих кодов терминала — читается как текст
        self.console = Console(
            file=self._file, width=160, no_color=True, highlight=False,
            legacy_windows=False,
        )
        os.environ[LOG_FILE_ENV] = self.path
        configure_worker_logging()

    def line(self, text: str = "") -> None:
        self._file.write(text + "\n")
        self._file.flush()

    def print(self, renderable) -> None:
        self.console.print(renderable)
        self._file.flush()

    def result(self, status: str, path: str, *fields: str, message: str = "") -> None:
        """Строка результата по файлу: STATUS\tпуть\tполя...\tсообщение (в одну строку)."""
        message = " ".join(message.split()) if "\n" in message else message
        self.line("\t".join([status, path, *fields, message]))

    def close(self) -> None:
        os.environ.pop(LOG_FILE_ENV, None)
        self._file.close()

    def __enter__(self) -> "RunLog":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def start_log(log_file: Optional[str], target_path: str, command: str) -> Optional[RunLog]:
    """Открыть журнал (`--log-file` или путь по умолчанию); None, если не создался."""
    path = log_file or default_log_path(target_path, command)
    try:
        return RunLog(path)
    except OSError as e:
        Console(stderr=True).print(f"[yellow]Журнал не создан ({e})[/yellow]")
        return None
