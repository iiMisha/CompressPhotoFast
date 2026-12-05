"""
Целостность метаданных CLI: копия и записи на месте не теряют ни одного тега
(включая неизвестные piexif и «не в своём» IFD), ни одного сегмента JPEG /
чанка PNG; повреждённый EXIF и сбой записи оставляют файл побайтово прежним.
"""

import logging
import os
import struct
import time

import piexif
import pytest
from PIL import Image, PngImagePlugin

from src import jpeg_metadata as jm
from src.compression import ImageCompressor, HEIC_SUPPORT_AVAILABLE, clean_double_extensions
from src.constants import COMPRESSION_QUALITY_MEDIUM as Q
from src.exif_handler import ExifHandler

# Теги, которые piexif не знает для своего IFD (Samsung хранит их в IFD0)
ODD_ZEROth = {0x9207: (jm.SHORT, 1, (2).to_bytes(2, "big"))}      # MeteringMode в IFD0
ODD_EXIF = {
    0x0201: (jm.LONG, 1, (1234).to_bytes(4, "big")),               # OtherImageStart (нет в piexif)
    0x9999: (jm.UNDEFINED, 5, b"\x01\x02\x03\x04\x05"),            # неизвестный тег
}
ICC = (b"ICC_PROFILE\x00\x01\x01" + b"fake-icc-profile-" * 40)
XMP = (b"http://ns.adobe.com/xap/1.0/\x00" + b"<x:xmpmeta>test</x:xmpmeta>")
IPTC = b"Photoshop 3.0\x00\x8BIM\x04\x04\x00\x00\x00\x00\x00\x0Ckillroy"
COMMENT = b"photo comment"

EXTRA_SEGMENTS = [
    (0xE2, ICC),
    (0xE1, XMP),
    (0xED, IPTC),
    (0xFE, COMMENT),
]


def _noise(size=(420, 320), seed=3):
    import random
    rnd = random.Random(seed)
    img = Image.new("RGB", size)
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(size[0] * size[1])])
    return img


def _thumb():
    import io
    buf = io.BytesIO()
    _noise((40, 30), seed=9).save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def _rich_exif():
    zeroth = {
        piexif.ImageIFD.Make: b"TestMake",
        piexif.ImageIFD.Model: b"TestModel",
        piexif.ImageIFD.Orientation: 6,
        piexif.ImageIFD.XResolution: (300, 1),
        piexif.ImageIFD.YCbCrPositioning: 2,
    }
    exif = {
        piexif.ExifIFD.DateTimeOriginal: b"2015:04:05 06:07:08",
        piexif.ExifIFD.FNumber: (22, 10),
        piexif.ExifIFD.ExposureTime: (1, 250),
        piexif.ExifIFD.UserComment: b"\x00" * 8 + b"user text",
    }
    gps = {
        piexif.GPSIFD.GPSLatitudeRef: b"N",
        piexif.GPSIFD.GPSLatitude: ((55, 1), (44, 1), (3300, 100)),
        piexif.GPSIFD.GPSDateStamp: b"2015:04:05",
    }
    return {
        "0th": zeroth, "Exif": exif, "GPS": gps,
        "1st": {piexif.ImageIFD.Compression: 6, piexif.ImageIFD.XResolution: (72, 1),
                piexif.ImageIFD.YResolution: (72, 1), piexif.ImageIFD.ResolutionUnit: 2},
        "thumbnail": _thumb(),
    }


def _with_interop(tiff):
    """Interoperability IFD (InteropIndex + InteropVersion): piexif не умеет его писать."""
    changes = {"Exif": {**ODD_EXIF, 0xA005: (jm.LONG, 1, (0).to_bytes(4, "big"))}}
    tiff = jm.strip_exif_prefix(jm.build_exif(tiff, changes))
    endian = "<" if tiff[0:2] == b"II" else ">"
    interop = struct.pack(endian + "H", 2) + struct.pack(
        endian + "HHI4s", 1, jm.ASCII, 4, b"R98\x00"
    ) + struct.pack(endian + "HHI4s", 2, jm.UNDEFINED, 4, b"0100")
    ifd0 = struct.unpack(endian + "L", tiff[4:8])[0]
    exif_off = jm._pointer(tiff, jm.parse_ifd(tiff, ifd0)[0], jm.T_EXIF_IFD_POINTER)
    entries, _ = jm.parse_ifd(tiff, exif_off)
    index = [tag for tag, _ in entries].index(0xA005)
    pos = exif_off + 2 + index * 12 + 8
    return tiff[:pos] + struct.pack(endian + "L", len(tiff)) + tiff[pos + 4:] + interop


def _rich_jpeg(path):
    """JPEG со всеми видами метаданных: EXIF всех IFD, превью, ICC, XMP, IPTC, COM."""
    exif = piexif.dump(_rich_exif())
    tiff = jm.strip_exif_prefix(exif)
    tiff = jm.strip_exif_prefix(jm.build_exif(tiff, {"0th": ODD_ZEROth}))
    tiff = _with_interop(tiff)
    plain = path + ".plain"
    _noise().save(plain, format="JPEG", quality=92)
    data = jm.splice_jpeg_metadata(
        jm.read_bytes(plain), EXTRA_SEGMENTS, tiff
    )
    os.remove(plain)
    with open(path, "wb") as f:
        f.write(data)
    return data


def _metadata_segments(data):
    """Только метаданные контейнера: APPn и COM, без APP1-Exif."""
    return [s for s in jm.jpeg_segments(data)
            if (0xE0 <= s[0] <= 0xEF or s[0] == 0xFE) and not jm.is_exif_segment(*s)]


def _set_old_mtime(path, epoch=1_500_000_000):
    os.utime(path, (epoch, epoch))
    return epoch


def _non_exif_chunks(data):
    return [c for c in jm.png_chunks(data) if c[0] != b"eXIf"]


def _rich_png(path, with_exif=True):
    meta = PngImagePlugin.PngInfo()
    meta.add_text("Title", "заголовок")
    meta.add_itxt("Description", "описание")
    kwargs = {"pnginfo": meta, "icc_profile": b"fake-png-icc" * 30, "dpi": (96, 96)}
    if with_exif:
        kwargs["exif"] = jm.build_exif(
            None, {"0th": {piexif.ImageIFD.Make: jm.ascii_value("PngMake")},
                   "Exif": {piexif.ExifIFD.DateTimeOriginal: jm.ascii_value("2016:07:08 09:10:11")}}
        )[len(jm.EXIF_PREFIX):]
    _noise().save(path, format="PNG", **kwargs)
    return jm.read_bytes(path)


# ------------------------------------------------------------------ копии JPEG


def test_jpeg_copy_keeps_every_tag_and_segment(tmp_path, monkeypatch):
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))
    src, out = str(tmp_path / "IMG_0001.jpg"), str(tmp_path / "out.jpg")
    before = _rich_jpeg(src)

    result = ImageCompressor.compress_image(src, Q, out)

    assert result.success, result.message
    assert result.metadata_preserved is True
    after = jm.read_bytes(out)
    assert ExifHandler.lost_tags(jm.find_exif_tiff(before), jm.find_exif_tiff(after), {("Exif", jm.T_USERCOMMENT)}) == []
    # неизвестные piexif теги и теги «не в своём» IFD пережили сжатие
    ifds = jm.raw_ifds(jm.find_exif_tiff(after))
    assert ifds["0th"][0x9207] == (2).to_bytes(2, "big")
    assert ifds["Exif"][0x0201] == (1234).to_bytes(4, "big")
    assert ifds["Exif"][0x9999] == b"\x01\x02\x03\x04\x05"
    assert ifds["Interop"][2] == b"0100"
    # ICC, XMP, IPTC, комментарий — побайтово те же сегменты
    assert _metadata_segments(after) == _metadata_segments(before)
    # превью не переписано (piexif вырезал бы из него APP0)
    assert ifds["1st"] == jm.raw_ifds(jm.find_exif_tiff(before))["1st"]


def test_copy_dates_added_when_missing_keep_orientation(tmp_path, monkeypatch):
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))
    src, out = str(tmp_path / "plain.jpg"), str(tmp_path / "out.jpg")
    exif = {"0th": {piexif.ImageIFD.Orientation: 3}, "Exif": {}}
    _noise().save(src, format="JPEG", quality=92, exif=piexif.dump(exif))
    mtime = _set_old_mtime(src)

    result = ImageCompressor.compress_image(src, Q, out)

    assert result.success, result.message
    tiff = jm.find_exif_tiff(jm.read_bytes(out))
    expected = time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(mtime))
    assert jm.tiff_ascii(tiff, "0th", jm.T_DATETIME) == expected
    assert jm.tiff_ascii(tiff, "Exif", jm.T_DATETIME_DIGITIZED) == expected
    assert jm.raw_ifds(tiff)["0th"][piexif.ImageIFD.Orientation] == (3).to_bytes(2, "big")


def test_copy_without_exif_gets_only_dates(tmp_path, monkeypatch):
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))
    src, out = str(tmp_path / "noexif.jpg"), str(tmp_path / "out.jpg")
    _noise().save(src, format="JPEG", quality=92)
    _set_old_mtime(src, 1_600_000_000)

    result = ImageCompressor.compress_image(src, Q, out)

    assert result.success, result.message
    ifds = jm.raw_ifds(jm.find_exif_tiff(jm.read_bytes(out)))
    assert set(ifds) == {"0th", "Exif"}


# ------------------------------------------------------- записи на месте JPEG


# ------------------------------------------- EXIF у предела APP1 (MakerNote камеры)

MAKER_NOTE = bytes(range(256)) * 224  # 57 344 байта — как у старых Nikon Coolpix


def _makernote_jpeg(path):
    """JPEG с EXIF ~61 КБ: MakerNote на 57 КБ + превью; свободно в APP1 ~4 КБ.

    Регрессия: копия Exif IFD переносила MakerNote целиком, EXIF вырастал на
    57 КБ и маркер пропуска не записывался («EXIF block too large for APP1»).
    """
    exif = _rich_exif()
    exif["Exif"][piexif.ExifIFD.MakerNote] = MAKER_NOTE
    tiff = jm.strip_exif_prefix(piexif.dump(exif))
    long_sum = sum(len(v) for tags in jm.raw_ifds(tiff).values() for v in tags.values()
                   if len(v) > 4)
    assert len(tiff) <= jm.MAX_APP_PAYLOAD - len(jm.EXIF_PREFIX) < len(tiff) + long_sum
    plain = path + ".plain"
    _noise().save(plain, format="JPEG", quality=92)
    data = jm.splice_jpeg_metadata(jm.read_bytes(plain), EXTRA_SEGMENTS, tiff)
    os.remove(plain)
    with open(path, "wb") as f:
        f.write(data)
    return data


def test_build_exif_does_not_copy_long_values(tmp_path):
    src = str(tmp_path / "DSCN0001.jpg")
    tiff = jm.find_exif_tiff(_makernote_jpeg(src))
    marker = jm.undefined_value(b"CompressPhotoFast_Compressed:99:1:" + b"0" * 30)

    built = jm.build_exif(tiff, {"Exif": {jm.T_USERCOMMENT: marker}})

    limit = jm.MAX_APP_PAYLOAD - len(jm.EXIF_PREFIX)
    assert len(built) <= limit
    # прибавка — только таблицы записей и сам маркер, без MakerNote
    assert len(built) - len(tiff) < 1500
    new_tiff = jm.strip_exif_prefix(built)
    assert ExifHandler.lost_tags(tiff, new_tiff, {("Exif", jm.T_USERCOMMENT)}) == []
    assert jm.raw_ifds(new_tiff)["Exif"][0x927C] == MAKER_NOTE
    assert piexif.load(built)["Exif"][piexif.ExifIFD.MakerNote] == MAKER_NOTE
    # значения <= 4 байт по-прежнему лежат в самой записи, не по смещению
    endian = jm._endian(new_tiff)
    ifd0 = struct.unpack(endian + "L", new_tiff[4:8])[0]
    orientation = [raw for tag, raw in jm.parse_ifd(new_tiff, ifd0)[0]
                   if tag == piexif.ImageIFD.Orientation][0]
    assert orientation[8:10] == (6).to_bytes(2, "big")


def test_marker_fits_next_to_big_makernote(tmp_path):
    src = str(tmp_path / "DSCN0002.jpg")
    before = _makernote_jpeg(src)
    old_mtime = _set_old_mtime(src, 1_400_000_000)

    assert ExifHandler.add_compression_marker(src, 99) is True

    after = jm.read_bytes(src)
    assert _metadata_segments(after) == _metadata_segments(before)
    assert ExifHandler.lost_tags(jm.find_exif_tiff(before), jm.find_exif_tiff(after),
                                 {("Exif", jm.T_USERCOMMENT)}) == []
    assert ExifHandler.get_marker_file_size(src) == len(after)
    assert ExifHandler.is_marker_skip(src) is True
    assert int(os.path.getmtime(src)) == old_mtime


def test_copy_keeps_big_makernote(tmp_path):
    src = str(tmp_path / "DSCN0003.jpg")
    _makernote_jpeg(src)
    dst = str(tmp_path / "out.jpg")

    result = ImageCompressor.compress_image(src, Q, dst, preserve_exif=True)

    assert result.success, result.message
    dst_tiff = jm.find_exif_tiff(jm.read_bytes(dst))
    assert jm.raw_ifds(dst_tiff)["Exif"][0x927C] == MAKER_NOTE


def test_marker_changes_only_exif_segment_and_keeps_mtime(tmp_path):
    src = str(tmp_path / "IMG_0002.jpg")
    before = _rich_jpeg(src)
    old_mtime = _set_old_mtime(src, 1_400_000_000)

    assert ExifHandler.add_compression_marker(src, 99, original_size=777) is True

    after = jm.read_bytes(src)
    assert _metadata_segments(after) == _metadata_segments(before)
    src_tiff, dst_tiff = jm.find_exif_tiff(before), jm.find_exif_tiff(after)
    assert ExifHandler.lost_tags(src_tiff, dst_tiff, {("Exif", jm.T_USERCOMMENT)}) == []
    # существовавшие даты не заменены, чужой UserComment перезаписан маркером
    assert jm.tiff_ascii(dst_tiff, "Exif", jm.T_DATETIME_ORIGINAL) == "2015:04:05 06:07:08"
    assert ExifHandler.get_marker_file_size(src) == len(after)
    assert int(ExifHandler._read_marker_parts(src)[4]) == 777
    assert int(os.path.getmtime(src)) == old_mtime
    # превью: те же записи IFD1 и те же байты JPEG превью по его смещению
    assert jm.raw_ifds(dst_tiff)["1st"] == jm.raw_ifds(src_tiff)["1st"]


def test_marker_without_dates_adds_mtime_dates(tmp_path):
    src = str(tmp_path / "nodates.jpg")
    _noise().save(src, format="JPEG", quality=92)
    before = jm.read_bytes(src)
    mtime = _set_old_mtime(src, 1_700_000_000)

    assert ExifHandler.add_compression_marker(src, 99) is True

    tiff = jm.find_exif_tiff(jm.read_bytes(src))
    expected = time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(mtime))
    assert jm.tiff_ascii(tiff, "0th", jm.T_DATETIME) == expected
    assert jm.tiff_ascii(tiff, "Exif", jm.T_DATETIME_DIGITIZED) == expected
    assert jm.tiff_ascii(tiff, "Exif", jm.T_DATETIME_ORIGINAL) is None
    assert _metadata_segments(jm.read_bytes(src)) == _metadata_segments(before)


def test_write_missing_dates_keeps_jfif_thumb_and_is_idempotent(tmp_path):
    src = str(tmp_path / "dates.jpg")
    # JFIF + превью, дат нет
    exif = {"0th": {piexif.ImageIFD.Make: b"M"},
            "1st": {piexif.ImageIFD.Compression: 6}, "thumbnail": _thumb(), "Exif": {}}
    _noise().save(src, format="JPEG", quality=92, exif=piexif.dump(exif), dpi=(300, 300))
    before = jm.read_bytes(src)
    mtime = _set_old_mtime(src, 1_300_000_000)

    assert ExifHandler.write_missing_dates(src, 1_300_000_000_000, True) is True

    after = jm.read_bytes(src)
    assert _metadata_segments(after) == _metadata_segments(before)  # JFIF 300 dpi на месте
    src_tiff, dst_tiff = jm.find_exif_tiff(before), jm.find_exif_tiff(after)
    allowed = {("0th", jm.T_DATETIME), ("Exif", jm.T_DATETIME_DIGITIZED),
               ("Exif", jm.T_DATETIME_ORIGINAL)}
    assert ExifHandler.lost_tags(src_tiff, dst_tiff, allowed) == []
    assert int(os.path.getmtime(src)) == mtime

    # повторная запись: даты уже есть — файл побайтово прежний
    assert ExifHandler.write_missing_dates(src, 1_400_000_000_000, True) is True
    assert jm.read_bytes(src) == after


# ------------------------------------------------------------------ PNG


def test_png_marker_keeps_all_chunks_and_icc(tmp_path):
    src = str(tmp_path / "shot.png")
    before = _rich_png(src)
    mtime = _set_old_mtime(src, 1_500_500_000)

    assert ExifHandler.add_compression_marker(src, 99) is True

    after = jm.read_bytes(src)
    assert _non_exif_chunks(after) == _non_exif_chunks(before)
    with Image.open(src) as img:
        assert img.info.get("icc_profile") == b"fake-png-icc" * 30
        assert img.info.get("Title") == "заголовок"
        assert [round(x) for x in img.info.get("dpi")] == [96, 96]
    assert ExifHandler.lost_tags(
        jm.find_exif_tiff(before), jm.find_exif_tiff(after), {("Exif", jm.T_USERCOMMENT)}
    ) == []
    assert ExifHandler.get_marker_file_size(src) == len(after)
    assert int(os.path.getmtime(src)) == mtime


def test_png_dates_in_place_keep_text_chunks(tmp_path):
    src = str(tmp_path / "nodates.png")
    before = _rich_png(src, with_exif=False)

    assert ExifHandler.write_missing_dates(src, 1_500_000_000_000, False) is True

    after = jm.read_bytes(src)
    assert _non_exif_chunks(after) == _non_exif_chunks(before)
    expected = time.strftime("%Y:%m:%d %H:%M:%S", time.localtime(1_500_000_000))
    assert jm.tiff_ascii(jm.find_exif_tiff(after), "0th", jm.T_DATETIME) == expected


def test_png_copy_keeps_exif_text_and_gamma(tmp_path, monkeypatch):
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))
    src, out = str(tmp_path / "copy.png"), str(tmp_path / "out.png")
    before = _rich_png(src)

    result = ImageCompressor.compress_image(src, Q, out)

    assert result.success and result.metadata_preserved, result.message
    after = jm.read_bytes(out)
    assert ExifHandler.lost_tags(jm.find_exif_tiff(before), jm.find_exif_tiff(after)) == []
    with Image.open(out) as img:
        assert img.info.get("Title") == "заголовок"
        assert img.info.get("icc_profile") == b"fake-png-icc" * 30
        assert [round(x) for x in img.info.get("dpi")] == [96, 96]


# ------------------------------------------------------------ отказ и сбои


def _broken_jpeg(path):
    """APP1-Exif с указателем IFD0 за пределами блока."""
    plain = str(path) + ".plain"
    _noise().save(plain, format="JPEG", quality=92)
    # указатель IFD0 = 0x7FFFFFFF — за пределами блока
    bad = jm.EXIF_PREFIX + b"II\x2a\x00" + b"\xff\xff\xff\x7f"
    data = jm.splice_jpeg_metadata(jm.read_bytes(plain), [], jm.strip_exif_prefix(bad))
    os.remove(plain)
    with open(path, "wb") as f:
        f.write(data)
    return data


def test_broken_exif_refuses_marker_but_compresses_verbatim(tmp_path, monkeypatch):
    """Битый EXIF не дописать: на месте файл не трогаем, копия — EXIF как есть."""
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))
    src, out = str(tmp_path / "broken.jpg"), str(tmp_path / "out.jpg")
    before = _broken_jpeg(src)
    src_tiff = jm.find_exif_tiff(before)

    assert ExifHandler.add_compression_marker(src, 99) is False
    assert ExifHandler.write_missing_dates(src, 1_500_000_000_000, False) is False
    result = ImageCompressor.compress_image(src, Q, out)
    assert result.success is True
    assert "broken EXIF kept as is" in result.message
    assert jm.find_exif_tiff(jm.read_bytes(out)) == src_tiff
    assert jm.read_bytes(src) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["broken.jpg", "out.jpg"]

    # неэффективное сжатие: маркер в битый EXIF не пишется — файл не тронут
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: False))
    result = ImageCompressor.compress_image(src, Q)
    assert result.success is False
    assert "untouched" in result.message
    assert jm.read_bytes(src) == before


def test_warning_names_file(tmp_path, caplog):
    """Предупреждение jpeg_metadata дополняется именем файла (журнал запуска)."""
    src = str(tmp_path / "near.jpg")
    _near_limit_jpeg(src)
    with caplog.at_level(logging.WARNING, logger="src.jpeg_metadata"):
        with jm.log_context(src):
            assert ExifHandler.add_compression_marker(src, 99, original_size=1000) is True
    assert any("превью удалено" in r.message and src in r.message for r in caplog.records)


def test_failed_atomic_write_leaves_original_intact(tmp_path, monkeypatch):
    src = str(tmp_path / "keep.jpg")
    before = _rich_jpeg(src)

    def boom(*args, **kwargs):
        raise OSError("simulated crash before replace")

    monkeypatch.setattr(jm.os, "replace", boom)
    assert ExifHandler.add_compression_marker(src, 99) is False
    assert jm.read_bytes(src) == before
    assert list(p.name for p in tmp_path.iterdir()) == ["keep.jpg"]
    monkeypatch.undo()
    # после сбоя запись проходит, маркер читается
    assert ExifHandler.add_compression_marker(src, 99) is True


def test_replace_mode_leaves_no_temp_and_keeps_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))
    src = str(tmp_path / "replace.jpg")
    before = _rich_jpeg(src)
    mtime = _set_old_mtime(src, 1_200_000_000)

    result = ImageCompressor.compress_image_safe(src, Q, replace_mode=True)

    assert result.success and result.metadata_preserved, result.message
    assert str(result.saved_path) == src
    after = jm.read_bytes(src)
    assert len(after) < len(before)
    assert _metadata_segments(after) == _metadata_segments(before)
    assert ExifHandler.lost_tags(jm.find_exif_tiff(before), jm.find_exif_tiff(after), {("Exif", jm.T_USERCOMMENT)}) == []
    assert list(p.name for p in tmp_path.iterdir()) == ["replace.jpg"]
    assert int(os.path.getmtime(src)) == mtime


def test_inefficient_marks_original_without_touching_segments(tmp_path, monkeypatch):
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: False))
    src, out = str(tmp_path / "ineff.jpg"), str(tmp_path / "out.jpg")
    before = _rich_jpeg(src)

    result = ImageCompressor.compress_image(src, Q, out)

    assert result.success and result.metadata_preserved, result.message
    assert not os.path.exists(out)
    after = jm.read_bytes(src)
    assert _metadata_segments(after) == _metadata_segments(before)
    assert ExifHandler.is_image_compressed(src) is True
    assert ExifHandler.get_marker_file_size(src) == len(after)


def test_rerun_does_not_duplicate_copies(tmp_path, monkeypatch):
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))
    src = str(tmp_path / "sub" / "IMG_5.jpg")
    os.makedirs(os.path.dirname(src))
    _noise().save(src, format="JPEG", quality=95)
    out_dir = str(tmp_path / "out")

    first = ImageCompressor.compress_image_safe(src, Q, output_dir=out_dir)
    second = ImageCompressor.compress_image_safe(src, Q, output_dir=out_dir)

    assert first.success and second.success
    assert os.listdir(out_dir) == ["IMG_5_compressed.jpg"]
    assert ImageCompressor.compressed_version_exists_for(src, out_dir) is True
    other = os.path.join(os.path.dirname(src), "IMG_55.jpg")
    _noise(seed=4).save(other, format="JPEG", quality=95)
    # префиксное совпадение не считается
    assert ImageCompressor.compressed_version_exists_for(other, out_dir) is False


# ------------------------------------------------------------------- HEIC


@pytest.mark.skipif(not HEIC_SUPPORT_AVAILABLE, reason="pillow-heif недоступен")
def test_heic_to_jpeg_keeps_exif_and_icc(tmp_path):
    import pillow_heif
    pillow_heif.register_heif_opener()
    src, out = str(tmp_path / "photo.heic"), str(tmp_path / "photo.jpg")
    exif_dict = _rich_exif()
    exif_dict["Exif"].pop(piexif.ExifIFD.UserComment)
    icc = b"heic-icc-profile-" * 20
    _noise((1200, 900), seed=5).save(
        src, format="HEIF", quality=90, exif=piexif.dump(exif_dict), icc_profile=icc
    )
    before = jm.read_bytes(src)

    result = ImageCompressor.compress_image(src, Q, out)

    assert result.success and result.metadata_preserved, result.message
    after = jm.read_bytes(out)
    with Image.open(out) as img:
        assert img.format == "JPEG"
    src_tiff, dst_tiff = ExifHandler.read_heic_tiff(src), jm.find_exif_tiff(after)
    assert src_tiff is not None, "тестовый HEIC без EXIF"
    lost = ExifHandler.lost_tags(src_tiff, dst_tiff, {("Exif", jm.T_USERCOMMENT)})
    ifds = jm.raw_ifds(dst_tiff)
    assert ifds["0th"][piexif.ImageIFD.Make] == b"TestMake\x00"
    # pillow-heif поворачивает пиксели по irot и сбрасывает Orientation в 1;
    # копия хранит уже ориентированные пиксели — тег остаётся 1, иначе снимок
    # показывался повёрнутым второй раз
    with Image.open(src) as heic_img, Image.open(out) as jpg_img:
        assert jpg_img.size == heic_img.size
    assert jm.raw_ifds(src_tiff)["0th"][jm.T_ORIENTATION] == (1).to_bytes(2, "big")
    assert ifds["0th"][jm.T_ORIENTATION] == (1).to_bytes(2, "big")
    assert ifds["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2015:04:05 06:07:08\x00"
    assert "GPS" in ifds and ifds["GPS"] == jm.raw_ifds(src_tiff)["GPS"]
    assert not lost
    assert any(m == 0xE2 and p == jm.ICC_HEADER + b"\x01\x01" + icc for m, p in jm.jpeg_segments(after))
    parts = ExifHandler._read_marker_parts(out)
    assert parts[0].startswith("CompressPhotoFast_Compressed")
    assert int(parts[3]) == len(after)
    assert int(parts[4]) == len(before)


@pytest.mark.skipif(not HEIC_SUPPORT_AVAILABLE, reason="pillow-heif недоступен")
def test_heic_orientation_not_restored_from_pillow_heif(tmp_path, monkeypatch):
    """Orientation не восстанавливается: пиксели pillow-heif уже повернул."""
    exif = piexif.dump({"0th": {piexif.ImageIFD.Make: b"M", piexif.ImageIFD.Orientation: 6},
                        "Exif": {}})
    reset = piexif.dump({"0th": {piexif.ImageIFD.Make: b"M", piexif.ImageIFD.Orientation: 1},
                         "Exif": {}})

    class FakeHeif:
        info = {"exif": reset, "original_orientation": 6}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(Image, "open", lambda path: FakeHeif())
    tiff = ExifHandler.read_heic_tiff(str(tmp_path / "x.heic"))
    ifds = jm.raw_ifds(tiff)
    assert ifds["0th"][jm.T_ORIENTATION] == (1).to_bytes(2, "big")
    assert ifds["0th"][piexif.ImageIFD.Make] == b"M\x00"
    # HEIC без EXIF, но с ориентацией: EXIF не выдумывается
    FakeHeif.info = {"exif": None, "original_orientation": 8}
    assert ExifHandler.read_heic_tiff(str(tmp_path / "y.heic")) is None


# ------------------------------------------------------------- проверка


def test_validate_exif_preservation_detects_loss(tmp_path):
    src, out = str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg")
    _noise().save(src, format="JPEG", quality=92,
                  exif=piexif.dump({"0th": {piexif.ImageIFD.Make: b"M"}, "Exif": {}}))
    _noise(seed=6).save(out, format="JPEG", quality=92)

    details = ExifHandler.validate_exif_preservation(src, out)

    assert details["0th:Make"] == (True, False, False)


def test_clean_double_extensions_unchanged():
    assert clean_double_extensions("image.HEIC.jpg") == "image"
    assert clean_double_extensions("PXL_1.PORTRAIT.jpg") == "PXL_1.PORTRAIT"


def test_scan_skips_only_real_app_folder(tmp_path):
    """Подстрока CompressPhotoFast в имени файла не должна прятать его от скана."""
    from src.file_utils import find_image_files
    root = tmp_path / "Shots"
    (root / "CompressPhotoFast").mkdir(parents=True)
    (root / "CompressPhotoFast" / "x_compressed.jpg").write_bytes(b"x")
    (root / "Screenshot_1_com.compressphotofast.jpg").write_bytes(b"x")
    names = sorted(f.name for f in find_image_files(str(root)))
    assert names == ["Screenshot_1_com.compressphotofast.jpg"]


# ------------------------------------- результат открывается декодером и маркирован

def _decodes(path):
    with Image.open(path) as im:
        size = im.size
        im.load()
    return size


@pytest.mark.parametrize("in_place", [False, True])
def test_jpeg_output_decodes_and_is_marked(tmp_path, monkeypatch, in_place):
    """Регрессия: таблицы и кадр исходника попадали перед таблицами результата —
    файл не открывался никаким декодером, а без маркера пережимался заново."""
    src = str(tmp_path / "IMG_0010.jpg")
    _rich_jpeg(src)
    size = _decodes(src)
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))

    result = ImageCompressor.compress_image(src, Q, None if in_place else str(tmp_path / "out.jpg"))

    assert result.success, result.message
    out = result.saved_path
    assert _decodes(out) == size
    data = jm.read_bytes(out)
    assert sum(1 for m, _ in jm.jpeg_header(data)[0] if m in jm.JPEG_SOF_MARKERS) == 1
    assert ExifHandler.is_marker_skip(out) is True
    assert ExifHandler.get_marker_file_size(out) == len(data)
    assert ExifHandler.get_compression_info(out) == (True, Q, ExifHandler.get_compression_info(out)[2])


@pytest.mark.parametrize("in_place", [False, True])
def test_png_output_decodes_and_is_marked(tmp_path, monkeypatch, in_place):
    src = str(tmp_path / "IMG_0011.png")
    _rich_png(src)
    size = _decodes(src)
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))

    result = ImageCompressor.compress_image(src, Q, None if in_place else str(tmp_path / "out.png"))

    assert result.success, result.message
    out = result.saved_path
    assert _decodes(out) == size
    assert ExifHandler.is_marker_skip(out) is True
    assert ExifHandler.get_marker_file_size(out) == os.path.getsize(out)


def test_splice_refuses_two_frames(tmp_path):
    plain = str(tmp_path / "plain.jpg")
    _noise().save(plain, format="JPEG", quality=92)
    data = jm.read_bytes(plain)
    with pytest.raises(jm.MetadataError):
        # все сегменты исходника, включая таблицы и кадр
        jm.splice_jpeg_metadata(data, jm.jpeg_header(data)[0], None)


# ------------------------- EXIF у предела APP1: превью жертвуется ради маркера

def _near_limit_jpeg(path):
    """JPEG с EXIF в ~40 байтах от предела APP1 и превью (IFD1) в конце блока."""
    thumb = _thumb()
    # большая строка в IFD0 добирает блок до предела (IFD0 + Exif, без IFD1)
    filler = jm.MAX_APP_PAYLOAD - len(jm.EXIF_PREFIX) - 40 - len(thumb) - 200
    changes = {
        "0th": {piexif.ImageIFD.ImageDescription: jm.ascii_value("d" * filler),
                piexif.ImageIFD.Orientation: (jm.SHORT, 1, (6).to_bytes(2, "big"))},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: jm.ascii_value("2015:04:05 06:07:08")},
    }
    tiff = bytearray(jm.strip_exif_prefix(jm.build_exif(None, changes)))
    endian = jm._endian(bytes(tiff))
    ifd0 = struct.unpack(endian + "L", tiff[4:8])[0]
    count = struct.unpack(endian + "H", tiff[ifd0:ifd0 + 2])[0]
    # IFD1 в конце: две записи (смещение и длина превью), затем данные превью
    ifd1_offset = len(tiff)
    thumb_offset = ifd1_offset + 2 + 12 * 2
    tiff[ifd0 + 2 + 12 * count:ifd0 + 2 + 12 * count + 4] = struct.pack(endian + "L", ifd1_offset)
    tiff += struct.pack(endian + "H", 2)
    tiff += struct.pack(endian + "HHI4s", 0x0201, jm.LONG, 1, struct.pack(endian + "L", thumb_offset))
    tiff += struct.pack(endian + "HHI4s", 0x0202, jm.LONG, 1, struct.pack(endian + "L", len(thumb)))
    tiff += thumb
    tiff = bytes(tiff)
    assert tiff.endswith(thumb)
    plain = path + ".plain"
    _noise().save(plain, format="JPEG", quality=92)
    data = jm.splice_jpeg_metadata(jm.read_bytes(plain), [], tiff)
    os.remove(plain)
    with open(path, "wb") as f:
        f.write(data)
    return tiff


def test_marker_near_limit_drops_thumbnail_only(tmp_path):
    src = str(tmp_path / "edge.jpg")
    tiff = _near_limit_jpeg(src)
    free = jm.MAX_APP_PAYLOAD - len(jm.EXIF_PREFIX) - len(tiff)
    assert 0 < free < 400
    thumb = jm.raw_ifds(tiff)["1st"]
    assert thumb  # в исходнике есть превью

    assert ExifHandler.add_compression_marker(src, 99) is True

    after = jm.find_exif_tiff(jm.read_bytes(src))
    assert len(jm.EXIF_PREFIX) + len(after) <= jm.MAX_APP_PAYLOAD
    ifds = jm.raw_ifds(after)
    assert "1st" not in ifds  # превью пожертвовано
    lost = jm.lost_tags(tiff, after, {("Exif", jm.T_USERCOMMENT), *(("1st", t) for t in thumb)})
    assert lost == []
    assert piexif.load(after)["Exif"][piexif.ExifIFD.UserComment].startswith(b"CompressPhotoFast_Compressed")
    assert ExifHandler.is_marker_skip(src) is True
    with Image.open(src) as im:
        im.load()


def test_near_limit_without_trailing_thumbnail_still_refuses(tmp_path):
    src = str(tmp_path / "edge2.jpg")
    tiff = _near_limit_jpeg(src)
    # превью не в конце: после него ещё байты — отрезать нельзя, файл не трогаем
    tiff = tiff + b"\x00" * 64
    plain = str(tmp_path / "p.jpg")
    _noise().save(plain, format="JPEG", quality=92)
    with open(src, "wb") as f:
        f.write(jm.splice_jpeg_metadata(jm.read_bytes(plain), [], tiff))
    before = jm.read_bytes(src)

    assert ExifHandler.add_compression_marker(src, 99) is False
    assert jm.read_bytes(src) == before


def _duplicate_makernote_tiff(with_duplicate=True):
    """Big-endian TIFF (как у Huawei) с двумя записями MakerNote в Exif IFD."""
    first, note = b"Auto\x00", b"HUAWEI\x00" + b"\x00" * 208
    entry = ">HHI4s"
    count = 2 if with_duplicate else 1
    exif_off = 8 + 2 + 12 * 2 + 4
    vals_off = exif_off + 2 + 12 * count + 4
    ifd0 = struct.pack(">H", 2) + struct.pack(entry, 0x010F, 2, 4, b"HUA\x00") \
        + struct.pack(entry, 0x8769, 4, 1, struct.pack(">I", exif_off)) + b"\x00" * 4
    exif = struct.pack(">H", count)
    if with_duplicate:
        exif += struct.pack(entry, 0x927C, 7, 5, struct.pack(">I", vals_off))
    exif += struct.pack(entry, 0x927C, 7, len(note), struct.pack(">I", vals_off + len(first))) \
        + b"\x00" * 4
    return b"MM\x00\x2a\x00\x00\x00\x08" + ifd0 + exif + first + note


def test_duplicate_tag_is_kept_and_its_loss_detected():
    tiff = _duplicate_makernote_tiff()
    marker = jm.undefined_value(b"CompressPhotoFast_Compressed:99:1:" + b"0" * 30)

    built = jm.strip_exif_prefix(jm.build_exif(tiff, {"Exif": {jm.T_USERCOMMENT: marker}}))

    assert jm.lost_tags(tiff, built, {("Exif", jm.T_USERCOMMENT)}) == []
    assert jm._ifd_values(built)["Exif"][0x927C] == [b"Auto\x00", b"HUAWEI\x00" + b"\x00" * 208]
    # результат, где дубль потерян, сверка после записи обязана забраковать
    assert jm.lost_tags(tiff, _duplicate_makernote_tiff(with_duplicate=False),
                        {("Exif", jm.T_USERCOMMENT)}) == ["Exif:0x927C"]


def test_mpo_saved_as_single_frame_jpeg(tmp_path, monkeypatch):
    """Snapseed MPO: Pillow открывает как MPO — результат должен быть JPEG первого кадра."""
    monkeypatch.setattr(ImageCompressor, "is_compression_efficient", staticmethod(lambda a, b: True))
    src, out = str(tmp_path / "mpo.jpg"), str(tmp_path / "out.jpg")
    from PIL import MpoImagePlugin  # noqa: F401  (регистрирует формат)
    _noise().save(src, format="MPO", save_all=True, append_images=[_noise(seed=2)], quality=95)
    assert Image.open(src).format == "MPO"

    result = ImageCompressor.compress_image(src, Q, out)

    assert result.success is True, result.message
    with Image.open(out) as img:
        assert img.format == "JPEG"
        img.load()
