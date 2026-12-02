r"""
tools/exif_audit.py — аудит сохранности метаданных CLI CompressPhotoFast.

Работает ТОЛЬКО на копиях: выборка копируется из исходных папок в рабочую
папку (.tmp/exif_audit), каждый сценарий выполняется на своей свежей копии.
Исходные папки открываются только для чтения (копирование + SHA-256 до/после).

Эталон — exiftool (не piexif, чтобы слепые зоны piexif не скрыли потери):
  1) все теги: -j -G1 -a -u -n -b (EXIF всех IFD, MakerNotes, ICC, XMP, IPTC…)
  2) побайтовый список сегментов JPEG / чанков PNG (тип, длина, SHA-1 payload)

Запуск:
  compressphotofast-cli/venv/Scripts/python.exe -I -u tools/exif_audit.py

Рабочая папка по умолчанию %TEMP%\cpf_exif_audit\exif_audit: путь не должен
содержать "CompressPhotoFast", иначе CLI молча пропускает все файлы.
"""

import argparse
import collections
import hashlib
import json
import os
import random
import shutil
import stat
import subprocess
import sys
import time

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI_DIR = os.path.join(REPO_DIR, "compressphotofast-cli")
# Снимок src на момент запуска: правки кода во время прогона не влияют на результат
CLI_RUN_DIR = None


def snapshot_cli():
    """Копия src CLI в рабочую папку; запускается только этот снимок."""
    global CLI_RUN_DIR
    CLI_RUN_DIR = os.path.join(WORK, "cli_src")
    assert_writable_target(CLI_RUN_DIR, WORK)
    if os.path.isdir(CLI_RUN_DIR):
        shutil.rmtree(CLI_RUN_DIR)
    os.makedirs(CLI_RUN_DIR)
    shutil.copytree(
        os.path.join(CLI_DIR, "src"), os.path.join(CLI_RUN_DIR, "src"),
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    log(f"  снимок CLI: {CLI_RUN_DIR}")
# ВНИМАНИЕ: рабочий путь не должен содержать "CompressPhotoFast" — CLI пропускает
# любые файлы под путём с этим именем (skip_app_dir в file_utils.find_image_files)
DEFAULT_WORK = os.path.join(os.environ.get("TEMP", r"C:\Windows\Temp"), "cpf_exif_audit", "exif_audit")
EXIFTOOL = r"D:\Docs\FOTO_trash\_tools\exiftool\exiftool.exe"
PROTECTED_ROOTS = [
    r"D:\Docs\Takeout",
    r"D:\Docs\FOTO",
    r"E:\\",
    r"D:\Docs\FOTO_trash",
]
HEIC_SUBDIR = "_heic_from_FOTO"
OUT_SUBDIR = "_out"

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".heic", ".heif", ".tif", ".tiff", ".webp"}
IMAGE_EXT_FOR_DOUBLE = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".webp"}
EXT_QUOTA = {".jpg": 1100, ".jpeg": 50, ".png": 300, ".bmp": 50}
SMALL_QUOTA = 60
RICH_QUOTA = 25
RICH_POOL = 700
HEIC_QUOTA = 60
SEED = 20261201

# Теги, которые CLI имеет право добавить, если их не было (гарантия дат)
DATE_TAGS = {
    "IFD0:ModifyDate",
    "ExifIFD:CreateDate",
    "ExifIFD:DateTimeOriginal",
    "GPS:GPSDateStamp",
}
MARKER_TAG = "ExifIFD:UserComment"
# Группы, не сравниваемые как метаданные пользователя
VOLATILE_GROUPS = {"System", "ExifTool"}

WORK = None
EXIFTOOL_PATH = EXIFTOOL


# ---------------------------------------------------------------- безопасность


def _norm(path):
    return os.path.normcase(os.path.abspath(path))


def _inside(path, root):
    p, r = _norm(path), _norm(root)
    return p == r or p.startswith(r.rstrip("\\") + "\\")


def guard_work_dir(work):
    for root in PROTECTED_ROOTS:
        if _inside(work, root):
            sys.exit(f"ОТКАЗ: рабочая папка внутри защищённого корня {root}")
    if os.path.basename(_norm(work)) != "exif_audit":
        sys.exit("ОТКАЗ: рабочая папка должна называться exif_audit")


def guard_sources(sources, work):
    for src in sources:
        if not os.path.isdir(src):
            sys.exit(f"ОТКАЗ: исходная папка не существует: {src}")
        if _inside(src, work) or _inside(work, src):
            sys.exit(f"ОТКАЗ: исходная папка и рабочая пересекаются: {src}")


def assert_writable_target(path, work):
    """Любая запись — только внутри рабочей папки, никогда в защищённых корнях."""
    if not _inside(path, work):
        raise RuntimeError(f"запись вне рабочей папки запрещена: {path}")
    for root in PROTECTED_ROOTS:
        if _inside(path, root):
            raise RuntimeError(f"запись в защищённый корень запрещена: {path}")


# ------------------------------------------------------------------ утилиты


def log(msg):
    print(msg, flush=True)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_double_extensions(file_name):
    """Как compression.clean_double_extensions (без импорта src — аудит независим)."""
    last_dot = file_name.rfind(".")
    if last_dot <= 0:
        return file_name
    before_last = file_name[:last_dot]
    second_last = before_last.rfind(".")
    inner = before_last[second_last:].lower() if second_last > 0 else ""
    if inner in IMAGE_EXT_FOR_DOUBLE:
        return before_last[:second_last]
    return before_last


def ext_of(path):
    return os.path.splitext(path)[1].lower()


def write_text(path, text):
    assert_writable_target(path, WORK)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def tsv_escape(v):
    s = "" if v is None else str(v)
    return s.replace("\t", " ").replace("\r", " ").replace("\n", " ")


# ------------------------------------------------------- листинг и выборка


def list_files(root, cache_path):
    """os.scandir по дереву; кэш TSV, чтобы не ходить по архиву повторно."""
    if os.path.exists(cache_path):
        out = []
        with open(cache_path, "r", encoding="utf-8") as f:
            for line in f:
                p, s, m = line.rstrip("\n").split("\t")
                out.append((p, int(s), int(m)))
        # кэш другого корня (листинг того же имени для другой папки) не годится
        if not out or _inside(out[0][0], root):
            return out
        log("  кэш листинга от другого корня — листинг заново")
    out = []
    stack = [root]
    scanned = 0
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                elif e.is_file(follow_symlinks=False) and ext_of(e.name) in IMAGE_EXTS:
                    st = e.stat()
                    out.append((e.path, st.st_size, st.st_mtime_ns))
            except OSError:
                continue
            scanned += 1
            if scanned % 20000 == 0:
                log(f"  scandir: просмотрено {scanned}, изображений {len(out)}")
    out.sort()
    write_text(
        cache_path, "".join(f"{p}\t{s}\t{m}\n" for p, s, m in out)
    )
    log(f"  листинг: {len(out)} изображений (просмотрено {scanned})")
    return out


def pick_random(items, n, rng):
    return list(items) if len(items) <= n else rng.sample(sorted(items), n)


def build_sample(entries, root, rng, scale=1.0):
    """Стратифицированная выборка: (часть Takeout × расширение) + мелкие файлы."""
    strata = collections.defaultdict(list)
    small = []
    for path, size, _ in entries:
        ext = ext_of(path)
        if ext in EXT_QUOTA:
            part = os.path.relpath(path, root).split(os.sep)[0]
            strata[(part, ext)].append(path)
        if ext in (".jpg", ".jpeg", ".png") and 0 < size < 100 * 1024:
            small.append(path)
    chosen = set()
    parts = sorted({p for p, _ in strata})
    for ext, quota0 in EXT_QUOTA.items():
        quota = max(1, int(quota0 * scale))
        pool_sizes = [len(strata.get((p, ext), [])) for p in parts]
        total = sum(pool_sizes)
        if total == 0:
            continue
        for i, part in enumerate(parts):
            pool = strata.get((part, ext), [])
            if not pool:
                continue
            n = max(min(len(pool), 3 if scale < 1 else 5), round(quota * pool_sizes[i] / total))
            chosen.update(pick_random(pool, n, rng))
    chosen.update(pick_random(small, max(1, int(SMALL_QUOTA * scale)), rng))
    return chosen, strata


def rich_features(tags):
    """Признаки «богатого» метаданными файла — для принудительного включения."""
    feats = set()
    for k in tags:
        group = k.split(":", 1)[0]
        if group == "ICC_Profile":
            feats.add("ICC")
        elif group == "XMP":
            feats.add("XMP")
        elif group == "IPTC":
            feats.add("IPTC")
        elif group == "Photoshop":
            feats.add("Photoshop")
        elif group == "MakerNotes":
            feats.add("MakerNotes")
        elif k == "IFD1:ThumbnailImage":
            feats.add("Thumbnail")
        elif k in ("GPS:GPSLatitude", "GPS:GPSLongitude"):
            feats.add("GPS")
        elif k == MARKER_TAG:
            feats.add("UserComment")
        elif k == "ExifTool:Warning":
            feats.add("Warning")
    return feats


# ------------------------------------------------------------------ exiftool


def exiftool_tags(paths, label):
    """Все теги exiftool для списка путей: {path(normcase): {Group:Tag: value}}."""
    paths = [p for p in paths if p is not None]
    if not paths:
        return {}
    args_path = os.path.join(WORK, f"_args_{label}.txt")
    lines = ["-j", "-G1", "-a", "-u", "-n", "-b", "-charset", "filename=utf8"]
    lines += paths + ["-execute"]
    write_text(args_path, "\n".join(lines) + "\n")
    t0 = time.time()
    proc = subprocess.run([EXIFTOOL_PATH, "-@", args_path], capture_output=True)
    if proc.returncode != 0 and not proc.stdout:
        raise RuntimeError(f"exiftool failed: {proc.stderr[:500]}")
    data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    out = {}
    for rec in data:
        src = rec.pop("SourceFile", None)
        if src is None:
            continue
        out[_norm(src)] = rec
    log(f"  exiftool[{label}]: {len(out)}/{len(paths)} файлов, {time.time() - t0:.0f} с")
    return out


# ----------------------------------------------- сегменты JPEG / чанки PNG


def segment_kind(marker, payload):
    if marker == 0xE1:
        if payload.startswith(b"Exif\x00\x00"):
            return "APP1-Exif"
        if payload.startswith(b"http://ns.adobe.com/xap/1.0/"):
            return "APP1-XMP"
        return "APP1"
    if marker == 0xE2:
        if payload.startswith(b"ICC_PROFILE\x00"):
            return "APP2-ICC"
        if payload.startswith(b"MPF\x00"):
            return "APP2-MPF"
        return "APP2"
    if marker == 0xED:
        return "APP13-Photoshop"
    if marker == 0xE0:
        return "APP0-JFIF" if payload.startswith(b"JFIF") else "APP0"
    if marker == 0xEE:
        return "APP14-Adobe"
    if marker == 0xFE:
        return "COM"
    if 0xE0 <= marker <= 0xEF:
        return f"APP{marker - 0xE0}"
    return f"0x{marker:02X}"


def jpeg_segments(data):
    """Сегменты JPEG до SOS: (kind, length, sha1(payload))."""
    segs = []
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            break
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0xD8, 0xD9, 0xDA):
            break
        if 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if length < 2:
            break
        payload = data[i + 4 : i + 2 + length]
        segs.append(
            (segment_kind(marker, payload), length - 2, hashlib.sha1(payload).hexdigest()[:16])
        )
        i += 2 + length
    return segs


PNG_SKIP = {"IHDR", "IDAT", "IEND", "PLTE", "tRNS"}


def png_chunks(data):
    """Чанки PNG: (kind, length, sha1(payload)); графические чанки пропущены."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    out = []
    i = 8
    n = len(data)
    while i + 8 <= n:
        length = int.from_bytes(data[i : i + 4], "big")
        ctype = data[i + 4 : i + 8].decode("latin1")
        payload = data[i + 8 : i + 8 + length]
        if ctype not in PNG_SKIP:
            out.append(
                (f"PNG-{ctype}", length, hashlib.sha1(payload).hexdigest()[:16])
            )
        i += 12 + length
        if ctype == "IEND":
            break
    return out


def container_segments(path):
    """Метаданные контейнера: APP/COM-сегменты JPEG или чанки PNG (без Exif)."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return []
    segs = jpeg_segments(data)
    if segs is None:
        segs = png_chunks(data)
    if segs is None:
        return []
    # только метаданные контейнера: APPn/COM у JPEG, не-графические чанки у PNG
    return [
        s for s in segs
        if (s[0].startswith("APP") or s[0] == "COM" or s[0].startswith("PNG-"))
        and s[0] not in ("APP1-Exif", "PNG-eXIf")
    ]


# ------------------------------------------------------------------ сравнение


def volatile(key):
    return key.split(":", 1)[0] in VOLATILE_GROUPS


def tag_diff(before, after, heic_source=False):
    """
    Сравнение тегов exiftool до/после.
    Для HEIC-исходника (конвертация в JPEG) значения несопоставимы — только
    потерянные теги по имени (без групп System/ExifTool/File/Composite).
    """
    lost, changed, added_dates, added_other = [], [], [], []
    uc_overwritten, marker_added = False, False
    if before is None or after is None:
        return None
    if heic_source:
        # QuickTime — структурные теги контейнера HEIC (MajorBrand, MediaData…)
        skip = VOLATILE_GROUPS | {"File", "Composite", "QuickTime"}
        after_names = {k.split(":", 1)[1] for k in after}
        for k in before:
            group, name = k.split(":", 1)
            if group not in skip and name not in after_names:
                lost.append(k)
        return dict(lost=lost, changed=changed, added_dates=added_dates,
                    added_other=added_other, uc_overwritten=False,
                    marker_added=False, file_group_changed=[])
    for k, v in before.items():
        if volatile(k):
            continue
        if k not in after:
            lost.append(k)
        elif after[k] != v:
            if k == MARKER_TAG:
                uc_overwritten = True
            else:
                changed.append(k)
    for k in after:
        if volatile(k) or k in before:
            continue
        if k in DATE_TAGS:
            added_dates.append(k)
        elif k == MARKER_TAG:
            marker_added = True
        else:
            added_other.append(k)
    # exiftool показывает смещения превью относительно позиции APP1 в файле:
    # кодировщик добавляет JFIF-заголовок перед EXIF, число сдвигается, хотя
    # само значение тега и байты превью не изменились
    for offset_tag, image_tag in (("IFD1:ThumbnailOffset", "IFD1:ThumbnailImage"),
                                  ("ExifIFD:OtherImageStart", "ExifIFD:OtherImageLength")):
        if offset_tag in changed and image_tag not in changed:
            changed.remove(offset_tag)
    file_group_changed = [k for k in changed if k.startswith("File:")]
    changed = [k for k in changed if not k.startswith("File:")]
    return dict(lost=lost, changed=changed, added_dates=added_dates,
                added_other=added_other, uc_overwritten=uc_overwritten,
                marker_added=marker_added, file_group_changed=file_group_changed)


def seg_diff(before, after):
    """Сегменты/чанки, имевшиеся до и отсутствующие после (побайтово)."""
    if before is None or after is None:
        return None
    have = set(after)
    return [f"{k}:{h}" for k, _, h in before if (k, _, h) not in have]


# ---------------------------------------------------------------- сценарии


def tree_files(root):
    out = []
    for d, _, files in os.walk(root):
        for name in files:
            out.append(os.path.relpath(os.path.join(d, name), root))
    return sorted(out)


def tree_hashes(root):
    return {rel: sha256_file(os.path.join(root, rel)) for rel in tree_files(root)}


def fresh_copy(name):
    dst = os.path.join(WORK, name)
    assert_writable_target(dst, WORK)
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    shutil.copytree(os.path.join(WORK, "src"), dst, copy_function=shutil.copy2)
    return dst


def run_cli(args, log_name):
    log_path = os.path.join(WORK, "logs", log_name)
    assert_writable_target(log_path, WORK)
    for a in args:
        if "compressphotofast" in a.lower():
            raise RuntimeError(
                "рабочий путь содержит CompressPhotoFast — CLI такие пути пропускает: " + a
            )
    cmd = [sys.executable, "-m", "src.cli", *args, "-y"]
    t0 = time.time()
    with open(log_path, "wb") as lf:
        proc = subprocess.run(cmd, cwd=CLI_RUN_DIR, stdout=lf, stderr=subprocess.STDOUT)
    log(f"  cli {log_name}: exit={proc.returncode}, {time.time() - t0:.0f} с")
    return proc.returncode


def link_outputs(out_rels, src_rels, base_tags, post_tags, sdir):
    """
    Выходной файл `<clean>_compressed[_N].<ext>` -> исходник.
    Одно имя в разных папках даёт несколько кандидатов — берётся тот, у кого
    больше совпадающих значений тегов с результатом.
    """
    by_key = collections.defaultdict(list)
    for rel in src_rels:
        name = os.path.basename(rel)
        stem = clean_double_extensions(name)
        out_ext = ".jpg" if ext_of(name) in (".heic", ".heif") else ext_of(name)
        by_key[(stem.lower(), out_ext)].append(rel)
    links, unresolved = {}, []
    for rel in out_rels:
        stem, out_ext = os.path.splitext(os.path.basename(rel))
        base = stem.lower().split("_compressed")[0]
        cands = by_key.get((base, out_ext.lower()), [])
        if len(cands) == 1:
            links[rel] = cands[0]
        elif len(cands) > 1:
            after = post_tags.get(_norm(os.path.join(sdir, rel))) or {}

            def score(c):
                before = base_tags.get(c) or {}
                return sum(1 for k, v in before.items() if after.get(k) == v and v not in ("", None))

            links[rel] = max(cands, key=score)
        else:
            unresolved.append(rel)
    return links, unresolved


def new_stats(title):
    """Счётчики сценария; суффиксы _ip — запись в сам оригинал, _cp — сжатая копия."""
    return dict(
        title=title, files=0, modified=0, untouched=0, outputs=0,
        pairs_ip=0, pairs_cp=0, unreadable=0, dates_only=0,
        lost_ip=0, lost_cp=0, seg_ip=0, seg_cp=0,
        lost=collections.Counter(), changed=collections.Counter(),
        lost_ip_c=collections.Counter(), lost_cp_c=collections.Counter(),
        seg=collections.Counter(), seg_ip_c=collections.Counter(),
        seg_cp_c=collections.Counter(),
        marker_added=0, uc_overwritten=0, date_added=0,
        lost_by_ext=collections.Counter(), examples_ip=[], examples_cp=[],
        modified_examples=[],
    )


def compare_pair(st, kind, before_tags, after_tags, before_segs, after_segs, heic_src, rel):
    """Одна пара «до/после» (kind: 'ip' — оригинал перезаписан, 'cp' — копия)."""
    st[f"pairs_{kind}"] += 1
    td = tag_diff(before_tags, after_tags, heic_src)
    sd = seg_diff(before_segs, after_segs)
    if td is None:
        st["unreadable"] += 1
        return [], [], [], [], False, False
    lost, changed = td["lost"], td["changed"]
    seg_kinds = [s.rsplit(":", 1)[0] for s in (sd or [])]
    st["lost"].update(lost)
    st["changed"].update(changed)
    st[f"lost_{kind}_c"].update(lost)
    st["seg"].update(seg_kinds)
    st[f"seg_{kind}_c"].update(seg_kinds)
    if td["added_dates"]:
        st["date_added"] += 1
    if td["marker_added"]:
        st["marker_added"] += 1
    if td["uc_overwritten"]:
        st["uc_overwritten"] += 1
    if lost or changed:
        st[f"lost_{kind}"] += 1
        st["lost_by_ext"][ext_of(rel)] += 1
    if seg_kinds:
        st[f"seg_{kind}"] += 1
    if lost or changed or seg_kinds:
        ex = st[f"examples_{kind}"]
        if len(ex) < 40:
            ex.append((rel, lost[:6] + [f"~{k}" for k in changed[:3]], seg_kinds[:4]))
    elif td["added_dates"]:
        st["dates_only"] += 1
    return lost, changed, sd, td["added_dates"], td["marker_added"], td["uc_overwritten"]


def compare_scenario(sc, title, sdir, ctx, rows):
    """
    Сравнивает с базой: (а) каждую созданную копию в OUT_SUBDIR и (б) каждый
    оригинал, который CLI переписал на месте (маркер, даты, replace).
    """
    st = new_stats(title)
    st["files"] = len(ctx["base_hash"])
    post_hash = tree_hashes(sdir)
    slot_rels = [r for r in post_hash if not r.startswith(OUT_SUBDIR + os.sep)]
    out_rels = [r for r in post_hash if r.startswith(OUT_SUBDIR + os.sep)]
    st["outputs"] = len(out_rels)
    post_tags = exiftool_tags([os.path.join(sdir, r) for r in slot_rels + out_rels], sc)
    links, unresolved = link_outputs(
        out_rels, list(ctx["base_hash"]), ctx["base_tags"], post_tags, sdir
    )
    out_by_src = collections.defaultdict(list)
    for o, s in links.items():
        out_by_src[s].append(o)

    for rel in ctx["base_hash"]:
        heic_src = ext_of(rel) in (".heic", ".heif")
        orig_changed = post_hash.get(rel) != ctx["base_hash"][rel]
        if orig_changed:
            st["modified"] += 1
            if len(st["modified_examples"]) < 15:
                st["modified_examples"].append(rel)
        else:
            st["untouched"] += 1
        targets = [("cp", o) for o in sorted(out_by_src.get(rel, []))]
        if orig_changed:
            targets.append(("ip", rel))
        for kind, out_rel in targets:
            after_tags = post_tags.get(_norm(os.path.join(sdir, out_rel)))
            after_segs = container_segments(os.path.join(sdir, out_rel))
            lost, changed, sd, dates, marker, uc = compare_pair(
                st, kind, ctx["base_tags"].get(rel), after_tags,
                ctx["base_segs"].get(rel, []), after_segs, heic_src, rel,
            )
            rows.append([
                sc, rel, out_rel, kind, ext_of(rel), ctx["size"][rel],
                int(orig_changed),
                len(lost), ";".join(lost[:40]),
                len(changed), ";".join(changed[:40]),
                ";".join(dates), int(marker), int(uc),
                len(sd) if sd is not None else "",
                ";".join(s.rsplit(":", 1)[0] for s in (sd or [])),
            ])
    st["unresolved"] = unresolved
    st["post_hash"] = post_hash
    return st


def log_tail(name, n=12):
    path = os.path.join(WORK, "logs", name)
    try:
        with open(path, "rb") as f:
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[-n:]


def md_table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def top(counter, n=15):
    return ", ".join(f"`{k}` ×{v}" for k, v in counter.most_common(n)) or "—"


def pct(a, b):
    return f"{(100.0 * a / b):.1f}%" if b else "-"


def main():
    global WORK, EXIFTOOL_PATH
    ap = argparse.ArgumentParser(description="Аудит сохранности метаданных CLI")
    ap.add_argument("--primary", default=r"D:\Docs\Takeout\_unique")
    ap.add_argument("--heic", default=r"D:\docs\FOTO",
                    help="папка HEIC-копий (в --primary их нет); --no-heic отключает")
    ap.add_argument("--no-heic", action="store_true")
    ap.add_argument("--work", default=DEFAULT_WORK)
    ap.add_argument("--exiftool", default=EXIFTOOL)
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--scale", type=float, default=1.0, help="масштаб квот выборки")
    ap.add_argument("--report-name", default="report.md")
    args = ap.parse_args()

    WORK = os.path.abspath(args.work)
    EXIFTOOL_PATH = args.exiftool
    guard_work_dir(WORK)
    sources = [args.primary] + ([] if args.no_heic else [args.heic])
    guard_sources(sources, WORK)
    os.makedirs(os.path.join(WORK, "logs"), exist_ok=True)
    rng = random.Random(args.seed)
    t_start = time.time()

    log("== 1. Листинг исходных папок (только чтение)")
    primary_entries = list_files(args.primary, os.path.join(WORK, "listing_primary.tsv"))
    heic_entries = []
    if not args.no_heic:
        heic_entries = list_files(args.heic, os.path.join(WORK, "listing_heic.tsv"))

    log("== 2. Выборка")
    chosen, _ = build_sample(primary_entries, args.primary, rng, args.scale)
    heic_pool = [
        p for p, s, _ in heic_entries
        if ext_of(p) in (".heic", ".heif") and 100 * 1024 <= s <= 100 * 1024 * 1024
    ]
    heic_chosen = pick_random(heic_pool, max(1, int(HEIC_QUOTA * args.scale)), rng)
    log(f"  основной пул: {len(chosen)}, HEIC: {len(heic_chosen)} (из {len(heic_pool)})")

    log("== 3. Поиск файлов с ICC/XMP/IPTC/MakerNotes/UserComment (чтение)")
    cand_pool = [
        p for p, _, _ in primary_entries
        if ext_of(p) in (".jpg", ".jpeg", ".png") and p not in chosen
    ]
    probe = pick_random(cand_pool, int(RICH_POOL * args.scale), rng)
    probe_tags = exiftool_tags(probe, "probe")
    per_feature = collections.Counter()
    rich_extra = []
    for p in probe:
        for feat in sorted(rich_features(probe_tags.get(_norm(p)) or {})):
            if per_feature[feat] < int(RICH_QUOTA * args.scale):
                per_feature[feat] += 1
                rich_extra.append(p)
                break
    log(f"  добавлено «богатых»: {len(rich_extra)} {dict(per_feature)}")

    log("== 4. Копирование выборки в рабочую папку")
    src_dir = os.path.join(WORK, "src")
    assert_writable_target(src_dir, WORK)
    if os.path.isdir(src_dir):
        shutil.rmtree(src_dir)
    plan = [(args.primary, os.path.relpath(p, args.primary)) for p in sorted(chosen)]
    plan += [(args.primary, os.path.relpath(p, args.primary)) for p in sorted(set(rich_extra))]
    plan += [(args.heic, os.path.join(HEIC_SUBDIR, os.path.relpath(p, args.heic)))
             for p in heic_chosen]
    originals = []  # (original_path, rel, sha256, size, mtime_ns)
    seen = set()
    for i, (root, rel) in enumerate(plan, 1):
        if rel in seen:
            continue
        seen.add(rel)
        inner = rel[len(HEIC_SUBDIR) + 1:] if rel.startswith(HEIC_SUBDIR + os.sep) else rel
        opath = os.path.join(root, inner)
        dst = os.path.join(src_dir, rel)
        assert_writable_target(dst, WORK)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # исходник — только чтение: копия сверяется с ним по SHA-256
        digest = sha256_file(opath)
        st = os.stat(opath)
        shutil.copyfile(opath, dst)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        if sha256_file(dst) != digest:
            raise RuntimeError(f"копия отличается от оригинала: {opath}")
        originals.append((opath, rel, digest, st.st_size, st.st_mtime_ns))
        if i % 200 == 0:
            log(f"  скопировано {i}/{len(plan)}")
    log(f"  всего скопировано: {len(originals)}")
    write_text(
        os.path.join(WORK, "originals.tsv"),
        "original\trel\tsha256\tsize\n"
        + "".join(f"{o}\t{r}\t{h}\t{s}\n" for o, r, h, s, _ in originals),
    )

    log("== 5. Базовые метаданные копий (байтово равны оригиналам)")
    src_rels = tree_files(src_dir)
    tags = exiftool_tags([os.path.join(src_dir, r) for r in src_rels], "base")
    ctx = {
        "src_dir": src_dir,
        "base_hash": {r: sha256_file(os.path.join(src_dir, r)) for r in src_rels},
        "base_tags": {r: tags.get(_norm(os.path.join(src_dir, r))) for r in src_rels},
        "base_segs": {r: container_segments(os.path.join(src_dir, r)) for r in src_rels},
        "size": {r: os.path.getsize(os.path.join(src_dir, r)) for r in src_rels},
    }
    ext_counter = collections.Counter(ext_of(r) for r in src_rels)
    small_counter = sum(1 for r in src_rels if ctx["size"][r] < 100 * 1024)
    feature_counter = collections.Counter()
    for r in src_rels:
        for f in rich_features(ctx["base_tags"][r] or {}):
            feature_counter[f] += 1
    log(f"  расширения: {dict(ext_counter)}; мелкие <100 КБ: {small_counter}")
    log(f"  признаки метаданных в выборке: {dict(feature_counter)}")

    log("== 6. Сценарии (каждый на своей свежей копии)")
    snapshot_cli()
    rows = []
    results = collections.OrderedDict()
    titles = collections.OrderedDict([
        ("copy", "compress -o (копии; оригиналы трогаются для маркера/дат)"),
        ("replace", "compress -r (перезапись оригиналов)"),
        ("dryrun", "compress -n (dry-run)"),
        ("fixdates", "fix-dates (запись дат на месте)"),
    ])

    s = fresh_copy("s_copy")
    run_cli(["compress", s, "-o", os.path.join(s, OUT_SUBDIR)], "copy.log")
    results["copy"] = compare_scenario("copy", titles["copy"], s, ctx, rows)

    rerun_before = tree_hashes(s)
    run_cli(["compress", s, "-o", os.path.join(s, OUT_SUBDIR)], "rerun.log")
    rerun_after = tree_hashes(s)
    rerun_changed = sorted(k for k in set(rerun_before) | set(rerun_after)
                           if rerun_before.get(k) != rerun_after.get(k))

    s = fresh_copy("s_replace")
    run_cli(["compress", s, "-r"], "replace.log")
    results["replace"] = compare_scenario("replace", titles["replace"], s, ctx, rows)

    s = fresh_copy("s_dryrun")
    run_cli(["compress", s, "-n"], "dryrun.log")
    results["dryrun"] = compare_scenario("dryrun", titles["dryrun"], s, ctx, rows)

    s = fresh_copy("s_fixdates")
    run_cli(["fix-dates", s], "fixdates.log")
    results["fixdates"] = compare_scenario("fixdates", titles["fixdates"], s, ctx, rows)

    log("== 7. Контроль целостности исходников (SHA-256 до/после)")
    integrity_bad = []
    for opath, rel, digest, size, mtime_ns in originals:
        try:
            st = os.stat(opath)
            if sha256_file(opath) != digest or st.st_size != size or st.st_mtime_ns != mtime_ns:
                integrity_bad.append(opath)
        except OSError:
            integrity_bad.append(opath)
    log(f"  проверено {len(originals)}, изменено: {len(integrity_bad)}")

    log("== 8. Отчёт")
    tsv = os.path.join(WORK, "results.tsv")
    write_text(tsv, "\t".join([
        "scenario", "src", "target", "kind", "ext", "size", "orig_changed",
        "lost_n", "lost_tags", "changed_n", "changed_tags", "added_dates",
        "marker_added", "uc_overwritten", "lost_segments_n", "lost_segments",
    ]) + "\n" + "".join("\t".join(tsv_escape(c) for c in r) + "\n" for r in rows))

    L = []
    L.append("# Аудит CLI CompressPhotoFast: сохранность метаданных\n")
    L.append(f"Дата: {time.strftime('%Y-%m-%d %H:%M')}, seed {args.seed}, "
             f"время прогона {time.time() - t_start:.0f} с.  "
             f"CLI: `{sys.executable} -m src.cli` (снимок src в `{CLI_RUN_DIR}`), exiftool 13.64.\n")
    L.append("## Целостность исходников\n")
    L.append(f"Проверено {len(originals)} файлов ({args.primary}"
             + ("" if args.no_heic else f" + HEIC из {args.heic}")
             + ") по SHA-256/размеру/mtime до и после прогона: "
             + ("**изменённых нет**.\n" if not integrity_bad else
                f"**ИЗМЕНЕНО {len(integrity_bad)}**: " + "; ".join(integrity_bad[:10]) + "\n"))
    L.append("## Выборка\n")
    L.append(md_table(["Показатель", "Значение"], [
        ["Файлов", len(src_rels)],
        ["По расширениям", ", ".join(f"{k or '(нет)'}: {v}" for k, v in ext_counter.most_common())],
        ["Мелкие <100 КБ", small_counter],
        ["С ICC / XMP / IPTC / Photoshop",
         f"{feature_counter['ICC']} / {feature_counter['XMP']} / "
         f"{feature_counter['IPTC']} / {feature_counter['Photoshop']}"],
        ["С MakerNotes / превью / GPS",
         f"{feature_counter['MakerNotes']} / {feature_counter['Thumbnail']} / {feature_counter['GPS']}"],
        ["С UserComment / предупреждения exiftool",
         f"{feature_counter['UserComment']} / {feature_counter['Warning']}"],
    ]))
    L.append("\nСравнение: теги exiftool (`-G1 -a -u -n -b`, без групп System/ExifTool) "
             "и побайтовые APP/COM-сегменты JPEG, чанки PNG. Допустимые отличия — только "
             "добавленные даты и маркер `UserComment`; потеря или изменение любого другого "
             "тега/сегмента — дефект. «Оригинал» — CLI переписал сам файл, «копия» — "
             "сжатая копия сравнивается с исходником.\n")

    for key, st in results.items():
        L.append(f"## {st['title']}\n")
        L.append(md_table(["Показатель", "Значение"], [
            ["Файлов в дереве", st["files"]],
            ["Оригиналы изменены CLI", f"{st['modified']} ({pct(st['modified'], st['files'])})"],
            ["Оригиналы не тронуты (побайтово)", st["untouched"]],
            ["Создано копий", st["outputs"]],
            ["Сравнено пар: оригинал / копия", f"{st['pairs_ip']} / {st['pairs_cp']}"],
            ["Потеряны или изменены теги: оригинал / копия",
             f"{st['lost_ip']} ({pct(st['lost_ip'], st['pairs_ip'])}) / "
             f"{st['lost_cp']} ({pct(st['lost_cp'], st['pairs_cp'])})"],
            ["Потеряны сегменты (ICC, XMP, JFIF, чанки PNG): оригинал / копия",
             f"{st['seg_ip']} ({pct(st['seg_ip'], st['pairs_ip'])}) / "
             f"{st['seg_cp']} ({pct(st['seg_cp'], st['pairs_cp'])})"],
            ["Только добавлены даты, без потерь", st["dates_only"]],
            ["Добавлен маркер / перезаписан чужой UserComment",
             f"{st['marker_added']} / {st['uc_overwritten']}"],
            ["Нечитаемые exiftool", st["unreadable"]],
        ]))
        if st["lost_by_ext"]:
            L.append("\nПотери по расширению исходника: "
                     + ", ".join(f"{k}: {v}" for k, v in st["lost_by_ext"].most_common()) + "\n")
        L.append("\n**Потерянные теги — оригиналы** (top):\n\n" + top(st["lost_ip_c"]) + "\n")
        L.append("\n**Потерянные теги — копии** (top):\n\n" + top(st["lost_cp_c"]) + "\n")
        L.append("\n**Изменённые теги** (top):\n\n" + top(st["changed"]) + "\n")
        L.append("\n**Потерянные сегменты/чанки — оригиналы**:\n\n" + top(st["seg_ip_c"]) + "\n")
        L.append("\n**Потерянные сегменты/чанки — копии**:\n\n" + top(st["seg_cp_c"]) + "\n")
        for kind, label in (("ip", "оригиналы"), ("cp", "копии")):
            if st[f"examples_{kind}"]:
                L.append(f"\nПримеры ({label}):\n")
                for rel, tg, segs in st[f"examples_{kind}"][:12]:
                    L.append(f"- `{rel}` — {'; '.join(tg) or 'сегменты: ' + '; '.join(segs)}")
                L.append("")
        L.append("\n<details><summary>хвост лога CLI</summary>\n\n```\n"
                 + "\n".join(log_tail(f"{key}.log")) + "\n```\n</details>\n")

    L.append("## Повторный прогон `compress -o` на том же дереве\n")
    L.append(f"Изменилось/добавилось файлов: {len(rerun_changed)}"
             + (": " + "; ".join(rerun_changed[:20]) if rerun_changed else "") + "\n")
    report_path = os.path.join(WORK, args.report_name)
    write_text(report_path, "\n".join(L))
    log(f"  отчёт: {report_path}")
    log(f"  детали: {tsv}")
    return 1 if integrity_bad else 0


if __name__ == "__main__":
    sys.exit(main())
