"""
Сверка метаданных FOTO\\Pictures\\Screenshots до/после реального прогона CLI.
  before  — снимок тегов exiftool и сегментов всех файлов (только чтение)
  after   — снимок после прогона, сравнение с 'before', отчёт
"""
import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import exif_audit as ea  # noqa: E402

SRC = r"D:\Docs\FOTO\Pictures\Screenshots"
WORK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".tmp", "exif_audit", "screenshots_check")
STATE = os.path.join(WORK, "before.json")
EXIFTOOL = ea.EXIFTOOL


def walk():
    out = []
    for d, _, files in os.walk(SRC):
        for name in files:
            out.append(os.path.relpath(os.path.join(d, name), SRC))
    return sorted(out)


def snapshot():
    rels = [r for r in walk() if ea.ext_of(r) in ea.IMAGE_EXTS]
    paths = [os.path.join(SRC, r) for r in rels]
    tags = ea.exiftool_tags(paths, "shot_" + sys.argv[1])
    return {r: {"tags": tags.get(ea._norm(os.path.join(SRC, r))),
                "segs": ea.container_segments(os.path.join(SRC, r)),
                "hash": ea.sha256_file(os.path.join(SRC, r))}
            for r in rels}


def main():
    os.makedirs(WORK, exist_ok=True)
    ea.WORK = WORK
    if sys.argv[1] == "before":
        snap = snapshot()
        json.dump(snap, open(STATE, "w", encoding="utf-8"), ensure_ascii=False)
        print(f"снимок: {len(snap)} файлов -> {STATE}")
        return
    before = json.load(open(STATE, encoding="utf-8"))
    after = snapshot()
    out_dir = os.path.join(SRC, "CompressPhotoFast")
    outs = [r for r in after if r.startswith("CompressPhotoFast" + os.sep)]
    base_tags = {r: v["tags"] for r, v in before.items()}
    post_tags = {r: v["tags"] for r, v in after.items()}
    links, unresolved = ea.link_outputs(
        outs, [r for r in before if not r.startswith("CompressPhotoFast" + os.sep)],
        {k: v for k, v in base_tags.items()}, {ea._norm(os.path.join(SRC, k)): v for k, v in post_tags.items()},
        SRC,
    )
    c = collections.Counter()
    lost_c, seg_c, changed_c = collections.Counter(), collections.Counter(), collections.Counter()
    examples, rows = [], []
    for rel, b in before.items():
        if rel.startswith("CompressPhotoFast" + os.sep):
            continue
        a = after.get(rel)
        if a is None:
            c["missing"] += 1
            continue
        changed = a["hash"] != b["hash"]
        targets = [("cp", o) for o in sorted(k for k, s in links.items() if s == rel)]
        if changed:
            targets.append(("ip", rel))
            c["original_modified"] += 1
        else:
            c["original_untouched"] += 1
        for kind, t in targets:
            c[f"pairs_{kind}"] += 1
            td = ea.tag_diff(b["tags"], after[t]["tags"], False)
            sd = ea.seg_diff(b["segs"], after[t]["segs"]) if after[t]["segs"] is not None else None
            lost, chg = (td["lost"], td["changed"]) if td else (["unreadable"], [])
            if lost or chg:
                c[f"lost_{kind}"] += 1
                lost_c.update(lost)
                changed_c.update(chg)
                if len(examples) < 30:
                    examples.append((rel, t, lost[:6], chg[:4]))
            if sd:
                c[f"seg_{kind}"] += 1
                seg_c.update(s.rsplit(":", 1)[0] for s in sd)
                if len(examples) < 30:
                    examples.append((rel, t, [], sd[:5]))
            rows.append((rel, t, kind, len(lost), len(sd or [])))
    print("== Сводка")
    for k in ("original_untouched", "original_modified", "missing", "pairs_cp", "pairs_ip",
              "lost_cp", "lost_ip", "seg_cp", "seg_ip"):
        print(f"  {k}: {c[k]}")
    print("копий создано:", len(outs), "неразрешённые имена:", len(unresolved))
    print("потерянные теги:", dict(lost_c.most_common(10)) or "—")
    print("изменённые теги:", dict(changed_c.most_common(10)) or "—")
    print("потерянные сегменты:", dict(seg_c.most_common(10)) or "—")
    for e in examples[:15]:
        print("  ", e)
    with open(os.path.join(WORK, "report_after.txt"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"counts": c, "lost": lost_c, "changed": changed_c, "segs": seg_c,
                            "examples": examples}, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
