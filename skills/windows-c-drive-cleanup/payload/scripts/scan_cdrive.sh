#!/usr/bin/env bash
# C 盘占用只读扫描脚本
#
# 用法：bash scan_cdrive.sh [用户名]
# 说明：只做统计，不修改任何文件。输出按占用降序排列。
# 注意：Git Bash 的 du 在 NTFS 上会虚报，本脚本结果仅用于目录之间的相对排序。
#       判断实际可用空间请用：fsutil volume diskfree C:

set -u
USER_NAME="${1:-$(whoami)}"
# whoami 可能返回 "域名\用户名" 形式，取最后一段
USER_NAME="${USER_NAME##*\\}"

echo "=============================================="
echo " C 盘占用扫描（只读）"
echo " 扫描用户：${USER_NAME}"
echo " 时间：$(date '+%Y-%m-%d %H:%M:%S')"
echo "=============================================="

echo ""
echo "### 1. 各分区剩余空间"
echo "----------------------------------------------"
df -h /c /d /e 2>/dev/null

echo ""
echo "### 2. C 盘顶层目录"
echo "----------------------------------------------"
du -sh \
  /c/Users \
  /c/Windows \
  /c/ProgramData \
  "/c/Program Files" \
  "/c/Program Files (x86)" \
  2>/dev/null | sort -rh

echo ""
echo "### 3. 常见可清理项"
echo "----------------------------------------------"
for item in \
  /c/Windows.old \
  /c/Windows/Temp \
  "/c/Users/${USER_NAME}/AppData/Local/Temp" \
  /c/Windows/SoftwareDistribution/Download \
  "/c/Users/${USER_NAME}/AppData/Local/NVIDIA" \
  "/c/ProgramData/NVIDIA Corporation" \
  "/c/Users/${USER_NAME}/AppData/Roaming/baidu" \
  "/c/Users/${USER_NAME}/AppData/Roaming/kingsoft/wps/addons" \
  ; do
  if [ -e "$item" ]; then
    size=$(du -sh "$item" 2>/dev/null | cut -f1)
    printf '%-60s %s\n' "$item" "${size:-(无权限)}"
  else
    printf '%-60s %s\n' "$item" "(不存在)"
  fi
done

echo ""
echo "### 4. 系统级大文件"
echo "----------------------------------------------"
for f in pagefile.sys hiberfil.sys swapfile.sys; do
  if [ -e "/c/${f}" ]; then
    size=$(du -sh "/c/${f}" 2>/dev/null | cut -f1)
    printf '%-20s %s\n' "$f" "${size:-(无权限)}"
  else
    printf '%-20s %s\n' "$f" "(不存在)"
  fi
done
echo "-- WinSxS 组件存储（不建议手动删，仅供了解）--"
du -sh /c/Windows/WinSxS 2>/dev/null

echo ""
echo "### 5. AppData 内 Top 20"
echo "----------------------------------------------"
du -sh \
  "/c/Users/${USER_NAME}/AppData/Local/"* \
  "/c/Users/${USER_NAME}/AppData/Roaming/"* \
  2>/dev/null | sort -rh | head -20

echo ""
echo "### 6. ProgramData 内 Top 20"
echo "----------------------------------------------"
du -sh /c/ProgramData/* 2>/dev/null | sort -rh | head -20

echo ""
echo "### 7. 用户主目录（含隐藏项）Top 15"
echo "----------------------------------------------"
du -sh "/c/Users/${USER_NAME}"/* "/c/Users/${USER_NAME}"/.[!.]* 2>/dev/null | sort -rh | head -15

echo ""
echo "=============================================="
echo " 扫描完成。下一步："
echo " 1) 用 fsutil volume diskfree C: 取得可信剩余空间"
echo " 2) 对占用的大目录逐层下挖，确认属于哪个软件"
echo " 3) 出报告给用户确认后，先 robocopy 备份再删"
echo "=============================================="
