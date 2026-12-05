r"""
tools/exif_audit_foto.py — аудит сохранности EXIF/дат CLI CompressPhotoFast
на стратифицированной выборке из всего D:\FOTO.

Оригиналы в D:\FOTO только читаются (exiftool, заголовок, копирование); вся работа
с копиями — в рабочей папке вне FOTO (%TEMP%\cpf_exif_audit\exif_audit).
Дополняет tools/exif_audit.py (оттуда берутся exiftool_tags/tag_diff/сегменты/
fresh_copy/run_cli): добавляет стратификацию по камерам и особым случаям EXIF,
защиту корня D:\FOTO и отдельную проверку дат.

Запуск:
  venv-win\Scripts\python.exe -X utf8 -u tools\exif_audit_foto.py
"""

import argparse
import collections
import csv
import hashlib
import json
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import exif_audit as ea  # noqa: E402

FOTO_ROOT = r"D:\FOTO"
REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ESTIMATE = r"D:\FOTO\_cleanup\compress_estimates\estimate_high_q80.csv"
INDEX = r"D:\FOTO\_cleanup\mailru_takeout\foto_index_now.csv"
DAMAGED = r"D:\FOTO\_cleanup\compress_estimates\damaged_files.csv"
DEFAULT_EXIFTOOL = r"D:\FOTO\_cleanup\tools\exiftool\exiftool-13.64_64\exiftool(-k).exe"
CLI_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif"}
HEIC_EXTS = {".heic", ".heif"}
SEED = 20261205
MIN_FREE_GB = 25

# обязательные квоты особых случаев
FEATURE_QUOTA = {
    "ORIENT": 20, "NOEXIF": 30, "PARTIAL_DATES": 30, "NODATES": 20, "GPS": 20,
    "MAKER": 20, "ICC": 15, "XMP": 15, "IPTC": 10, "THUMB": 15, "USERCOMMENT": 15,
    "NONASCII_UC": 8, "EXIF_BIG": 6, "MPF": 10, "PNGEXIF": 15, "FMT_MISMATCH": 10,
    "SMALL": 40, "NOTEF": 40, "SCREENSHOT": 15, "MESSENGER": 20, "TAKEOUT": 15,
    "UNPACKED": 10, "CYRILLIC": 10, "DAMAGE": 10, "ROOT": 10, "WARN": 20,
}
EXT_MIN = {".heic": 80, ".heif": 80, ".png": 80, ".jpeg": 10}
CAMERA_EXT_CAP = 12
YEAR_MIN = 5
MAX_FILE = 48 * 1024 * 1024
PIXEL_DIFF_MAX = 0.05

MAIN_DATES = ["IFD0:ModifyDate", "ExifIFD:DateTimeOriginal", "ExifIFD:CreateDate"]
DATE_GROUPS_SKIP = {"System", "ExifTool", "File", "Composite", "QuickTime", "ICC_Profile"}
DATE_RE = re.compile(r"Date|Time")
EXIF_KINDS = ("APP1-Exif", "PNG-eXIf")
MTIME_TOL_NS = 2 * 10**9

ea.PROTECTED_ROOTS = list(ea.PROTECTED_ROOTS) + [FOTO_ROOT]

WORK = None


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ------------------------------------------------------------------ этап 1


def year_of(path):
    rel = os.path.relpath(path, FOTO_ROOT).split(os.sep)
    return rel[0] if len(rel) > 1 else "(root)"


def bucket_of(size):
    for lim, name in ((100 * 1024, "<100K"), (500 * 1024, "100-500K"),
                      (2 * 1024 * 1024, "0.5-2M"), (10 * 1024 * 1024, "2-10M")):
        if size < lim:
            return name
    return ">10M"


def build_pool(rng, pool_size):
    rows = {}

    def want(p):
        ext = os.path.splitext(p)[1].lower()
        return ext in CLI_EXTS and "\\_cleanup\\" not in p.lower()

    n_est = 0
    with open(ESTIMATE, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            p = r["path"]
            if not want(p):
                continue
            try:
                size = int(r["size_before"])
            except (ValueError, TypeError):
                continue
            rows[p] = dict(path=p, ext=os.path.splitext(p)[1].lower(), size=size,
                           verdict=r.get("verdict", ""), reason=r.get("reason", ""))
            n_est += 1
    with open(INDEX, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            p = r["path"]
            if not want(p) or p in rows:
                continue
            try:
                rows[p] = dict(path=p, ext=os.path.splitext(p)[1].lower(), size=int(r["size"]),
                               verdict="", reason="")
            except ValueError:
                continue
    log(f"  индексы: estimate {n_est}, +полный индекс {len(rows) - n_est}, всего {len(rows)}")
    damaged_text = ""
    if os.path.exists(DAMAGED):
        with open(DAMAGED, encoding="utf-8", errors="replace") as f:
            damaged_text = f.read()

    strata = collections.defaultdict(list)
    for p, r in rows.items():
        r["year"] = year_of(p)
        r["bucket"] = bucket_of(r["size"])
        r["damaged"] = p in damaged_text
        strata[(r["year"], r["ext"], r["bucket"])].append(r)
    keys = sorted(strata)
    for k in keys:
        rng.shuffle(strata[k])
    pool, pos = [], collections.Counter()
    while len(pool) < pool_size and any(pos[k] < len(strata[k]) for k in keys):
        for k in keys:
            if len(pool) >= pool_size:
                break
            if pos[k] >= len(strata[k]):
                continue
            r = strata[k][pos[k]]
            pos[k] += 1
            try:
                st = os.stat(r["path"])
            except OSError:
                continue  # файл перемещён пользователем параллельно
            if not stat.S_ISREG(st.st_mode):
                continue
            r["size"] = st.st_size
            r["mtime_ns"] = st.st_mtime_ns
            pool.append(r)
    log(f"  пул: {len(pool)} файлов, групп {len({r['year'] for r in pool})}, "
        f"{sum(r['size'] for r in pool) / 2**30:.1f} ГБ")
    return pool


def head_info(path):
    """Только чтение: заголовок файла (сегменты JPEG / чанки PNG / сигнатура)."""
    try:
        with open(path, "rb") as f:
            d = f.read(262144)
    except OSError:
        return None
    info = {"exif_len": 0}
    segs = ea.jpeg_segments(d)
    if segs is not None:
        info["exif_len"] = sum(n for k, n, _ in segs if k == "APP1-Exif")
        info["mpf"] = any(k == "APP2-MPF" for k, _, _ in segs)
        info["sig"] = "jpeg"
    elif d[:8] == b"\x89PNG\r\n\x1a\n":
        chunks = ea.png_chunks(d) or []
        info["exif_len"] = sum(n for k, n, _ in chunks if k == "PNG-eXIf")
        info["pngexif"] = any(k == "PNG-eXIf" for k, _, _ in chunks)
        info["sig"] = "png"
    elif len(d) >= 12 and d[4:8] == b"ftyp":
        info["sig"] = "heic"
    else:
        info["sig"] = "other:" + d[:4].hex()
    return info


def exiftool_fast(paths, label, chunk=400):
    """Только имена/текстовые теги (`-fast`, без `-b`): для стратификации пула."""
    out = {}
    for i in range(0, len(paths), chunk):
        part = paths[i:i + chunk]
        args_path = os.path.join(WORK, f"_args_{label}{i // chunk:03d}.txt")
        ea.write_text(args_path, "\n".join(
            ["-j", "-G1", "-a", "-u", "-n", "-fast", "-charset", "filename=utf8"]
            + part + ["-execute"]) + "\n")
        proc = subprocess.run([ea.EXIFTOOL_PATH, "-@", args_path], capture_output=True)
        if proc.returncode != 0 and not proc.stdout:
            raise RuntimeError(f"exiftool failed: {proc.stderr[:500]}")
        for rec in json.loads(proc.stdout.decode("utf-8", errors="replace")):
            src = rec.pop("SourceFile", None)
            if src is not None:
                out[ea._norm(src)] = rec
        log(f"  exiftool[{label}]: {min(i + chunk, len(paths))}/{len(paths)}")
    return out


def exiftool_full(paths, label, chunk=200):
    """Все теги (кроме System/ExifTool) без `-b`: бинарные значения exiftool выдаёт
    заглушкой с размером — на ПК мало ОЗУ, `-b` на большом блобе исчерпывает память.
    Байты ICC/XMP/IPTC сверяются отдельно по хэшу сегментов."""
    out = {}
    for i in range(0, len(paths), chunk):
        part = paths[i:i + chunk]
        args_path = os.path.join(WORK, f"_args_{label}{i // chunk:03d}.txt")
        ea.write_text(args_path, "\n".join(
            ["-j", "-G1", "-a", "-u", "-n", "-charset", "filename=utf8"]
            + part + ["-execute"]) + "\n")
        proc = subprocess.run([ea.EXIFTOOL_PATH, "-@", args_path], capture_output=True)
        if proc.returncode != 0 and not proc.stdout:
            raise RuntimeError(f"exiftool failed: {proc.stderr[:500]}")
        for rec in json.loads(proc.stdout.decode("utf-8", errors="replace")):
            src = rec.pop("SourceFile", None)
            if src is not None:
                out[ea._norm(src)] = rec
        log(f"  exiftool[{label}]: {min(i + chunk, len(paths))}/{len(paths)}")
    return out


exiftool_chunks = exiftool_full


CLI_WORKERS = 2
CLI_RUNNER = r"""
import os, sys
os.cpu_count = lambda: int(os.environ.get("CPF_AUDIT_WORKERS", "2"))
sys.path.insert(0, os.getcwd())
if __name__ == "__main__":  # дочерние воркеры (spawn) импортируют файл снова — без запуска cli
    sys.argv = ["cli"] + sys.argv[1:]
    from src.cli import cli
    cli()
"""


def write_cli_runner():
    """Обёртка над снимком CLI: только ограничение числа воркеров (на ПК 7 ГБ ОЗУ)."""
    path = os.path.join(WORK, "cli_run.py")
    ea.write_text(path, CLI_RUNNER)
    return path


def run_cli(args, log_name):
    """Как ea.run_cli, но через обёртку с ограничением воркеров."""
    log_path = os.path.join(WORK, "logs", log_name)
    ea.assert_writable_target(log_path, WORK)
    # журнал CLI — отдельный файл: если направить его туда же, куда и stdout, две записи
    # по разным дескрипторам затирают строки друг друга (потеря строк на больших прогонах)
    journal = log_path.replace(".log", "_journal.log")
    args = [journal if a == log_path else a for a in args]
    for a in args:
        if "compressphotofast" in a.lower():
            raise RuntimeError("рабочий путь содержит CompressPhotoFast: " + a)
    env = dict(os.environ, CPF_AUDIT_WORKERS=str(CLI_WORKERS), PYTHONIOENCODING="utf-8")
    t0 = time.time()
    with open(log_path, "wb") as lf:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", os.path.join(WORK, "cli_run.py"), *args, "-y"],
            cwd=ea.CLI_RUN_DIR, stdout=lf, stderr=subprocess.STDOUT, env=env, stdin=subprocess.DEVNULL)
    log(f"  cli {log_name}: exit={proc.returncode}, {time.time() - t0:.0f} с")
    return proc.returncode


def pick_tag(tags, suffix):
    for k, v in (tags or {}).items():
        if k.endswith(":" + suffix) and k.split(":", 1)[0] != "Composite":
            return str(v).strip("\x00 ").strip()
    return ""


def file_features(r, tags, hinfo):
    tags = tags or {}
    hinfo = hinfo or {}
    f = set()
    ext = r["ext"]
    groups = collections.Counter(k.split(":", 1)[0] for k in tags)
    has_exif = hinfo.get("exif_len", 0) > 0 or any(
        g.startswith(("IFD", "ExifIFD")) for g in groups)
    n_dates = sum(1 for t in MAIN_DATES if tags.get(t))
    orient = pick_tag(tags, "Orientation")
    uc = pick_tag(tags, "UserComment")
    pl = r["path"].lower()
    if has_exif:
        if orient and str(orient) != "1":
            f.add("ORIENT")
        if n_dates in (1, 2):
            f.add("PARTIAL_DATES")
        elif n_dates == 0 and ext not in HEIC_EXTS:
            f.add("NODATES")
    else:
        f.add("NOEXIF")
    if any(k.startswith("GPS:") and k.endswith(("Latitude", "Longitude")) for k in tags):
        f.add("GPS")
    for feat, group in (("MAKER", "MakerNotes"), ("ICC", "ICC_Profile"), ("XMP", "XMP"),
                        ("IPTC", "IPTC"), ("THUMB", "IFD1")):
        if groups.get(group):
            f.add(feat)
    if uc:
        f.add("USERCOMMENT")
        if any(ord(c) > 127 for c in uc):
            f.add("NONASCII_UC")
    if hinfo.get("exif_len", 0) > 55000:
        f.add("EXIF_BIG")
    if hinfo.get("mpf"):
        f.add("MPF")
    if hinfo.get("pngexif"):
        f.add("PNGEXIF")
    sig = hinfo.get("sig", "")
    if (ext in (".jpg", ".jpeg") and sig != "jpeg") or (ext == ".png" and sig != "png") \
            or (ext in HEIC_EXTS and sig != "heic"):
        f.add("FMT_MISMATCH")
    if r["size"] < 100 * 1024:
        f.add("SMALL")
    if r.get("reason") == "not_efficient":
        f.add("NOTEF")
    if "screenshot" in pl:
        f.add("SCREENSHOT")
    if any(s in pl for s in ("\\whatsapp", "\\telegram", "\\vk", "mmexport")):
        f.add("MESSENGER")
    if "takeout" in pl:
        f.add("TAKEOUT")
    if "_unpacked" in pl:
        f.add("UNPACKED")
    if any("\u0400" <= c <= "\u04ff" for c in r["path"]):
        f.add("CYRILLIC")
    if r.get("damaged"):
        f.add("DAMAGE")
    if r["year"] == "(root)":
        f.add("ROOT")
    if "ExifTool:Warning" in tags:
        f.add("WARN")
    return f


# ------------------------------------------------------------------ этап 2


def build_sample(pool, feats, rng, sample_size, max_bytes):
    by_path = {r["path"]: r for r in pool}
    chosen, order, total = set(), [], [0]

    def fits(p):
        return by_path[p]["size"] <= MAX_FILE and total[0] + by_path[p]["size"] <= max_bytes

    def take(paths, n):
        if n <= 0:
            return
        cands = sorted(p for p in set(paths) if p not in chosen and fits(p))
        for p in (rng.sample(cands, n) if len(cands) > n else cands):
            chosen.add(p)
            order.append(p)
            total[0] += by_path[p]["size"]

    for feat, quota in FEATURE_QUOTA.items():
        take([r["path"] for r in pool if feat in feats[r["path"]]], quota)
    log(f"  после квот особых случаев: {len(chosen)}")
    for ext, quota in EXT_MIN.items():
        take([r["path"] for r in pool if r["ext"] == ext and r["size"] >= 100 * 1024],
             quota - sum(1 for p in chosen if by_path[p]["ext"] == ext))
    for cam in sorted({r["cam"] for r in pool}):
        take([r["path"] for r in pool if r["cam"] == cam], 1)
    for y in sorted({r["year"] for r in pool}):
        take([r["path"] for r in pool if r["year"] == y], YEAR_MIN)
    strata = collections.defaultdict(list)
    for r in pool:
        strata[(r["cam"], r["ext"])].append(r["path"])
    for k in strata:
        rng.shuffle(strata[k])
    pos = collections.Counter()
    keys = sorted(strata)
    while len(chosen) < sample_size and any(pos[k] < min(len(strata[k]), CAMERA_EXT_CAP) for k in keys):
        progressed = False
        for k in keys:
            if len(chosen) >= sample_size:
                break
            if pos[k] >= min(len(strata[k]), CAMERA_EXT_CAP):
                continue
            p = strata[k][pos[k]]
            pos[k] += 1
            progressed = True
            if p not in chosen and fits(p):
                chosen.add(p)
                order.append(p)
                total[0] += by_path[p]["size"]
        if not progressed:
            break
    final = [by_path[p] for p in order if p in chosen]
    cams = collections.Counter(r["cam"] for r in final)
    log(f"  выборка: {len(final)} файлов, {total[0] / 2**30:.2f} ГБ, камер {len(cams)}, "
        f"лет {len({r['year'] for r in final})}")
    return final


# ------------------------------------------------------------- копирование


def copy_sample(sample):
    src_dir = os.path.join(WORK, "src")
    ea.assert_writable_target(src_dir, WORK)
    if os.path.isdir(src_dir):
        shutil.rmtree(src_dir)
    originals = []
    skipped = 0
    for i, r in enumerate(sample, 1):
        rel = os.path.relpath(r["path"], FOTO_ROOT)
        if "compressphotofast" in rel.lower():
            raise RuntimeError("путь содержит CompressPhotoFast: " + rel)
        dst = os.path.join(src_dir, rel)
        ea.assert_writable_target(dst, WORK)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            # исходник — только чтение: копия сверяется с ним по SHA-256
            digest = ea.sha256_file(r["path"])
            st = os.stat(r["path"])
            shutil.copyfile(r["path"], dst)
        except OSError as e:
            skipped += 1  # пользователь переместил файл после составления пула
            log(f"  пропущен (недоступен): {rel} — {e.__class__.__name__}")
            continue
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        if ea.sha256_file(dst) != digest:
            raise RuntimeError("копия отличается от оригинала: " + r["path"])
        originals.append((r["path"], rel, digest, st.st_size, st.st_mtime_ns))
        if i % 100 == 0:
            log(f"  скопировано {i}/{len(sample)}")
    ea.write_text(
        os.path.join(WORK, "originals.tsv"),
        "original\trel\tsha256\tsize\tmtime_ns\n"
        + "".join(f"{o}\t{r}\t{h}\t{s}\t{m}\n" for o, r, h, s, m in originals),
    )
    log(f"  всего скопировано: {len(originals)}, пропущено недоступных: {skipped}")
    return src_dir, originals


# --------------------------------------------------------------- картинки

try:
    from PIL import Image, ImageOps
    import pillow_heif
    try:
        pillow_heif.register_heif_opener()
    except AttributeError:
        pillow_heif.register_opener()
    PIL_OK = True
except Exception as e:  # pragma: no cover
    PIL_OK = False
    _PIL_ERR = str(e)


def thumb(path, transpose=True):
    """(w, h после Orientation, 32×32 grayscale) либо ('ERR', сообщение).
    Для HEIC-исходника transpose=False: декодер уже применяет поворот контейнера."""
    if not PIL_OK:
        return None
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im) if transpose else im
            wh = im.size
            g = im.convert("L").resize((32, 32), Image.BOX)
            return (wh, list(g.getdata()))
    except Exception as e:
        return ("ERR", f"{type(e).__name__}: {str(e)[:80]}")


def thumb_cmp(a, b, heic_src=False, disp=None):
    """'' | PIXEL_DECODE_ERR | PIXEL_SIZE_MISMATCH | PIXEL_DIFF:x.
    heic_src: b уже показан с учётом Orientation; ожидаемый размер — как показывает
    исходник (File:ImageWidth/Height, поворот контейнера применён)."""
    if a is None or b is None:
        return "PIXEL_SKIPPED"
    if a[0] == "ERR" or b[0] == "ERR":
        return "PIXEL_DECODE_ERR" + (f" (src {a[1]})" if a[0] == "ERR" else f" (out {b[1]})")
    if heic_src:
        if disp and tuple(disp) != b[0]:
            return f"PIXEL_SIZE_MISMATCH shown {tuple(disp)}->{b[0]}"
    elif a[0] != b[0]:
        return f"PIXEL_SIZE_MISMATCH {a[0]}->{b[0]}"
    d = sum(abs(x - y) for x, y in zip(a[1], b[1])) / (32 * 32 * 255.0)
    return "" if d <= PIXEL_DIFF_MAX else f"PIXEL_DIFF:{d:.3f}"


HEIC_CONTAINER_GROUPS = {"Meta"}
OFFSET_RE = re.compile(r"(Offset|Start|Length)$")
BIN_TAGS = ["-ThumbnailImage", "-PreviewImage", "-MakerNoteAll", "-JpgFromRaw", "-JpgFromRaw2"]


def binary_hashes(paths, label):
    """SHA-256 бинарных значений (превью, MakerNote) — только выбранные теги с -b."""
    out = {}
    for i in range(0, len(paths), 200):
        part = paths[i:i + 200]
        args_path = os.path.join(WORK, f"_args_{label}{i // 200:03d}.txt")
        ea.write_text(args_path, "\n".join(
            ["-j", "-G1", "-a", "-n", "-b", "-charset", "filename=utf8", *BIN_TAGS]
            + part + ["-execute"]) + "\n")
        proc = subprocess.run([ea.EXIFTOOL_PATH, "-@", args_path], capture_output=True)
        if proc.returncode != 0 and not proc.stdout:
            raise RuntimeError(f"exiftool failed: {proc.stderr[:500]}")
        for rec in json.loads(proc.stdout.decode("utf-8", errors="replace")):
            src = rec.pop("SourceFile", None)
            if src is not None:
                out[ea._norm(src)] = {
                    k: hashlib.sha256(str(v).encode("utf-8")).hexdigest()[:16]
                    for k, v in rec.items()
                    if not k.startswith(("System:", "ExifTool:"))}
    return out


# ------------------------------------------------------------------ даты


def is_date_key(k):
    if ":" not in k:
        return False
    g, n = k.split(":", 1)
    return g not in DATE_GROUPS_SKIP and DATE_RE.search(n) is not None and not n.startswith("0x")


def date_check(before, after, heic_src):
    """[(тег, статус, до, после)]; статус KEPT / ADDED / LOST_DATE / CHANGED_DATE."""
    before, after, rows = before or {}, after or {}, []
    if heic_src:
        src_dates = {str(v)[:10] for k, v in before.items() if is_date_key(k) and v}
        after_dates = [str(v)[:10] for k, v in after.items() if k in MAIN_DATES and v]
        for k in MAIN_DATES:
            if after.get(k):
                if not src_dates:
                    rows.append((k, "ADDED", "", after[k]))
                else:
                    ok = str(after[k])[:10] in src_dates
                    rows.append((k, "KEPT" if ok else "CHANGED_DATE", "", after[k]))
        if not after_dates:
            rows.append(("ExifIFD:DateTimeOriginal", "LOST_DATE",
                         ";".join(sorted(src_dates))[:60], ""))
        return rows
    for k in sorted({k for k in list(before) + list(after) if is_date_key(k)}):
        b, a = before.get(k), after.get(k)
        if b and a == b:
            rows.append((k, "KEPT", b, a))
        elif b and a is None:
            rows.append((k, "LOST_DATE", b, ""))
        elif b and a != b:
            rows.append((k, "CHANGED_DATE", b, a))
        elif not b and a:
            rows.append((k, "ADDED", "", a))
    return rows


# ------------------------------------------------------------ лог CLI / пары


def parse_cli_log(log_path, sdir):
    """{normcase(исходник): [rel пути копий]} из строк COMPRESSED ... -> путь."""
    links = collections.defaultdict(list)
    statuses = collections.Counter()
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return links, statuses
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        statuses[parts[0]] += 1
        if parts[0] != "COMPRESSED":
            continue
        m = re.search(r"-> (.+)$", line)
        if not m:
            continue
        saved = m.group(1).strip()
        src = parts[1]
        if not os.path.isabs(saved):
            saved = os.path.join(sdir, saved)
        if not os.path.isabs(src):
            src = os.path.join(sdir, src)
        links[ea._norm(src)].append(os.path.relpath(saved, sdir))
    return links, statuses


def segs_of(path):
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    s = ea.jpeg_segments(data)
    return s if s is not None else ea.png_chunks(data)


def scenario_dir(key):
    return os.path.join(WORK, "s_" + key)


def short(tag):
    """Имя тега без группы; ключи без ':' (напр. '<unreadable>') — как есть."""
    return tag.split(":", 1)[1] if ":" in tag else tag


def new_stats():
    return dict(pairs_cp=0, pairs_ip=0, tag_bad=0, date_bad=0, date_bad_ip=0, added=0, seg_bad=0,
                pix_bad=0, mtime_bad=0, ip_nonexif=0, unreadable=0, container=0, embedded_bad=0,
                lost=collections.Counter(),
                changed=collections.Counter(), seg=collections.Counter(),
                lost_by_cam=collections.Counter(), out_bytes_before=0, out_bytes_after=0,
                examples=collections.defaultdict(list), skipped_dates=collections.Counter())


def compare_scenario(key, sdir, out_prefix, ctx, rows, date_rows, statuses):
    st = new_stats()
    post_hash = ea.tree_hashes(sdir)
    slot_rels = [r for r in post_hash if not r.startswith(out_prefix)]
    out_rels = [r for r in post_hash if r.startswith(out_prefix)]
    st["outputs"] = len(out_rels)
    st["modified"] = sum(1 for r in slot_rels if post_hash.get(r) != ctx["base_hash"].get(r))
    st["new_slots"] = sum(1 for r in slot_rels if r not in ctx["base_hash"])
    post_tags = exiftool_chunks([os.path.join(sdir, r) for r in slot_rels + out_rels], f"post_{key}")
    post_bin = binary_hashes([os.path.join(sdir, r) for r in slot_rels + out_rels], f"bin_{key}")
    links, st["cli"] = parse_cli_log(os.path.join(WORK, "logs", key + "_journal.log"), sdir)
    linked_outs = {o for v in links.values() for o in v}
    for o in out_rels:
        if o in linked_outs:
            continue
        fb, _ = ea.link_outputs([o], slot_rels, ctx["base_tags"], post_tags, sdir)
        for oo, s in fb.items():
            links[ea._norm(os.path.join(sdir, s))].append(oo)
    out_by_src = collections.defaultdict(list)
    for s_norm, outs in links.items():
        for o in outs:
            if o in post_hash:
                out_by_src[s_norm].append(o)

    for rel in sorted(ctx["base_hash"]):
        heic_src = ea.ext_of(rel) in HEIC_EXTS
        # ключи связок в normcase (Windows): relpath от normcase-пути даёт нижний регистр
        targets = [("cp", o) for o in sorted(out_by_src.get(ea._norm(os.path.join(sdir, rel)), []))]
        if post_hash.get(rel) != ctx["base_hash"][rel]:
            targets.append(("ip", rel))
        for kind, out_rel in targets:
            out_path = os.path.join(sdir, out_rel)
            st[f"pairs_{kind}"] += 1
            after_tags = post_tags.get(ea._norm(out_path))
            td = ea.tag_diff(ctx["base_tags"][rel], after_tags, heic_src)
            if td is None:
                st["unreadable"] += 1
                td = dict(lost=["<unreadable>"], changed=[], added_dates=[], marker_added=False,
                          uc_overwritten=False)
            sd = ea.seg_diff(ctx["base_segs"][rel], ea.container_segments(out_path))
            lost, changed, segs = td["lost"], td["changed"], [s.rsplit(":", 1)[0] for s in (sd or [])]
            if heic_src:
                # служебные теги контейнера HEIF (какой элемент главный) не переносятся в JPEG
                container = [k for k in lost if k.split(":", 1)[0] in HEIC_CONTAINER_GROUPS]
                lost = [k for k in lost if k not in container]
                st["container"] += len(container)
            # побайтовая сверка встроенных превью/MakerNote: если байты те же, сдвиг Offset — не потеря
            embedded_bad = ctx["bin"][rel] != post_bin.get(ea._norm(out_path), {})
            if not embedded_bad:
                changed = [k for k in changed if not OFFSET_RE.search(short(k))]
            dc = date_check(ctx["base_tags"][rel], after_tags, heic_src)
            bad_dates = [d for d in dc if d[1] in ("LOST_DATE", "CHANGED_DATE")]
            added = [d for d in dc if d[1] == "ADDED"]
            try:
                m_ok = abs(os.stat(out_path).st_mtime_ns - ctx["mtime"][rel]) <= MTIME_TOL_NS
            except OSError:
                m_ok = False
            mtime_bad = not m_ok
            pix = thumb_cmp(ctx["thumb"][rel], thumb(out_path), heic_src, ctx["disp"][rel])
            strict = ""
            if kind == "ip" and key != "replace":
                b, a = segs_of(os.path.join(ctx["src_dir"], rel)), segs_of(out_path)
                rest = lambda s: [x for x in (s or []) if x[0] not in EXIF_KINDS]
                strict = "OK" if rest(b) == rest(a) else "IP_NONEXIF_CHANGED"
            if kind == "cp":
                st["out_bytes_before"] += ctx["size"][rel]
                st["out_bytes_after"] += os.path.getsize(out_path)
            flags = []
            if lost or changed:
                flags.append("TAGS")
                st["tag_bad"] += 1
                st["lost_by_cam"][ctx["cam"][rel]] += 1
            if embedded_bad:
                flags.append("EMBEDDED")
                st["embedded_bad"] += 1
            if bad_dates:
                flags.append("DATES")
                st["date_bad"] += 1
                st["date_bad_ip"] += kind == "ip"
            if segs:
                flags.append("SEGMENTS")
                st["seg_bad"] += 1
            if pix:
                flags.append("PIXEL")
                st["pix_bad"] += 1
            if mtime_bad:
                flags.append("MTIME")
                st["mtime_bad"] += 1
            if strict == "IP_NONEXIF_CHANGED":
                flags.append("IP_NONEXIF")
                st["ip_nonexif"] += 1
            if added:
                st["added"] += 1
            st["lost"].update(lost)
            st["changed"].update(changed)
            st["seg"].update(segs)
            for d in dc:
                if d[1] != "KEPT":
                    date_rows.append([key, rel, out_rel, kind, ctx["cam"][rel], d[0], d[1], d[2], d[3]])
                    if d[1] == "ADDED" and len(st["examples"]["ADDED"]) < 25:
                        st["examples"]["ADDED"].append((rel, d[0], d[3]))
            for fl in flags:
                if len(st["examples"][fl]) < 30:
                    st["examples"][fl].append(
                        (rel, out_rel, lost[:4], [f"~{k}" for k in changed[:4]],
                         [f"{short(d[0])} {d[1]} {d[2]}->{d[3]}" for d in bad_dates[:3]],
                         segs[:4], pix, strict))
            rows.append([
                key, rel, out_rel, kind, ctx["cam"][rel], ea.ext_of(rel), ctx["size"][rel],
                int(kind == "ip"), len(lost), ";".join(lost[:40]),
                len(changed), ";".join(changed[:40]), len(bad_dates),
                ";".join(f"{d[0]}={d[3]}" for d in added), int(td["marker_added"]),
                int(td["uc_overwritten"]), len(sd) if sd is not None else "",
                ";".join(segs), pix, int(mtime_bad), strict, ";".join(flags),
            ])
    return st


# ------------------------------------------------------------------ отчёт


def md_table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in r) + " |")
    return "\n".join(out)


def top(counter, n=15):
    return ", ".join(f"`{k}` ×{v}" for k, v in counter.most_common(n)) or "—"


def main():
    global WORK
    ap = argparse.ArgumentParser(description="Аудит EXIF/дат CLI на выборке из D:\\FOTO")
    ap.add_argument("--work", default=ea.DEFAULT_WORK)
    ap.add_argument("--exiftool", default=DEFAULT_EXIFTOOL)
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--pool-size", type=int, default=8000)
    ap.add_argument("--sample-size", type=int, default=800)
    ap.add_argument("--max-gb", type=float, default=8.0)
    ap.add_argument("--resume", action="store_true",
                    help="переиспользовать pool_meta.json (этапы 1-2 пропускаются)")
    ap.add_argument("--reports-dir", default=os.path.join(REPO_DIR, "reports"))
    args = ap.parse_args()

    WORK = os.path.abspath(args.work)
    ea.WORK = WORK
    ea.EXIFTOOL_PATH = args.exiftool
    ea.guard_work_dir(WORK)
    os.makedirs(os.path.join(WORK, "logs"), exist_ok=True)
    free = shutil.disk_usage(WORK).free
    log(f"  рабочая папка: {WORK}, свободно {free / 2**30:.0f} ГБ")
    if free < MIN_FREE_GB * 2**30:
        sys.exit(f"ОТКАЗ: на рабочем диске мало места ({free / 2**30:.0f} ГБ < {MIN_FREE_GB})")
    rng = random.Random(args.seed)
    t_start = time.time()

    meta_path = os.path.join(WORK, "pool_meta.json")
    if args.resume and os.path.exists(meta_path):
        log("== 1-2. Пул и метаданные взяты из pool_meta.json (--resume)")
        with open(meta_path, encoding="utf-8") as f:
            saved = json.load(f)
        pool = saved["pool"]
        feats = {k: set(v) for k, v in saved["feats"].items()}
    else:
        log("== 1. Кандидатный пул из индексов (дерево не обходится)")
        pool = build_pool(rng, args.pool_size)
        log("== 2. Метаданные пула: exiftool + заголовки (оригиналы только читаются)")
        tags = exiftool_fast([r["path"] for r in pool], "pool")
        for i, r in enumerate(pool, 1):
            r["tags"] = tags.get(ea._norm(r["path"]), {})
            r["hinfo"] = head_info(r["path"])
            r["cam"] = (pick_tag(r["tags"], "Make") + "|" + pick_tag(r["tags"], "Model")) or "(no make/model)"
            if i % 1000 == 0:
                log(f"  заголовки {i}/{len(pool)}")
        feats = {r["path"]: file_features(r, r["tags"], r["hinfo"]) for r in pool}
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"args": vars(args), "pool": pool,
                       "feats": {k: sorted(v) for k, v in feats.items()}}, f, ensure_ascii=False)
    pool_cam = collections.Counter(r["cam"] for r in pool)
    log(f"  камер в пуле: {len(pool_cam)}; top: {pool_cam.most_common(8)}")

    log("== 3. Выборка")
    sample = build_sample(pool, feats, rng, args.sample_size, int(args.max_gb * 2**30))

    log("== 4. Копирование выборки (SHA-256 копии = оригинала)")
    src_dir, originals = copy_sample(sample)

    log("== 5. База: теги/сегменты/превью копий")
    src_rels = ea.tree_files(src_dir)
    if sorted(src_rels) != sorted(r[1] for r in originals):
        sys.exit("ОТКАЗ: дерево копий не совпадает со списком оригиналов")
    base_full = exiftool_chunks([os.path.join(src_dir, r) for r in src_rels], "base")
    binary_hashes_cache = binary_hashes([os.path.join(src_dir, r) for r in src_rels], "bin_base")
    rel_cam = {os.path.relpath(r["path"], FOTO_ROOT): r["cam"] for r in sample}
    ctx = {
        "src_dir": src_dir,
        "base_hash": {r: ea.sha256_file(os.path.join(src_dir, r)) for r in src_rels},
        "base_tags": {r: base_full.get(ea._norm(os.path.join(src_dir, r))) for r in src_rels},
        "base_segs": {r: ea.container_segments(os.path.join(src_dir, r)) for r in src_rels},
        "size": {r: os.path.getsize(os.path.join(src_dir, r)) for r in src_rels},
        "mtime": {r: os.stat(os.path.join(src_dir, r)).st_mtime_ns for r in src_rels},
        "thumb": {r: thumb(os.path.join(src_dir, r), transpose=ea.ext_of(r) not in HEIC_EXTS)
                  for r in src_rels},
        # как исходник показывается просмотрщиком (exiftool применяет поворот контейнера HEIC)
        "disp": {r: ((base_full.get(ea._norm(os.path.join(src_dir, r))) or {}).get("File:ImageWidth"),
                     (base_full.get(ea._norm(os.path.join(src_dir, r))) or {}).get("File:ImageHeight"))
                 for r in src_rels},
        "bin": {r: binary_hashes_cache.get(ea._norm(os.path.join(src_dir, r)), {})
                for r in src_rels},
        "cam": rel_cam,
    }
    if not PIL_OK:
        log(f"  Pillow недоступен, пиксели не проверяются: {_PIL_ERR}")

    log("== 6. Сценарии (каждый на своей свежей копии)")
    ea.snapshot_cli()
    write_cli_runner()
    log(f"  воркеры CLI ограничены: {CLI_WORKERS} (ОЗУ ПК 7 ГБ)")
    rows, date_rows, statuses = [], [], {}
    results = collections.OrderedDict()

    def run(key, cli_args, out_prefix):
        s = ea.fresh_copy("s_" + key)
        log_path = os.path.join(WORK, "logs", key + ".log")
        run_cli([*cli_args, "--log-file", log_path], key + ".log")
        return s

    t = ("compress", "-q", "medium")
    s = run("default", ["compress", scenario_dir("default"), *t[1:]], "CompressPhotoFast" + os.sep)
    results["default"] = compare_scenario("default", s, "CompressPhotoFast" + os.sep, ctx, rows,
                                           date_rows, statuses)
    before = ea.tree_hashes(s)
    run_cli(["compress", s, "-q", "medium", "--log-file",
                os.path.join(WORK, "logs", "rerun.log")], "rerun.log")
    after = ea.tree_hashes(s)
    rerun_changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    shutil.rmtree(s)

    s = run("copy_o", ["compress", scenario_dir("copy_o"), "-o",
                       os.path.join(scenario_dir("copy_o"), "_out"), *t[1:]], "_out" + os.sep)
    results["copy_o"] = compare_scenario("copy_o", s, "_out" + os.sep, ctx, rows, date_rows, statuses)
    shutil.rmtree(s)

    s = run("replace", ["compress", scenario_dir("replace"), "-r", *t[1:]], "CompressPhotoFast" + os.sep)
    results["replace"] = compare_scenario("replace", s, "CompressPhotoFast" + os.sep, ctx, rows,
                                           date_rows, statuses)
    shutil.rmtree(s)

    s = run("dryrun", ["compress", scenario_dir("dryrun"), "-n", *t[1:]], "CompressPhotoFast" + os.sep)
    results["dryrun"] = compare_scenario("dryrun", s, "CompressPhotoFast" + os.sep, ctx, rows,
                                          date_rows, statuses)
    shutil.rmtree(s)

    log("== 7. Целостность оригиналов (SHA-256/размер/mtime до и после)")
    integrity_bad = []
    for opath, rel, digest, size, mtime_ns in originals:
        try:
            st = os.stat(opath)
            if ea.sha256_file(opath) != digest or st.st_size != size or st.st_mtime_ns != mtime_ns:
                integrity_bad.append(opath)
        except OSError:
            integrity_bad.append(opath)
    log(f"  проверено {len(originals)}, изменено: {len(integrity_bad)}")

    log("== 8. Отчёт")
    ea.write_text(os.path.join(WORK, "results.tsv"), "\t".join([
        "scenario", "src", "target", "kind", "camera", "ext", "size", "orig_changed", "lost_n",
        "lost_tags", "changed_n", "changed_tags", "bad_dates_n", "added_dates", "marker_added",
        "uc_overwritten", "lost_segments_n", "lost_segments", "pixel", "mtime_changed",
        "ip_nonexif", "flags"]) + "\n"
        + "".join("\t".join(ea.tsv_escape(c) for c in r) + "\n" for r in rows))
    ea.write_text(os.path.join(WORK, "dates_check.csv"), "scenario;src;target;kind;camera;tag;status;"
                    "before;after\n" + "".join(";".join(ea.tsv_escape(c).replace(";", ",") for c in r)
                                               + "\n" for r in date_rows))

    ext_c = collections.Counter(ea.ext_of(r) for r in src_rels)
    cam_c = collections.Counter(ctx["cam"][r] for r in src_rels)
    year_c = collections.Counter(r.split(os.sep)[0] for r in src_rels)
    feat_c = collections.Counter()
    for r in sample:
        feat_c.update(feats[r["path"]])
    feat_pool = collections.Counter()
    for p in feats:
        feat_pool.update(feats[p])
    n_date_tags = sum(1 for r in src_rels for t in MAIN_DATES if (ctx["base_tags"][r] or {}).get(t))

    L = ["# Аудит CLI CompressPhotoFast на выборке из D:\\FOTO: EXIF и даты\n"]
    L.append(f"Дата: {time.strftime('%Y-%m-%d %H:%M')}; seed {args.seed}; пул {len(pool)}, "
             f"выборка {len(src_rels)} файлов; время {time.time() - t_start:.0f} с. "
             f"CLI — снимок src, `python -m src.cli`, качество medium (70). "
             f"Эталон — exiftool 13.64 (`-G1 -a -u -n -b`) и побайтовые сегменты JPEG/чанки PNG.\n")
    L.append("## Целостность оригиналов\n")
    L.append(f"{len(originals)} исходников в D:\\FOTO сверены по SHA-256, размеру и mtime до и после "
             + ("всех прогонов: **изменений нет**.\n" if not integrity_bad
                else f"**ИЗМЕНЕНО {len(integrity_bad)}**: " + "; ".join(integrity_bad[:10]) + "\n"))
    L.append("## Состав выборки\n")
    L.append(md_table(["Показатель", "Значение"], [
        ["Расширения", ", ".join(f"{k}: {v}" for k, v in ext_c.most_common())],
        ["Камеры (Make|Model)", f"{len(cam_c)}"],
        ["Годы", ", ".join(f"{k}: {v}" for k, v in sorted(year_c.items()))],
        ["Файлов с EXIF-датами (хотя бы один из 3 основных)", n_date_tags],
        ["Объём, ГБ", f"{sum(ctx['size'].values()) / 2**30:.2f}"],
    ]))
    L.append("\n**Камеры в выборке** (в пуле / в выборке):\n")
    L.append(md_table(["Make|Model", "в пуле", "в выборке"],
                      [[c, pool_cam[c], cam_c[c]] for c, _ in cam_c.most_common(60)]))
    L.append("\n**Особые случаи** (в пуле / в выборке):\n")
    L.append(md_table(["Случай", "в пуле", "в выборке"],
                      [[k, feat_pool.get(k, 0), feat_c.get(k, 0)] for k in FEATURE_QUOTA]))
    L.append("\nСтатусы: пара «копия» — сжатая копия против исходника; пара «оригинал» — сам файл "
             "после записи в него маркера/дат или замены. Допустимые отличия — только добавленный "
             "маркер `UserComment` и добавленные даты; LOSS/CHANGE любого тега или даты — дефект.\n")

    titles = {"default": "1. `compress` (обычный: копии плоско в CompressPhotoFast/)",
              "copy_o": "2. `compress -o` (копии в отдельную папку)",
              "replace": "3. `compress -r` (замена оригинала)",
              "dryrun": "4. `compress -n` (dry-run)"}
    for key, st in results.items():
        L.append(f"## {titles[key]}\n")
        L.append(md_table(["Показатель", "Значение"], [
            ["Строки журнала CLI", ", ".join(f"{k}: {v}" for k, v in sorted(st["cli"].items())) or "—"],
            ["Создано копий", st["outputs"]],
            ["Файлы дерева, изменённые CLI", st["modified"]],
            ["Пар: копия / оригинал", f"{st['pairs_cp']} / {st['pairs_ip']}"],
            ["Объём копий: до → после",
             f"{st['out_bytes_before'] / 2**30:.2f} → {st['out_bytes_after'] / 2**30:.2f} ГБ"],
            ["**Потеряны/изменены теги**", f"**{st['tag_bad']}**"],
            ["**Потеряны/изменены даты**", f"**{st['date_bad']}** (в т.ч. в самом файле: {st['date_bad_ip']})"],
            ["**Потеряны сегменты/чанки**", f"**{st['seg_bad']}**"],
            ["**Расхождение пикселей/размера**", f"**{st['pix_bad']}**"],
            ["**Изменён mtime**", f"**{st['mtime_bad']}**"],
            ["**Запись в файл задела не-EXIF часть**", f"**{st['ip_nonexif']}**"],
            ["**Изменены байты встроенных превью / MakerNote**", f"**{st['embedded_bad']}**"],
            ["Служебные теги контейнера HEIC не переносятся (норма)", st["container"]],
            ["Нечитаемые exiftool", st["unreadable"]],
            ["Пар с добавленными датами (допустимо)", st["added"]],
        ]))
        L.append("\n**Потерянные теги:** " + top(st["lost"]) + "\n")
        L.append("\n**Изменённые теги:** " + top(st["changed"]) + "\n")
        L.append("\n**Потерянные сегменты:** " + top(st["seg"]) + "\n")
        if st["lost_by_cam"]:
            L.append("\n**Дефекты по камерам:** " + top(st["lost_by_cam"], 30) + "\n")
        for fl in ("TAGS", "DATES", "SEGMENTS", "PIXEL", "MTIME", "IP_NONEXIF", "EMBEDDED"):
            ex = st["examples"].get(fl)
            if not ex:
                continue
            L.append(f"\nПримеры ({fl}, до 30):\n")
            for rel, out_rel, lost, changed, dates, segs, pix, strict in ex:
                bits = lost + changed + [f"{short(d[0])} {d[1]} {d[2]}->{d[3]}" for d in dates] + segs
                L.append(f"- `{rel}` — {'; '.join(bits)} {pix} {strict}")
            L.append("")
        ex = st["examples"].get("ADDED")
        if ex:
            L.append("\nДобавленные даты (примеры):\n")
            for rel, tag, val in ex[:15]:
                L.append(f"- `{rel}` — {tag} = {val}")
            L.append("")
        tail = ea.log_tail(key + ".log", 10)
        L.append("\n<details><summary>хвост журнала CLI</summary>\n\n```\n" + "\n".join(tail)
                 + "\n```\n</details>\n")
    L.append("## Повторный запуск сценария 1 на том же дереве\n")
    L.append(f"Изменилось/добавилось файлов: {len(rerun_changed)}"
             + (": " + "; ".join(rerun_changed[:20]) if rerun_changed else "") + "\n")

    report_path = os.path.join(WORK, "report.md")
    ea.write_text(report_path, "\n".join(L))
    log(f"  отчёт: {report_path}")
    rep_dir = os.path.join(args.reports_dir, "foto_audit_" + time.strftime("%Y%m%d_%H%M"))
    os.makedirs(rep_dir)
    for name in ("report.md", "results.tsv", "dates_check.csv", "originals.tsv"):
        shutil.copy2(os.path.join(WORK, name), os.path.join(rep_dir, name))
    log(f"  копии отчётов: {rep_dir}")
    return 1 if integrity_bad else 0


if __name__ == "__main__":
    sys.exit(main())
