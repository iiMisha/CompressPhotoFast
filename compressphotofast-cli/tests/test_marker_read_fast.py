"""
Чтение маркера сжатия без ложных «нет маркера» и без загрузки файла.

Регрессия: Android сохраняет UserComment с завершающим NUL, а отдельные
редакторы — с префиксом кодировки (ASCII\\0\\0\\0). Такой маркер не
распознавался, и сжатый файл каждый раз шёл в декодирование/пережатие.
"""
import os
import struct

import piexif
import pytest
from PIL import Image

import src.jpeg_metadata as jm
from src.constants import (
    EXIF_COMPRESSION_MARKER,
    MARKER_SIZE_TOLERANCE_BYTES,
)
from src.exif_handler import ExifHandler

TIMESTAMP = 1788030794010


def make_jpeg(path, exif_dict=None) -> None:
    img = Image.new("RGB", (64, 48), (120, 90, 60))
    kw = {}
    if exif_dict is not None:
        kw["exif"] = piexif.dump(exif_dict)
    img.save(str(path), **kw)


def jpeg_with_user_comment(path, comment: bytes) -> None:
    make_jpeg(path, {"Exif": {piexif.ExifIFD.UserComment: comment}})


def marker_bytes(text: str) -> bytes:
    return text.encode("ascii")


class TestUserCommentText:
    def test_trailing_nul_stripped(self):
        assert ExifHandler._user_comment_text(marker_bytes(f"{EXIF_COMPRESSION_MARKER}:70:{TIMESTAMP}") + b"\x00") \
            == f"{EXIF_COMPRESSION_MARKER}:70:{TIMESTAMP}"

    def test_ascii_prefix_stripped(self):
        assert ExifHandler._user_comment_text(b"ASCII\x00\x00\x00" + marker_bytes("abc\x00")) == "abc"

    def test_other_prefixes_not_stripped_like_androidx(self):
        # AndroidX ExifInterface отбрасывает только ASCII-префикс; JIS/NUL-префикс
        # обрезается по первому NUL и маркером не становится
        assert ExifHandler._user_comment_text(b"JIS\x00\x00\x00\x00abc") == "JIS"
        assert ExifHandler._user_comment_text(b"\x00" * 8 + marker_bytes("abc")) == ""

    def test_jis_prefixed_marker_is_not_marker(self, tmp_path):
        path = str(tmp_path / "jis.jpg")
        jpeg_with_user_comment(path, b"JIS\x00\x00\x00\x00" + marker_bytes(f"{EXIF_COMPRESSION_MARKER}:70:{TIMESTAMP}"))

        assert ExifHandler.is_image_compressed(path) is False
        assert ExifHandler.is_marker_skip(path) is False

    def test_plain_value(self):
        assert ExifHandler._user_comment_text(marker_bytes(f"{EXIF_COMPRESSION_MARKER}:70:{TIMESTAMP}")) \
            == f"{EXIF_COMPRESSION_MARKER}:70:{TIMESTAMP}"

    def test_other_comment_untouched(self):
        assert ExifHandler._user_comment_text(b"ASCII\x00\x00\x00oppo_2") == "oppo_2"


class TestMarkerRecognition:
    @pytest.mark.parametrize("comment", [
        marker_bytes(f"{EXIF_COMPRESSION_MARKER}:70:{TIMESTAMP}") + b"\x00",
        b"ASCII\x00\x00\x00" + marker_bytes(f"{EXIF_COMPRESSION_MARKER}:70:{TIMESTAMP}") + b"\x00",
    ])
    def test_nul_terminated_marker_is_recognized(self, tmp_path, comment):
        path = str(tmp_path / "IMG_0001.jpg")
        jpeg_with_user_comment(path, comment)

        assert ExifHandler.is_image_compressed(path) is True
        assert ExifHandler.get_compression_info(path) == (True, 70, TIMESTAMP)
        assert ExifHandler.should_recompress(path) is False
        assert ExifHandler.is_marker_skip(path) is True

    def test_other_comment_is_not_marker(self, tmp_path):
        path = str(tmp_path / "oppo.jpg")
        jpeg_with_user_comment(path, b"ASCII\x00\x00\x00oppo_2")

        assert ExifHandler.is_image_compressed(path) is False
        assert ExifHandler.is_marker_skip(path) is False


class TestIsMarkerSkip:
    def _marked(self, path):
        assert ExifHandler.add_compression_marker(str(path), 70) is True

    def test_no_marker(self, tmp_path):
        path = tmp_path / "plain.jpg"
        make_jpeg(path)

        assert ExifHandler.is_marker_skip(str(path)) is False

    def test_marker_without_size(self, tmp_path):
        path = tmp_path / "old.jpg"
        jpeg_with_user_comment(str(path), marker_bytes(f"{EXIF_COMPRESSION_MARKER}:70:{TIMESTAMP}"))

        assert ExifHandler.is_marker_skip(str(path)) is True

    def test_marker_size_matches(self, tmp_path):
        path = tmp_path / "same.jpg"
        make_jpeg(path)
        self._marked(path)

        assert ExifHandler.is_marker_skip(str(path)) is True
        assert ExifHandler.is_marker_skip(str(path)) == (
            ExifHandler.is_image_compressed(str(path))
            and not ExifHandler.should_recompress(str(path))
        )

    def test_marker_size_mismatch(self, tmp_path):
        path = tmp_path / "grown.jpg"
        make_jpeg(path)
        self._marked(path)
        with open(path, "ab") as f:
            f.write(b"\x00" * (MARKER_SIZE_TOLERANCE_BYTES + 1))

        assert ExifHandler.is_marker_skip(str(path)) is False
        assert ExifHandler.should_recompress(str(path)) is True


# ------------------------------------------------------- чтение без загрузки


def png_bytes(exif_dict, eXIf_after_idat: bool = False) -> bytes:
    import io

    buf = io.BytesIO()
    kw = {"exif": piexif.dump(exif_dict)} if exif_dict else {}
    Image.new("RGB", (64, 48), (120, 90, 60)).save(buf, "PNG", **kw)
    data = buf.getvalue()
    if not eXIf_after_idat:
        return data
    chunks, head = [], data[:8]
    i = 8
    while i + 12 <= len(data):
        length = int.from_bytes(data[i:i + 4], "big")
        chunks.append((data[i + 4:i + 8], data[i:i + 12 + length]))
        i += 12 + length
    exif = [c for t, c in chunks if t == b"eXIf"]
    assert exif, "Pillow не записал eXIf"
    rest = [c for t, c in chunks if t not in (b"eXIf", b"IEND")]
    iend = [c for t, c in chunks if t == b"IEND"]
    return head + b"".join(rest) + exif[0] + iend[0]


def broken_jpeg(path):
    with open(path, "wb") as f:
        f.write(b"\xff\xd8\xff\xe1\x00\x05truncated")


class TestFindExifTiffInFile:
    """Те же результат и ошибка, что у find_exif_tiff(read_bytes(path))."""

    def _same(self, path):
        def run(fn):
            try:
                return ("ok", fn(path))
            except jm.MetadataError as e:
                return ("err", str(e))

        assert run(jm.find_exif_tiff_in_file) == run(lambda p: jm.find_exif_tiff(jm.read_bytes(p)))

    def test_jpeg_exif_first(self, tmp_path):
        path = str(tmp_path / "a.jpg")
        make_jpeg(path, {"0th": {piexif.ImageIFD.Make: b"Canon"},
                         "Exif": {piexif.ExifIFD.UserComment: marker_bytes("x")}})
        self._same(path)
        assert jm.find_exif_tiff_in_file(path) is not None

    def test_jpeg_big_app2_before_exif(self, tmp_path):
        path = tmp_path / "b.jpg"
        make_jpeg(str(path), {"0th": {piexif.ImageIFD.Make: b"Canon"}})
        data = path.read_bytes()
        icc = b"ICC_PROFILE\x00\x01\x01" + b"\x00" * 200_000
        parts = [icc[i:i + 65533] for i in range(0, len(icc), 65533)]
        app2 = b"".join(b"\xff\xe2" + struct.pack(">H", len(p) + 2) + p for p in parts)
        path.write_bytes(data[:2] + app2 + data[2:])

        self._same(str(path))
        assert jm.find_exif_tiff_in_file(str(path)) is not None

    def test_jpeg_without_exif(self, tmp_path):
        path = str(tmp_path / "c.jpg")
        make_jpeg(path)

        self._same(path)
        assert jm.find_exif_tiff_in_file(path) is None

    def test_png_exif_before_idat(self, tmp_path):
        path = tmp_path / "d.png"
        path.write_bytes(png_bytes({"Exif": {piexif.ExifIFD.UserComment: marker_bytes("x")}}))

        self._same(str(path))
        assert jm.find_exif_tiff_in_file(str(path)) is not None

    def test_png_exif_after_idat(self, tmp_path):
        path = tmp_path / "e.png"
        path.write_bytes(png_bytes({"Exif": {piexif.ExifIFD.UserComment: marker_bytes("x")}},
                                   eXIf_after_idat=True))

        self._same(str(path))
        assert jm.find_exif_tiff_in_file(str(path)) is not None

    def test_png_without_exif(self, tmp_path):
        path = tmp_path / "f.png"
        path.write_bytes(png_bytes({}))

        self._same(path)
        assert jm.find_exif_tiff_in_file(str(path)) is None

    def test_broken_jpeg_raises(self, tmp_path):
        path = tmp_path / "g.jpg"
        broken_jpeg(path)

        with pytest.raises(jm.MetadataError):
            jm.find_exif_tiff_in_file(str(path))
        self._same(str(path))

    def test_unsupported_container(self, tmp_path):
        path = tmp_path / "h.txt"
        path.write_bytes(b"not an image" * 100)

        with pytest.raises(jm.MetadataError):
            jm.find_exif_tiff_in_file(str(path))

    def test_marker_round_trip_through_file_reader(self, tmp_path):
        path = tmp_path / "i.jpg"
        make_jpeg(str(path))
        assert ExifHandler.add_compression_marker(str(path), 80) is True

        assert ExifHandler.get_marker_file_size(str(path)) == path.stat().st_size
        assert ExifHandler.is_marker_skip(str(path)) is True
