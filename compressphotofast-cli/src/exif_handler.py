import os
import re
import logging
from datetime import datetime
from typing import Tuple, Dict, Optional, Any

import piexif
from PIL import Image

from . import jpeg_metadata as jm
from .date_parser import parse_date_ms
from .date_sources_cli import folder_date_ms, parse_date_cli_extra_ms
from .constants import (
    EXIF_COMPRESSION_MARKER,
    MARKER_SIZE_TOLERANCE_BYTES,
    TIME_DIFFERENCE_ALLOWED_SECONDS,
)

logger = logging.getLogger(__name__)

# Суффикс имени HEIC-файла, заменяющий EXIF-маркер (CompressionMarker в Android)
HEIC_COMPRESSED_SUFFIX = "_compressed"
# Распознавание: regex _compressed\.(heic|heif)$, ignore case (CompressionMarker в Android)
HEIC_COMPRESSED_NAME = re.compile(r"_compressed\.(heic|heif)$", re.IGNORECASE)


def has_heic_compressed_suffix(file_name: Optional[str]) -> bool:
    """
    Проверяет, есть ли у имени файла суффикс _compressed перед расширением .heic/.heif.
    Соответствует CompressionMarker.hasHeicCompressedSuffix в Android.
    """
    return file_name is not None and HEIC_COMPRESSED_NAME.search(file_name) is not None


class ExifHandler:
    """
    Чтение EXIF и запись маркера/дат.

    Запись никогда не пересобирает EXIF через piexif (load -> dump теряет
    неизвестные теги, теги «не в своём» IFD и APP-сегменты превью) и не
    использует piexif.insert (удаляет из JPEG всё, кроме EXIF). Изменения
    дописываются к исходному TIFF-блоку (jpeg_metadata.build_exif), в файле
    меняется только APP1-Exif (JPEG) или чанк eXIf (PNG), запись атомарна.
    """

    EXIF_TAGS_TO_COPY = [
        "DateTimeOriginal",
        "DateTime",
        "DateTimeDigitized",
        "Make",
        "Model",
        "Software",
        "Orientation",
        "Flash",
        "SceneType",
        "SceneCaptureType",
        "ExposureTime",
        "ExposureBiasValue",
        "ExposureProgram",
        "ExposureMode",
        "ExposureIndex",
        "ApertureValue",
        "FNumber",
        "FocalLength",
        "FocalLengthIn35mmFilm",
        "DigitalZoomRatio",
        "PhotographicSensitivity",
        "WhiteBalance",
        "LightSource",
        "SubjectDistance",
        "MeteringMode",
        "Contrast",
        "Saturation",
        "Sharpness",
        "SubjectDistanceRange",
    ]

    GPS_TAGS_TO_COPY = [
        "GPSLatitude",
        "GPSLatitudeRef",
        "GPSLongitude",
        "GPSLongitudeRef",
        "GPSAltitude",
        "GPSAltitudeRef",
        "GPSProcessingMethod",
        "GPSDateStamp",
        "GPSTimeStamp",
    ]

    # ----------------------------------------------------------- форматы

    @staticmethod
    def is_heic_file(file_path: str) -> bool:
        """HEIC/HEIF по расширению имени (аналог isHeicFile в Android ExifUtil)."""
        return os.path.splitext(file_path)[1].lower() in {".heic", ".heif"}

    @staticmethod
    def mark_heic_file_as_compressed(file_path: str) -> bool:
        """
        HEIC не получает EXIF-маркер: пропуск помечается переименованием
        name.heic -> name_compressed.heic (аналог ExifUtil.markHeicFileAsCompressed).
        Идемпотентно: файл с суффиксом не переименовывается повторно.
        """
        try:
            directory, file_name = os.path.split(file_path)
            if has_heic_compressed_suffix(file_name):
                logger.debug(f"У файла уже есть суффикс {HEIC_COMPRESSED_SUFFIX}: {file_name}")
                return True

            name_part, ext = os.path.splitext(file_name)
            new_name = f"{name_part}{HEIC_COMPRESSED_SUFFIX}{ext}"

            # Коллизия: сохраняем контракт суффикса, счётчик перед _compressed
            counter = 1
            while os.path.exists(os.path.join(directory, new_name)):
                new_name = f"{name_part}_{counter}{HEIC_COMPRESSED_SUFFIX}{ext}"
                counter += 1

            new_path = os.path.join(directory, new_name)
            os.rename(file_path, new_path)
            logger.info(f"Переименование: {file_name} -> {new_name}")
            return True
        except OSError as e:
            logger.warning(f"Не удалось переименовать HEIC-файл {file_path}: {e}")
            return False

    # ----------------------------------------------------------- чтение

    @staticmethod
    def read_heic_tiff(file_path: str) -> Optional[bytes]:
        """
        TIFF-блок EXIF из HEIC через pillow-heif; None — EXIF нет/не прочитан.

        pillow-heif при чтении применяет повороты контейнера (irot/imir) к
        пикселям и сбрасывает EXIF Orientation в 1 (исходное значение кладёт
        в info["original_orientation"]). Пиксели JPEG-копии уже ориентированы,
        поэтому Orientation остаётся 1 (как Android: ImageDecoder поворачивает
        HEIC и ориентация не переносится). Восстановление тега поворачивало
        бы вертикальные снимки второй раз.
        """
        try:
            with Image.open(file_path) as img:
                return jm.strip_exif_prefix(img.info.get("exif"))
        except Exception as e:
            logger.debug(f"HEIC EXIF не прочитан {file_path}: {e}")
            return None

    @staticmethod
    def read_tiff(file_path: str) -> Optional[bytes]:
        """
        Сырой TIFF-блок EXIF файла (JPEG/PNG/HEIC). None — EXIF отсутствует.
        MetadataError — контейнер/EXIF повреждены, файл нельзя менять.
        """
        if ExifHandler.is_heic_file(file_path):
            return ExifHandler.read_heic_tiff(file_path)
        return jm.find_exif_tiff_in_file(file_path)

    @staticmethod
    def read_exif_data(file_path: str) -> Optional[Dict[str, Any]]:
        """
        EXIF в виде словаря piexif — только для чтения известных тегов
        (маркер, даты). Для записи не используется: load отбрасывает
        неизвестные теги. None — EXIF нет или не разбирается.
        """
        try:
            tiff = ExifHandler.read_tiff(file_path)
        except jm.MetadataError as e:
            logger.debug(f"EXIF не разобран {file_path}: {e}")
            return None
        if tiff is None:
            return None
        try:
            return piexif.load(tiff)
        except Exception:
            return None

    # Держится прежнее имя: часть кода и тестов ссылалась на _load_exif_dict
    _load_exif_dict = read_exif_data

    @staticmethod
    def _user_comment(tiff: Optional[bytes]) -> Optional[str]:
        if tiff is None:
            return None
        try:
            value = jm.raw_ifds(tiff).get("Exif", {}).get(jm.T_USERCOMMENT)
        except jm.MetadataError:
            return None
        if value is None:
            return None
        return ExifHandler._user_comment_text(value)

    # Кодировка в начале UserComment (спецификация EXIF). AndroidX ExifInterface
    # (getValue, IFD_FORMAT_UNDEFINED) отбрасывает только её и читает до первого
    # NUL — CLI строго так же: прочие префиксы (JIS, восемь NUL) Android маркером
    # не считает, и файл обрабатывает.
    _USER_COMMENT_CHARSET_PREFIX = b"ASCII\x00\x00\x00"

    @staticmethod
    def _user_comment_text(value: bytes) -> str:
        """Текст UserComment: без кодировки-префикса и до первого NUL
        (Android сохраняет строку с завершающим NUL — `int('123\\x00')` иначе
        ломает разбор маркера, и сжатый файл считается несжатым)."""
        if value.startswith(ExifHandler._USER_COMMENT_CHARSET_PREFIX):
            value = value[len(ExifHandler._USER_COMMENT_CHARSET_PREFIX):]
        return value.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")

    @staticmethod
    def _read_marker_parts(file_path: str) -> Optional[list]:
        """Возвращает поля маркера сжатия из UserComment или None, если маркера нет."""
        user_comment = ExifHandler._user_comment(ExifHandler.read_tiff(file_path))
        if user_comment is None or not user_comment.startswith(EXIF_COMPRESSION_MARKER):
            return None
        return user_comment.split(":")

    @staticmethod
    def _compression_info_from_parts(parts: Optional[list]) -> Tuple[bool, int, int]:
        if parts is None:
            return False, -1, 0

        try:
            if len(parts) >= 3:
                quality = int(parts[1])
                timestamp = int(parts[2])
                return True, quality, timestamp
        except (ValueError, IndexError):
            pass

        return False, -1, 0

    @staticmethod
    def get_compression_info(file_path: str) -> Tuple[bool, int, int]:
        return ExifHandler._compression_info_from_parts(
            ExifHandler._read_marker_parts(file_path)
        )

    @staticmethod
    def _marker_file_size_from_parts(parts: Optional[list]) -> Optional[int]:
        if parts is None or len(parts) < 4:
            return None
        try:
            size = int(parts[3].strip("\x00 "))
        except ValueError:
            return None
        return size if size > 0 else None

    @staticmethod
    def get_marker_file_size(file_path: str) -> Optional[int]:
        """
        Размер файла, записанный в маркере на момент сжатия.

        None — старый формат маркера без размера, заглушка незавершённой
        двухфазной записи (нули) или нечитаемое поле (как в Android ExifUtil).
        """
        return ExifHandler._marker_file_size_from_parts(
            ExifHandler._read_marker_parts(file_path)
        )

    @staticmethod
    def _has_heic_compressed_suffix(file_path: str) -> bool:
        return ExifHandler.is_heic_file(file_path) and has_heic_compressed_suffix(
            os.path.basename(file_path)
        )

    @staticmethod
    def is_marker_skip(file_path: str) -> bool:
        """
        Файл с маркером, повторно не обрабатываемый: маркер есть, и размер
        в нём либо не записан, либо совпадает с текущим. Эквивалентен
        `is_image_compressed(p) and not should_recompress(p)`, но EXIF
        разбирается один раз, а не три (воркеры проверяют так каждый файл).
        """
        if ExifHandler._has_heic_compressed_suffix(file_path):
            return True
        try:
            parts = ExifHandler._read_marker_parts(file_path)
        except jm.MetadataError:
            return False
        if parts is None:
            return False
        is_compressed, _, _ = ExifHandler._compression_info_from_parts(parts)
        if not is_compressed:
            return False
        marker_file_size = ExifHandler._marker_file_size_from_parts(parts)
        if marker_file_size is None:
            return True
        try:
            file_size = os.path.getsize(file_path)
        except OSError:
            return True
        return not (
            file_size > 0
            and ExifHandler.is_marker_size_mismatch(file_size, marker_file_size)
        )

    @staticmethod
    def is_image_compressed(file_path: str) -> bool:
        """
        HEIC: первичный признак сжатости — суффикс имени (EXIF-маркер недоступен,
        как в Android getCompressionMarker). Далее стандартная проверка EXIF
        (в .heic-имени может быть JPEG-контент с маркером после replace-режима).
        """
        if ExifHandler._has_heic_compressed_suffix(file_path):
            return True
        try:
            is_compressed, _, _ = ExifHandler.get_compression_info(file_path)
        except jm.MetadataError:
            is_compressed = False
        return is_compressed

    @staticmethod
    def is_marker_size_mismatch(file_size: int, marker_file_size: int) -> bool:
        """Расхождение размеров сверх допуска — файл изменён после сжатия."""
        return abs(file_size - marker_file_size) > MARKER_SIZE_TOLERANCE_BYTES

    @staticmethod
    def should_recompress(file_path: str) -> bool:
        """
        Файл с маркером обрабатывается повторно только при расхождении текущего
        размера с размером в маркере сверх допуска (ImageProcessingChecker в Android).
        Маркер без размера — доверяем маркеру и пропускаем.
        HEIC с суффиксом _compressed — маркер без размера, всегда пропуск
        (как HEIC-маркер без размера в Android).
        """
        if ExifHandler._has_heic_compressed_suffix(file_path):
            return False

        try:
            parts = ExifHandler._read_marker_parts(file_path)
        except jm.MetadataError:
            return False
        is_compressed, _, _ = ExifHandler._compression_info_from_parts(parts)
        if not is_compressed:
            return True

        marker_file_size = ExifHandler._marker_file_size_from_parts(parts)
        if marker_file_size is None:
            return False

        try:
            file_size = os.path.getsize(file_path)
        except OSError:
            return False
        return file_size > 0 and ExifHandler.is_marker_size_mismatch(file_size, marker_file_size)

    # ----------------------------------------------------------- даты

    MARKER_SIZE_FIELD_WIDTH = 15
    MARKER_ORIG_SIZE_FIELD_WIDTH = 15

    @staticmethod
    def _build_marker(
        quality: int, timestamp: int, size: Optional[int], orig_size: Optional[int]
    ) -> str:
        """
        Build marker string in the format:
        CompressPhotoFast_Compressed:quality:timestamp:size:origSize

        size/origSize use fixed-width zero-padded fields (same as Android),
        so a placeholder write keeps the string length stable.
        """
        size_field = str(size or 0).zfill(ExifHandler.MARKER_SIZE_FIELD_WIDTH)
        orig_size_field = str(orig_size or 0).zfill(
            ExifHandler.MARKER_ORIG_SIZE_FIELD_WIDTH
        )
        return (
            f"{EXIF_COMPRESSION_MARKER}:{quality}:{timestamp}:"
            f"{size_field}:{orig_size_field}"
        )

    @staticmethod
    def _has_any_date(exif_dict: Optional[dict]) -> bool:
        """
        Есть ли в EXIF любая дата (зеркально checkDateAvailability в Android):
        DateTime (0th), DateTimeOriginal/DateTimeDigitized (Exif) или GPSDateStamp (GPS).
        """
        if not exif_dict:
            return False

        zeroth = exif_dict.get("0th") or {}
        if piexif.ImageIFD.DateTime in zeroth:
            return True

        exif_ifd = exif_dict.get("Exif") or {}
        if (
            piexif.ExifIFD.DateTimeOriginal in exif_ifd
            or piexif.ExifIFD.DateTimeDigitized in exif_ifd
        ):
            return True

        gps = exif_dict.get("GPS") or {}
        return piexif.GPSIFD.GPSDateStamp in gps

    @staticmethod
    def missing_date_source(name: str, path: str,
                            mtime_ms: Optional[int]) -> Tuple[Optional[int], str, bool]:
        """
        Дата для файла без единой даты в EXIF: (epoch ms, источник,
        всегда True; оставлен совместимости ради). Источники по приоритету — как в fix-dates:
        имя файла → timestamp маркера сжатия → дата из имени папки → mtime.
        Файл без дат получает все три тега из любого источника: галереи
        читают дату съёмки из DateTimeOriginal. None — даты нет (нет и mtime).
        """
        parsed = parse_date_ms(name)
        if parsed is None:
            # CLI-расширение: старотелефонные форматы имён (Siemens/Meizu/Lenovo)
            parsed = parse_date_cli_extra_ms(name)
        if parsed is not None:
            return parsed, "filename", True

        # Заглушки (0) не источник
        _, _, marker_timestamp = ExifHandler.get_compression_info(path)
        if marker_timestamp > 0:
            return marker_timestamp, "marker", True

        folder_ms = folder_date_ms(path)
        if folder_ms is not None:
            return folder_ms, "folder", True

        if mtime_ms is not None and mtime_ms > 0:
            return mtime_ms, "mtime", True
        return None, "", False

    @staticmethod
    def _backfill_missing_dates(exif_dict: dict, mtime: float) -> None:
        """
        Добавляет DateTime и DateTimeDigitized из даты модификации файла,
        если ни одной даты в EXIF нет (как addDigitizedDateFromFileMetadata в Android).
        Все три тега: галереи читают дату съёмки из DateTimeOriginal.
        """
        if ExifHandler._has_any_date(exif_dict):
            return

        date_str = datetime.fromtimestamp(mtime).strftime("%Y:%m:%d %H:%M:%S")
        exif_dict.setdefault("0th", {})[piexif.ImageIFD.DateTime] = date_str
        exif_dict.setdefault("Exif", {})[piexif.ExifIFD.DateTimeDigitized] = date_str
        exif_dict.setdefault("Exif", {})[piexif.ExifIFD.DateTimeOriginal] = date_str

    THREE_DATE_TAGS = (
        ("Exif", jm.T_DATETIME_ORIGINAL),
        ("0th", jm.T_DATETIME),
        ("Exif", jm.T_DATETIME_DIGITIZED),
    )

    @staticmethod
    def _date_changes(tiff: Optional[bytes], date_str: str) -> Dict[str, Dict[int, tuple]]:
        """Изменения дат для build_exif; пусто, если все три тега уже есть.

        Есть часть из трёх тегов — недостающие получают значение имеющейся
        (DateTimeOriginal → DateTime → DateTimeDigitized), date_str не нужен:
        MediaStore и галереи читают дату съёмки только из DateTimeOriginal
        (как Android ExifUtil.writeMissingDates).
        """
        present = [t for t in ExifHandler.THREE_DATE_TAGS if tiff and jm.tiff_ascii(tiff, t[0], t[1]) is not None]
        if len(present) == len(ExifHandler.THREE_DATE_TAGS):
            return {}
        if present:
            date_str = jm.tiff_ascii(tiff, present[0][0], present[0][1])
        values = (
            ("0th", jm.T_DATETIME, date_str),
            ("Exif", jm.T_DATETIME_DIGITIZED, date_str),
            ("Exif", jm.T_DATETIME_ORIGINAL, date_str),
        )
        changes: Dict[str, Dict[int, tuple]] = {"0th": {}, "Exif": {}}
        for ifd, tag, value in values:
            if (ifd, tag) not in present:
                changes[ifd][tag] = jm.ascii_value(value)
        return changes

    # ----------------------------------------------------------- запись

    @staticmethod
    def _render(data: bytes, changes: Dict[str, Dict[int, tuple]]) -> bytes:
        """Файл с изменённым EXIF: меняется только APP1-Exif / eXIf."""
        tiff = jm.find_exif_tiff(data)
        return ExifHandler._render_with_tiff(data, tiff, changes)

    @staticmethod
    def _render_with_tiff(data: bytes, tiff: Optional[bytes],
                          changes: Dict[str, Dict[int, tuple]]) -> bytes:
        if not any(changes.values()):
            return data
        if data[0:2] == b"\xff\xd8":
            return jm.replace_jpeg_exif(data, jm.strip_exif_prefix(jm.build_exif(tiff, changes)))
        if data.startswith(jm.PNG_SIGNATURE):
            return jm.replace_png_exif(data, jm.strip_exif_prefix(jm.build_exif(tiff, changes)))
        raise jm.MetadataError("unsupported container")

    @staticmethod
    def _write_changes(file_path: str,
                       changes: Dict[str, Dict[int, tuple]]) -> bool:
        """Атомарная запись изменений EXIF в файл; mtime сохраняется."""
        try:
            with jm.log_context(file_path):
                data = jm.read_bytes(file_path)
                rendered = ExifHandler._render(data, changes)
        except (OSError, jm.MetadataError) as e:
            logger.warning(f"EXIF не изменён {file_path}: {e}")
            return False
        if rendered == data:
            return True
        return jm.write_in_place(file_path, rendered)

    @staticmethod
    def write_missing_dates(
        file_path: str, date_source_ms: int
    ) -> bool:
        """
        Идемпотентная запись дат из заданного источника (epoch ms) при полном
        отсутствии дат в EXIF: DateTime (0th) + DateTimeDigitized +
        DateTimeOriginal (Exif) из любого источника — как Android
        ExifUtil.writeMissingDates). При наличии любой даты — no-op (True),
        файл остаётся байт в байт прежним. HEIC не поддерживается (False) —
        соответствует Android ExifInterface.
        """
        if ExifHandler.is_heic_file(file_path):
            return False
        try:
            tiff = ExifHandler.read_tiff(file_path)
            changes = ExifHandler._date_changes(
                tiff,
                datetime.fromtimestamp(date_source_ms / 1000).strftime("%Y:%m:%d %H:%M:%S"),
            )
        except (OSError, jm.MetadataError) as e:
            logger.warning(f"Не удалось дописать даты в {file_path}: {e}")
            return False
        return ExifHandler._write_changes(file_path, changes)

    @staticmethod
    def backfill_missing_dates(file_path: str) -> bool:
        """
        Запись дат файлу без дат (обёртка write_missing_dates): источник —
        missing_date_source (имя файла → маркер → папка → mtime).
        """
        date_ms, _, _ = ExifHandler.missing_date_source(
            os.path.basename(file_path), file_path,
            int(os.path.getmtime(file_path) * 1000),
        )
        if date_ms is None:
            return False
        return ExifHandler.write_missing_dates(file_path, date_ms)

    @staticmethod
    def add_compression_marker(
        file_path: str,
        quality: int,
        source_exif: Optional[dict] = None,
        original_size: Optional[int] = None,
        date_source_mtime: Optional[float] = None,
        date_source_ms: Optional[int] = None,
    ) -> bool:
        """
        Add compression marker to file, preserving all source metadata.

        В UserComment пишется маркер; если в EXIF файла нет ни одной даты,
        добавляются DateTime/DateTimeDigitized/DateTimeOriginal (гарантия дат,
        как Android writeSkipMarker). Источник даты — missing_date_source (имя файла →
        маркер → папка → mtime); date_source_ms
        задаёт готовый результат (для перезаписи, когда mtime исходника
        снят до записи). Прочие теги, превью и все
        прочие сегменты/чанки файла остаются байт в байт прежними: EXIF берётся
        из самого файла, `source_exif` не используется для записи (словарь
        piexif неполон) и оставлен совместимости ради.
        Поле size маркера — точная длина файла после записи (как патч
        artifact в Android), поэтому рендер выполняется дважды: поля
        фиксированной ширины дают одинаковую длину.

        Args:
            file_path: Path to file to modify
            quality: Compression quality level
            source_exif: Не используется (совместимость сигнатуры)
            original_size: Original file size before compression (defaults to
                the current file size, e.g. for inefficient-skip markers)
            date_source_mtime: Optional mtime источника дат (например, mtime
                исходника, снятый до перезаписи файла)
            date_source_ms: готовый источник даты (epoch ms) или None —
                определяется по file_path и mtime

        Returns:
            True if marker added successfully, False otherwise
        """
        if ExifHandler.is_heic_file(file_path):
            return False
        try:
            # mtime исходника дат строго до любой записи
            file_mtime = (date_source_mtime if date_source_mtime is not None
                          else os.path.getmtime(file_path))
            data = jm.read_bytes(file_path)
            tiff = jm.find_exif_tiff(data)
            marker_orig_size = (original_size if original_size and original_size > 0
                                else len(data))
            timestamp = int(datetime.now().timestamp() * 1000)
            if date_source_ms is None:
                date_source_ms, _, _ = (
                    ExifHandler.missing_date_source(
                        os.path.basename(file_path), file_path,
                        int(file_mtime * 1000) if file_mtime else None,
                    )
                )

            def render(marker_size: int) -> bytes:
                marker = ExifHandler._build_marker(quality, timestamp, marker_size, marker_orig_size)
                changes: Dict[str, Dict[int, tuple]] = {"0th": {}, "Exif": {}}
                date_changes = ExifHandler._date_changes(
                    tiff,
                    datetime.fromtimestamp(date_source_ms / 1000).strftime("%Y:%m:%d %H:%M:%S")
                    if date_source_ms is not None else "",
                )
                for ifd, tags in date_changes.items():
                    changes[ifd].update(tags)
                changes["Exif"][jm.T_USERCOMMENT] = jm.undefined_value(marker.encode("utf-8"))
                return ExifHandler._render_with_tiff(data, tiff, changes)

            stub = render(0)
            final = render(len(stub))
            if len(final) != len(stub):
                # поля фиксированной ширины: длина обязана совпасть
                final = render(len(final))
        except (OSError, OverflowError, ValueError, jm.MetadataError) as e:
            logger.warning(f"Не удалось записать маркер в {file_path}: {e}")
            return False
        return jm.write_in_place(file_path, final)

    @staticmethod
    def preserve_file_dates(source_path: str, target_path: str) -> bool:
        try:
            atime = os.path.getatime(source_path)
            mtime = os.path.getmtime(source_path)
            os.utime(target_path, (atime, mtime))
            return True
        except OSError:
            return False

    # ------------------------------------------------------ проверка

    @staticmethod
    def lost_tags(source_tiff: Optional[bytes], target_tiff: Optional[bytes],
                  allowed: set = frozenset()) -> list:
        """Теги исходника, потерянные/изменённые в результате, по всем IFD."""
        try:
            return jm.lost_tags(source_tiff, target_tiff, allowed)
        except jm.MetadataError as e:
            return [f"unreadable: {e}"]

    @staticmethod
    def validate_exif_preservation(source_path: str, target_path: str) -> Dict[str, tuple]:
        """
        Validate if EXIF metadata was preserved in the compressed file.

        Сравнивает все теги всех IFD исходника и результата (включая
        неизвестные piexif и теги «не в своём» IFD). Маркер и добавленные
        даты — разрешённые отличия.

        Args:
            source_path: Path to the original image file
            target_path: Path to the compressed image file

        Returns:
            Dictionary with format: {tag_name: (present_in_source, present_in_target, values_equal)}
        """
        source_tiff = ExifHandler.read_tiff(source_path)
        target_tiff = ExifHandler.read_tiff(target_path)
        if source_tiff is None:
            return {}
        allowed = {("Exif", jm.T_USERCOMMENT)}
        allowed.update((ifd, tag) for ifd, tags in jm.DATE_TAGS.items() for tag in tags
                       if tag not in jm.raw_ifds(source_tiff).get(ifd, {}))
        lost = set(jm.lost_tags(source_tiff, target_tiff, allowed))
        result: Dict[str, tuple] = {}
        for ifd, tags in jm.raw_ifds(source_tiff).items():
            for tag, value in tags.items():
                name = f"{ifd}:{piexif.TAGS.get(ifd, {}).get(tag, {}).get('name', f'0x{tag:04X}')}"
                result[name] = (True, f"{ifd}:0x{tag:04X}" not in lost,
                                f"{ifd}:0x{tag:04X}" not in lost and
                                jm.raw_ifds(target_tiff).get(ifd, {}).get(tag) == value)
        return result
