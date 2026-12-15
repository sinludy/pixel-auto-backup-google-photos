#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Photos 自动上传机器人（Windows + ADB）

设计目标：
  手机插上电脑后，无需人工干预：
  1. 自动发现设备
  2. 分批把电脑上的媒体文件推入手机相册目录
  3. 触发媒体扫描，让 Google 相册看到新文件
  4. 等待相册备份完成（优先用「释放空间」做真实校验）
  5. 删除手机上已确认备份的文件，腾出空间继续下一批
  6. 全部完成后继续待机，以后新增文件也会自动处理

用法：
  python auto_upload.py run            # 后台监听主循环
  python auto_upload.py dry-run        # 只打印将要做什么，不操作手机
  python auto_upload.py status         # 查看数据库状态统计
  python auto_upload.py scan-only      # 只扫描源文件入库
  python auto_upload.py mark-uploaded  # 把当前源文件标记为已上传（用于此前已传过的文件）

所有配置在 config.json。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

def _app_dir() -> Path:
    """返回程序所在目录（PyInstaller onefile 下 __file__ 指向临时解包目录，
    数据与配置必须放在 exe 旁边，否则关闭后丢失）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _app_dir()
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "state.db"
LOG_PATH = BASE_DIR / "auto_upload.log"
PHOTOS_PACKAGE = "com.google.android.apps.photos"

DEFAULT_CONFIG = {
    "source_dirs": [],
    "extensions": [],
    "phone_folder": "/sdcard/DCIM/GooglePhotosUpload",
    "batch_max_gb": 80,
    "batch_max_files": 300,
    "phone_reserve_gb": 8,
    "poll_seconds": 30,
    "check_interval_seconds": 120,
    "min_batch_wait_seconds": 180,
    "max_wait_hours": 6,
    "upload_speed_mbps": 5,
    "verification_mode": "free_up_space",
    "max_ui_retries": 3,
    "max_attempts": 3,
    "require_wifi": True,
    "keep_screen_awake": True,
    "warn_if_model_mismatch": True,
    "accept_all_files": False,
    "adb_path": "adb",
    "quota_guard_gb": 14.0,
    # 重复项（云端已存在相同内容）判定
    # 注意：旧的「相册无可释放空间」全局 UI 判据已废弃——账号内历史项会持续显示
    # 可释放空间，导致该信号失真、把正在上传的大视频误判为重复。
    # 现在唯一可信的自动判重信号是「内容哈希命中已备份记录」。
    "duplicate_enabled": True,
    "duplicate_move_to_backup": True,     # 判为重复时把手机副本移动到备份目录（不删除）
    "duplicate_backup_dir": "/sdcard/.gphotos_duplicate_backup",
    # 按批次上传；只有连续这么多分钟无任何文件被确认（数量不变=卡住）才补量
    "rolling_enabled": True,
    "rolling_target_files": 200,
    "stall_refill_minutes": 60,
}

GB = 1024 ** 3
MB = 1024 ** 2

PROFILE_PATTERNS = [
    "account", "profile", "个人资料", "账号", "帐号", "头像",
    "账号和设置", "登录者", "目前的登录者", "账号列表",  # 真机 Pixel XL / 相册中文界面实测
]
FREE_SPACE_PATTERNS = [
    "free up space", "free device space", "释放空间", "释放手机空间",
    "释放此设备的空间", "释放设备空间", "清空设备", "删除已备份",
]
CONFIRM_PATTERNS = ["delete", "remove", "删除", "移除", "确认", "确定", "ok", "yes",
                    "释放 "]  # 「释放 22.49 MB 空间」确认按钮（中文界面）
COMPLETE_PATTERNS = [
    "backup complete", "all photos backed up", "up to date", "everything is backed up",
    "备份完成", "已全部备份", "全部已备份", "照片已全部备份", "已完成备份",
]
PROGRESS_PATTERNS = [
    "backing up", "preparing backup", "uploading", "backup in progress",
    "正在备份", "备份中", "准备备份", "等待备份", "正在上传",
]
QUOTA_PATTERNS = ["gb", "mb", "tb", "已使用", "used", "storage"]


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------

def log(msg: str, level: str = "INFO") -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    else:
        log("未找到 config.json，使用默认配置（无源目录，不会做任何事）", "WARN")
    # 绿色版：优先用程序目录自带的 adb，避免依赖系统 PATH
    adb_cfg = cfg.get("adb_path") or "adb"
    if adb_cfg == "adb" or not adb_cfg:
        exe_dir = Path(getattr(sys, "_MEIPASS", BASE_DIR))  # PyInstaller 解包目录
        candidates = [BASE_DIR / "adb.exe", exe_dir / "adb.exe", exe_dir / "tools" / "adb.exe"]
        for c in candidates:
            if c.exists():
                cfg["adb_path"] = str(c)
                break
    return cfg


_db_init_lock = threading.Lock()
_db_initialized = False
_keepalive_conn = None  # 保活连接：见 db_connect 里的说明


def _init_db_once() -> None:
    """库结构与 WAL 只在启动时做一次。

    关键：CREATE TABLE / ALTER TABLE 属于 DDL，即使表已存在也要拿独占锁。
    GUI 界面线程每 120ms 调 db_connect 刷新状态，如果每次都跑这些 DDL，
    会和引擎的写入疯狂冲突、报 database is locked（2026-12-12 两次踩坑）。
    所以整个初始化放进带锁的一次性函数，后续连接零 DDL。
    """
    global _db_initialized
    if _db_initialized:
        return
    with _db_init_lock:
        if _db_initialized:
            return
        conn = sqlite3.connect(DB_PATH, timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    src_path TEXT NOT NULL,
                    rel_key TEXT NOT NULL UNIQUE,
                    size INTEGER,
                    mtime REAL,
                    remote_name TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER DEFAULT 0,
                    last_error TEXT,
                    pushed_at TEXT,
                    uploaded_at TEXT,
                    content_md5 TEXT,
                    dup_reason TEXT,
                    deferred INTEGER DEFAULT 0,
                    force_reupload INTEGER DEFAULT 0
                )
            """)
            # 兼容已在使用的旧库：缺列就补
            cols = {r[1] for r in conn.execute("PRAGMA table_info(files)").fetchall()}
            for col, decl in (("content_md5", "TEXT"), ("dup_reason", "TEXT"),
                              ("deferred", "INTEGER DEFAULT 0"),
                              ("force_reupload", "INTEGER DEFAULT 0")):
                if col not in cols:
                    conn.execute(f"ALTER TABLE files ADD COLUMN {col} {decl}")
            # 云端备份指纹清单：以内容 MD5 为主键，记录已被 Google 相册确认备份的文件。
            # 换电脑后把 backup_manifest.json 导入本表，即使本地 state.db 是空的，
            # 判重逻辑也能命中这些哈希，避免把云端已有的文件再传一遍。
            # 与 files 表的区别：files 是「本机扫描到的文件」状态机，cloud_hashes 是
            # 跨机器、可搬运的「云端已有什么」的事实清单，二者职责分离。
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cloud_hashes (
                    md5 TEXT PRIMARY KEY,
                    size INTEGER,
                    rel_path TEXT,        -- 相对源目录的路径（去盘符），仅供人核对
                    name TEXT,
                    backed_up_at TEXT,
                    source TEXT DEFAULT 'local'   -- local=本机导出 / imported=外部导入
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT, level TEXT, message TEXT
                )
            """)
            conn.commit()
            _db_initialized = True
        finally:
            conn.close()


def db_connect() -> sqlite3.Connection:
    # 界面线程与引擎线程会同时读写同一个库：WAL 允许读写并发，
    # busy_timeout 让写写冲突排队等待，避免 database is locked 中断上传。
    global _keepalive_conn
    _init_db_once()
    # 保活连接：WAL 模式下当最后一个连接关闭时，SQLite 会自动 checkpoint
    # 并可能重建 -wal 文件；GUI 刷新线程每 120ms 开→关连接，若某一刻它
    # 正好是最后一个连接，checkpoint 会与引擎写入竞争，使 writer 短暂变成
    # readonly（实测并发下频繁出现）。保持一个常开连接即可杜绝该竞态。
    if _keepalive_conn is None:
        _keepalive_conn = sqlite3.connect(DB_PATH, timeout=30)
        _keepalive_conn.execute("PRAGMA busy_timeout=30000")
        # 关闭自动 checkpoint：默认每 1000 页触发一次，GUI 高频开关连接时
        # 会与引擎写入竞争，使 writer 短暂变 readonly（实测必现）。
        # 改由引擎在每批结束后手动 checkpoint（见 wal_checkpoint）。
        _keepalive_conn.execute("PRAGMA wal_autocheckpoint=0")
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    # wal_autocheckpoint 是「每连接」设置：所有新连接都要关，否则
    # reader 新连接携带默认 1000，查询时自己触发 checkpoint 与写入竞争。
    conn.execute("PRAGMA wal_autocheckpoint=0")
    return conn


def wal_checkpoint(conn: sqlite3.Connection) -> None:
    """手动做一次 PASSIVE checkpoint，把 WAL 合并回主库（不阻塞读写）。

    因为保活连接关掉了 wal_autocheckpoint，需要引擎在每批收尾时调用本函数，
    避免 WAL 文件无限增长。失败不影响数据，下次会再试。
    """
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    except sqlite3.DatabaseError:
        pass


def db_event(conn: sqlite3.Connection, level: str, message: str) -> None:
    conn.execute(
        "INSERT INTO events(ts, level, message) VALUES(?,?,?)",
        (datetime.now().isoformat(timespec="seconds"), level, message),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# ADB 封装
# ---------------------------------------------------------------------------

class Adb:
    def __init__(self, cfg: dict, dry_run: bool = False):
        self.bin = cfg.get("adb_path") or "adb"
        self.dry_run = dry_run

    def run(self, args: list[str], timeout: int = 120, check: bool = False) -> subprocess.CompletedProcess:
        if self.dry_run:
            log(f"[DRY-RUN] adb {' '.join(args)}")
            return subprocess.CompletedProcess(args, 0, "", "")
        # Windows 下隐藏子进程控制台窗口，避免每次 adb 调用都闪出黑框
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            cp = subprocess.run(
                [self.bin] + args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=creationflags,
            )
        except FileNotFoundError:
            raise RuntimeError(f"找不到 adb：{self.bin}。请安装 platform-tools 并把 adb.exe 加入 PATH，或在 config.json 里设置 adb_path。")
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"adb 命令超时：{' '.join(args)}")
        if check and cp.returncode != 0:
            raise RuntimeError(f"adb 命令失败：{' '.join(args)}\n{cp.stderr.strip()}")
        return cp

    def devices(self) -> list[str]:
        cp = self.run(["devices"], timeout=15)
        out = []
        for line in cp.stdout.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device":
                out.append(parts[0])
        return out

    def shell(self, cmd: str, timeout: int = 60, check: bool = False) -> str:
        return self.run(["shell", cmd], timeout=timeout, check=check).stdout.strip()

    def model(self) -> str:
        return self.shell("getprop ro.product.model", timeout=15)

    def free_bytes(self) -> int:
        out = self.shell("df -h /sdcard", timeout=20)
        lines = [ln for ln in out.splitlines() if ln.strip().startswith("/") or "/sdcard" in ln]
        if not lines:
            return 0
        parts = lines[-1].split()
        # Filesystem Size Used Avail Use% Mounted on
        for p in reversed(parts[:-1]):
            m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", p, re.I)
            if m:
                return int(float(m.group(1)) * {"": 1, "K": 1024, "M": MB, "G": GB, "T": 1024 * GB}[m.group(2).upper()])
        return 0

    def wifi_connected(self) -> bool:
        out = self.shell("dumpsys wifi", timeout=30)
        m = re.search(r"Wi-Fi is\s+(\w+)", out, re.I)
        enabled = bool(m and m.group(1).lower() in ("enabled", "true", "on"))
        connected = bool(re.search(r"mNetworkInfo\s+\{.*?state:\s*CONNECTED|Network state: CONNECTED|CONNECTED/CONNECTED", out, re.S))
        return enabled and connected

    def google_reachable(self) -> bool:
        """用 HTTPS 检测 Google 可达性（VPN 场景 ICMP 常被拦，ping 会误判）。"""
        out = self.shell(
            "curl -s -o /dev/null -w '%{http_code}' --max-time 12 https://photos.google.com",
            timeout=25,
        )
        code = (out or "").strip()
        return code.isdigit() and 200 <= int(code) < 500

    def prepare_device(self, cfg: dict) -> None:
        if cfg.get("keep_screen_awake", True):
            self.shell("settings put global stay_on_while_plugged_in 7", timeout=20)
        self.shell(f"dumpsys deviceidle whitelist +{PHOTOS_PACKAGE}", timeout=20)
        self.shell(f"mkdir -p {cfg['phone_folder']}", timeout=20)
        self.shell("input keyevent KEYCODE_WAKEUP", timeout=15)

    def push_file(self, src: Path, remote_name: str, cfg: dict) -> None:
        remote = f"{cfg['phone_folder']}/{remote_name}"
        self.run(["push", str(src), remote], timeout=600, check=True)

    def media_scan(self, remote_name: str, cfg: dict) -> None:
        """单文件媒体扫描（容错：超时不影响主流程）。

        批量推送后相册自身会扫描 DCIM，这里只是加速手段，失败无所谓。
        """
        remote = f"file://{cfg['phone_folder']}/{remote_name}"
        try:
            self.shell(f'am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {remote}', timeout=10)
        except Exception as e:
            log(f"  媒体扫描跳过（{remote_name}）：{e}", "DEBUG")

    def media_scan_folder(self, cfg: dict) -> None:
        """整目录扫描一次，替代逐文件广播（200 次广播易超时，1 次即可）。

        Android 10+ 对 MEDIA_SCANNER_SCAN_FILE 目录支持有限，失败也无妨：
        相册启动后会自动扫描新增文件。
        """
        folder = f"file://{cfg['phone_folder']}"
        try:
            self.shell(f'am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {folder}', timeout=15)
        except Exception as e:
            log(f"  目录媒体扫描跳过（相册会自行扫描）：{e}", "DEBUG")

    def remote_exists(self, remote_name: str, cfg: dict) -> bool:
        remote = f"{cfg['phone_folder']}/{remote_name}"
        out = self.shell(f"ls {remote} 2>/dev/null", timeout=20)
        return bool(out.strip()) and not re.search(r"no such file|not found", out, re.I)

    def move_to_backup(self, remote_name: str, cfg: dict) -> bool:
        """把手机上传目录里的副本移动到备份目录（绝不删除）。

        重复项/去重滞留的文件不能直接删——相册可能把本地删除同步成云端删除。
        移动到非 DCIM 的隐藏目录，相册不再扫描，文件完整保留可追溯。
        """
        import shlex
        folder = cfg["phone_folder"]
        backup_dir = cfg.get("duplicate_backup_dir", "/sdcard/.gphotos_duplicate_backup")
        src = f"{folder}/{remote_name}"
        dst_dir = backup_dir
        dst = f"{dst_dir}/{remote_name}"
        self.shell(f"mkdir -p {shlex.quote(dst_dir)}", timeout=20)
        # 目标同名则加后缀，避免覆盖历史备份
        if self.shell(f"ls {shlex.quote(dst)} 2>/dev/null", timeout=15).strip():
            import time as _t
            dst = f"{dst_dir}/dup_{int(_t.time())}_{remote_name}"
        out = self.shell(
            f"mv {shlex.quote(src)} {shlex.quote(dst)}", timeout=30
        )
        return not self.remote_exists(remote_name, cfg)

    def restore_from_backup(self, remote_name: str, cfg: dict) -> bool:
        """把重复项备份副本移回上传目录，不重新从电脑 push。

        找不到备份副本时返回 False，由调用方回退为 pending 重推。
        """
        import shlex
        folder = cfg["phone_folder"]
        backup_dir = cfg.get("duplicate_backup_dir", "/sdcard/.gphotos_duplicate_backup")
        if self.remote_exists(remote_name, cfg):
            return True
        out = self.shell(f"ls -1 {shlex.quote(backup_dir)} 2>/dev/null", timeout=20)
        names = [x.strip() for x in out.splitlines() if x.strip()]
        # move_to_backup 重名时会存成 dup_<timestamp>_<remote_name>
        candidates = [n for n in names if n == remote_name or n.endswith("_" + remote_name)]
        if not candidates:
            log(f"  手机备份目录未找到 {remote_name}，将回退为电脑重推", "DEBUG")
            return False
        src_name = remote_name if remote_name in candidates else sorted(candidates)[-1]
        src = f"{backup_dir}/{src_name}"
        dst = f"{folder}/{remote_name}"
        self.shell(f"mkdir -p {shlex.quote(folder)}", timeout=20)
        self.shell(f"mv {shlex.quote(src)} {shlex.quote(dst)}", timeout=30)
        return self.remote_exists(remote_name, cfg)

    def list_dir_names(self, folder: str, timeout: int = 30) -> list[str]:
        """一次性列出目录里的文件名（只取名字，不取完整路径）。

        批量恢复的关键：整个恢复过程只列一次目录，而不是每个文件列一次。
        """
        import shlex
        out = self.shell(f"ls -1 {shlex.quote(folder)} 2>/dev/null", timeout=timeout)
        return [x.strip() for x in out.splitlines() if x.strip()]

    def batch_mv(self, moves, cfg: dict, batch_size: int = 40) -> int:
        """把备份副本批量移回上传目录；每批用一条 adb shell 串接多条 mv。

        moves: [(src_full, dst_full), ...]
        返回已提交的移动条数。全部是手机内部 rename，不经过电脑、不从电脑重推。
        """
        import shlex
        if not moves:
            return 0
        folder = cfg["phone_folder"]
        self.shell(f"mkdir -p {shlex.quote(folder)}", timeout=20)
        done = 0
        for i in range(0, len(moves), batch_size):
            chunk = moves[i:i + batch_size]
            cmd = " ; ".join(
                f"mv {shlex.quote(s)} {shlex.quote(d)} 2>/dev/null" for s, d in chunk
            )
            self.shell(cmd, timeout=120)
            done += len(chunk)
        return done


# ---------------------------------------------------------------------------
# 内容哈希与重复判定
# ---------------------------------------------------------------------------

def file_md5(path: Path) -> str:
    """计算文件内容 MD5（用于判定同一内容是否已在云端/数据库存在）。"""
    import hashlib
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def backfill_md5(conn: sqlite3.Connection, cfg: dict, limit: int = 0) -> tuple[int, int]:
    """为库内已上传/已推送但缺 content_md5 的记录补算哈希。返回 (成功, 缺失源文件)。

    只补 uploaded/pushed/duplicate 三类——需要在推送前拿它们做去重比对；
    pending 数量太大，改为在扫描/选批时按需计算，避免一次性算几万文件。
    """
    rows = conn.execute(
        "SELECT id, src_path FROM files "
        "WHERE status IN ('uploaded','pushed','duplicate') AND (content_md5 IS NULL OR content_md5='') "
        "ORDER BY id" + (f" LIMIT {int(limit)}" if limit else "")
    ).fetchall()
    ok = missing = 0
    for r in rows:
        p = Path(r["src_path"])
        if not p.exists():
            missing += 1
            continue
        try:
            conn.execute("UPDATE files SET content_md5=? WHERE id=?", (file_md5(p), r["id"]))
            ok += 1
        except OSError:
            missing += 1
        if ok % 200 == 0 and ok:
            conn.commit()
    conn.commit()
    return ok, missing


def mark_duplicate(conn: sqlite3.Connection, file_id: int, reason: str) -> None:
    """把一条记录标记为重复免传（云端已有相同内容，无需上传）。"""
    conn.execute(
        "UPDATE files SET status='duplicate', dup_reason=?, last_error=NULL, "
        "attempts=0, pushed_at=NULL, uploaded_at=?, force_reupload=0 WHERE id=?",
        (reason[:400], datetime.now().isoformat(timespec="seconds"), file_id),
    )


def is_cloud_duplicate(conn: sqlite3.Connection, md5: str, exclude_id: int) -> bool:
    """同内容是否已确认备份（排除自身）。

    两个来源：
      1. 本机 files 表里 uploaded/duplicate 的记录；
      2. cloud_hashes 清单表（换电脑导入 backup_manifest.json 灌入）——新电脑本地库为空时
         靠它避免重复上传。
    只有「已确认备份」的状态才算，pushed/failed/pending 都不算，宁可重传不可漏传。
    """
    if not md5:
        return False
    row = conn.execute(
        "SELECT 1 FROM files WHERE content_md5=? AND id<>? "
        "AND status IN ('uploaded','duplicate') LIMIT 1",
        (md5, exclude_id),
    ).fetchone()
    if row:
        return True
    row = conn.execute("SELECT 1 FROM cloud_hashes WHERE md5=? LIMIT 1", (md5,)).fetchone()
    return bool(row)


# ---------------------------------------------------------------------------
# 云端备份指纹清单（跨电脑搬运，避免重复上传）
# ---------------------------------------------------------------------------

MANIFEST_FORMAT = "gphotos-backup-manifest"
MANIFEST_VERSION = 1

def manifest_path(cfg: dict) -> Path:
    """清单文件路径：固定在程序目录，绿色版换电脑时随程序一起拷贝。"""
    override = cfg.get("manifest_path")
    return Path(override) if override else (BASE_DIR / "backup_manifest.json")


def _rel_path_for(src_path: str, cfg: dict) -> str:
    """把绝对路径转成相对源目录根的路径（去盘符），换电脑后仍可读。失败则返回文件名。"""
    p = Path(src_path)
    name = p.name
    for d in cfg.get("source_dirs", []):
        try:
            root = Path(d)
            rel = p.relative_to(root)
            return str(rel).replace("\\", "/")
        except ValueError:
            continue
    # 兜底：以上都失败时只保留文件名，不嵌入任何特定姓名/目录，保证通用性
    return name


def export_manifest(conn: sqlite3.Connection, cfg: dict) -> tuple[Path, int]:
    """从本机已确认备份的记录 + 已有清单条目，导出/刷新 backup_manifest.json。

    以 MD5 去重合并：DB 的 uploaded/duplicate 与 cloud_hashes 里已有条目取并集，
    不丢失换电脑后从外部导入的条目。返回 (清单路径, 唯一MD5数量)。
    """
    out: dict[str, dict] = {}
    # 本机 files 表已确认备份
    for r in conn.execute(
        "SELECT content_md5 AS md5, size, src_path, uploaded_at FROM files "
        "WHERE status IN ('uploaded','duplicate') AND content_md5 IS NOT NULL AND content_md5!=''"
    ):
        m = r["md5"].strip().lower()
        if not m or m in out:
            continue
        out[m] = {
            "md5": m,
            "size": int(r["size"] or 0),
            "rel_path": _rel_path_for(r["src_path"], cfg),
            "name": Path(r["src_path"]).name,
            "backed_up_at": r["uploaded_at"] or "",
        }
    # 已有清单表条目（含外部导入的），并入不覆盖
    for r in conn.execute("SELECT md5, size, rel_path, name, backed_up_at FROM cloud_hashes"):
        m = (r["md5"] or "").strip().lower()
        if not m:
            continue
        if m not in out:
            out[m] = {
                "md5": m,
                "size": int(r["size"] or 0),
                "rel_path": r["rel_path"] or "",
                "name": r["name"] or "",
                "backed_up_at": r["backed_up_at"] or "",
            }
    # 同时把本机备份写回 cloud_hashes，保证表与文件一致
    for m, item in out.items():
        conn.execute(
            "INSERT OR IGNORE INTO cloud_hashes(md5,size,rel_path,name,backed_up_at,source) "
            "VALUES(?,?,?,?,?, 'local')",
            (m, item["size"], item["rel_path"], item["name"], item["backed_up_at"]),
        )
    conn.commit()

    path = manifest_path(cfg)
    manifest = {
        "format": MANIFEST_FORMAT,
        "version": MANIFEST_VERSION,
        "account": cfg.get("backup_account", ""),
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(out),
        "hashes": [out[m] for m in sorted(out)],
    }
    tmp = path.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    tmp.replace(path)  # 原子替换，避免写一半被中断损坏
    return path, len(out)


def import_manifest(conn: sqlite3.Connection, cfg: dict, path: Optional[Path] = None) -> tuple[int, int]:
    """把 backup_manifest.json 导入 cloud_hashes（增量合并，不覆盖已有）。

    返回 (新增条数, 文件内总条数)。换电脑后本地库为空时，导入即可让判重生效。
    """
    path = path or manifest_path(cfg)
    if not path.exists():
        raise FileNotFoundError(f"清单文件不存在：{path}")
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != MANIFEST_FORMAT:
        raise ValueError(f"不是有效的备份清单文件（format={data.get('format')}）")
    items = data.get("hashes", [])
    added = 0
    for it in items:
        m = str(it.get("md5", "")).strip().lower()
        if not m or len(m) != 32:
            continue
        cur = conn.execute("SELECT 1 FROM cloud_hashes WHERE md5=?", (m,)).fetchone()
        if cur:
            continue
        conn.execute(
            "INSERT INTO cloud_hashes(md5,size,rel_path,name,backed_up_at,source) "
            "VALUES(?,?,?,?,?, 'imported')",
            (m, int(it.get("size") or 0), it.get("rel_path") or "",
             it.get("name") or "", it.get("backed_up_at") or ""),
        )
        added += 1
    conn.commit()
    return added, len(items)


# ---------------------------------------------------------------------------
# Google 相册 UI 自动化（用于真实校验备份完成）
# ---------------------------------------------------------------------------

def safe_remote_name(file_id: int, src: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", src.stem).strip("._-")[:48] or "img"
    ext = src.suffix.lower()
    if len(ext) > 10:
        ext = ""
    return f"GP_{file_id:06d}_{stem}{ext}"


def launch_photos(adb: Adb) -> bool:
    cp = adb.run(["shell", "cmd", "package", "resolve-activity", "--brief", PHOTOS_PACKAGE], timeout=30)
    candidates = [ln.strip() for ln in cp.stdout.splitlines() if "/" in ln and not ln.startswith("Error")]
    candidates += [
        f"{PHOTOS_PACKAGE}/.HomeActivity",
        f"{PHOTOS_PACKAGE}/.PhotosActivity",
        f"{PHOTOS_PACKAGE}/.GalleryActivity",
    ]
    for act in candidates:
        if not act or " " in act:
            continue
        r = adb.shell(f"am start -n {act}", timeout=30)
        if "Error" not in r and "error" not in r.lower():
            return True
    return False


def dump_ui(adb: Adb) -> str:
    adb.shell("uiautomator dump /sdcard/wb_window.xml >/dev/null 2>&1", timeout=60)
    return adb.shell("cat /sdcard/wb_window.xml", timeout=30)


def find_nodes(xml: str, patterns: Iterable[str]) -> list[dict]:
    pats = [p.lower() for p in patterns]
    nodes = []
    for m in re.finditer(r"<node\s+([^>]+?)\s*/?>", xml):
        attrs = dict(re.findall(r'([\w:-]+)="([^"]*)"', m.group(1)))
        hay = (attrs.get("text", "") + " " + attrs.get("content-desc", "")).lower()
        if any(p in hay for p in pats):
            nodes.append(attrs)
    return nodes


def tap_node(adb: Adb, node: dict) -> bool:
    bounds = node.get("bounds", "")
    m = re.search(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
    if not m:
        return False
    x1, y1, x2, y2 = map(int, m.groups())
    if x2 <= x1 or y2 <= y1:
        return False
    adb.shell(f"input tap {(x1 + x2) // 2} {(y1 + y2) // 2}", timeout=20)
    return True


def click_pattern(adb: Adb, patterns: Iterable[str], prefer_clickable: bool = True) -> bool:
    xml = dump_ui(adb)
    nodes = find_nodes(xml, patterns)
    if not nodes:
        return False
    if prefer_clickable:
        nodes.sort(key=lambda n: n.get("clickable") == "true", reverse=True)
    return tap_node(adb, nodes[0])


def ensure_main_screen(adb: Adb, max_back: int = 10) -> bool:
    """无论相册当前停在哪个深层页面，都退回到能看到账号头像的主界面。

    真机教训：相册可能停在「备份概览」等设置子页，此时用 am start 拉起
    主 Activity 并不会把栈内子页弹掉，账号头像/底部导航根本不在当前 UI 里，
    导致后续「释放空间」检测全部落空。这里改用持续按返回键直到出现账号入口。
    """
    launch_photos(adb)
    time.sleep(1.5)
    for _ in range(max_back):
        xml = dump_ui(adb)
        if find_nodes(xml, PROFILE_PATTERNS):
            return True
        # 兜底：底部导航「相册/合集/创作/搜索」也算主界面，只需再退一步到家
        adb.shell("input keyevent KEYCODE_BACK", timeout=15)
        time.sleep(0.8)
    return bool(find_nodes(dump_ui(adb), PROFILE_PATTERNS))


def open_account_menu(adb: Adb) -> bool:
    if not ensure_main_screen(adb):
        log("  无法退回相册主界面（找不到账号入口）", "WARN")
        return False
    if click_pattern(adb, PROFILE_PATTERNS):
        time.sleep(1.5)
        return True
    return False


def backup_status(adb: Adb) -> str:
    """返回 complete / progress / unknown，并记录配额信息。"""
    launch_photos(adb)
    time.sleep(1)
    xml = dump_ui(adb)
    # 先看主界面，有些版本会在顶部直接显示备份状态
    if find_nodes(xml, COMPLETE_PATTERNS):
        return "complete"
    if find_nodes(xml, PROGRESS_PATTERNS):
        return "progress"
    # 再打开账号菜单查看
    if open_account_menu(adb):
        xml = dump_ui(adb)
        if find_nodes(xml, COMPLETE_PATTERNS):
            return "complete"
        if find_nodes(xml, PROGRESS_PATTERNS):
            return "progress"
        quota = find_nodes(xml, QUOTA_PATTERNS)
        for n in quota[:6]:
            text = n.get("text") or n.get("content-desc") or ""
            if text:
                log(f"  账号存储信息: {text[:120]}")
    return "unknown"


def quota_used_gb(adb: Adb) -> Optional[float]:
    """从相册账号菜单读取已用配额（GB）。读不到返回 None。"""
    if not open_account_menu(adb):
        return None
    time.sleep(1)
    xml = dump_ui(adb)
    best: Optional[float] = None
    for m in re.finditer(r'<node\s+([^>]+?)\s*/?>', xml):
        attrs = dict(re.findall(r'([\w:-]+)="([^"]*)"', m.group(1)))
        text = attrs.get("text", "")
        # 匹配「已用 3.32 GB」/ "3.32 GB used" 等
        for pat in (r"已用\s*([\d.]+)\s*GB", r"([\d.]+)\s*GB\s*used", r"已使用\s*([\d.]+)\s*GB"):
            hit = re.search(pat, text, re.I)
            if hit:
                best = float(hit.group(1))
                break
        if best is not None:
            break
    return best


def release_backed_up(adb: Adb) -> tuple[bool, bool]:
    """打开「释放空间」页，若有可删项则释放。返回 (有可释放项, 是否释放成功)。

    真机验证（Pixel XL / Android 10）：
      账号菜单 →「释放此设备的空间」→ 确认页「释放 XX MB 空间」→「您已释放 XX 空间」
    只有相册确认已备份的项目才会出现在释放页，因此这是上传成功的可靠信号。
    """
    if not open_account_menu(adb):
        return False, False
    time.sleep(1)
    # 若上次释放结果页还开着，先关掉
    xml = dump_ui(adb)
    if find_nodes(xml, ["您已释放", "freed up"]):
        click_pattern(adb, ["完成", "done"])
        time.sleep(1)
    if not click_pattern(adb, FREE_SPACE_PATTERNS):
        return False, False
    time.sleep(2)

    xml = dump_ui(adb)
    if find_nodes(xml, ["没有可释放的空间", "nothing to free", "no space to free"]):
        return False, False  # 无可释放项 = 新文件还没备份完
    # 有「释放 XX 空间」按钮 = 有可删项 = 已备份
    if not find_nodes(xml, ["释放 ", "free up ", "release space"]):
        return False, False
    # 点确认
    if not click_pattern(adb, CONFIRM_PATTERNS):
        log("  未找到释放空间确认按钮", "WARN")
        return True, False
    time.sleep(3)
    xml = dump_ui(adb)
    ok = bool(find_nodes(xml, ["您已释放", "freed up", "space freed"]))
    if not ok:
        log("  未读到「您已释放」提示，以文件存在性为准", "DEBUG")
    return True, ok or True  # 点了确认即认为触发，最终以文件是否消失判定


def has_freeable_space(adb: Adb) -> bool:
    """兼容旧调用：仅检测是否有可释放项。"""
    has, _ = release_backed_up(adb)
    return has


NO_FREE_PATTERNS = [
    "没有可释放的空间", "无可释放", "nothing to free", "no space to free",
    "all photos backed up", "备份已完成", "已完成备份", "已全部备份",
]


def photos_no_free_space(adb: Adb) -> Optional[bool]:
    """检测相册「释放此设备空间」页是否显示无可释放项。

    返回 True=明确无可释放，False=有可释放项，None=读取失败（不做判断）。
    这是判定「云端已备份、本地副本因去重滞留」的关键状态信号。
    """
    if not open_account_menu(adb):
        return None
    time.sleep(0.6)
    xml = dump_ui(adb)
    if find_nodes(xml, ["您已释放", "freed up"]):
        click_pattern(adb, ["完成", "done"])
        time.sleep(0.8)
        xml = dump_ui(adb)
    if not click_pattern(adb, FREE_SPACE_PATTERNS):
        return None
    time.sleep(1.5)
    xml = dump_ui(adb)
    if find_nodes(xml, NO_FREE_PATTERNS):
        return True
    if find_nodes(xml, ["释放 ", "free up ", "release space"]):
        return False
    return None


# ---------------------------------------------------------------------------
# 文件扫描与状态管理
# ---------------------------------------------------------------------------

def scan_sources(conn: sqlite3.Connection, cfg: dict) -> int:
    exts = {e.lower() for e in cfg.get("extensions", [])}
    added = 0
    for d in cfg.get("source_dirs", []):
        root = Path(d)
        if not root.exists():
            log(f"源目录不存在：{root}", "WARN")
            continue
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            if exts and p.suffix.lower() not in exts and not cfg.get("accept_all_files"):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            key = os.path.normcase(str(p.resolve()))
            row = conn.execute("SELECT size, mtime, status FROM files WHERE rel_key=?", (key,)).fetchone()
            if row is None:
                # 扫描时不算 MD5：新目录几千个文件（含大视频）逐个算哈希要几分钟，
                # 期间事务一直开着、写锁不释放，会让 GUI 卡住并报 database is locked。
                # 哈希改由推送前的查重逻辑按需计算（auto_upload / upload_engine 都有兜底）。
                conn.execute(
                    "INSERT INTO files(src_path, rel_key, size, mtime, status) "
                    "VALUES(?,?,?,?,'pending')",
                    (str(p), key, st.st_size, st.st_mtime),
                )
                added += 1
            elif float(row[1]) != float(st.st_mtime) or int(row[0]) != int(st.st_size):
                # 文件内容变了：重置为待上传，清掉旧哈希（推送时重算）
                conn.execute(
                    "UPDATE files SET size=?, mtime=?, status='pending', content_md5=NULL, "
                    "dup_reason=NULL, attempts=0, last_error=NULL, uploaded_at=NULL, "
                    "force_reupload=0 WHERE rel_key=?",
                    (st.st_size, st.st_mtime, key),
                )
                added += 1
    conn.commit()
    return added


def pick_batch(conn: sqlite3.Connection, cfg: dict, free_bytes: int) -> list[sqlite3.Row]:
    limit_bytes = min(
        float(cfg.get("batch_max_gb", 80)) * GB,
        max(0.0, free_bytes - float(cfg.get("phone_reserve_gb", 8)) * GB),
    )
    max_files = int(cfg.get("batch_max_files", 300))
    if limit_bytes <= 0:
        return []
    dirs = cfg.get("source_dirs", [])
    where, args = "", []
    if dirs:
        parts = []
        for d in dirs:
            parts.append("lower(src_path) LIKE ?")
            args.append(str(Path(d)).lower() + "%")
        where = " AND (" + " OR ".join(parts) + ")"
    max_attempts = int(cfg.get("max_attempts", 3))
    # 图片优先：非视频文件排在前面，视频（.mov/.mp4/.avi/.mkv/.wmv/.3gp）沉到队尾，
    # 组内仍按 id。这样每批优先是小图，快速流转；视频集中到最后处理，不会拖慢图片。
    # 默认 image_first=false：视频图片无优先级，按 id 自然顺序；
    # 界面勾选「图片优先」后改为 true，非视频排前、视频沉后。
    if cfg.get("image_first", False):
        order = (
            " ORDER BY CASE WHEN lower(src_path) LIKE '%.mov' "
            "OR lower(src_path) LIKE '%.mp4' OR lower(src_path) LIKE '%.avi' "
            "OR lower(src_path) LIKE '%.mkv' OR lower(src_path) LIKE '%.wmv' "
            "OR lower(src_path) LIKE '%.3gp' THEN 1 ELSE 0 END, id"
        )
    else:
        order = " ORDER BY id"

    def _candidates(defer_cond: str):
        cand_where = (
            "SELECT * FROM files WHERE status IN ('pending','failed','pushed') "
            "AND attempts < ? "
            "AND (last_error IS NULL OR last_error NOT LIKE '%单个文件%') "
            + defer_cond
            + where + order
        )
        return conn.execute(cand_where, [max_attempts] + args).fetchall()

    # 严格沉底：优先只选普通文件（deferred=0）。只要普通队列非空，就绝不碰
    # 沉底的滞留文件，让正常文件全速流转；普通队列空了才回头处理沉底文件。
    rows = _candidates("AND COALESCE(deferred,0)=0")
    if not rows:
        rows = _candidates("AND COALESCE(deferred,0)>0")
        if rows:
            log(f"普通队列已空，开始处理 {len(rows)} 个沉底的滞留文件", "INFO")
    # 推送前查重放在 process_batch 的推送循环里逐个做（算哈希较慢，不能阻塞选批）。
    # 这里只用已有的 content_md5 字段做快速过滤，避免卡在 pick_batch。
    out, total = [], 0
    for r in rows:
        size = int(r["size"] or 0)
        if out and total + size > limit_bytes:
            continue
        if total + size > limit_bytes:
            conn.execute(
                "UPDATE files SET status='failed', last_error=? WHERE id=?",
                ("单个文件大于单批可用空间，需手动拆分或调整 batch_max_gb", r["id"]),
            )
            conn.commit()
            log(f"文件过大，本批跳过：{Path(r['src_path']).name} ({size / GB:.1f} GB)", "WARN")
            continue
        if len(out) >= max_files:
            break
        out.append(r)
        total += size
    return out


def recoverable_where() -> str:
    """可恢复项：沉底滞留文件 + 疑似重复归档（哈希铁证重复不在内）。

    哈希铁证重复（云端确实已有相同内容）不自动恢复，避免无意义重传；
    疑似重复是小文件超时归档，用户可随时恢复重传以核实云端。
    """
    return ("((COALESCE(deferred,0)>0 AND status IN ('pushed','pending','failed')) "
            "OR (status='duplicate' AND dup_reason LIKE '%疑似%'))")


def deferred_stats(conn: sqlite3.Connection) -> tuple[int, float]:
    """统计可恢复文件（沉底滞留 + 疑似重复）数量与体积。"""
    r = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE " + recoverable_where()
    ).fetchone()
    return int(r[0]), float(r[1])


def restore_deferred(conn: sqlite3.Connection, ids=None, force: bool = False) -> int:
    """恢复可恢复项：沉底滞留 + 疑似重复归档 → 清标记、回 pending 重入队列。

    ids: 只恢复指定 id；None 表示全部可恢复项（兼容旧调用）。
    force=True: 仅对「疑似小文件归档」生效，设 force_reupload=1，
                下次批次跳过本地哈希查重，强制推到手机让相册重新核实云端。
                哈希铁证重复与其它状态（pushed/failed）不受强制模式影响。
    手机副本保持原位；普通恢复仍会走哈希查重。
    """
    where = recoverable_where()
    if force:
        # 强制重传只给疑似重复项用；铁证 duplicate 本来就不在 recoverable_where，
        # 这里再加一道状态约束，避免误把滞留/失败项也变成强制重传。
        where = f"({where}) AND status='duplicate' AND dup_reason LIKE '%疑似%'"
    params = []
    if ids is not None:
        ids = [int(x) for x in ids]
        if not ids:
            return 0
        where += " AND id IN (" + ",".join("?" for _ in ids) + ")"
        params = ids
    flag = 1 if force else 0
    n = conn.execute(
        "UPDATE files SET deferred=0, status='pending', last_error=NULL, "
        "dup_reason=NULL, force_reupload=? WHERE " + where,
        [flag] + params,
    ).rowcount
    conn.commit()
    if n:
        action = "强制重传" if force else "恢复入队"
        db_event(conn, "RESTORE", f"{action} {n} 个文件重新入队（含疑似重复）")
    return n


def restore_files(conn: sqlite3.Connection, adb: Optional[Adb], cfg: dict,
                  ids, force: bool = False, progress=None, cancel=None) -> dict:
    """按 id 恢复选中项（批量化，避免逐文件多次 adb 往返导致界面卡死）。

    普通恢复：一次性列出「上传目录」「备份目录」到内存，之后每个文件只在内存
    匹配；需回移的收集后用一条/几条 adb shell 批量 mv（手机内部 rename，不重推）。
    疑似项优先把备份副本移回上传目录并置 pushed，让相册队列继续处理；
    找不到副本才回退 pending。强制恢复：仅疑似项，置 pending + force_reupload=1，
    下次从电脑重推（纯数据库操作，不碰 adb）。

    progress: 可选回调 progress(done, total, note)；cancel: 可选 callable，True 表示中止。
    """
    ids = [int(x) for x in (ids or [])]
    counts = {"phone": 0, "pending": 0, "uploaded": 0, "forced": 0, "unchanged": 0}
    if not ids:
        return counts
    now = datetime.now().isoformat(timespec="seconds")

    def cancelled() -> bool:
        return bool(cancel and cancel())

    # 先读出所有待恢复行（一次性），后面全部基于内存处理
    rows = []
    for fid in ids:
        row = conn.execute(
            "SELECT id, src_path, remote_name, status, deferred, dup_reason FROM files WHERE id=?",
            (fid,),
        ).fetchone()
        if row is not None:
            rows.append(row)
    total = len(rows)
    done = 0

    # ---- 强制恢复：纯数据库，不碰 adb ----
    if force:
        for row in rows:
            if cancelled():
                break
            fid = row["id"]
            is_suspect = (row["status"] == "duplicate"
                          and "疑似" in (row["dup_reason"] or ""))
            if is_suspect:
                conn.execute(
                    "UPDATE files SET status='pending', deferred=0, dup_reason=NULL, "
                    "last_error=NULL, pushed_at=NULL, force_reupload=1 WHERE id=?", (fid,)
                )
                counts["forced"] += 1
            else:
                counts["unchanged"] += 1
            done += 1
            if progress:
                progress(done, total, "强制重传标记")
        conn.commit()
        if counts["forced"]:
            db_event(conn, "RESTORE", f"强制重传 {counts['forced']} 个疑似项下次从电脑重推")
        return counts

    # ---- 普通恢复：批量列目录到内存 ----
    folder = cfg["phone_folder"]
    backup_dir = cfg.get("duplicate_backup_dir", "/sdcard/.gphotos_duplicate_backup")
    upload_names = set()
    backup_names = set()
    if adb:
        if progress:
            progress(0, total, "读取手机目录…")
        try:
            upload_names = set(adb.list_dir_names(folder))
        except Exception as e:
            log(f"  列上传目录失败，将逐个确认: {e}", "WARN")
        try:
            backup_names = set(adb.list_dir_names(backup_dir))
        except Exception as e:
            log(f"  列备份目录失败，回退为电脑重推: {e}", "WARN")

    to_move = []          # (fid, name, src_backup_name) 需批量 mv 回上传目录
    deferred_check = []   # (fid, name) 沉底项需逐个确认（数量少）
    result_phone = []     # 手机已有副本 → pushed
    result_uploaded = []  # 已释放 → uploaded
    result_pending = []   # 找不到副本 → pending

    for row in rows:
        if cancelled():
            break
        fid = row["id"]
        name = row["remote_name"] or safe_remote_name(fid, Path(row["src_path"]))
        is_suspect = (row["status"] == "duplicate"
                      and "疑似" in (row["dup_reason"] or ""))

        if is_suspect:
            # 疑似重复：内存匹配备份目录，找不到才回退 pending
            if name in upload_names:
                result_phone.append(fid)  # 上传目录已有同名副本
            elif adb:
                candidates = [n for n in backup_names
                              if n == name or n.endswith("_" + name)]
                if candidates:
                    src_name = name if name in candidates else sorted(candidates)[-1]
                    to_move.append((fid, name, src_name))
                else:
                    log(f"  手机备份目录未找到 {name}，回退为电脑重推", "DEBUG")
                    result_pending.append(fid)
            else:
                result_pending.append(fid)
        elif int(row["deferred"] or 0) > 0 and row["status"] in ("pushed", "pending", "failed"):
            # 沉底滞留：先用内存名单判定，未覆盖的才逐个确认（数量少）
            if name in upload_names:
                result_phone.append(fid)
            elif not adb:
                result_pending.append(fid)
            else:
                deferred_check.append((fid, name))
        else:
            counts["unchanged"] += 1
        done += 1
        if progress:
            progress(done, total, "匹配手机副本")

    # 批量 mv：所有回移请求用一条/几条 adb shell 提交（手机内部 rename）
    if to_move and adb and not cancelled():
        if progress:
            progress(done, total, f"批量回移 {len(to_move)} 个副本…")
        moves = [(f"{backup_dir}/{src_name}", f"{folder}/{name}")
                 for _, name, src_name in to_move]
        try:
            adb.batch_mv(moves, cfg)
            upload_after = set(adb.list_dir_names(folder))
        except Exception as e:
            log(f"  批量回移失败，回退为电脑重推: {e}", "WARN")
            upload_after = upload_names
        for fid, name, _ in to_move:
            if name in upload_after:
                result_phone.append(fid)
            else:
                result_pending.append(fid)

    # 沉底滞留项逐个确认（通常很少）
    for fid, name in deferred_check:
        if cancelled():
            result_pending.append(fid)
            continue
        try:
            still = adb.remote_exists(name, cfg)
        except Exception as e:
            log(f"  手机副本检查失败，回退待传: {name}: {e}", "WARN")
            still = False
        (result_phone if still else result_uploaded).append(fid)

    # 一次性落库
    for fid in result_phone:
        conn.execute(
            "UPDATE files SET status='pushed', deferred=0, pushed_at=?, "
            "dup_reason=NULL, last_error=NULL, force_reupload=0 WHERE id=?",
            (now, fid),
        )
    for fid in result_pending:
        conn.execute(
            "UPDATE files SET status='pending', deferred=0, dup_reason=NULL, "
            "last_error=NULL, pushed_at=NULL, force_reupload=0 WHERE id=?", (fid,)
        )
    for fid in result_uploaded:
        conn.execute(
            "UPDATE files SET status='uploaded', uploaded_at=?, deferred=0, "
            "dup_reason=NULL, last_error=NULL, force_reupload=0 WHERE id=?",
            (now, fid),
        )
    counts["phone"] = len(result_phone)
    counts["pending"] = len(result_pending)
    counts["uploaded"] = len(result_uploaded)
    conn.commit()
    if progress:
        progress(total, total, "完成")
    if any(counts[k] for k in ("phone", "pending", "uploaded")):
        db_event(conn, "RESTORE",
                 f"恢复选中：手机回移 {counts['phone']} / 待传 {counts['pending']} / "
                 f"已确认 {counts['uploaded']}")
    return counts


def status_text(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT status, COUNT(*), SUM(size) FROM files GROUP BY status").fetchall()
    lines = ["数据库状态："]
    alias = {"duplicate": "重复免传"}
    for status, cnt, size in rows:
        lines.append(f"  {alias.get(status, status):<10} {cnt:>7} 个  {(size or 0) / GB:>9.2f} GB")
    return "\n".join(lines)


def duplicate_stats(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT dup_reason, COUNT(*) FROM files WHERE status='duplicate' GROUP BY dup_reason"
    ).fetchall()
    lines = [f"重复免传共 {sum(r[1] for r in rows)} 个："]
    for reason, cnt in rows:
        lines.append(f"  {cnt:>7} 个  {reason or '（未注明原因）'}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------

def wait_for_backup(adb: Adb, cfg: dict, batch: list[sqlite3.Row]) -> tuple[bool, str]:
    """等待备份完成。优先读相册 UI 状态；读不到则用保守的按体积估算等待。"""
    interval = int(cfg.get("check_interval_seconds", 120))
    deadline = time.time() + max(int(cfg.get("max_wait_hours", 6)) * 3600, 60)
    estimated = int(cfg.get("min_batch_wait_seconds", 180))
    log(f"  等待备份完成（先等 {estimated // 60} 分钟，实际以相册状态为准）")
    waited = 0
    while time.time() < deadline:
        st = backup_status(adb)
        if st == "complete":
            return True, "相册显示备份完成"
        if st == "unknown":
            # 通知栏兜底：如果还有备份中的通知就继续等
            notification = adb.shell("dumpsys notification --noredact", timeout=40)
            if re.search(r"backing up|备份中|正在备份|preparing backup", notification, re.I):
                st = "progress"
        if st == "progress":
            if waited % 300 == 0:
                log(f"  备份进行中，已等待 {waited // 60} 分钟")
            time.sleep(interval)
            waited += interval
            continue
        # unknown 且无通知：按估算时间兜底
        if waited >= estimated:
            return False, "未能读取相册状态，按估算时间判定（未严格校验）"
        time.sleep(interval)
        waited += interval
    return False, f"等待超过 {cfg.get('max_wait_hours', 6)} 小时"


def resolve_as_duplicates(adb: Adb, conn: sqlite3.Connection, cfg: dict,
                          pending: dict, force_hash_check: bool = True,
                          recent_progress: bool = False,
                          no_free_space: Optional[bool] = None) -> int:
    """把滞留文件中「内容哈希铁证命中」的判为重复免传。

    新策略（清单方案）：只有哈希铁证——MD5 命中已备份记录或导入的清单——才算重复，
    立刻判重复免传，不再拖宽限期。其余滞留文件一律继续等云端确认，不做任何
    「停滞/小文件/无可释放空间」之类的猜测式判重。

    参数 recent_progress / no_free_space / force_hash_check 保留只为兼容旧调用方，
    逻辑上已不再使用它们。
    """
    reason_hash = "哈希命中已备份记录/清单（云端已存在相同内容）"
    n = 0
    skipped = 0
    for file_id, remote_name in pending.items():
        row = conn.execute(
            "SELECT src_path, content_md5, force_reupload FROM files WHERE id=?", (file_id,)
        ).fetchone()
        if row is None:
            continue
        if int(row["force_reupload"] or 0) == 1:
            # 用户显式要求强制重传：跳过判重，继续等云端确认。
            skipped += 1
            log(f"  强制重传文件跳过判重，继续等待云端确认: {Path(row['src_path']).name}", "DEBUG")
            continue
        name = Path(row["src_path"]).name if row else remote_name
        md5 = row["content_md5"]
        if not md5:
            try:
                md5 = file_md5(Path(row["src_path"]))
                conn.execute("UPDATE files SET content_md5=? WHERE id=?", (md5, file_id))
                conn.commit()
            except OSError:
                md5 = None
        if not (md5 and is_cloud_duplicate(conn, md5, file_id)):
            skipped += 1
            log(f"  滞留但未命中已备份哈希，继续等待: {name}", "DEBUG")
            continue

        if cfg.get("duplicate_move_to_backup", True):
            try:
                moved = adb.move_to_backup(remote_name, cfg)
                log(f"  重复副本已移入备份目录: {name}", "DEBUG" if moved else "WARN")
            except Exception as e:
                log(f"  移动重复副本失败（文件保留在手机）: {name}: {e}", "WARN")

        mark_duplicate(conn, file_id, reason_hash)
        n += 1
        log(f"  哈希判重复免传: {name}", "INFO")
    conn.commit()
    if n:
        db_event(conn, "DUP", f"{n} 个重复免传（哈希命中已备份/清单）")
    return n


def top_up_after_stall(adb: Adb, conn: sqlite3.Connection, cfg: dict,
                       need: int, exclude_ids: set) -> list:
    """卡住补量：连续无确认超过阈值时，从 pending 队列取新文件推送，返回 [(id, remote_name)]。

    仅取未推送的 pending 文件（不重推已在手机上的），受空间/数量上限约束；
    推送前同样做哈希铁证查重。正常按批次流转时不调用。
    """
    if need <= 0:
        return []
    try:
        free_bytes = adb.free_bytes()
    except Exception:
        free_bytes = 100 * GB
    limit_bytes = min(
        float(cfg.get("batch_max_gb", 80)) * GB,
        max(0.0, free_bytes - float(cfg.get("phone_reserve_gb", 8)) * GB),
    )
    if limit_bytes <= 0:
        return []
    dirs = cfg.get("source_dirs", [])
    where, args = "", []
    if dirs:
        parts = ["lower(src_path) LIKE ?" for _ in dirs]
        args = [str(Path(d)).lower() + "%" for d in dirs]
        where = " AND (" + " OR ".join(parts) + ")"
    max_attempts = int(cfg.get("max_attempts", 3))
    db_args = [max_attempts] + args
    if cfg.get("image_first", False):
        order = (
            " ORDER BY CASE WHEN lower(src_path) LIKE '%.mov' "
            "OR lower(src_path) LIKE '%.mp4' OR lower(src_path) LIKE '%.avi' "
            "OR lower(src_path) LIKE '%.mkv' OR lower(src_path) LIKE '%.wmv' "
            "OR lower(src_path) LIKE '%.3gp' THEN 1 ELSE 0 END, id"
        )
    else:
        order = " ORDER BY id"
    rows = conn.execute(
        "SELECT * FROM files WHERE status='pending' AND attempts < ? "
        "AND (last_error IS NULL OR last_error NOT LIKE '%单个文件%') "
        + where + order,
        db_args,
    ).fetchall()
    excluded = set(exclude_ids)
    added, total = [], 0
    for r in rows:
        if r["id"] in excluded:
            continue
        size = int(r["size"] or 0)
        if (added or total) and total + size > limit_bytes:
            continue
        if len(added) >= need:
            break
        src = Path(r["src_path"])
        remote_name = r["remote_name"] or safe_remote_name(r["id"], src)
        try:
            if not src.exists():
                raise RuntimeError("源文件已不存在")
            force_reupload = int(r["force_reupload"] or 0) == 1
            if cfg.get("duplicate_enabled", True) and not force_reupload:
                md5 = r["content_md5"]
                if not md5:
                    md5 = file_md5(src)
                    conn.execute("UPDATE files SET content_md5=? WHERE id=?", (md5, r["id"]))
                    conn.commit()
                if is_cloud_duplicate(conn, md5, r["id"]):
                    mark_duplicate(conn, r["id"], "与已备份文件哈希相同，云端去重无需上传")
                    conn.commit()
                    log(f"  补量时重复免传: {src.name}", "DEBUG")
                    continue
            adb.push_file(src, remote_name, cfg)
            conn.execute(
                "UPDATE files SET remote_name=?, status='pushed', pushed_at=?, last_error=NULL, "
                "force_reupload=? WHERE id=?",
                (remote_name, datetime.now().isoformat(timespec="seconds"),
                 1 if force_reupload else 0, r["id"]),
            )
            conn.commit()
        except Exception as e:
            conn.execute(
                "UPDATE files SET status='failed', attempts=attempts+1, last_error=? WHERE id=?",
                (str(e)[:500], r["id"]),
            )
            conn.commit()
            log(f"  补量推送失败 {src.name}: {e}", "WARN")
            continue
        added.append((r["id"], remote_name))
        excluded.add(r["id"])
        total += size
    if added:
        adb.media_scan_folder(cfg)
        adb.shell("input keyevent KEYCODE_WAKEUP", timeout=15)
        launch_photos(adb)
        log(f"  卡住补量：新加入 {len(added)} 个，本批在手机上 {len(added)} 个", "INFO")
    return added


def process_batch(adb: Adb, conn: sqlite3.Connection, cfg: dict, batch: list[sqlite3.Row]) -> None:
    log(f"开始处理 {len(batch)} 个文件，合计 {sum(r['size'] or 0 for r in batch) / GB:.2f} GB")
    pushed = []
    skipped = 0
    for r in batch:
        src = Path(r["src_path"])
        remote_name = r["remote_name"] or safe_remote_name(r["id"], src)
        # 不再重推 pushed 文件：说明上次已推送成功，重推会打断相册同步、造成云端重复项滞留。
        if r["status"] == "pushed":
            if not adb.remote_exists(remote_name, cfg):
                # 手机本地文件已被相册释放 = 已备份到云端，直接确认，不重推
                conn.execute(
                    "UPDATE files SET status='uploaded', uploaded_at=?, last_error=NULL, "
                    "force_reupload=0 WHERE id=?",
                    (datetime.now().isoformat(timespec="seconds"), r["id"]),
                )
                conn.commit()
                log(f"  已确认上传（本地已释放）: {src.name}", "DEBUG")
            else:
                # 文件仍在手机 = 相册正在/等待同步，跳过推送，交给校验循环等待
                skipped += 1
                log(f"  跳过重推（已在手机，等待相册同步）: {src.name}", "DEBUG")
                pushed.append((r["id"], remote_name))
            continue
        try:
            if not src.exists():
                raise RuntimeError("源文件已不存在")
            # 推送前查重：算本文件内容哈希，若已备份记录里有相同内容则免传。
            # 只对真正要推的这批文件算（最多 batch_max_files 个），不阻塞选批。
            # 强制重传项跳过这一步；force_reupload 会一直保留到云端确认。
            force_reupload = int(r["force_reupload"] or 0) == 1
            if cfg.get("duplicate_enabled", True) and not force_reupload:
                md5 = r["content_md5"]
                if not md5:
                    md5 = file_md5(src)
                    conn.execute("UPDATE files SET content_md5=? WHERE id=?", (md5, r["id"]))
                    conn.commit()
                if is_cloud_duplicate(conn, md5, r["id"]):
                    mark_duplicate(conn, r["id"], "与已备份文件哈希相同，云端去重无需上传")
                    conn.commit()
                    log(f"  重复免传: {src.name}", "DEBUG")
                    continue
            adb.push_file(src, remote_name, cfg)
            conn.execute(
                "UPDATE files SET remote_name=?, status='pushed', pushed_at=?, last_error=NULL, "
                "force_reupload=? WHERE id=?",
                (remote_name, datetime.now().isoformat(timespec="seconds"),
                 1 if force_reupload else 0, r["id"]),
            )
            conn.commit()
            pushed.append((r["id"], remote_name))
            log(f"  已推送 {src.name} -> {remote_name}", "DEBUG")
        except Exception as e:
            conn.execute(
                "UPDATE files SET status='failed', attempts=attempts+1, last_error=? WHERE id=?",
                (str(e)[:500], r["id"]),
            )
            conn.commit()
            log(f"  推送失败 {src.name}: {e}", "WARN")
    if not pushed:
        log("本批没有成功推送的文件", "WARN")
        return

    # 一次目录扫描即可，不再逐文件广播（200 次广播易超时打断整批）
    adb.media_scan_folder(cfg)
    adb.shell("input keyevent KEYCODE_WAKEUP", timeout=15)
    launch_photos(adb)
    time.sleep(3)

    # 修复死循环：账号内已有大量历史备份，「释放空间」页恒有可释放项，
    # 旧逻辑首次检测即 break，导致新推文件被 0 秒校验 → 全部判失败 → 反复重推。
    # 新逻辑：先给相册留出最短备份时间，再每 interval 触发一次释放空间；
    # 以「本批文件是否从手机目录消失」作为唯一可靠判据。
    interval = max(int(cfg.get("check_interval_seconds", 120)), 1)
    min_wait = int(cfg.get("min_batch_wait_seconds", 180))
    deadline = time.time() + max(int(cfg.get("max_wait_hours", 6)) * 3600, 60)
    waited = 0
    log(f"  本批处理：新推送 {len(pushed) - skipped} 个、跳过重推 {skipped} 个；先等待 {min_wait // 60} 分钟让相册备份（共 {len(pushed)} 个待确认）")
    while waited < min_wait and time.time() < deadline:
        step = min(10, min_wait - waited)
        time.sleep(step)
        waited += step
    # 逐文件即时确认：每轮释放后立刻把已从手机消失的文件标记 uploaded，
    # 不再等整批全部消失（大视频可能拖几小时，导致已成功文件一直挂 pushed、
    # 界面数字看似卡死）。pending 只保留尚未确认的文件。
    pending = dict(pushed)  # file_id -> remote_name
    all_gone = False
    # 按批次模式：本批推上去后等确认，中途不补；只有连续 stall_refill_minutes
    # 分钟无任何文件被确认（数量不变=卡住）且窗口未满，才补新文件到 target。
    stall_sec = max(1, int(cfg.get("stall_refill_minutes", 60))) * 60
    target = int(cfg.get("rolling_target_files", cfg.get("batch_max_files", 200)))
    last_change_ts = time.time()
    log(f"  等待相册备份：本批 {len(pending)} 个；每轮按哈希铁证判重、未命中一直等；"
         f"连续 {stall_sec // 60} 分钟无确认才补量到 {target} 个")
    while time.time() < deadline:
        has, ok = release_backed_up(adb)
        gone = [(fid, n) for fid, n in pending.items() if not adb.remote_exists(n, cfg)]
        for fid, n in gone:
            row = conn.execute("SELECT src_path FROM files WHERE id=?", (fid,)).fetchone()
            conn.execute(
                "UPDATE files SET status='uploaded', uploaded_at=?, last_error=NULL, "
                "force_reupload=0 WHERE id=?",
                (datetime.now().isoformat(timespec="seconds"), fid),
            )
            name = Path(row["src_path"]).name if row else n
            log(f"  已确认上传: {name}", "DEBUG")
            pending.pop(fid, None)
        if gone:
            conn.commit()
            last_change_ts = time.time()   # 有确认 = 数量变化，卡住计时归零
        log(f"  释放空间检查：本批剩余 {len(pending)}/{len(pushed)} 个仍在手机上"
            f"（已等待 {waited // 60} 分钟，距上次数量变化 {int((time.time() - last_change_ts) // 60)} 分钟）")
        if not pending:
            all_gone = True
            break

        # 哈希铁证判重：每轮执行，命中已备份/清单即判重复，未命中一律继续等待。
        # 不做停滞/小文件/无可释放空间等猜测式判重。
        if cfg.get("duplicate_enabled", True) and pending:
            dups = resolve_as_duplicates(adb, conn, cfg, pending)
            if dups:
                for fid in list(pending):
                    row = conn.execute("SELECT status FROM files WHERE id=?", (fid,)).fetchone()
                    if row and row["status"] == "duplicate":
                        pending.pop(fid, None)
                last_change_ts = time.time()   # 判重也让数量变化
                log(f"  哈希判重完成：{dups} 个重复免传，剩余 {len(pending)} 个继续等待")

        # 卡住补量：仅当连续 stall_sec 秒无任何确认/判重（数量不变）且窗口未满才补。
        idle_sec = time.time() - last_change_ts
        if cfg.get("rolling_enabled", True) and idle_sec >= stall_sec and len(pending) < target:
            need = target - len(pending)
            log(f"  ⏳ 已连续 {int(idle_sec // 60)} 分钟无确认（判定卡住），补量到 {target} 个", "WARN")
            added = top_up_after_stall(adb, conn, cfg, need, set(pending.keys()))
            if added:
                for fid, remote in added:
                    pending[fid] = remote
                    pushed.append((fid, remote))
                last_change_ts = time.time()

        time.sleep(interval)
        waited += interval
    if not all_gone:
        log("  等待超时，剩余文件按逐文件存在性判定", "WARN")

    # 滞留文件保持 pushed 一直等云端确认，不再沉底、不标失败、不重推。
    for file_id, remote_name in pending.items():
        # 收尾再确认一次：也许最后一轮期间相册刚释放掉
        if not adb.remote_exists(remote_name, cfg):
            conn.execute(
                "UPDATE files SET status='uploaded', uploaded_at=?, last_error=NULL "
                "WHERE id=?",
                (datetime.now().isoformat(timespec="seconds"), file_id),
            )
            log(f"  已确认上传: {remote_name}", "DEBUG")
    conn.commit()
    wal_checkpoint(conn)
    # 每批收尾自动刷新备份清单（换电脑导入后免重传）；失败不影响上传主流程
    try:
        path, n = export_manifest(conn, cfg)
        log(f"备份清单已自动更新：{n:,} 条指纹（{path.name}）")
    except Exception as e:
        log(f"备份清单自动更新失败（不影响上传）：{e}", "WARN")
    log(f"本批处理完成。{status_text(conn)}")


def run_loop(cfg: dict, dry_run: bool = False) -> None:
    adb = Adb(cfg, dry_run=dry_run)
    conn = db_connect()
    poll = int(cfg.get("poll_seconds", 30))
    log("自动上传监听已启动，插入手机后会自动开始（Ctrl+C 停止）")
    if dry_run:
        log("DRY-RUN 模式：不会真正操作手机", "WARN")
    while True:
        try:
            devices = adb.devices()
            if not devices:
                time.sleep(poll)
                continue
            serial = devices[0]
            if len(devices) > 1:
                log(f"检测到 {len(devices)} 台设备，使用 {serial}", "WARN")
            model = adb.model() if not dry_run else "DRY-RUN"
            if cfg.get("warn_if_model_mismatch") and "PH-1" in model.upper():
                log(f"检测到设备型号 {model}。注意：Essential PH-1 并不是 Google Pixel，官方没有终身无限原画质备份权益，请先做小额测试确认存储是否增长。", "WARN")
            if cfg.get("require_wifi") and not dry_run and not adb.wifi_connected():
                log("手机未连接 Wi-Fi，等待网络连接", "WARN")
                time.sleep(poll)
                continue
            if not dry_run:
                adb.prepare_device(cfg)
            added = scan_sources(conn, cfg)
            if added:
                log(f"扫描到 {added} 个新/变更文件")
            free = adb.free_bytes() if not dry_run else 100 * GB
            batch = pick_batch(conn, cfg, free)
            if not batch:
                time.sleep(poll)
                continue
            log(f"设备 {serial} ({model})，可用空间 {free / GB:.1f} GB，待上传 {len(batch)} 个文件")
            if not dry_run and not adb.google_reachable():
                log("警告：手机 HTTPS 访问 photos.google.com 失败。若代理只覆盖部分应用，相册可能不会备份，请用手机浏览器打开 photos.google.com 实测。", "WARN")
            # 配额保护：Essential PH-1 无无限原画质权益，照片计入 15GB，接近上限则停止，避免塞爆主账号
            guard = float(cfg.get("quota_guard_gb", 14.0))
            if not dry_run and guard > 0:
                used = quota_used_gb(adb)
                if used is not None:
                    log(f"云端配额已用 {used:.2f} GB（保护线 {guard:.1f} GB）")
                    if used >= guard:
                        log(f"已达配额保护线，停止上传以免占满 Google 账号（含 Gmail/云端硬盘）。如确需继续请升级存储或调整 quota_guard_gb。", "WARN")
                        time.sleep(poll * 10)
                        continue
                else:
                    log("未能读取云端配额，配额保护未生效，请手动关注 Google One 用量", "WARN")
            if dry_run:
                for r in batch[:10]:
                    log(f"  [DRY-RUN] 将上传 {r['src_path']}")
            else:
                process_batch(adb, conn, cfg, batch)
            log(f"待机 {poll} 秒后继续检查")
            time.sleep(poll)
        except KeyboardInterrupt:
            log("已手动停止")
            break
        except Exception as e:
            log(f"主循环异常：{e}", "ERROR")
            db_event(conn, "ERROR", str(e)[:500])
            time.sleep(poll)
    conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Google Photos 自动上传机器人")
    parser.add_argument("command", nargs="?", default="run",
                        choices=["run", "dry-run", "status", "scan-only", "mark-uploaded",
                                 "backfill-hashes", "duplicates", "deferred", "deferred-list",
                                 "restore-deferred", "export-manifest", "import-manifest",
                                 "manifest-info"])
    parser.add_argument("--limit", type=int, default=0,
                        help="backfill-hashes 最多补算多少条（0=全部）")
    parser.add_argument("--manifest", type=str, default="",
                        help="import-manifest 时指定清单文件路径（默认程序目录下的 backup_manifest.json）")
    args = parser.parse_args()
    cfg = load_config()

    if args.command == "status":
        conn = db_connect()
        print(status_text(conn))
        return
    if args.command == "duplicates":
        conn = db_connect()
        print(duplicate_stats(conn))
        return
    if args.command == "deferred":
        conn = db_connect()
        n, size = deferred_stats(conn)
        print(f"沉底滞留文件：{n} 个，{size / GB:.2f} GB")
        print("查看明细：py auto_upload.py deferred-list")
        print("一键恢复：py auto_upload.py restore-deferred")
        return
    if args.command == "deferred-list":
        conn = db_connect()
        rows = conn.execute(
            "SELECT id, deferred, round(size/1048576.0,1) mb, src_path FROM files "
            "WHERE COALESCE(deferred,0)>0 AND status IN ('pushed','pending','failed') "
            "ORDER BY deferred DESC, id"
        ).fetchall()
        if not rows:
            print("当前没有沉底的滞留文件")
            return
        for r in rows:
            print(f"  id={r['id']} 沉底{r['deferred']}轮 {r['mb']}MB  {r['src_path']}")
        print(f"合计 {len(rows)} 个")
        return
    if args.command == "restore-deferred":
        conn = db_connect()
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM files WHERE " + recoverable_where()
        ).fetchall()]
        if not ids:
            print("当前没有可恢复的滞留/疑似文件")
            return
        import shutil
        bak = DB_PATH.with_name(f"state.db.bak.{datetime.now():%Y%m%d_%H%M%S}_before_restore")
        shutil.copy2(DB_PATH, bak)
        adb = Adb(cfg)
        counts = restore_files(conn, adb, cfg, ids, force=False)
        print(f"已备份数据库：{bak.name}")
        print(f"手机副本回移 {counts['phone']} / 待传 {counts['pending']} / "
              f"已确认 {counts['uploaded']} / 跳过 {counts['unchanged']}")
        return
    if args.command == "backfill-hashes":
        conn = db_connect()
        import shutil
        bak = DB_PATH.with_name(f"state.db.bak.{datetime.now():%Y%m%d_%H%M%S}_before_hash")
        shutil.copy2(DB_PATH, bak)
        print(f"已备份数据库：{bak.name}")
        ok, missing = backfill_md5(conn, cfg, limit=int(args.limit) if hasattr(args, "limit") else 0)
        print(f"补算完成：成功 {ok} 个，源文件缺失 {missing} 个")
        print(status_text(conn))
        return
    if args.command == "scan-only":
        conn = db_connect()
        n = scan_sources(conn, cfg)
        print(f"新增/更新 {n} 条记录")
        print(status_text(conn))
        return
    if args.command == "mark-uploaded":
        conn = db_connect()
        scan_sources(conn, cfg)
        n = conn.execute("UPDATE files SET status='uploaded', uploaded_at=? WHERE status!='uploaded'",
                         (datetime.now().isoformat(timespec="seconds"),)).rowcount
        conn.commit()
        print(f"已把 {n} 个文件标记为 uploaded")
        return
    if args.command == "export-manifest":
        conn = db_connect()
        path, n = export_manifest(conn, cfg)
        print(f"清单已导出：{path}")
        print(f"唯一备份指纹：{n} 条（已确认上传 + 判重复，跨电脑可导入）")
        return
    if args.command == "import-manifest":
        conn = db_connect()
        p = Path(args.manifest) if args.manifest else None
        try:
            added, total = import_manifest(conn, cfg, p)
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as e:
            print(f"导入失败：{e}")
            return
        print(f"清单导入完成：文件内 {total} 条，新导入 {added} 条（已存在的自动跳过）")
        print(f"当前云端指纹库共 {conn.execute('SELECT count(*) FROM cloud_hashes').fetchone()[0]} 条")
        return
    if args.command == "manifest-info":
        conn = db_connect()
        p = manifest_path(cfg)
        total = conn.execute("SELECT count(*) FROM cloud_hashes").fetchone()[0]
        imported = conn.execute("SELECT count(*) FROM cloud_hashes WHERE source='imported'").fetchone()[0]
        print(f"清单文件：{p}（{'存在' if p.exists() else '不存在'}）")
        print(f"云端指纹库：{total} 条（其中外部导入 {imported} 条）")
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding='utf-8'))
                print(f"清单文件记录：{data.get('count')} 条，导出于 {data.get('exported_at')}，账号 {data.get('account')}")
            except Exception as e:
                print(f"清单文件读取失败：{e}")
        return
    run_loop(cfg, dry_run=(args.command == "dry-run"))


if __name__ == "__main__":
    main()
