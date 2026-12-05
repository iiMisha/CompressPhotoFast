"""
Источник дат для файлов без дат при сжатии — та же цепочка, что в fix-dates:
имя файла → маркер → папка → mtime.
"""

import os
import time

import piexif
import pytest
from PIL import Image

from src.compression import ImageCompressor
from src.exif_handler import ExifHandler
from src import jpeg_metadata as jm

Q = 80


def _save(path, size=(900, 700), quality=95, exif=b""):
    img = Image.effect_noise(size, 40).convert("RGB")
    img.save(path, format="JPEG", quality=quality, exif=exif or b"")
    return str(path)


def _dates(file_path):
    """(DateTime, DateTimeOriginal, DateTimeDigitized) без завершающего NUL."""
    ifds = jm.raw_ifds(jm.find_exif_tiff(jm.read_bytes(file_path))) or {}

    def val(group, tag):
        return ifds.get(group, {}).get(tag, b"").rstrip(b"\x00") or None

    return (val("0th", jm.T_DATETIME),
            val("Exif", jm.T_DATETIME_ORIGINAL),
            val("Exif", jm.T_DATETIME_DIGITIZED))


def test_filename_is_first_source_and_gives_datetime_original(tmp_path):
    src = _save(tmp_path / "IMG_20201122_123456.jpg")
    os.utime(src, (1_600_000_000, 1_600_000_000))  # 2020-09-13 — не совпадает с именем

    result = ImageCompressor.compress_image_safe(src, Q, output_dir=str(tmp_path))

    assert result.success, result.message
    assert result.saved_path == str(tmp_path / "IMG_20201122_123456_compressed.jpg")
    assert _dates(result.saved_path) == (b"2020:11:22 12:34:56",) * 3


def test_folder_date_beats_mtime(tmp_path):
    folder = tmp_path / "2014" / "ПРОГНОЗ"
    folder.mkdir(parents=True)
    src = _save(folder / "DSC01234.jpg")
    # mtime — «мусорная» дата (2027)
    os.utime(src, (1_800_000_000, 1_800_000_000))

    result = ImageCompressor.compress_image_safe(src, Q, output_dir=str(folder))

    assert result.success, result.message
    assert _dates(src) == (None, None, None), "оригинал в режиме копий не меняется"
    # дата папки не даёт DateTimeOriginal — реальное время съёмки неизвестно
    assert _dates(result.saved_path) == (b"2014:01:01 00:00:00", None, b"2014:01:01 00:00:00")


def test_mtime_is_last_resort(tmp_path):
    src = _save(tmp_path / "photo.jpg")
    os.utime(src, (1_600_000_000, 1_600_000_000))

    result = ImageCompressor.compress_image_safe(src, Q, output_dir=str(tmp_path))

    assert result.success, result.message
    expected = time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(1_600_000_000)).encode()
    assert _dates(result.saved_path) == (expected, None, expected)


def test_skip_marker_and_small_file_use_same_sources(tmp_path):
    folder = tmp_path / "2016"
    folder.mkdir()
    # Мелкий JPEG: ветка «Already small» — даты из имени файла
    small = _save(folder / "Screenshot_20200601_101010.jpg", size=(40, 30), quality=30)
    os.utime(small, (1_800_000_000, 1_800_000_000))

    assert ExifHandler.backfill_missing_dates(small) is True
    assert _dates(small) == (b"2020:06:01 10:10:10",) * 3
    assert ExifHandler.backfill_missing_dates(small) is True  # идемпотентно

    # Маркер неэффективного сжатия: даты из папки, а не из mtime
    no_dates = _save(folder / "DSC01234.jpg", quality=20)
    os.utime(no_dates, (1_800_000_000, 1_800_000_000))
    assert ExifHandler.add_compression_marker(no_dates, 99) is True
    assert _dates(no_dates) == (b"2016:01:01 00:00:00", None, b"2016:01:01 00:00:00")


def test_existing_dates_never_touched(tmp_path):
    folder = tmp_path / "2014"
    folder.mkdir()
    exif = piexif.dump({"0th": {piexif.ImageIFD.DateTime: b"2001:02:03 04:05:06"},
                        "Exif": {}})
    src = _save(folder / "IMG_20200101_000000.jpg", exif=exif)

    result = ImageCompressor.compress_image_safe(src, Q, output_dir=str(folder))

    assert result.success, result.message
    assert _dates(src)[:1] == (b"2001:02:03 04:05:06",)
    assert _dates(result.saved_path) == _dates(src)


def test_missing_date_source_priority(tmp_path):
    path = _save(tmp_path / "x.jpg")
    mtime_ms = 1_600_000_000_000

    # mtime — последний резерв; без него даты нет
    assert ExifHandler.missing_date_source("x.jpg", path, mtime_ms) == (
        mtime_ms, "mtime", False
    )
    assert ExifHandler.missing_date_source("x.jpg", path, None) == (None, "", False)

    # папка старше mtime; имя файла старше папки и даёт DateTimeOriginal
    year_folder = tmp_path / "2014"
    year_folder.mkdir()
    in_year = _save(year_folder / "x.jpg")
    folder_ms = int(time.mktime((2014, 1, 1, 0, 0, 0, 0, 1, -1)) * 1000)
    assert ExifHandler.missing_date_source("x.jpg", in_year, mtime_ms) == (
        folder_ms, "folder", False
    )
    expected = int(time.mktime((2020, 1, 1, 0, 0, 0, 0, 1, -1)) * 1000)
    assert ExifHandler.missing_date_source("IMG_20200101_000000.jpg", in_year, mtime_ms) == (
        expected, "filename", True
    )


@pytest.mark.parametrize("name", ["photo.jpg", "IMG_20200101_000000.jpg"])
def test_replace_mode_uses_source_dates(name, tmp_path):
    folder = tmp_path / "2014"
    folder.mkdir()
    src = _save(folder / name)
    os.utime(src, (1_800_000_000, 1_800_000_000))

    result = ImageCompressor.compress_image_safe(src, Q, replace_mode=True)

    assert result.success, result.message
    dt, do, dd = _dates(src)
    if name.startswith("IMG_"):
        assert (dt, do, dd) == (b"2020:01:01 00:00:00",) * 3
    else:
        assert (dt, do, dd) == (b"2014:01:01 00:00:00", None, b"2014:01:01 00:00:00")
