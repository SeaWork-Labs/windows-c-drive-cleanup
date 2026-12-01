# -*- coding: utf-8 -*-
"""
清理前后盾：robocopy 全量备份 + 可验证恢复（只复制，绝不删除）
=============================================================
设计前提：安全不靠「哪些能删」的分级，靠「删之前已经完整备份、并且能一键还原」。
备份没做完、清单没校验通过，一项都不许删。

用法：
  1) 写一份计划 plan.json：
     {
       "备份根": "E:\\清理备份\\2026-11-06",
       "源": ["C:\\Users\\me\\AppData\\Local\\Temp", "D:\\剪辑\\旧素材"]
     }

  2) 备份（只复制，源目录一个字节都不动）：
     python backup_restore.py backup --plan plan.json
     python backup_restore.py backup --plan plan.json --dry-run   # 只看命令不执行

  3) 随时核对备份是否完好：
     python backup_restore.py verify --manifest "<备份根>\\backup_manifest.json"

  4) 需要还原时（叠加复制，不删目标里后来新增的文件）：
     python backup_restore.py restore --manifest "<备份根>\\backup_manifest.json"
     python backup_restore.py restore --manifest "<...>" --only 1   # 只还原第 1 项
     python backup_restore.py restore --manifest "<...>" --dry-run

退出码：0 成功 / 1 有失败项 / 2 参数或计划错误。

安全约束（不要改）：
  - 备份根必须在**另一个分区**，同盘备份等于没备份（除非显式 --allow-same-drive）。
  - robocopy 用 /E 而非 /MIR：/MIR 会删掉目标里多出来的文件，恢复时用它等于二次破坏。
  - 本脚本**不删除任何东西**：不删源、不删备份、不删目标多余文件。
    备份目录的清除由用户自己决定。
  - 用户数据（文档/照片/聊天记录）删除前仍须本人明确确认，脚本不代替确认。
"""
import os
import sys
import json
import time
import shutil
import subprocess

try:
    sys.stdout.reconfigure(encoding="utf-8")
except AttributeError:
    pass

REPARSE = 0x400
ROBO_FLAGS = ["/E", "/COPY:DAT", "/DCOPY:DAT", "/NFL", "/NDL", "/NJH", "/NJS",
              "/R:1", "/W:1"]


def is_link(path):
    try:
        st = os.lstat(path)
        return bool(getattr(st, "st_file_attributes", 0) & REPARSE) or os.path.islink(path)
    except OSError:
        return False


def stat_tree(path):
    """(文件数, 总字节)；跳过 junction/symlink，避免循环计数。"""
    n = b = 0
    stack = [path]
    seen = set()
    while stack:
        d = stack.pop()
        key = os.path.normcase(os.path.abspath(d))
        if key in seen:
            continue
        seen.add(key)
        try:
            with os.scandir(d) as it:
                for e in it:
                    if is_link(e.path):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        try:
                            st = e.stat(follow_symlinks=False)
                            n += 1
                            b += st.st_size
                        except OSError:
                            pass
        except OSError:
            pass
    return n, b


def gb(n):
    return round(n / 1024 ** 3, 3)


def run_robocopy(src, dst, dry=False):
    cmd = ["robocopy", src, dst] + ROBO_FLAGS
    print("  CMD:", " ".join('"%s"' % x if " " in x else x for x in cmd))
    if dry:
        return 0
    try:
        rc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL).returncode
    except OSError as e:
        print("  robocopy 无法启动:", e)
        return 99
    print("  robocopy rc =", rc, "(0~7 成功, >=8 有错误)")
    return rc


def safe_name(s, idx):
    base = os.path.basename(os.path.normpath(s)) or "item"
    keep = "".join(ch for ch in base if ch.isalnum() or ch in "_-")
    return "%03d_%s" % (idx, keep[:40] or "item")


def load_plan(path):
    with open(path, encoding="utf-8") as f:
        plan = json.load(f)
    root = plan.get("备份根")
    srcs = plan.get("源")
    if not root or not isinstance(srcs, list) or not srcs:
        raise ValueError("plan.json 需要非空的 '备份根' 与 '源' 列表")
    return os.path.abspath(root), [os.path.abspath(s) for s in srcs]


def cmd_backup(args):
    root, srcs = load_plan(args.plan)
    root_drv = os.path.splitdrive(root)[0].upper()
    items = []
    ok = True
    print("备份根:", root)
    for i, s in enumerate(srcs, 1):
        if not os.path.isdir(s):
            print("[%d] 源目录不存在，跳过: %s" % (i, s))
            ok = False
            continue
        if not args.allow_same_drive and os.path.splitdrive(s)[0].upper() == root_drv:
            print("[%d] 拒绝：备份根与源在同一分区 %s（加 --allow-same-drive 才放行）: %s"
                  % (i, root_drv, s))
            ok = False
            continue
        dst = os.path.join(root, safe_name(s, i))
        print("[%d] %s -> %s" % (i, s, dst))
        rc = run_robocopy(s, dst, args.dry_run)
        if args.dry_run:
            continue
        if rc > 7:
            ok = False
            continue
        sn, sb = stat_tree(s)
        dn, db = stat_tree(dst)
        match = (dn >= sn and db >= sb)
        print("  源 %d 文件 / %.3f GB ; 备份 %d 文件 / %.3f GB -> %s"
              % (sn, gb(sb), dn, gb(db), "校验通过" if match else "校验不足，需人工复核"))
        items.append({"序": i, "源": s, "备份": dst, "文件数": dn, "字节数": db,
                      "源文件数": sn, "源字节数": sb, "robocopy_rc": rc,
                      "校验通过": match})
        if not match:
            ok = False
    if args.dry_run:
        print("dry-run：未执行任何复制，也未写清单。")
        return 0
    # 一项都没备份成功时不写清单——空清单会覆盖此前有效的清单，等于把恢复凭据弄丢。
    if not items:
        print("没有任何成功备份项，未写清单（已有清单保持不变）。")
        return 1
    manifest = {"时间": time.strftime("%Y-%m-%d %H:%M:%S"), "备份根": root,
                "项": items, "说明": "robocopy /E 全量备份；恢复用同脚本 restore，不删任何文件"}
    os.makedirs(root, exist_ok=True)
    mf = os.path.join(root, "backup_manifest.json")
    if os.path.isfile(mf):
        old = os.path.join(root, "backup_manifest_%s.json" % time.strftime("%Y%m%d_%H%M%S"))
        shutil.copy2(mf, old)
        print("旧清单已保留:", old)
    with open(mf, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    print("清单已写入:", mf)
    print("备份DIR由用户自行决定何时清除，本脚本不会删除它。")
    return 0 if ok else 1


def load_manifest(path):
    with open(path, encoding="utf-8") as f:
        m = json.load(f)
    if not m.get("项"):
        raise ValueError("清单里没有可操作的项")
    return m


def cmd_verify(args):
    m = load_manifest(args.manifest)
    print("清单时间:", m["时间"], "| 项数:", len(m["项"]))
    ok = True
    for it in m["项"]:
        n, b = stat_tree(it["备份"])
        good = os.path.isdir(it["备份"]) and n >= it["文件数"] and b >= it["字节数"]
        print("  [%d] %s -> %d 文件 / %.3f GB (清单 %d / %.3f) %s"
              % (it["序"], it["备份"], n, gb(b), it["文件数"], gb(it["字节数"]),
                 "完好" if good else "异常"))
        ok = ok and good
    return 0 if ok else 1


def cmd_restore(args):
    m = load_manifest(args.manifest)
    ok = True
    for it in m["项"]:
        if args.only and it["序"] != args.only:
            continue
        print("[%d] %s -> %s" % (it["序"], it["备份"], it["源"]))
        if not os.path.isdir(it["备份"]):
            print("  备份目录不存在，无法还原")
            ok = False
            continue
        rc = run_robocopy(it["备份"], it["源"], args.dry_run)
        if args.dry_run:
            continue
        if rc > 7:
            ok = False
            continue
        n, b = stat_tree(it["源"])
        print("  还原后源目录 %d 文件 / %.3f GB (>= 清单 %d 文件即可)"
              % (n, gb(b), it["文件数"]))
        if n < it["文件数"]:
            ok = False
    if args.dry_run:
        print("dry-run：未执行任何复制。")
        return 0
    print("恢复完成，备份目录仍保留，由用户自行决定何时清除。")
    return 0 if ok else 1


def main():
    import argparse
    p = argparse.ArgumentParser(description="清理前后盾：robocopy 全量备份 + 可验证恢复（只复制不删除）")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="按 plan.json 全量备份")
    b.add_argument("--plan", required=True)
    b.add_argument("--dry-run", action="store_true")
    b.add_argument("--allow-same-drive", action="store_true")
    b.set_defaults(func=cmd_backup)
    v = sub.add_parser("verify", help="核对备份清单是否完好")
    v.add_argument("--manifest", required=True)
    v.set_defaults(func=cmd_verify)
    r = sub.add_parser("restore", help="按清单还原到源路径（叠加复制，不删新文件）")
    r.add_argument("--manifest", required=True)
    r.add_argument("--only", type=int)
    r.add_argument("--dry-run", action="store_true")
    r.set_defaults(func=cmd_restore)
    args = p.parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, KeyError) as e:
        print("ERROR:", e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
