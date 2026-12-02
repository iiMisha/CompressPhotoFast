"""
Журнал запуска (src/run_log.py): итоги и ошибки большого прогона читаются из
файла, а не из окна консоли.
"""
import logging
import os

import pytest
from click.testing import CliRunner
from PIL import Image

from src.cli import cli
from src.run_log import LOG_FILE_ENV, RunLog, configure_worker_logging, default_log_path


def _noise(size=(500, 400), seed=5):
    import random
    rnd = random.Random(seed)
    img = Image.new("RGB", size)
    img.putdata([(rnd.randrange(256),) * 3 for _ in range(size[0] * size[1])])
    return img


def _photos(folder):
    os.makedirs(folder, exist_ok=True)
    _noise((700, 600), seed=1).save(os.path.join(folder, "big.jpg"), quality=98)
    _noise((40, 30), seed=2).save(os.path.join(folder, "tiny.jpg"), quality=98)
    return folder


def test_default_log_path_is_inside_app_folder(tmp_path):
    target = _photos(str(tmp_path))

    log_path = default_log_path(target, "compress")

    assert os.path.basename(os.path.dirname(os.path.dirname(log_path))) == "CompressPhotoFast"
    assert os.path.basename(log_path).startswith("compress_")
    assert os.path.isdir(os.path.dirname(log_path))


def test_worker_logging_handler_added_once(tmp_path, monkeypatch):
    log_file = str(tmp_path / "w.log")
    monkeypatch.setenv(LOG_FILE_ENV, log_file)
    logger = logging.getLogger("src")

    configure_worker_logging()
    configure_worker_logging()
    try:
        logging.getLogger("src.compression").warning("воркер: тест")
    finally:
        for handler in [h for h in logger.handlers if isinstance(h, logging.FileHandler)]:
            logger.handlers.remove(handler)
            handler.close()

    assert open(log_file, encoding="utf-8").read().strip().endswith("воркер: тест")


def test_dry_run_journal_has_results_and_tables(tmp_path):
    target = _photos(str(tmp_path / "photos"))
    log_file = str(tmp_path / "run.log")

    result = CliRunner().invoke(
        cli, ["compress", target, "--dry-run", "--yes", "--log-file", log_file],
        prog_name="compressphotofast", color=False,
    )

    assert result.exit_code == 0, result.output
    text = open(log_file, encoding="utf-8").read()
    assert text.splitlines()[0].endswith("--dry-run")
    assert "WILL_COMPRESS\t" + os.path.join(target, "big.jpg") in text
    # массовый пропуск — только сводкой, без строки на файл
    assert "SKIP\t" not in text
    assert "Dry Run - Images to Compress" in text
    assert "Dry Run - Skipped" in text
    assert "Compression Summary" in text
    assert "\x1b[" not in text  # без управляющих кодов терминала


def test_real_run_journal_lists_every_outcome(tmp_path):
    target = _photos(str(tmp_path / "photos"))
    log_file = str(tmp_path / "run.log")
    runner = CliRunner()

    result = runner.invoke(
        cli, ["compress", target, "--replace", "--yes", "--log-file", log_file],
        prog_name="compressphotofast", color=False,
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        cli, ["compress", target, "--replace", "--yes", "--log-file", log_file],
        prog_name="compressphotofast", color=False,
    )
    assert result.exit_code == 0, result.output

    lines = open(log_file, encoding="utf-8").read().splitlines()
    compressed = [line for line in lines if line.startswith("COMPRESSED\t")]
    skipped = [line for line in lines if line.startswith("SKIP\t")]
    assert len(compressed) == 1 and compressed[0].split("\t")[1] == os.path.join(target, "big.jpg")
    # повторный запуск: сжатый файл пропущен по маркеру, мелкий — по размеру (2 запуска)
    assert len([line for line in skipped if line.endswith("Already compressed")]) == 1
    assert len([line for line in skipped if line.endswith("Already small")]) == 2


def test_journal_closes_and_clears_env(tmp_path):
    log_file = str(tmp_path / "x.log")
    with RunLog(log_file) as log:
        assert os.environ[LOG_FILE_ENV] == log.path
        log.result("ERROR", "c:\\p\\a.jpg", "123", message="boom\ntraceback")
        log.print("таблица")

    assert LOG_FILE_ENV not in os.environ
    assert open(log_file, encoding="utf-8").read() == \
        "ERROR\tc:\\p\\a.jpg\t123\tboom traceback\nтаблица\n"


def test_fix_dates_journal(tmp_path):
    target = str(tmp_path / "photos")
    os.makedirs(target)
    Image.new("RGB", (60, 40), (200, 10, 10)).save(os.path.join(target, "IMG_20240102_030405.jpg"))
    log_file = str(tmp_path / "dates.log")

    result = CliRunner().invoke(
        cli, ["fix-dates", target, "--yes", "--log-file", log_file],
        prog_name="compressphotofast", color=False,
    )

    assert result.exit_code == 0, result.output
    text = open(log_file, encoding="utf-8").read()
    assert "FIXED\t" in text and "\tfilename\t2024:01:02 03:04:05" in text
    assert "Date Fix Results" in text
