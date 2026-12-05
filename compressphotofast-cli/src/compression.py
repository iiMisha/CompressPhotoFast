import os
import re
import time
import logging
from typing import Tuple, Optional, Dict
from PIL import Image
import io

logger = logging.getLogger(__name__)

from .constants import (
    MIN_COMPRESSION_SAVING_PERCENT,
    MIN_PROCESSABLE_FILE_SIZE,
    MIN_BYTES_SAVING,
    MIN_COMPRESSION_RATIO,
    SUPPORTED_EXTENSIONS,
    APP_DIRECTORY,
)
from .exif_handler import ExifHandler
from . import jpeg_metadata as jm

# Попытка инициализации поддержки HEIC
try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIC_SUPPORT_AVAILABLE = True
except ImportError:
    HEIC_SUPPORT_AVAILABLE = False


class CompressionResult:
    def __init__(
        self,
        success: bool,
        original_size: int = 0,
        compressed_size: int = 0,
        saved_path: Optional[str] = None,
        message: str = "",
        metadata_preserved: bool = True,
        metadata_details: Optional[dict] = None,
    ):
        self.success = success
        self.original_size = original_size
        self.compressed_size = compressed_size
        self.saved_path = saved_path
        self.message = message
        self.metadata_preserved = metadata_preserved
        self.metadata_details = metadata_details

    @property
    def size_reduction(self) -> float:
        if self.original_size <= 0:
            return 0.0
        return ((self.original_size - self.compressed_size) / self.original_size) * 100

    @property
    def is_efficient(self) -> bool:
        if self.original_size <= 0:
            return False
        return self.compressed_size <= self.original_size * MIN_COMPRESSION_RATIO


# Расширения изображений, которые считаются частью «двойного расширения» (image.HEIC.jpg)
IMAGE_EXTENSIONS = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".webp"}


def clean_double_extensions(file_name: str) -> str:
    """
    Очищает двойные расширения в имени файла.
    Например: image.HEIC.jpg -> image, photo.heif.jpeg -> photo

    Внутреннее расширение срезается, только если это известное расширение
    изображения; прочие точки — часть имени (PXL_1.PORTRAIT.jpg -> PXL_1.PORTRAIT).
    Семантика совпадает с FileOperationsUtil.cleanDoubleExtensions (Android).

    Args:
        file_name: Исходное имя файла

    Returns:
        Имя файла без двойных расширений (только базовое имя)
    """
    last_dot_index = file_name.rfind('.')
    if last_dot_index <= 0:
        return file_name

    before_last_dot = file_name[:last_dot_index]
    second_last_dot = before_last_dot.rfind('.')
    inner_ext = before_last_dot[second_last_dot:].lower() if second_last_dot > 0 else ""

    if inner_ext in IMAGE_EXTENSIONS:
        clean_name = before_last_dot[:second_last_dot]
        logger.debug(f"Очистка двойного расширения: {file_name} -> {clean_name}")
        return clean_name
    return before_last_dot


class ImageCompressor:
    @staticmethod
    def is_supported_file(file_path: str) -> bool:
        ext = os.path.splitext(file_path)[1].lower()
        # Проверка поддержки HEIC
        if ext in {".heic", ".heif"}:
            if not HEIC_SUPPORT_AVAILABLE:
                return False
        return ext in SUPPORTED_EXTENSIONS

    @staticmethod
    def get_file_size(file_path: str) -> int:
        try:
            return os.path.getsize(file_path)
        except OSError:
            return 0

    @staticmethod
    def is_processable(file_path: str) -> bool:
        file_size = ImageCompressor.get_file_size(file_path)
        return file_size >= MIN_PROCESSABLE_FILE_SIZE

    @staticmethod
    def compress_to_bytes(
        image: Image.Image, quality: int, format: str = "JPEG"
    ) -> Tuple[Optional[bytes], int]:
        output = io.BytesIO()

        try:
            if format.upper() == "JPEG":
                image.save(output, format="JPEG", quality=quality, optimize=True)
            elif format.upper() == "PNG":
                image.save(output, format="PNG", optimize=True)
            elif format.upper() in ["HEIC", "HEIF"]:
                image.convert("RGB").save(
                    output, format="JPEG", quality=quality, optimize=True
                )
            else:
                image.save(output, format=format, quality=quality, optimize=True)

            compressed_bytes = output.getvalue()
            return compressed_bytes, len(compressed_bytes)
        except Exception:
            return None, 0

    @staticmethod
    def test_compression(file_path: str, quality: int) -> Optional[CompressionResult]:
        try:
            original_size = ImageCompressor.get_file_size(file_path)
            if original_size < MIN_PROCESSABLE_FILE_SIZE:
                return CompressionResult(
                    False, original_size, original_size, None, "File too small"
                )

            with Image.open(file_path) as img:
                format = img.format or "JPEG"
                if format.upper() in ["HEIC", "HEIF", "MPO"]:
                    format = "JPEG"

                compressed_bytes, compressed_size = ImageCompressor.compress_to_bytes(
                    img, quality, format
                )

                if compressed_bytes is None:
                    return None

                return CompressionResult(True, original_size, compressed_size)

        except Exception as e:
            logger.error(f"Error testing compression: {e}")
            return None

    @staticmethod
    def is_compression_efficient(original_size: int, compressed_size: int) -> bool:
        if original_size <= 0:
            return False

        size_reduction_percent = (
            (original_size - compressed_size) / original_size
        ) * 100
        bytes_saving = original_size - compressed_size

        return (
            size_reduction_percent >= MIN_COMPRESSION_SAVING_PERCENT
            and bytes_saving >= MIN_BYTES_SAVING
        )

    # ------------------------------------------------- метаданные копии

    @staticmethod
    def _heic_source_segments(file_path: str) -> list:
        """
        Не-EXIF метаданные HEIC как JPEG-сегменты: ICC-профиль (APP2,
        частями по 64 КБ) и XMP (APP1). Переносятся в JPEG-копию.
        """
        segments = []
        try:
            with Image.open(file_path) as img:
                icc = img.info.get("icc_profile")
                xmp = img.info.get("xmp")
        except Exception as e:
            logger.debug(f"Метаданные HEIC не прочитаны {file_path}: {e}")
            return segments
        if icc:
            chunks = [icc[i:i + (jm.MAX_APP_PAYLOAD - len(jm.ICC_HEADER))]
                      for i in range(0, len(icc), jm.MAX_APP_PAYLOAD - len(jm.ICC_HEADER))]
            for i, chunk in enumerate(chunks, 1):
                segments.append((0xE2, jm.ICC_HEADER + bytes([i, len(chunks)]) + chunk))
        if xmp:
            header = b"http://ns.adobe.com/xap/1.0/\x00"
            if len(header) + len(xmp) <= jm.MAX_APP_PAYLOAD:
                segments.append((0xE1, header + xmp))
        return segments

    @staticmethod
    def _source_metadata(file_path: str, source_is_heic: bool) -> Tuple[str, list]:
        """(контейнер 'JPEG'|'PNG', метаданные исходника для переноса в копию)."""
        if source_is_heic:
            return "JPEG", ImageCompressor._heic_source_segments(file_path)
        data = jm.read_bytes(file_path)
        if data.startswith(jm.PNG_SIGNATURE):
            return "PNG", jm.png_chunks(data) or []
        header = jm.jpeg_header(data)
        if header is None:
            raise jm.MetadataError("broken JPEG structure")
        # из заголовка исходника переносятся только метаданные: таблицы (DQT),
        # кадр (SOF) и таблицы Хаффмана принадлежат кодированным пикселям
        # исходника и перед таблицами результата дают недекодируемый файл
        return "JPEG", [s for s in header[0] if 0xE0 <= s[0] <= 0xEF or s[0] == 0xFE]

    @staticmethod
    def _splice(dst_data: bytes, container: str, source_meta: list, tiff: Optional[bytes]
                ) -> bytes:
        if container == "PNG":
            return jm.splice_png_metadata(dst_data, source_meta, tiff)
        return jm.splice_jpeg_metadata(dst_data, source_meta, tiff)

    @staticmethod
    def _output_tiff(source_tiff: Optional[bytes],
                     date_source: Tuple[Optional[int], bool],
                     marker: Optional[dict] = None) -> Optional[bytes]:
        """
        EXIF копии: исходный TIFF-блок плюс даты (гарантия дат в копии),
        если дат нет, плюс маркер сжатия. date_source — (epoch ms,
        ставить ли DateTimeOriginal) из ExifHandler.missing_date_source.
        """
        changes: Dict[str, Dict[int, tuple]] = {"0th": {}, "Exif": {}}
        if date_source[0] is not None and not jm.has_any_date(source_tiff):
            date_str = time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(date_source[0] / 1000))
            changes["0th"][jm.T_DATETIME] = jm.ascii_value(date_str)
            changes["Exif"][jm.T_DATETIME_DIGITIZED] = jm.ascii_value(date_str)
            if date_source[1]:
                changes["Exif"][jm.T_DATETIME_ORIGINAL] = jm.ascii_value(date_str)
        if marker is not None:
            changes["Exif"][jm.T_USERCOMMENT] = jm.undefined_value(
                marker["text"].encode("utf-8")
            )
        if not any(changes.values()):
            return source_tiff
        return jm.strip_exif_prefix(jm.build_exif(source_tiff, changes))

    @staticmethod
    def compress_image(
        file_path: str,
        quality: int,
        output_path: Optional[str] = None,
        preserve_exif: bool = True,
    ) -> CompressionResult:
        """Сжатие файла; предупреждениям даёт имя файла (журнал запуска)."""
        with jm.log_context(file_path):
            return ImageCompressor._compress_image(file_path, quality, output_path, preserve_exif)

    @staticmethod
    def _compress_image(
        file_path: str,
        quality: int,
        output_path: Optional[str] = None,
        preserve_exif: bool = True,
    ) -> CompressionResult:
        """
        Сжатие файла.

        output_path задан — создаётся копия. Не задан — перезапись оригинала,
        но всегда через временный файл: оригинал заменяется (os.replace) только
        после успешного кодирования и сверки метаданных.

        Метаданные копии: EXIF исходника (без перестройки — неизвестные теги,
        MakerNote, превью сохраняются), добавленные даты при их отсутствии и
        все прочие сегменты JPEG (ICC, XMP, IPTC, JFIF, комментарии) / чанки
        PNG (текст, gAMA, pHYs…). После записи результат перечитывается и
        сверяется с исходником по всем IFD; потеря любого тега — копия
        удаляется, исходник не тронут, результат FAILED.

        Неэффективное сжатие (кроме HEIC): копия не создаётся, в оригинал
        атомарно пишется маркер пропуска (меняется только APP1-Exif/eXIf).
        """
        target: Optional[str] = None
        try:
            if not ImageCompressor.is_supported_file(file_path):
                ext = os.path.splitext(file_path)[1].lower()
                if ext in {".heic", ".heif"} and not HEIC_SUPPORT_AVAILABLE:
                    return CompressionResult(
                        False, 0, 0, None,
                        "HEIC/HEIF support not available. Install pillow-heif."
                    )
                return CompressionResult(False, 0, 0, None, "Unsupported file format")

            if not ImageCompressor.is_processable(file_path):
                return CompressionResult(
                    False, 0, 0, None, "File too small for compression"
                )

            original_size = ImageCompressor.get_file_size(file_path)
            try:
                source_mtime = os.path.getmtime(file_path)
            except OSError:
                source_mtime = None
            # HEIC определяется по исходному расширению: при перезаписи file_path
            # может стать JPEG-контентом до проверки эффективности
            source_is_heic = ExifHandler.is_heic_file(file_path)
            # Источник дат для файла без дат: по исходному пути и его mtime
            # (имя файла → маркер → папка → mtime) — до любой записи
            date_ms, _, include_original = ExifHandler.missing_date_source(
                os.path.basename(file_path), file_path,
                int(source_mtime * 1000) if source_mtime is not None else None,
            )
            date_source = (date_ms, include_original)

            # EXIF и метаданные контейнера исходника читаются до любой записи.
            # Нечитаемая структура — отказ: файл не трогаем.
            try:
                source_tiff = ExifHandler.read_tiff(file_path)
                container, source_meta = ImageCompressor._source_metadata(
                    file_path, source_is_heic
                )
            except jm.MetadataError as e:
                return CompressionResult(
                    False, original_size, 0, None,
                    f"Metadata unreadable; file left untouched: {e}"
                )
            # EXIF с битой структурой (неизвестный тип TIFF, значение за
            # границей блока) не разобрать и не дописать: пиксели сжимаются,
            # блок EXIF переносится как есть — без маркера и дат, поэтому
            # сверка ниже — побайтовая
            broken_exif = False
            if preserve_exif and not source_is_heic and source_tiff is not None:
                try:
                    jm.raw_ifds(source_tiff)
                except jm.MetadataError as e:
                    broken_exif = True
                    logger.warning(f"EXIF исходника повреждён, перенесён без изменений: {e}")

            in_place = output_path is None
            target = file_path + jm.TMP_SUFFIX if in_place else output_path

            with Image.open(file_path) as img:
                format = img.format or "JPEG"
                if format.upper() in ["HEIC", "HEIF", "MPO"]:
                    # MPO (Snapseed, стерео) — многокадровый JPEG: сжимается
                    # первый кадр, как BitmapFactory в Android
                    format = "JPEG"
                img_copy = img.copy()
                if format.upper() == "JPEG":
                    img_copy.save(target, format="JPEG", quality=quality, optimize=True)
                else:
                    img_copy.save(target, format="PNG", optimize=True)

            # Маркер сжатия в копии (как writeExifToArtifact в Android): поле
            # size — точная длина файла, поэтому рендер дважды (поля
            # фиксированной ширины). Без маркера повторный запуск пережимал бы
            # уже сжатый файл заново
            marker_info = {
                "quality": quality,
                "timestamp": int(time.time() * 1000),
                "orig_size": original_size,
            }

            def render(marker_text: Optional[str]) -> bytes:
                tiff = None
                if broken_exif:
                    tiff = source_tiff
                elif preserve_exif:
                    marker = {"text": marker_text} if marker_text is not None else None
                    tiff = ImageCompressor._output_tiff(
                        source_tiff if preserve_exif else None, date_source, marker
                    )
                return ImageCompressor._splice(
                    jm.read_bytes(target), container, source_meta, tiff
                )

            stub = ExifHandler._build_marker(
                marker_info["quality"], marker_info["timestamp"], 0, marker_info["orig_size"]
            )
            size = len(render(stub))
            marker_text = ExifHandler._build_marker(
                marker_info["quality"], marker_info["timestamp"], size, marker_info["orig_size"]
            )
            new_data = render(marker_text)

            # Сверка: все теги исходника на месте (кроме разрешённых изменений)
            lost = []
            if preserve_exif and broken_exif:
                out_tiff = jm.find_exif_tiff(new_data)
                lost = [] if out_tiff == source_tiff else ["broken EXIF not carried verbatim"]
            elif preserve_exif:
                allowed = {("Exif", jm.T_USERCOMMENT)}
                try:
                    out_tiff = jm.find_exif_tiff(new_data)
                    # EXIF исходника у предела APP1: превью пожертвовано ради
                    # маркера — теги IFD1 в свёртке не считаются потерей
                    src_ifds = jm.raw_ifds(source_tiff) if source_tiff is not None else {}
                    if out_tiff is not None and "1st" in src_ifds and "1st" not in jm.raw_ifds(out_tiff):
                        allowed |= {("1st", tag) for tag in src_ifds["1st"]}
                    lost = ExifHandler.lost_tags(source_tiff, out_tiff, allowed)
                except jm.MetadataError as e:
                    lost = [f"unreadable output: {e}"]
            if lost:
                _remove_quietly(target)
                return CompressionResult(
                    False, original_size, 0, None,
                    "Metadata not preserved; output discarded: " + ", ".join(lost[:10]),
                    metadata_preserved=False,
                )

            compressed_size = len(new_data)
            with open(target, "wb") as f:
                f.write(new_data)

            # HEIC всегда конвертируется в JPEG: проверка 30%/10 КБ к нему
            # не применяется (соответствует CompressImageUseCase в Android).
            # Переименование _compressed.heic остаётся только backlog-маркером.
            if not source_is_heic and not ImageCompressor.is_compression_efficient(
                original_size, compressed_size
            ):
                _remove_quietly(target)
                # Маркер неэффективного сжатия; все прочие метаданные не трогаются
                ok = ExifHandler.add_compression_marker(
                    file_path, 99, original_size=original_size,
                    date_source_ms=date_source[0],
                    include_datetime_original=date_source[1],
                )
                if not ok:
                    return CompressionResult(
                        False, original_size, 0, None,
                        "Compression not efficient; skip marker not written, file untouched"
                    )
                return CompressionResult(
                    True,
                    original_size,
                    compressed_size,
                    None,
                    "Compression not efficient (marker added to original)",
                    metadata_preserved=ExifHandler.lost_tags(
                        source_tiff, ExifHandler.read_tiff(file_path), {("Exif", jm.T_USERCOMMENT)}
                    ) == [],
                )

            if in_place:
                # атомарная замена оригинала уже сверенным результатом
                os.replace(target, file_path)
                if source_mtime is not None:
                    os.utime(file_path, (source_mtime, source_mtime))
                saved_path = file_path
            else:
                saved_path = target

            metadata_details = None
            try:
                metadata_details = ExifHandler.validate_exif_preservation(file_path, saved_path)
            except jm.MetadataError:
                metadata_details = None
            return CompressionResult(
                True,
                original_size,
                compressed_size,
                saved_path,
                "Compressed (broken EXIF kept as is, no marker)" if broken_exif
                else "Compressed successfully",
                metadata_preserved=True,
                metadata_details=metadata_details,
            )
        except Exception as e:
            # недописанный результат (временный файл или копия) убирается; оригинал не тронут
            if target is not None and target != file_path:
                _remove_quietly(target)
            return CompressionResult(False, 0, 0, None, f"Error: {str(e)}")

    @staticmethod
    def compressed_version_exists(output_dir: str, clean_name: str, output_ext: str) -> bool:
        """
        Точное имя копии (основа + _compressed + опц. _N + расширение) уже есть
        в папке назначения — повторный запуск не создаёт _compressed_1 и т.д.
        (как hasCompressedVersionName в Android; префиксное совпадение запрещено).
        """
        try:
            names = os.listdir(output_dir)
        except OSError:
            return False
        pattern = re.compile(
            re.escape(clean_name) + r"_compressed(?:_\d+)?" + re.escape(output_ext) + r"$",
            re.IGNORECASE,
        )
        return any(pattern.match(name) for name in names)

    @staticmethod
    def compressed_version_exists_for(file_path: str, output_dir: Optional[str]) -> bool:
        """Копия этого файла уже лежит в папке назначения (режим копий)."""
        if output_dir is None:
            output_dir = os.path.join(os.path.dirname(file_path), APP_DIRECTORY)
        base_name = os.path.basename(file_path)
        _, last_ext = os.path.splitext(base_name)
        output_ext = ".jpg" if last_ext.lower() in {".heic", ".heif"} else last_ext
        return ImageCompressor.compressed_version_exists(
            output_dir, clean_double_extensions(base_name), output_ext
        )

    @staticmethod
    def compress_image_safe(
        file_path: str,
        quality: int,
        replace_mode: bool = False,
        output_dir: Optional[str] = None,
    ) -> CompressionResult:
        original_size = ImageCompressor.get_file_size(file_path)

        if replace_mode:
            # Перезапись через временный файл внутри compress_image: оригинал
            # не открывается на запись до успешной сверки, .bak не нужен
            return ImageCompressor.compress_image(
                file_path, quality, None, preserve_exif=True
            )

        if output_dir is None:
            base_dir = os.path.dirname(file_path)
            output_dir = os.path.join(base_dir, APP_DIRECTORY)

        os.makedirs(output_dir, exist_ok=True)

        base_name = os.path.basename(file_path)

        # Сначала очищаем двойные расширения
        clean_name = clean_double_extensions(base_name)

        # Определяем расширение для сохранения
        # HEIC/HEIF файлы всегда конвертируются в JPEG
        _, last_ext = os.path.splitext(base_name)
        if last_ext.lower() in {".heic", ".heif"}:
            output_ext = ".jpg"
        else:
            output_ext = last_ext

        # Копия этого файла уже есть — повторный запуск её не дублирует
        if ImageCompressor.compressed_version_exists(output_dir, clean_name, output_ext):
            return CompressionResult(
                True, original_size, original_size, None, "Compressed version already exists"
            )

        output_name = f"{clean_name}_compressed{output_ext}"
        output_path = os.path.join(output_dir, output_name)

        # Process-safe filename generation with retry logic
        max_attempts = 100
        counter = 1

        for attempt in range(max_attempts):
            if not os.path.exists(output_path):
                break

            # Используем то же расширение output_ext, что определено выше
            output_name = f"{clean_name}_compressed_{counter}{output_ext}"
            output_path = os.path.join(output_dir, output_name)
            counter += 1

        # Check if we exhausted all attempts
        if os.path.exists(output_path):
            return CompressionResult(
                False, original_size, 0, None,
                "Failed to generate unique filename after 100 attempts"
            )

        result = ImageCompressor.compress_image(
            file_path, quality, output_path, preserve_exif=True
        )

        if result.success and result.saved_path:
            ExifHandler.preserve_file_dates(file_path, output_path)

        return result


def _remove_quietly(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass
