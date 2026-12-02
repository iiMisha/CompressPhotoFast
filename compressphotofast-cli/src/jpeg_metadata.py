"""
Побайтовая работа с метаданными JPEG/PNG.

Почему не piexif.load -> piexif.dump: такая пересборка теряет данные —
`load` молча отбрасывает любой тег, которого нет в его таблице для данного
IFD (теги Samsung/Panasonic в IFD0, OtherImageStart, InteropVersion,
неизвестные теги), `dump` вырезает APP-сегменты из встроенного превью и
сдвигает MakerNote. `piexif.insert` поверх этого удаляет из JPEG все
сегменты, кроме EXIF (ICC, XMP, IPTC, JFIF, комментарии).

Принцип этого модуля: исходный TIFF-блок EXIF не перестраивается. Изменения
(маркер, даты) дописываются в конец блока копиями затронутых IFD — все
прежние смещения остаются действительными, MakerNote и превью не трогаются;
копии IFD содержат только таблицы записей и ссылаются на прежние значения
(не копируют MakerNote/превью-данные, иначе EXIF не влезает в APP1).
В JPEG заменяется только сегмент APP1-Exif, в PNG — только чанк eXIf.
Запись на место — только атомарная: временный файл -> сверка -> os.replace.
"""

import contextlib
import logging
import os
import struct
import zlib
from contextvars import ContextVar
from typing import Dict, Iterator, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# файл, над которым идёт текущая операция: добавляется к предупреждениям
# модуля, иначе в журнале запуска предупреждение без пути
_log_path: ContextVar[Optional[str]] = ContextVar("log_path", default=None)


@contextlib.contextmanager
def log_context(path: Optional[str]) -> Iterator[None]:
    """Контекст: предупреждения jpeg_metadata дополняются именем файла."""
    token = _log_path.set(path)
    try:
        yield
    finally:
        _log_path.reset(token)


def _where() -> str:
    path = _log_path.get()
    return f" ({path})" if path else ""

EXIF_PREFIX = b"Exif\x00\x00"
ICC_HEADER = b"ICC_PROFILE\x00"
# Максимальная полезная нагрузка APPn-сегмента: 65535 минус 2 байта длины
MAX_APP_PAYLOAD = 65533
# Суффикс временного файла: не расширение изображения, скан его не подхватит
TMP_SUFFIX = ".cpf-tmp"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Маркеры кадра (SOF0…SOF15 кроме DHT/JPG/DAC): в заголовке JPEG ровно один
JPEG_SOF_MARKERS = frozenset(
    m for m in range(0xC0, 0xD0) if m not in (0xC4, 0xC8, 0xCC))

BYTE, ASCII, SHORT, LONG, RATIONAL, UNDEFINED, SLONG, SRATIONAL = 1, 2, 3, 4, 5, 7, 9, 10
TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}

# Номера тегов (совпадают с piexif.ImageIFD / ExifIFD / GPSIFD)
T_DATETIME = 0x0132
T_EXIF_IFD_POINTER = 0x8769
T_GPS_IFD_POINTER = 0x8825
T_INTEROP_IFD_POINTER = 0xA005
T_DATETIME_ORIGINAL = 0x9003
T_DATETIME_DIGITIZED = 0x9004
T_USERCOMMENT = 0x9286
T_GPS_DATESTAMP = 0x001D
# IFD1 (встроенное превью): смещение и длина JPEG-данных превью
T_THUMBNAIL_OFFSET = 0x0201
T_THUMBNAIL_LENGTH = 0x0202

DATE_TAGS: Dict[str, Tuple[int, ...]] = {
    "0th": (T_DATETIME,),
    "Exif": (T_DATETIME_ORIGINAL, T_DATETIME_DIGITIZED),
    "GPS": (T_GPS_DATESTAMP,),
}

# Указатели на подчинённые IFD — структура, а не метаданные: их значения
# меняются при любой дописке тегов, потерей они не считаются
POINTER_TAGS = {("0th", T_EXIF_IFD_POINTER), ("0th", T_GPS_IFD_POINTER),
                ("Exif", T_INTEROP_IFD_POINTER)}


class MetadataError(ValueError):
    """EXIF/контейнер не разобран: файл нельзя безопасно изменять."""


# --------------------------------------------------------------- значения


def ascii_value(text: str) -> Tuple[int, int, bytes]:
    """(type, count, bytes) для ASCII-тега с завершающим NUL."""
    raw = text.encode("ascii") + b"\x00"
    return ASCII, len(raw), raw


def undefined_value(raw: bytes) -> Tuple[int, int, bytes]:
    return UNDEFINED, len(raw), raw


T_ORIENTATION = 0x0112


def set_short_tag(tiff: Optional[bytes], ifd: str, tag: int, value: int) -> bytes:
    """TIFF с SHORT-тегом (порядок байтов — как в исходном блоке)."""
    little = tiff is None or tiff[0:2] == b"II"
    changes = {ifd: {tag: (SHORT, 1, value.to_bytes(2, "little" if little else "big"))}}
    return strip_exif_prefix(build_exif(tiff, changes))


# ------------------------------------------------------------ чтение TIFF


def _endian(tiff: bytes) -> str:
    if len(tiff) < 8 or tiff[0:2] not in (b"II", b"MM"):
        raise MetadataError("not a TIFF block")
    return "<" if tiff[0:2] == b"II" else ">"


def strip_exif_prefix(data: Optional[bytes]) -> Optional[bytes]:
    if data is None:
        return None
    return data[len(EXIF_PREFIX):] if data.startswith(EXIF_PREFIX) else data


def parse_ifd(tiff: bytes, offset: int) -> Tuple[List[Tuple[int, bytes]], bytes]:
    """
    IFD по смещению: [(tag, 12 сырых байт записи)] и до 4 байтов указателя на
    следующий IFD (пусто, если их нет в блоке — у подчинённых IFD его нет).
    """
    endian = _endian(tiff)
    if offset < 8 or offset + 2 > len(tiff):
        raise MetadataError("IFD offset out of bounds")
    count = struct.unpack(endian + "H", tiff[offset:offset + 2])[0]
    end = offset + 2 + count * 12
    if end > len(tiff):
        raise MetadataError("IFD entries out of bounds")
    entries = []
    for i in range(count):
        raw = tiff[offset + 2 + i * 12: offset + 14 + i * 12]
        entries.append((struct.unpack(endian + "H", raw[0:2])[0], raw))
    next_ptr = tiff[end:end + 4]
    return entries, next_ptr


def _entry_type_count(tiff: bytes, raw: bytes) -> Tuple[int, int]:
    endian = _endian(tiff)
    typ, count = struct.unpack(endian + "HL", raw[2:8])
    if typ not in TYPE_SIZE:
        raise MetadataError("unknown TIFF type")
    return typ, count


def entry_value(tiff: bytes, raw: bytes) -> bytes:
    """Значение записи: само поле (<= 4 байт) либо байты по смещению."""
    typ, count = _entry_type_count(tiff, raw)
    size = TYPE_SIZE[typ] * count
    if size <= 4:
        return raw[8:8 + size]
    offset = struct.unpack(_endian(tiff) + "L", raw[8:12])[0]
    if offset + size > len(tiff):
        raise MetadataError("value out of bounds")
    return tiff[offset:offset + size]


def _pointer(tiff: bytes, entries: List[Tuple[int, bytes]], tag: int) -> int:
    for t, raw in entries:
        if t == tag:
            return struct.unpack(_endian(tiff) + "L", raw[8:12])[0]
    return 0


def raw_ifds(tiff: Optional[bytes]) -> Dict[str, Dict[int, bytes]]:
    """
    Все теги всех IFD как {ifd: {tag: value_bytes}} — включая неизвестные
    piexif и находящиеся «не в своём» IFD. Пусто, если EXIF нет.
    """
    result: Dict[str, Dict[int, bytes]] = {}
    _walk_ifds(tiff, result, lambda ifd, tag, value: ifd.__setitem__(tag, value))
    return result


def _ifd_values(tiff: Optional[bytes]) -> Dict[str, Dict[int, List[bytes]]]:
    """Все значения тегов всех IFD списками (дубли тега — по порядку)."""
    result: Dict[str, Dict[int, List[bytes]]] = {}
    _walk_ifds(tiff, result, lambda ifd, tag, value: ifd.setdefault(tag, []).append(value))
    return result


def _walk_ifds(tiff: Optional[bytes], result: dict, visit) -> None:
    if tiff is None:
        return
    endian = _endian(tiff)
    ifd0 = struct.unpack(endian + "L", tiff[4:8])[0]
    visited: Set[int] = set()

    def collect(name: str, offset: int) -> List[Tuple[int, bytes]]:
        if offset in visited:
            raise MetadataError("IFD loop")
        visited.add(offset)
        entries, _ = parse_ifd(tiff, offset)
        ifd = result.setdefault(name, {})
        for tag, raw in entries:
            visit(ifd, tag, entry_value(tiff, raw))
        return entries

    if ifd0:
        zeroth = collect("0th", ifd0)
        _, next_ptr = parse_ifd(tiff, ifd0)
        exif_offset = _pointer(tiff, zeroth, T_EXIF_IFD_POINTER)
        gps_offset = _pointer(tiff, zeroth, T_GPS_IFD_POINTER)
        if exif_offset:
            exif = collect("Exif", exif_offset)
            interop_offset = _pointer(tiff, exif, T_INTEROP_IFD_POINTER)
            if interop_offset:
                collect("Interop", interop_offset)
        if gps_offset:
            collect("GPS", gps_offset)
        if len(next_ptr) == 4 and any(next_ptr):
            collect("1st", struct.unpack(endian + "L", next_ptr)[0])


def has_any_date(tiff: Optional[bytes]) -> bool:
    """Есть ли в EXIF любая дата (зеркально checkDateAvailability в Android)."""
    ifds = raw_ifds(tiff)
    return any(tag in ifds.get(ifd, {}) for ifd, tags in DATE_TAGS.items() for tag in tags)


def tiff_ascii(tiff: bytes, ifd: str, tag: int) -> Optional[str]:
    value = raw_ifds(tiff).get(ifd, {}).get(tag)
    if value is None:
        return None
    return value.rstrip(b"\x00 ").decode("ascii", errors="replace")


def lost_tags(src_tiff: Optional[bytes], dst_tiff: Optional[bytes],
              allowed: Set[Tuple[str, int]] = frozenset()) -> List[str]:
    """
    Теги исходника, отсутствующие в результате или изменившие значение.
    `allowed` — пары (ifd, tag), которые разрешено менять или добавлять.
    Проверяются все IFD и все теги, включая неизвестные piexif.
    """
    if src_tiff is None:
        return []
    src, dst = _ifd_values(src_tiff), _ifd_values(dst_tiff)
    lost = []
    for ifd, tags in src.items():
        for tag, value in tags.items():
            # список значений: дубль тега должен остаться в том же числе
            if ((ifd, tag) not in allowed and (ifd, tag) not in POINTER_TAGS
                    and dst.get(ifd, {}).get(tag) != value):
                lost.append(f"{ifd}:0x{tag:04X}")
    return lost


# ---------------------------------------------------------- сборка EXIF


def build_exif(tiff: Optional[bytes],
               changes: Dict[str, Dict[int, Tuple[int, int, bytes]]]) -> bytes:
    """
    'Exif\\0\\0' + TIFF с изменениями (format: {ifd: {tag: (type, count, bytes)}}).
    Исходный блок копируется байт в байт; копии затронутых IFD дописываются
    в конец (сначала Exif IFD, затем IFD0 с указателем на него), заголовок
    TIFF указывает на новую IFD0. Значения неизменённых тегов длиннее 4 байт
    не копируются — записи копии ссылаются на них в исходном блоке. Поддерживаются IFD0 и Exif IFD.
    """
    if tiff is not None:
        endian = _endian(tiff)
        base = bytearray(tiff)
    else:
        endian = "<"
        base = bytearray(b"II" + struct.pack("<HI", 42, 0))
    ifd0_offset = struct.unpack(endian + "L", bytes(base[4:8]))[0]
    if ifd0_offset:
        zeroth, next_ptr = parse_ifd(bytes(base), ifd0_offset)
        exif_offset = _pointer(bytes(base), zeroth, T_EXIF_IFD_POINTER)
        exif_entries = parse_ifd(bytes(base), exif_offset)[0] if exif_offset else []
    else:
        zeroth, next_ptr, exif_entries = [], b"\x00\x00\x00\x00", []

    base_bytes = bytes(base)

    def merged(entries: List[Tuple[int, bytes]], diff: Dict[int, Tuple[int, int, bytes]]):
        # неизменённые записи переносятся как есть: тот же тип и count; значения
        # длиннее 4 байт (MakerNote, превью-данные) остаются лежать в исходном
        # блоке — копия IFD ссылается на них прежним смещением, а не копирует их
        # (иначе EXIF с MakerNote в десятки КБ не влезает в APP1)
        # записи списком: дубль тега в исходном IFD (встречается у Huawei)
        # переносится вместе с остальными
        kept = []
        for tag, raw in entries:
            if tag in diff:
                continue
            typ, count = _entry_type_count(base_bytes, raw)
            value = entry_value(base_bytes, raw)
            if len(value) > 4:
                kept.append((tag, (typ, count, b"", raw[8:12])))
            else:
                kept.append((tag, (typ, count, value, None)))
        kept.extend((tag, (*entry, None)) for tag, entry in diff.items())
        return kept

    def block(offset: int,
              entries: List[Tuple[int, Tuple[int, int, bytes, Optional[bytes]]]],
              with_next: bytes) -> bytes:
        entries = sorted(entries, key=lambda item: item[0])
        table_len = 2 + 12 * len(entries) + len(with_next)
        values = bytearray()
        packed = []
        for tag, (typ, count, value, field) in entries:
            if field is None:
                if TYPE_SIZE.get(typ, 0) * count != len(value):
                    raise MetadataError("value length does not match type/count")
                if len(value) <= 4:
                    field = value.ljust(4, b"\x00")
                else:
                    field = struct.pack(endian + "L", offset + table_len + len(values))
                    values += value
            packed.append(struct.pack(endian + "HHI", tag, typ, count) + field)
        return (struct.pack(endian + "H", len(entries)) + b"".join(packed)
                + with_next + bytes(values))

    out = bytearray(base)
    new_exif_offset = None
    if changes.get("Exif"):
        new_exif_offset = len(out)
        out += block(new_exif_offset, merged(exif_entries, changes["Exif"]), b"")
    zeroth_changes: Dict[int, Tuple[int, int, bytes]] = dict(changes.get("0th") or {})
    if new_exif_offset is not None:
        zeroth_changes[T_EXIF_IFD_POINTER] = (
            LONG, 1, struct.pack(endian + "L", new_exif_offset)
        )
    if zeroth_changes:
        new_ifd0_offset = len(out)
        out += block(new_ifd0_offset, merged(zeroth, zeroth_changes), next_ptr)
        out[4:8] = struct.pack(endian + "L", new_ifd0_offset)
    result = EXIF_PREFIX + bytes(out)
    if len(result) > MAX_APP_PAYLOAD:
        # EXIF у самого предела APP1: пожертвовать встроенным превью (IFD1),
        # иначе маркер/даты в файл не записать
        stripped = _without_thumbnail(base_bytes)
        if stripped is None:
            raise MetadataError("EXIF block too large for APP1 segment")
        logger.warning("EXIF не влезает в APP1: встроенное превью удалено" + _where())
        return build_exif(bytes(stripped), changes)
    return result


def _without_thumbnail(tiff: bytes) -> Optional[bytes]:
    """
    TIFF без встроенного превью: данные превью отрезаются от начала до конца
    блока, указатель IFD0 на IFD1 обнуляется — остальные смещения не меняются
    (MakerNote с абсолютными смещениями остаётся целым). None — превью нет
    или оно не в конце блока.
    """
    endian = _endian(tiff)
    ifd0_offset = struct.unpack(endian + "L", tiff[4:8])[0]
    if not ifd0_offset:
        return None
    zeroth, next_ptr = parse_ifd(tiff, ifd0_offset)
    if len(next_ptr) < 4 or not any(next_ptr):
        return None
    try:
        thumb_offset = _pointer(tiff, parse_ifd(tiff, struct.unpack(endian + "L", next_ptr)[0])[0],
                               T_THUMBNAIL_OFFSET)
        thumb_length = _pointer(tiff, parse_ifd(tiff, struct.unpack(endian + "L", next_ptr)[0])[0],
                                T_THUMBNAIL_LENGTH)
    except MetadataError:
        return None
    # за превью разрешён только короткий хвост-выравнивание
    if not thumb_offset or not thumb_length or thumb_offset > len(tiff) \
            or len(tiff) - (thumb_offset + thumb_length) > 32:
        return None
    out = bytearray(tiff[:thumb_offset])
    next_pos = ifd0_offset + 2 + 12 * len(zeroth)
    out[next_pos:next_pos + 4] = b"\x00\x00\x00\x00"
    return bytes(out)


# ------------------------------------------------------------------- JPEG


def jpeg_header(data: bytes) -> Optional[Tuple[List[Tuple[int, bytes]], int]]:
    """([(marker, payload)] до SOS, смещение SOS); None — не JPEG или битый."""
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return None
    segments: List[Tuple[int, bytes]] = []
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker == 0xD8 or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker in (0xD9, 0xDA):
            break
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if length < 2 or i + 2 + length > n:
            return None
        segments.append((marker, data[i + 4:i + 2 + length]))
        i += 2 + length
    return segments, i


def jpeg_segments(data: bytes) -> Optional[List[Tuple[int, bytes]]]:
    header = jpeg_header(data)
    return header[0] if header else None


def is_exif_segment(marker: int, payload: bytes) -> bool:
    return marker == 0xE1 and payload.startswith(EXIF_PREFIX)


def find_exif_tiff(data: bytes) -> Optional[bytes]:
    """TIFF-блок из JPEG (APP1-Exif) или PNG (eXIf); None — EXIF нет."""
    if data[0:2] == b"\xff\xd8":
        header = jpeg_header(data)
        if header is None:
            raise MetadataError("broken JPEG structure")
        for marker, payload in header[0]:
            if is_exif_segment(marker, payload):
                return strip_exif_prefix(payload)
        return None
    if data.startswith(PNG_SIGNATURE):
        for ctype, payload in png_chunks(data) or []:
            if ctype == b"eXIf":
                return strip_exif_prefix(payload)
        return None
    raise MetadataError("unsupported container")


def _read_exact(f, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = f.read(n - len(data))
        if not chunk:
            break
        data += chunk
    return data


def find_exif_tiff_in_file(path: str) -> Optional[bytes]:
    """
    То же, что find_exif_tiff(read_bytes(path)), но без загрузки файла:
    сегменты JPEG / чанки PNG пропускаются seek'ом, читается только APP1-Exif
    / eXIf. Проверка маркера не читает мегабайты ради 60 байтов UserComment.
    """
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(0)
        head = _read_exact(f, 2)
        if head == b"\xff\xd8":
            i = 2
            while i + 4 <= size:
                f.seek(i)
                hdr = _read_exact(f, 4)
                if len(hdr) < 4 or hdr[0] != 0xFF:
                    raise MetadataError("broken JPEG structure")
                marker = hdr[1]
                if marker == 0xFF:
                    i += 1
                    continue
                if marker == 0xD8 or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                if marker in (0xD9, 0xDA):
                    break
                length = int.from_bytes(hdr[2:4], "big")
                if length < 2 or i + 2 + length > size:
                    raise MetadataError("broken JPEG structure")
                payload_len = length - 2
                peek = _read_exact(f, min(len(EXIF_PREFIX), payload_len))
                if marker == 0xE1 and peek == EXIF_PREFIX:
                    return strip_exif_prefix(peek + _read_exact(f, payload_len - len(peek)))
                i += 2 + length
            return None
        f.seek(0)
        if _read_exact(f, len(PNG_SIGNATURE)) == PNG_SIGNATURE:
            i = 8
            while i + 12 <= size:
                f.seek(i)
                hdr = _read_exact(f, 8)
                if len(hdr) < 8:
                    break
                length = int.from_bytes(hdr[0:4], "big")
                ctype = hdr[4:8]
                if i + 12 + length > size:
                    break
                if ctype == b"eXIf":
                    return strip_exif_prefix(_read_exact(f, length))
                i += 12 + length
                if ctype == b"IEND":
                    break
            return None
    raise MetadataError("unsupported container")


def _segment(marker: int, payload: bytes) -> bytes:
    if len(payload) > MAX_APP_PAYLOAD:
        raise MetadataError("APP segment too large")
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def replace_jpeg_exif(data: bytes, tiff: bytes) -> bytes:
    """Замена только APP1-Exif (или вставка после APP0); остальное байт в байт."""
    header = jpeg_header(data)
    if header is None:
        raise MetadataError("broken JPEG structure")
    segments, rest = header
    new_segment = _segment(0xE1, EXIF_PREFIX + tiff)
    out = bytearray(b"\xff\xd8")
    inserted = False
    for marker, payload in segments:
        if is_exif_segment(marker, payload):
            if not inserted:
                out += new_segment
                inserted = True
            continue
        out += _segment(marker, payload)
        if marker == 0xE0 and not inserted:
            out += new_segment
            inserted = True
    if not inserted:
        out = bytearray(b"\xff\xd8") + new_segment + out[2:]
    out += data[rest:]
    return bytes(out)


def splice_jpeg_metadata(dst_data: bytes, src_segments: List[Tuple[int, bytes]],
                         tiff: Optional[bytes]) -> bytes:
    """
    Заголовок JPEG-копии: APP0 исходника (плотность JFIF; иначе — результата),
    новый APP1-Exif, все APPn/COM исходника (APP14 — только если результат
    свой не записал), затем закодированные данные результата.
    """
    header = jpeg_header(dst_data)
    if header is None:
        raise MetadataError("broken JPEG structure")
    dst_segments, rest = header
    out = bytearray(b"\xff\xd8")
    src_app0 = [p for m, p in src_segments if m == 0xE0]
    dst_app0 = [p for m, p in dst_segments if m == 0xE0]
    if src_app0 or dst_app0:
        out += _segment(0xE0, (src_app0 or dst_app0)[0])
    if tiff is not None:
        out += _segment(0xE1, EXIF_PREFIX + tiff)
    dst_has_app14 = any(m == 0xEE for m, _ in dst_segments)
    src_has_app14 = any(m == 0xEE for m, _ in src_segments)
    first_app0_skipped = False
    for marker, payload in src_segments:
        if is_exif_segment(marker, payload):
            continue
        # индекс MPF ссылается смещениями на доп. изображения (gain map, burst),
        # которые в копию не переносятся — битые ссылки хуже отсутствия
        if marker == 0xE2 and payload.startswith(b"MPF\x00"):
            continue
        if marker == 0xE0 and not first_app0_skipped:
            first_app0_skipped = True
            continue
        if marker == 0xEE and dst_has_app14:
            continue
        out += _segment(marker, payload)
    for marker, payload in dst_segments:
        # APPn/COM результата заменены сегментами исходника; APP14 кодировщика
        # (цветовое преобразование его же пикселей) остаётся, если исходника нет
        if marker == 0xEE and not src_has_app14:
            out += _segment(marker, payload)
            continue
        if 0xE0 <= marker <= 0xEF or marker == 0xFE:
            continue
        out += _segment(marker, payload)
    out += dst_data[rest:]
    result = bytes(out)
    # ровно один кадр: таблицы/кадр исходника перед таблицами результата
    # дают файл, который ни один декодер не открывает
    if sum(1 for marker, _ in jpeg_header(result)[0] if marker in JPEG_SOF_MARKERS) != 1:
        raise MetadataError("output JPEG would have more than one frame")
    return result


# -------------------------------------------------------------------- PNG


PNG_CARRY_TYPES = {b"tEXt", b"zTXt", b"iTXt", b"tIME"}


def png_chunks(data: bytes) -> Optional[List[Tuple[bytes, bytes]]]:
    """[(type, payload)] всех чанков; None — не PNG."""
    if not data.startswith(PNG_SIGNATURE):
        return None
    out: List[Tuple[bytes, bytes]] = []
    i, n = 8, len(data)
    while i + 12 <= n:
        length = int.from_bytes(data[i:i + 4], "big")
        ctype = data[i + 4:i + 8]
        if i + 12 + length > n:
            break
        out.append((ctype, data[i + 8:i + 8 + length]))
        i += 12 + length
        if ctype == b"IEND":
            break
    return out


def _chunk(ctype: bytes, payload: bytes) -> bytes:
    body = ctype + payload
    return len(payload).to_bytes(4, "big") + body + struct.pack(">I", zlib.crc32(body))


def replace_png_exif(data: bytes, tiff: bytes) -> bytes:
    """Замена только чанка eXIf (или вставка после IHDR); остальное байт в байт."""
    chunks = png_chunks(data)
    if not chunks or chunks[0][0] != b"IHDR":
        raise MetadataError("broken PNG structure")
    out = PNG_SIGNATURE + _chunk(*chunks[0]) + _chunk(b"eXIf", tiff)
    for ctype, payload in chunks[1:]:
        if ctype != b"eXIf":
            out += _chunk(ctype, payload)
    return out


def splice_png_metadata(dst_data: bytes, src_chunks: List[Tuple[bytes, bytes]],
                        tiff: Optional[bytes]) -> bytes:
    """
    PNG-копия: IHDR результата, новый eXIf, метаданные исходника, которые
    кодировщик не записал (текстовые чанки, gAMA/cHRM/sRGB/pHYs/tIME…),
    затем остальные чанки результата.
    """
    chunks = png_chunks(dst_data)
    if not chunks or chunks[0][0] != b"IHDR":
        raise MetadataError("broken PNG structure")
    dst_types = {ctype for ctype, _ in chunks}
    out = PNG_SIGNATURE + _chunk(*chunks[0])
    if tiff is not None:
        out += _chunk(b"eXIf", tiff)
    for ctype, payload in src_chunks:
        if ctype in (b"IHDR", b"IEND", b"IDAT", b"PLTE", b"eXIf"):
            continue
        if ctype in PNG_CARRY_TYPES or ctype not in dst_types:
            out += _chunk(ctype, payload)
    for ctype, payload in chunks[1:]:
        if ctype not in PNG_CARRY_TYPES and ctype != b"eXIf":
            out += _chunk(ctype, payload)
    return out


# ------------------------------------------------------------ запись файла


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def write_in_place(path: str, data: bytes) -> bool:
    """
    Атомарная перезапись файла: временный файл в той же папке, fsync, сверка
    прочитанного, os.replace, восстановление mtime. При любом сбое оригинал
    не тронут.
    """
    tmp = path + TMP_SUFFIX
    try:
        st = os.stat(path)
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if read_bytes(tmp) != data:
            raise OSError("temporary file verification failed")
        os.replace(tmp, path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
