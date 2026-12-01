# -*- coding: utf-8 -*-
"""
磁盘空间只读扫描（默认 C 盘，支持 --drive 指定其他分区）
=========================================================
用途：定期体检某个分区，定位「软件本体 + 软件缓存/日志」的堆积点，提前干预。

用法：
    python scan_cdrive.py                     # 扫描 C 盘并打印报告
    python scan_cdrive.py --drive D:         # 扫描 D 盘（也接受 D / D:\\ / d:/）
    python scan_cdrive.py --drive F: --json  # 结构化输出，便于二次处理
    python scan_cdrive.py --warn 25          # 目标盘剩余低于 25 GB 时返回退出码 2
    python scan_cdrive.py --drive E: --warn 10

退出码：0 正常 / 2 低于阈值（供计划任务报警）/ 3 盘符无效或分区不存在。

系统盘（C）额外扫描 AppData / ProgramData / Program Files / 用户主目录 / 已知软件堆积点；
非系统盘没有这些目录，改为「顶层占用 + 大目录二级下钻 + 通用清理候选」，
避免拿 C 盘专有路径去拼 D/E/F 盘得出一份空报告。

关键修正（相对朴素 os.walk 的坑）：
  1. NTFS junction / symlink 会让 os.walk 无限递归，把 99 GB 的盘算出 300 GB。
     通过 st_file_attributes & 0x400 (FILE_ATTRIBUTE_REPARSE_POINT) 识别并跳过。
  2. WinSxS 内部大量硬链接，按文件累加会重复计数。st_nlink > 1 时按 (dev, ino) 去重。
  3. 权限不足的目录静默跳过，统计值会偏低——报告里已标注为下界值。
  4. WinSxS 永远不要手动删，只能用 DISM /StartComponentCleanup。

本工具只读，不删除、不移动、不修改任何文件。
"""
import os
import sys
import json
import time

USER = os.environ.get("USERNAME", "Administrator")
DRIVE = "C"
ROOT = "C:\\"
USER_DIR = os.path.join(ROOT, "Users", USER)
IS_SYSTEM = True
REPARSE = 0x400
_HARD = set()          # 跨调用共享，用于硬链接去重
_HARD_SCOPED = False


def set_drive(spec):
    """把 'C' / 'C:' / 'D:\\' / 'd:/' 归一成盘符，切换全局扫描根。"""
    global DRIVE, ROOT, USER_DIR, IS_SYSTEM
    d = spec.strip().replace("/", "\\").split("\\")[0].split(":")[0].upper()
    if len(d) != 1 or not d.isalpha():
        raise ValueError("invalid drive spec: %r" % spec)
    root = d + ":\\"
    if not os.path.isdir(root):
        raise ValueError("drive %s: not found or not accessible" % d)
    DRIVE, ROOT, IS_SYSTEM = d, root, (d == "C")
    USER_DIR = os.path.join(ROOT, "Users", USER)
    _HARD.clear()      # 不同分区的 (dev, ino) 不能共用去重集合


def is_reparse(entry):
    """判断条目是否为 junction / symlink（reparse point）。"""
    try:
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & REPARSE)
    except (OSError, AttributeError, ValueError):
        return False


def dirsize(path, timeout=30, _depth=0):
    """目录真实占用（字节）。跳过重解析点 + 硬链接去重；超时返回下界值。"""
    if _depth > 40:
        return 0
    total = 0
    t0 = time.time()
    stack = [path]
    seen = set()
    while stack:
        if time.time() - t0 > timeout:
            break
        d = stack.pop()
        key = os.path.normcase(os.path.abspath(d))
        if key in seen:          # 8.3 别名/自指路径兜底
            continue
        seen.add(key)
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_symlink() or is_reparse(e):
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            st = e.stat(follow_symlinks=False)
                            total += st.st_size
                            if getattr(st, "st_nlink", 1) > 1:
                                ino = (st.st_dev, st.st_ino)
                                if ino in _HARD:
                                    total -= st.st_size
                                else:
                                    _HARD.add(ino)
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def gb(n):
    return round(n / 1024 ** 3, 3)


def children_sizes(base, timeout=25):
    """列出 base 下各直接子项大小，降序 dict。"""
    res = {}
    if not os.path.isdir(base):
        return res
    try:
        entries = list(os.scandir(base))
    except OSError:
        return res
    for e in entries:
        try:
            if e.is_symlink() or is_reparse(e):
                continue
            if e.is_dir(follow_symlinks=False):
                res[e.name] = dirsize(e.path, timeout)
            else:
                res[e.name] = e.stat(follow_symlinks=False).st_size
        except OSError:
            pass
    return dict(sorted(res.items(), key=lambda x: -x[1]))


def disk_free():
    """目标盘剩余字节。用 shutil.disk_usage，避免依赖 PowerShell 回显。"""
    import shutil
    d = shutil.disk_usage(ROOT)
    return {"盘符": DRIVE, "totalGB": gb(d.total), "usedGB": gb(d.used),
            "freeGB": gb(d.free), "freePct": round(d.free / d.total * 100, 1)}


# ---------------------------------------------------------------- 软件堆积点
# 已知会在 C 盘堆积的第三方软件数据/缓存目录（仅系统盘使用）
ACCUM_POINTS = [
    ("Adobe 媒体缓存",        r"AppData\Roaming\Adobe\Common\Media Cache Files", "rebuild", "Pr/Ae 素材代理，会自动重建"),
    ("Adobe 全局缓存",        r"AppData\Roaming\Adobe",                        "rebuild", "首选项/字体/LUT"),
    ("WPS 插件缓存",     r"AppData\Roaming\kingsoft\wps\addons", "rebuild", "需先退出 WPS，否则删完立刻回填"),
    ("WPS 全量数据",          r"AppData\Roaming\kingsoft",                     "ask",     "含文档缓存，需确认"),
    ("腾讯电脑管家数据",  r"AppData\Roaming\Tencent\QQPCMgr",               "rebuild", "管家会重建"),
    ("微信数据",              r"AppData\Roaming\Tencent\xwechat",               "ask",     "聊天记录，用户数据"),
    ("QQ 数据",           r"AppData\Roaming\Tencent\QQ",                      "ask",     "聊天记录，用户数据"),
    ("Edge 用户数据",    r"AppData\Local\Microsoft\Edge",                    "partial", "只清 Cache 子目录"),
    ("Chrome 用户数据",       r"AppData\Local\Google\Chrome",                   "partial", "只清 Cache 子目录"),
    ("豆包工作台数据",  r"AppData\Local\DoubaoWork\User Data",              "rebuild", "AI 工作台会话"),
    ("豆包客户端",            r"AppData\Local\Doubao",                          "rebuild", ""),
    ("抖音数据",              r"AppData\Roaming\douyin",                         "ask",     "可能含草稿"),
    ("迅雷数据",         r"AppData\Roaming\thunder",                        "rebuild", "下载缓存"),
    ("夸克浏览器数据",  r"AppData\Local\Quark",                           "partial", "只清 Cache"),
    ("GitHub Desktop",        r"AppData\Local\GitHubDesktop",                   "rebuild", "含 git 对象"),
    ("Android SDK",           r"AppData\Local\Android\Sdk",                     "move",    "建议整体迁到 D/E 盘"),
    ("Gradle 缓存",     r".gradle\caches",                               "rebuild", "构建缓存，删后重新下载"),
    ("pip 缓存",              r"AppData\Local\pip\Cache",                       "rebuild", ""),
    ("npm 缓存",         r"AppData\Local\npm-cache",                      "rebuild", ""),
    ("uv 缓存",           r"AppData\Roaming\uv",                             "rebuild", ""),
    ("用户临时",        r"AppData\Local\Temp",                              "rebuild", "关掉正在运行的软件再清"),
    ("Windows 更新缓存",     r"Windows\SoftwareDistribution\Download",           "rebuild", "先停 wuauserv"),
    ("崩溃转储",             r"AppData\Local\CrashDumps",                      "rebuild", "排查用，删了就没证据了"),
    ("电脑管家下载",   r"QMDownload\SoftMgr",                         "rebuild", ""),
    ("ProgramData Adobe",    r"ProgramData\Adobe",                             "ask",     "含 Creative Cloud 状态"),
    ("ProgramData NVIDIA",   r"ProgramData\NVIDIA Corporation",                "partial", "只清 Downloader/UpdateFramework"),
]

# 非系统盘通用清理候选：按目录名分类，给出处置建议（不是删除依据）
# 精确名优先于子串：避免 'tmp' 这类短词把 $WINDOWS.~TMP 及其所有子项
# 误判成「可重建缓存」——实测踩过，3.77 GB 的升级回滚目录被标成 rebuild。
GENERIC_RULES = [
    ({"$recycle.bin"}, (), "ask", "回收站，清空前必须让用户确认"),
    ({"$windows.~tmp", "$windows.~bt", "$windows.~ws", "windows.old"}, (),
     "ask", "Windows 升级/回滚残留，量大且涉及系统还原能力，必须确认后走磁盘清理"),
    ({"temp", "tmp", "cache", "logs", "crashdumps", "downloads", "download"},
     ("cache", "logs", "临时", "缓存", "日志"), "rebuild", "缓存/日志/转储，多数可重建"),
    ({"backup", "backups"}, ("下载", "备份", "归档", "archive"),
     "ask", "可能含用户数据，必须确认"),
    ({"steamlibrary", "steamapps"}, ("games", "游戏"), "ask", "游戏本体/素材，别误删"),
]


def classify(name):
    """返回 (处置, 备注)；不匹配返回 None。"""
    low = name.lower()
    for exact, subs, action, note in GENERIC_RULES:
        if low in exact or any(s in low for s in subs):
            return action, note
    return None


def generic_candidates(top, drill=None):
    """按目录名给候选。子项只用自己的名字匹配，避免父目录关键词污染整棵子树。"""
    out, seen = [], set()
    for name, size in top.items():
        c = classify(name)
        if c and name not in seen:
            out.append({"项目": name, "GB": size, "路径": name, "处置": c[0], "备注": c[1]})
            seen.add(name)
    if drill:
        for parent, items in drill.items():
            for child, size in items.items():
                c = classify(child)
                if c and child not in seen:
                    out.append({"项目": parent + "\\" + child, "GB": size,
                                "路径": parent + "\\" + child, "处置": c[0], "备注": c[1]})
                    seen.add(child)
    return out


def installed_apps():
    """从注册表读已安装软件，按盘符动态分组（不再写死 C/D/E）。"""
    import winreg
    out = {}
    for hive, path in [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]:
        try:
            k = winreg.OpenKey(hive, path)
        except OSError:
            continue
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(k, i)
            except OSError:
                break
            i += 1
            try:
                sk = winreg.OpenKey(k, sub)
            except OSError:
                continue
            try:
                name = winreg.QueryValueEx(sk, "DisplayName")[0]
                try:
                    loc = winreg.QueryValueEx(sk, "InstallLocation")[0] or ""
                except OSError:
                    loc = ""
                try:
                    size_kb = winreg.QueryValueEx(sk, "EstimatedSize")[0]
                except OSError:
                    size_kb = 0
                drv = loc[:1].upper()
                key = drv if drv.isalpha() else "未标记"
                out.setdefault(key, []).append(
                    {"name": name, "sizeMB": round(size_kb / 1024, 1), "loc": loc})
            except OSError:
                pass
            finally:
                try:
                    sk.Close()
                except OSError:
                    pass
        try:
            k.Close()
        except OSError:
            pass
    for v in out.values():
        v.sort(key=lambda x: -x["sizeMB"])
    return out


def scan(warn_gb=25):
    rep = {"时间": time.strftime("%Y-%m-%d %H:%M:%S"), "盘符": DRIVE,
           "系统盘": IS_SYSTEM, "磁盘": disk_free()}

    rep["顶层"] = {k: gb(v) for k, v in list(children_sizes(ROOT, 90).items())[:12]}
    rep["二级下钻"] = {}
    rep["其他盘清理候选"] = []

    if IS_SYSTEM:
        rep["用户主目录"] = {k: gb(v) for k, v in list(children_sizes(USER_DIR, 60).items())[:12]}
        rep["Program Files"] = {k: gb(v) for k, v in list(children_sizes(os.path.join(ROOT, "Program Files"), 30).items())[:12]}
        rep["Program Files (x86)"] = {k: gb(v) for k, v in list(children_sizes(os.path.join(ROOT, "Program Files (x86)"), 30).items())[:12]}
        rep["ProgramData"] = {k: gb(v) for k, v in list(children_sizes(os.path.join(ROOT, "ProgramData"), 30).items())[:12]}
        for sub in ["Local", "Roaming"]:
            p = os.path.join(USER_DIR, "AppData", sub)
            rep[f"AppData\\{sub}"] = {k: gb(v) for k, v in list(children_sizes(p, 25).items())[:15]}
        acc = []
        for label, rel, action, note in ACCUM_POINTS:
            p = rel if os.path.isabs(rel) else os.path.join(ROOT, *rel.split("\\")) if rel.startswith(("Windows", "ProgramData", "QMDownload")) else os.path.join(USER_DIR, *rel.split("\\"))
            if os.path.exists(p):
                acc.append({"项目": label, "GB": gb(dirsize(p, 20)), "路径": p,
                            "处置": action, "备注": note})
        rep["软件堆积点"] = sorted(acc, key=lambda x: -x["GB"])
        rep["系统文件"] = {f: (gb(os.path.getsize(os.path.join(ROOT, f)))
                              if os.path.exists(os.path.join(ROOT, f)) else 0)
                          for f in ["pagefile.sys", "hiberfil.sys", "swapfile.sys"]}
    else:
        # 非系统盘：C 盘专有段留空以兼容旧 JSON 消费者，改走通用下钻
        for k in ["用户主目录", "Program Files", "Program Files (x86)", "ProgramData",
                  "AppData\\Local", "AppData\\Roaming", "系统文件"]:
            rep[k] = {}
        rep["软件堆积点"] = []
        for name, size in list(rep["顶层"].items())[:6]:
            if size < 0.5:
                continue
            sub = children_sizes(os.path.join(ROOT, name), 15)
            rep["二级下钻"][name] = {k: gb(v) for k, v in list(sub.items())[:8]}
        rep["其他盘清理候选"] = generic_candidates(rep["顶层"], rep["二级下钻"])

    apps = installed_apps()
    rep["软件盘符分布"] = {k: {"数量": len(v), "登记GB": round(sum(x["sizeMB"] for x in v) / 1024, 2)}
                          for k, v in apps.items()}
    rep["C盘软件Top"] = apps.get(DRIVE, [])[:20]   # 保留旧键名，值改为目标盘软件
    rep["warn_gb"] = warn_gb
    rep["告警"] = rep["磁盘"]["freeGB"] < warn_gb
    return rep


def render(rep):
    L = []
    d = rep["磁盘"]
    title = "C 盘软件堆积预检查" if rep["系统盘"] else f"{rep['盘符']} 盘空间扫描"
    L.append("=" * 60)
    L.append(f" {title}   {rep['时间']}")
    L.append("=" * 60)
    L.append(f" 总 {d['totalGB']} GB | 已用 {d['usedGB']} GB | 剩余 {d['freeGB']} GB ({d['freePct']}%)")
    flag = "  << 低于阈值，告警" if rep["告警"] else "  正常"
    L.append(f" 阈值 {rep['warn_gb']} GB -> {flag}")
    L.append("")

    L.append("--- 顶层占用 ---")
    for k, v in rep["顶层"].items():
        if v >= 0.05:
            L.append(f"  {v:8.2f} GB  {k}")
    L.append("")

    if rep["系统盘"]:
        L.append("--- 软件堆积点（按大小降序）---")
        L.append(" 处置: rebuild=可删会自动重建 / ask=需用户确认 / partial=只清子目录 / move=建议迁移")
        for a in rep["软件堆积点"]:
            if a["GB"] < 0.05:
                continue
            L.append(f"  {a['GB']:8.2f} GB  [{a['处置']:>7}] {a['项目']}")
            L.append(f"            {a['路径']}")
            if a["备注"]:
                L.append(f"            {a['备注']}")
        L.append("")
        for sec in ["AppData\\Local", "AppData\\Roaming"]:
            L.append(f"--- {sec} Top ---")
            for k, v in list(rep[sec].items())[:10]:
                L.append(f"  {v:8.2f} GB  {k}")
        L.append("")
        L.append("--- 系统文件 ---")
        for k, v in rep["系统文件"].items():
            L.append(f"  {v:8.2f} GB  {k}")
        L.append("")
    else:
        L.append("--- 大目录二级下钻（非系统盘专用）---")
        if not rep["二级下钻"]:
            L.append("  （顶层没有 >=0.5 GB 的目录，无需下钻）")
        for parent, items in rep["二级下钻"].items():
            L.append(f"  [{parent}]")
            for k, v in items.items():
                L.append(f"    {v:8.2f} GB  {k}")
        L.append("")
        L.append("--- 其他盘清理候选（按目录名推断，仅供核查）---")
        L.append(" 处置: rebuild=多为可重建缓存 / ask=可能含用户数据，必须确认")
        if not rep["其他盘清理候选"]:
            L.append("  （未命中常见缓存/下载/回收站目录名）")
        for a in rep["其他盘清理候选"]:
            L.append(f"  {a['GB']:8.2f} GB  [{a['处置']:>7}] {a['项目']}")
            L.append(f"            {a['备注']}")
        L.append("")
        L.append("  注意：非系统盘没有 AppData/ProgramData/Program Files，")
        L.append("  C 盘那套「已知软件堆积点」在这里不适用，以上候选不能当作删除依据。")
        L.append("")

    L.append("--- 已安装软件按盘符 ---")
    for k, v in rep["软件盘符分布"].items():
        L.append(f"  {k:>6}: {v['数量']:>3} 个, 登记 {v['登记GB']} GB")
    L.append("")
    L.append(f"--- 装在 {rep['盘符']} 盘的软件 Top 12 ---")
    for a in rep["C盘软件Top"][:12]:
        L.append(f"  {a['sizeMB']:8.1f} MB  {a['name'][:42]}")
    L.append("")
    L.append("提示: WinSxS 组件存储必须用 DISM /StartComponentCleanup，禁止手动删。")
    L.append("想止住持续增长（改缓存路径/迁盘/装机定路径），请用 windows-c-drive-space-guard。")
    L.append("本报告为只读扫描结果，未做任何删除/移动。")
    return "\n".join(L)


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--help" in args or "-h" in args:
        print(__doc__)
        sys.exit(0)
    warn = 25
    if "--warn" in args:
        warn = float(args[args.index("--warn") + 1])
    if "--drive" in args:
        try:
            set_drive(args[args.index("--drive") + 1])
        except (ValueError, IndexError) as e:
            print("ERROR: %s" % e, file=sys.stderr)
            sys.exit(3)
    rep = scan(warn)
    if "--json" in args:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        print(render(rep))
    sys.exit(2 if rep["告警"] else 0)
