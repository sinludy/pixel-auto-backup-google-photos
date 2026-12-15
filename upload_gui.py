#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""谷歌相册备份 · 桌面版

可视化选择文件夹、实时进度、速度与预计剩余时间、暂停/继续/停止、
关闭重开从断点继续。上传逻辑见 upload_engine.py。
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import auto_upload as au
from upload_engine import UploadEngine

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

BG = "#f5f6f8"
CARD = "#ffffff"
ACCENT = "#1a73e8"
TEXT = "#202124"
MUTED = "#5f6368"
GREEN = "#188038"
RED = "#c5221f"


def fmt_gb(num: float) -> str:
    return f"{num / au.GB:.2f} GB"


def fmt_dur(sec) -> str:
    if sec is None:
        return "计算中…"
    sec = int(sec)
    if sec < 0:
        return "—"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m:02d} 分"
    if m:
        return f"{m} 分 {s:02d} 秒"
    return f"{s} 秒"


def fmt_speed(bps: float) -> str:
    if bps <= 0:
        return "—"
    if bps >= au.GB:
        return f"{bps / au.GB:.2f} GB/s"
    if bps >= au.MB:
        return f"{bps / au.MB:.2f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.1f} KB/s"
    return f"{bps:.0f} B/s"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("谷歌相册备份 · 桌面版")
        self.root.geometry("860x640")
        self.root.minsize(760, 560)
        self.root.configure(bg=BG)

        self.cfg = au.load_config()
        self.q: queue.Queue = queue.Queue()
        self.engine = UploadEngine(self.cfg, self.q)
        self._log_lines = 0

        self._build_ui()
        self._refresh_from_db()
        self.root.after(120, self._drain_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Card.TFrame", background=CARD, relief="flat")
        style.configure("HB.TButton", font=("Microsoft YaHei UI", 10, "bold"),
                        padding=6, foreground="#ffffff", background=ACCENT)
        style.map("HB.TButton", background=[("active", "#1765cc")])
        style.configure("GB.TButton", font=("Microsoft YaHei UI", 10), padding=6)
        style.configure("TProgressbar", troughcolor="#e8eaed", background=ACCENT,
                        thickness=18)

        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=18, pady=(14, 8))
        tk.Label(header, text="谷歌相册备份", bg=BG, fg=TEXT,
                 font=("Microsoft YaHei UI", 17, "bold")).pack(side="left")
        self.lbl_device = tk.Label(header, text="● 未连接手机", bg=BG, fg=MUTED,
                                   font=("Microsoft YaHei UI", 10))
        self.lbl_device.pack(side="right")

        # 文件夹卡片
        card1 = ttk.Frame(self.root, style="Card.TFrame")
        card1.pack(fill="x", padx=18, pady=6, ipadx=12, ipady=10)
        tk.Label(card1, text="备份文件夹", bg=CARD, fg=TEXT,
                 font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
        row = tk.Frame(card1, bg=CARD)
        row.pack(fill="x", pady=(6, 0))
        self.var_dir = tk.StringVar(value="; ".join(self.cfg.get("source_dirs", [])))
        self.entry_dir = tk.Entry(row, textvariable=self.var_dir, font=("Consolas", 10),
                                  relief="solid", bd=1, state="readonly")
        self.entry_dir.pack(side="left", fill="x", expand=True, ipady=4)
        ttk.Button(row, text="选择…", style="GB.TButton",
                   command=self._choose_folder).pack(side="left", padx=(8, 0))
        ttk.Button(row, text="扫描", style="GB.TButton",
                   command=self._rescan).pack(side="left", padx=(6, 0))
        self.lbl_scope = tk.Label(card1, text="", bg=CARD, fg=MUTED,
                                  font=("Microsoft YaHei UI", 9), anchor="w", justify="left")
        self.lbl_scope.pack(fill="x", pady=(6, 0))
        # 图片优先（可选）：默认关闭，视频图片无优先级；勾选后图片排在视频前面
        self.var_image_first = tk.BooleanVar(value=bool(self.cfg.get("image_first", False)))
        ttk.Checkbutton(card1, text="图片优先（先传图片，视频排后；默认关闭=不区分）",
                        variable=self.var_image_first,
                        command=self._toggle_image_first).pack(anchor="w", pady=(4, 0))

        # 进度卡片
        card2 = ttk.Frame(self.root, style="Card.TFrame")
        card2.pack(fill="x", padx=18, pady=10, ipadx=12, ipady=12)
        top = tk.Frame(card2, bg=CARD)
        top.pack(fill="x")
        tk.Label(top, text="备份进度", bg=CARD, fg=TEXT,
                 font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
        self.lbl_percent = tk.Label(top, text="0%", bg=CARD, fg=ACCENT,
                                    font=("Microsoft YaHei UI", 14, "bold"))
        self.lbl_percent.pack(side="right")

        self.pbar = ttk.Progressbar(card2, mode="determinate", maximum=100.0)
        self.pbar.pack(fill="x", pady=(12, 8))

        self.lbl_amount = tk.Label(card2, text="已传 0.00 GB / 0.00 GB  ·  0 / 0 个文件",
                                   bg=CARD, fg=TEXT, font=("Microsoft YaHei UI", 10))
        self.lbl_amount.pack(anchor="w")

        grid = tk.Frame(card2, bg=CARD)
        grid.pack(fill="x", pady=(10, 0))
        self.metrics = {}
        for i, (key, title) in enumerate([
            ("elapsed", "已用时间"), ("eta", "预计剩余"),
            ("speed", "实时速度"), ("status", "当前状态"),
        ]):
            cell = tk.Frame(grid, bg=CARD)
            cell.grid(row=0, column=i, sticky="nsew", padx=(0, 10))
            grid.columnconfigure(i, weight=1)
            tk.Label(cell, text=title, bg=CARD, fg=MUTED,
                     font=("Microsoft YaHei UI", 9)).pack(anchor="w")
            v = tk.Label(cell, text="—", bg=CARD, fg=TEXT,
                         font=("Microsoft YaHei UI", 11, "bold"))
            v.pack(anchor="w", pady=(2, 0))
            self.metrics[key] = v

        # 控制条
        ctrl = tk.Frame(self.root, bg=BG)
        ctrl.pack(fill="x", padx=18, pady=(2, 8))
        self.btn_start = ttk.Button(ctrl, text="▶  开始备份", style="HB.TButton",
                                    command=self._start)
        self.btn_start.pack(side="left")
        self.btn_pause = ttk.Button(ctrl, text="⏸  暂停", style="GB.TButton",
                                    command=self._toggle_pause, state="disabled")
        self.btn_pause.pack(side="left", padx=8)
        self.btn_stop = ttk.Button(ctrl, text="⏹  停止", style="GB.TButton",
                                   command=self._stop, state="disabled")
        self.btn_stop.pack(side="left")
        self.btn_clear = ttk.Button(ctrl, text="↺  清理缓存", style="GB.TButton",
                                    command=self._clear_cache)
        self.btn_clear.pack(side="left", padx=(8, 0))
        self.btn_dup = ttk.Button(ctrl, text="⇄  查看重复项", style="GB.TButton",
                                  command=self._show_duplicates)
        self.btn_dup.pack(side="left", padx=(8, 0))
        self.btn_defer = ttk.Button(ctrl, text="↩  恢复滞留文件", style="GB.TButton",
                                    command=self._restore_deferred)
        self.btn_defer.pack(side="left", padx=(8, 0))
        self.btn_queue = ttk.Button(ctrl, text="📋  实时队列", style="GB.TButton",
                                    command=self._show_queue)
        self.btn_queue.pack(side="left", padx=(8, 0))
        self.btn_prog = ttk.Button(ctrl, text="📊  查看进度", style="GB.TButton",
                                   command=self._show_progress)
        self.btn_prog.pack(side="left", padx=(8, 0))
        self.btn_export = ttk.Button(ctrl, text="⬆  导出清单", style="GB.TButton",
                                     command=self._export_manifest)
        self.btn_export.pack(side="left", padx=(8, 0))
        self.btn_import = ttk.Button(ctrl, text="⬇  导入清单", style="GB.TButton",
                                     command=self._import_manifest)
        self.btn_import.pack(side="left", padx=(8, 0))
        tk.Label(ctrl, text="关闭窗口后重新打开，会自动从断点继续",
                 bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 9)).pack(side="right")

        # 日志
        lg = ttk.Frame(self.root, style="Card.TFrame")
        lg.pack(fill="both", expand=True, padx=18, pady=(0, 14))
        tk.Label(lg, text="运行日志", bg=CARD, fg=TEXT,
                 font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", padx=10, pady=(8, 4))
        frame = tk.Frame(lg, bg=CARD)
        frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.txt = tk.Text(frame, height=10, wrap="word", font=("Consolas", 9),
                           relief="solid", bd=1)
        self.txt.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(frame, command=self.txt.yview)
        sb.pack(side="right", fill="y")
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.tag_config("WARN", foreground="#b06000")
        self.txt.tag_config("ERROR", foreground=RED)
        self.txt.tag_config("DEBUG", foreground=MUTED)
        self.txt.insert("end", "准备就绪。插上手机（Pixel，USB 调试已授权、VPN 已开），点击「开始备份」。\n")

    # ------------------------------------------------------------------
    # 文件夹
    # ------------------------------------------------------------------
    def _choose_folder(self):
        initial = self.cfg.get("source_dirs", [""])[0]
        folder = filedialog.askdirectory(initialdir=initial if os.path.isdir(initial) else None,
                                         title="选择要备份的文件夹")
        if not folder:
            return
        if self.engine.running:
            messagebox.showwarning("请先停止", "上传进行中，请先点「停止」再切换文件夹。")
            return
        folder = os.path.normpath(folder)
        self.cfg["source_dirs"] = [folder]
        self._save_config()
        self.var_dir.set(folder)
        self.log(f"已选择文件夹：{folder}")
        self._rescan()

    def _save_config(self):
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)

    def _toggle_image_first(self):
        """切换「图片优先」：写回配置即时生效（下一批选批时读取）。"""
        val = bool(self.var_image_first.get())
        self.cfg["image_first"] = val
        self._save_config()
        self.log(f"图片优先已{'开启（图片排在视频前）' if val else '关闭（视频图片不区分）'}")

    def _rescan(self):
        if self.engine.running:
            messagebox.showwarning("请先停止", "上传进行中，不能重新扫描。")
            return
        def work():
            conn = au.db_connect()
            n = au.scan_sources(conn, self.cfg)
            conn.close()
            self.q.put({"kind": "rescanned", "added": n})
        threading.Thread(target=work, daemon=True).start()
        self.log("正在扫描文件夹…", "DEBUG")

    def _refresh_from_db(self):
        conn = au.db_connect()
        try:
            dirs = self.cfg.get("source_dirs", [])
            where, args = "", []
            if dirs:
                parts = []
                for d in dirs:
                    parts.append("lower(src_path) LIKE ?")
                    args.append(str(Path(d)).lower() + "%")
                where = " WHERE " + " OR ".join(parts)
            row = conn.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(size),0) b, "
                "SUM(CASE WHEN status='uploaded' THEN 1 ELSE 0 END) dn, "
                "COALESCE(SUM(CASE WHEN status='uploaded' THEN size ELSE 0 END),0) db, "
                "SUM(CASE WHEN status='duplicate' THEN 1 ELSE 0 END) dupn, "
                "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failn, "
                "SUM(CASE WHEN COALESCE(deferred,0)>0 AND status IN ('pushed','pending','failed') "
                "THEN 1 ELSE 0 END) defn "
                "FROM files" + where, args).fetchone()
        finally:
            conn.close()
        self._apply_progress({
            "total_n": row["n"] or 0, "total_bytes": row["b"] or 0,
            "done_n": row["dn"] or 0, "done_bytes": row["db"] or 0,
            "dup_n": row["dupn"] or 0, "fail_n": row["failn"] or 0,
            "elapsed": 0, "speed": 0, "eta": None,
        })
        scope = (f"范围内 {row['n'] or 0:,} 个文件 / {fmt_gb(row['b'] or 0)}；"
                 f"已备份 {row['dn'] or 0:,} 个 · 重复免传 {row['dupn'] or 0:,} 个")
        if row["defn"]:
            scope += f" · 沉底待处理 {row['defn']:,} 个"
        self.lbl_scope.configure(text=scope + "（关掉窗口后自动从断点继续）")

    # ------------------------------------------------------------------
    # 控制
    # ------------------------------------------------------------------
    def _start(self):
        if not self.cfg.get("source_dirs"):
            messagebox.showinfo("先选文件夹", "请先选择要备份的文件夹。")
            return
        if self.engine.start():
            self.btn_start.configure(state="disabled")
            self.btn_pause.configure(state="normal")
            self.btn_stop.configure(state="normal")
            self.metrics["status"].configure(text="运行中", fg=GREEN)

    def _toggle_pause(self):
        if not self.engine.running:
            return
        paused = not self.engine.paused
        self.engine.set_paused(paused)
        self.btn_pause.configure(text="▶  继续" if paused else "⏸  暂停")
        self.metrics["status"].configure(text="已暂停" if paused else "运行中",
                                         fg="#b06000" if paused else GREEN)

    def _stop(self):
        self.engine.stop()
        self.btn_stop.configure(state="disabled")
        self.metrics["status"].configure(text="正在停止…", fg=RED)

    def _clear_cache(self):
        """清除断点状态，让所有文件重新上传（手机上的文件同名覆盖，不另删）。"""
        if self.engine.running:
            messagebox.showwarning("请先停止", "上传进行中，请先点「停止」再清理缓存。")
            return
        ok = messagebox.askyesno(
            "清理缓存 · 全部重传",
            "这会清除所有上传记录，让全部文件重新传一遍。\n\n"
            "· 已备份的文件会重新推送，相册里可能出现重复照片\n"
            "· 已判「重复免传」的文件也会一并重置并重新推送\n"
            "· 云端指纹清单也会一并清空，否则会被判重复而跳过重传\n"
            "· 手机上的同名文件会被覆盖，不会额外删除\n"
            "· 清理前会自动备份当前状态数据库\n\n"
            "确定继续吗？",
        )
        if not ok:
            return
        import shutil
        try:
            backup = au.DB_PATH.with_name(
                f"state.db.bak.{datetime.now():%Y%m%d_%H%M%S}"
            )
            shutil.copy2(au.DB_PATH, backup)
            conn = au.db_connect()
            n = conn.execute(
                "UPDATE files SET status='pending', attempts=0, "
                "last_error=NULL, pushed_at=NULL, uploaded_at=NULL, force_reupload=0"
            ).rowcount
            h = conn.execute("DELETE FROM cloud_hashes").rowcount
            conn.commit()
            conn.close()
            self.log(f"缓存已清理：{n:,} 个文件重置为待上传，{h:,} 条云端指纹已清空")
            self.log(f"原状态已备份：{backup.name}", "DEBUG")
            self._refresh_from_db()
            self.metrics["status"].configure(text="已就绪", fg=MUTED)
        except Exception as e:
            self.log(f"清理缓存失败：{e}", "ERROR")
            messagebox.showerror("清理失败", str(e))

    def _export_manifest(self):
        """导出备份清单：把已确认备份的唯一 MD5 写入 backup_manifest.json，换电脑可导入。"""
        if self.engine.running:
            messagebox.showwarning("请先停止", "上传进行中，请先点「停止」再导出清单。")
            return
        try:
            conn = au.db_connect()
            path, n = au.export_manifest(conn, self.cfg)
            conn.close()
            self.log(f"备份清单已导出：{path.name}（{n:,} 条唯一指纹）")
            messagebox.showinfo(
                "导出完成",
                f"已导出 {n:,} 条已确认备份的文件指纹。\n\n"
                f"文件位置：{path}\n\n"
                "换电脑时把这个文件放到新程序目录，点「导入清单」即可避免重复上传。",
            )
        except Exception as e:
            self.log(f"清单导出失败：{e}", "ERROR")
            messagebox.showerror("导出失败", str(e))

    def _import_manifest(self):
        """导入备份清单：把清单里的 MD5 灌入指纹库，命中即判重复免传。"""
        if self.engine.running:
            messagebox.showwarning("请先停止", "上传进行中，请先点「停止」再导入清单。")
            return
        path = filedialog.askopenfilename(
            title="选择备份清单文件",
            filetypes=[("备份清单", "*.json"), ("所有文件", "*.*")],
            initialdir=str(BASE_DIR),
        )
        if not path:
            return
        try:
            conn = au.db_connect()
            added, total = au.import_manifest(conn, self.cfg, Path(path))
            n = conn.execute("SELECT count(*) FROM cloud_hashes").fetchone()[0]
            conn.close()
            self.log(f"清单导入完成：文件内 {total:,} 条，新导入 {added:,} 条，指纹库共 {n:,} 条")
            self._refresh_from_db()
            messagebox.showinfo(
                "导入完成",
                f"清单共 {total:,} 条，新导入 {added:,} 条（已存在自动跳过）。\n"
                f"当前云端指纹库：{n:,} 条。\n\n"
                "之后上传按 MD5 比对：命中清单的自动判重复免传，未命中的照常硬传。",
            )
        except Exception as e:
            self.log(f"清单导入失败：{e}", "ERROR")
            messagebox.showerror("导入失败", str(e))

    def _show_duplicates(self):
        """弹窗列出所有被判为重复免传的文件。"""
        conn = au.db_connect()
        try:
            rows = conn.execute(
                "SELECT src_path, size, dup_reason, content_md5 FROM files "
                "WHERE status='duplicate' ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        n_suspect = sum(1 for r in rows if "疑似" in (r["dup_reason"] or ""))
        n_hash = len(rows) - n_suspect
        win = tk.Toplevel(self.root)
        win.title(f"重复免传清单（{len(rows)} 个）")
        win.geometry("900x520")
        win.transient(self.root)
        tk.Label(win,
                 text=f"共 {len(rows)} 个：哈希铁证 {n_hash} 个（云端确实有相同内容）· "
                      f"疑似归档 {n_suspect} 个（小文件滞留超时，云端大概率有，非铁证，可在恢复列表核实重传）。"
                      "手机副本均已移入备份目录保留。",
                 font=("Microsoft YaHei UI", 10), fg=MUTED, anchor="w",
                 wraplength=860, justify="left").pack(fill="x", padx=12, pady=(10, 6))
        cols = ("file", "size", "reason", "md5")
        frame = ttk.Frame(win)
        frame.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        tree = ttk.Treeview(frame, columns=cols, show="headings", height=16)
        for key, title, width in (("file", "文件名 / 路径", 480), ("size", "大小", 90),
                                  ("reason", "判定原因", 240), ("md5", "内容哈希", 130)):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="w")
        for r in rows:
            tree.insert("", "end", values=(
                r["src_path"], fmt_gb(r["size"] or 0), r["dup_reason"] or "", (r["content_md5"] or "")[:12],
            ))
        sb = ttk.Scrollbar(frame, command=tree.yview)
        sb.pack(side="right", fill="y")
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        ttk.Button(win, text="关闭", command=win.destroy).pack(pady=(0, 10))

    # ------------------------------------------------------------------
    # 查看全库云端备份进度
    # ------------------------------------------------------------------
    def _show_progress(self):
        """随时查看全库云端备份进度：写进运行日志并显示在界面，不依赖上传线程。"""
        try:
            eng = UploadEngine(self.cfg, queue.Queue())
            conn = au.db_connect()
            try:
                eng.conn = conn
                line = eng._global_queue_stats()
            finally:
                conn.close()
        except Exception as e:
            line = f"全库进度读取失败：{e}"
        au.log(f"📊 {line}")   # 写入 auto_upload.log
        self.log(f"📊 {line}")  # 显示在界面日志区

    # 实时队列
    # ------------------------------------------------------------------
    def _show_queue(self):
        """打开实时队列窗口：列出当前文件夹范围内未传完的文件，每 1.5 秒自动刷新。

        只做展示，不改上传逻辑。顶部统计随数据库变化，并显示「数量已多久没变」
        用来识别程序是否卡住/停住。
        """
        if getattr(self, "_queue_win", None) is not None and self._queue_win.winfo_exists():
            self._queue_win.lift()
            self._queue_win.focus_force()
            return

        win = tk.Toplevel(self.root)
        self._queue_win = win
        win.title("实时上传队列（当前文件夹）")
        win.geometry("1040x620")
        win.transient(self.root)
        win.configure(bg=BG)
        win.protocol("WM_DELETE_WINDOW", lambda: (setattr(self, "_queue_win", None), win.destroy()))

        head = tk.Frame(win, bg=BG)
        head.pack(fill="x", padx=12, pady=(10, 6))
        _dirs_hint = "、".join(Path(d).name for d in self.cfg.get("source_dirs", [])) or "未选择文件夹"
        tk.Label(head, text=f"实时上传队列（当前文件夹：{_dirs_hint}）", bg=BG, fg=TEXT,
                 font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
        tk.Label(head, text="每 1.5 秒自动刷新", bg=BG, fg=MUTED,
                 font=("Microsoft YaHei UI", 9)).pack(side="right")

        lbl_stat = tk.Label(win, text="读取中…", bg=BG, fg=TEXT,
                            font=("Microsoft YaHei UI", 10), anchor="w", justify="left")
        lbl_stat.pack(fill="x", padx=12, pady=(0, 6))

        frame = ttk.Frame(win)
        frame.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        cols = ("status", "file", "size", "attempts", "note")
        specs = (("status", "状态", 92, "center"), ("file", "文件 / 路径", 550, "w"),
                 ("size", "大小", 90, "w"), ("attempts", "重试", 52, "center"),
                 ("note", "备注", 190, "w"))
        tree = ttk.Treeview(frame, columns=cols, show="headings", height=20)
        for key, title, width, anchor in specs:
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor=anchor)
        tree.tag_configure("pushed", foreground="#1a73e8")
        tree.tag_configure("failed", foreground=RED)
        sb = ttk.Scrollbar(frame, command=tree.yview)
        sb.pack(side="right", fill="y")
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=12, pady=(0, 10))
        ttk.Button(bar, text="关闭", style="GB.TButton",
                   command=lambda: (setattr(self, "_queue_win", None), win.destroy())).pack(side="right")

        alias = {"pushed": "手机待确认", "pending": "待传", "failed": "失败"}
        rank = {"pushed": 0, "pending": 1, "failed": 2}
        state = {"sig": None, "last_change": time.time()}

        def refresh():
            if not win.winfo_exists():
                self._queue_win = None
                return
            conn = au.db_connect()
            try:
                # 只显示当前选择的文件夹范围内未传完的文件
                dirs = self.cfg.get("source_dirs", [])
                where, args = "", []
                if dirs:
                    parts = ["lower(src_path) LIKE ?" for _ in dirs]
                    where = " AND (" + " OR ".join(parts) + ")"
                    args = [str(Path(d)).lower() + "%" for d in dirs]
                rows = conn.execute(
                    "SELECT id, status, src_path, size, attempts, last_error FROM files "
                    "WHERE status IN ('pushed','pending','failed')" + where + " ORDER BY id",
                    args,
                ).fetchall()
            except Exception as exc:
                lbl_stat.configure(text=f"读取失败：{exc}")
                win.after(1500, refresh)
                return
            finally:
                conn.close()

            rows = sorted(rows, key=lambda r: (rank.get(r["status"], 9), r["id"]))
            cnt = {"pending": 0, "pushed": 0, "failed": 0}
            for r in rows:
                if r["status"] in cnt:
                    cnt[r["status"]] += 1
            total_b = sum((r["size"] or 0) for r in rows)

            sig = tuple((r["id"], r["status"]) for r in rows)
            now = time.time()
            if sig != state["sig"]:
                state["sig"] = sig
                state["last_change"] = now
                tree.delete(*tree.get_children())
                for r in rows:
                    tree.insert("", "end", values=(
                        alias.get(r["status"], r["status"]),
                        r["src_path"],
                        fmt_gb(r["size"] or 0),
                        r["attempts"] if r["attempts"] is not None else "",
                        (r["last_error"] or "")[:40],
                    ), tags=(r["status"],))

            idle = int(now - state["last_change"])
            idle_txt = "刚刚变化" if idle < 5 else f"数量已 {idle} 秒无变化"
            lbl_stat.configure(text=(
                f"待传 {cnt['pending']:,} · 手机待确认 {cnt['pushed']:,} · 失败 {cnt['failed']:,}"
                f" · 合计 {len(rows):,} 个 / {fmt_gb(total_b)}　|　{idle_txt}"
                f"　|　刷新 {datetime.now().strftime('%H:%M:%S')}"))
            win.after(1500, refresh)

        refresh()

    def _restore_deferred(self):
        """勾选式恢复：先看明细，再选择普通恢复或强制重传。"""
        if self.engine.running:
            messagebox.showwarning("请先停止备份",
                                   "请先点「停止」再恢复滞留文件，避免引擎正在选批时发生冲突。")
            return
        conn = au.db_connect()
        try:
            rows = conn.execute(
                "SELECT id, src_path, size, deferred, status, last_error, dup_reason, force_reupload "
                "FROM files WHERE " + au.recoverable_where() + " ORDER BY deferred DESC, id"
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            messagebox.showinfo("恢复滞留文件", "当前没有滞留文件或疑似重复项，无需恢复。")
            return

        kind_suspect = "疑似小文件"
        kind_deferred = "沉底滞留"
        records = []
        for r in rows:
            is_suspect = r["status"] == "duplicate" and "疑似" in (r["dup_reason"] or "")
            records.append({
                "id": r["id"], "row": r, "selected": False,
                "kind": kind_suspect if is_suspect else kind_deferred,
                "iid": None,
            })
        total_size = sum((r["size"] or 0) for r in rows)

        win = tk.Toplevel(self.root)
        win.title(f"可恢复文件清单（{len(rows)} 个 / {fmt_gb(total_size)}）")
        win.geometry("1120x600")
        win.transient(self.root)
        tk.Label(win,
                 text="勾选需要的文件后二选一：\n"
                      "① 普通恢复：疑似项优先从手机备份目录移回上传目录，继续等相册处理，不从电脑重推；\n"
                      "② 强制重传：仅用于「疑似小文件」，跳过本地哈希查重，重新从电脑推到手机。\n"
                      "哈希铁证重复（云端确实有相同内容）不在本列表；操作前会自动备份 state.db。",
                 font=("Microsoft YaHei UI", 10), fg=MUTED, anchor="w",
                 wraplength=1080, justify="left").pack(fill="x", padx=12, pady=(10, 6))

        top = ttk.Frame(win)
        top.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Label(top, text="筛选：").pack(side="left")
        filter_var = tk.StringVar(value="全部")
        filt = ttk.Combobox(top, textvariable=filter_var, state="readonly", width=18,
                            values=("全部", "仅疑似小文件", "仅沉底滞留"))
        filt.pack(side="left", padx=(4, 12))

        cols = ("select", "file", "kind", "size", "round", "status", "note")
        frame = ttk.Frame(win)
        frame.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        tree = ttk.Treeview(frame, columns=cols, show="headings", height=17)
        for key, title, width, anchor in (("select", "选", 42, "center"),
                                          ("file", "文件名 / 路径", 400, "w"),
                                          ("kind", "类别", 105, "center"),
                                          ("size", "大小", 80, "w"),
                                          ("round", "沉底轮次", 75, "center"),
                                          ("status", "当前状态", 80, "center"),
                                          ("note", "判定原因", 260, "w")):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor=anchor)
        alias = {"duplicate": "疑似重复", "pushed": "滞留", "pending": "待传", "failed": "失败"}
        item_by_iid = {}

        def visible_records():
            f = filter_var.get()
            if f == "仅疑似小文件":
                return [x for x in records if x["kind"] == kind_suspect]
            if f == "仅沉底滞留":
                return [x for x in records if x["kind"] == kind_deferred]
            return records

        def update_count():
            selected = [x for x in records if x["selected"]]
            selected_susp = [x for x in selected if x["kind"] == kind_suspect]
            lbl_count.configure(text=f"已选 {len(selected)} 个（其中疑似 {len(selected_susp)}）")
            btn_normal.configure(text=f"普通恢复选中（{len(selected)}）",
                                 state="normal" if selected else "disabled")
            btn_force.configure(text=f"⚡ 强制重传疑似（{len(selected_susp)}）",
                                state="normal" if selected_susp else "disabled")

        def redraw(rec):
            iid = rec["iid"]
            if iid is not None and tree.exists(iid):
                vals = list(tree.item(iid, "values"))
                vals[0] = "☑" if rec["selected"] else "☐"
                tree.item(iid, values=vals)
            update_count()

        def rebuild_tree():
            item_by_iid.clear()
            for iid in tree.get_children(""):
                tree.delete(iid)
            for rec in visible_records():
                r = rec["row"]
                reason = r["dup_reason"] or r["last_error"] or ""
                iid = tree.insert("", "end", values=(
                    "☑" if rec["selected"] else "☐",
                    r["src_path"], rec["kind"], fmt_gb(r["size"] or 0),
                    r["deferred"] or 0, alias.get(r["status"], r["status"]), reason,
                ))
                rec["iid"] = iid
                item_by_iid[iid] = rec
            update_count()

        def on_tree_click(event):
            if tree.identify_region(event.x, event.y) != "cell":
                return
            if tree.identify_column(event.x) != "#1":
                return
            iid = tree.identify_row(event.y)
            rec = item_by_iid.get(iid)
            if rec is None:
                return
            rec["selected"] = not rec["selected"]
            redraw(rec)
            return "break"

        tree.bind("<Button-1>", on_tree_click)
        sb = ttk.Scrollbar(frame, command=tree.yview)
        sb.pack(side="right", fill="y")
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)

        def set_visible(value):
            for rec in visible_records():
                rec["selected"] = value
                redraw(rec)

        def invert_visible():
            for rec in visible_records():
                rec["selected"] = not rec["selected"]
                redraw(rec)

        def on_filter_change(_event=None):
            # 切换筛选先清空选择，避免隐藏行被误操作。
            for rec in records:
                rec["selected"] = False
            rebuild_tree()

        filt.bind("<<ComboboxSelected>>", on_filter_change)
        ttk.Button(top, text="全选可见", command=lambda: set_visible(True)).pack(side="left", padx=(0, 6))
        ttk.Button(top, text="反选可见", command=invert_visible).pack(side="left", padx=(0, 6))
        ttk.Button(top, text="清空选择", command=lambda: set_visible(False)).pack(side="left")

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=12, pady=(0, 12))
        lbl_count = ttk.Label(bar, text="已选 0 个（其中疑似 0）")
        lbl_count.pack(side="left")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")
        btn_force = ttk.Button(bar, text="⚡ 强制重传疑似（0）", state="disabled",
                               style="GB.TButton", command=lambda: do_restore(True))
        btn_force.pack(side="right", padx=(8, 0))
        btn_normal = ttk.Button(bar, text="普通恢复选中（0）", state="disabled",
                                style="GB.TButton", command=lambda: do_restore(False))
        btn_normal.pack(side="right", padx=(8, 0))
        rebuild_tree()

        def do_restore(force: bool):
            selected = [x for x in records if x["selected"]]
            if not selected:
                messagebox.showwarning("未选择文件", "请先在左侧「选」列勾选文件。")
                return
            ids = [x["id"] for x in selected]
            if force:
                susp = [x for x in selected if x["kind"] == kind_suspect]
                if len(susp) != len(selected):
                    messagebox.showwarning(
                        "强制重传仅限疑似项",
                        "强制重传只作用于「疑似小文件」。你勾选的内容包含沉底滞留项，\n"
                        "请改用「仅疑似小文件」筛选后重新勾选，或用普通恢复处理。")
                    return
                title = "确认强制重传"
                body = (f"确定强制重传选中的 {len(ids)} 个疑似小文件吗？\n\n"
                        "· 跳过本地哈希查重，直接推到手机让相册重新核实云端\n"
                        "· 若云端确实没有，这次会补传；若云端已有，相册会自行去重\n"
                        "· 手机副本保持原位，不会删除\n"
                        "· 操作在后台执行，界面不会卡住；操作前自动备份 state.db")
            else:
                title = "确认普通恢复"
                body = (f"确定普通恢复选中的 {len(ids)} 个文件吗？\n\n"
                        "· 疑似重复：批量把手机备份副本移回上传目录，继续等相册处理，不从电脑重推\n"
                        "· 找不到手机副本时才回退为待上传\n"
                        "· 沉底滞留：若手机副本还在，继续等；已释放则直接确认上传\n"
                        "· 操作在后台执行，界面不会卡住；操作前自动备份 state.db")
            ok = messagebox.askyesno(title, body)
            if not ok:
                return
            win.destroy()

            # 先备份数据库（主线程，很快）
            import shutil
            tag = "before_gui_force" if force else "before_gui_restore"
            bak = au.DB_PATH.with_name(
                f"state.db.bak.{datetime.now():%Y%m%d_%H%M%S}_{tag}")
            try:
                shutil.copy2(au.DB_PATH, bak)
            except Exception as e:
                messagebox.showerror("备份失败", f"无法备份 state.db，已取消操作：{e}")
                return

            action = "强制重传" if force else "普通恢复"
            cancel_evt = threading.Event()
            q = queue.Queue()

            # 独立进度窗口（非阻塞，可取消）
            prog = tk.Toplevel(self.root)
            prog.title(f"{action}进度")
            prog.geometry("500x190")
            prog.transient(self.root)
            prog.resizable(False, False)
            ttk.Label(prog, text=f"正在{action} {len(ids)} 个文件（后台执行，界面不会卡住）",
                      font=("Microsoft YaHei UI", 10)).pack(fill="x", padx=16, pady=(14, 6))
            lbl_prog = ttk.Label(prog, text="准备中…", foreground=MUTED)
            lbl_prog.pack(fill="x", padx=16, pady=(0, 8))
            pb = ttk.Progressbar(prog, mode="determinate", maximum=100, length=460)
            pb.pack(fill="x", padx=16, pady=(0, 12))
            btn_cancel = ttk.Button(prog, text="取消本次操作", command=cancel_evt.set)
            btn_cancel.pack(pady=(0, 12))

            def on_prog_close():
                cancel_evt.set()   # 关窗 = 取消（工作线程会在检查点停下）
                prog.destroy()
            prog.protocol("WM_DELETE_WINDOW", on_prog_close)

            def worker():
                try:
                    adb = au.Adb(self.cfg)
                    conn = au.db_connect()
                    try:
                        def cb(done, total, note):
                            q.put(("progress", done, total, note))
                        counts = au.restore_files(
                            conn, adb, self.cfg, ids, force=force,
                            progress=cb, cancel=cancel_evt.is_set)
                    finally:
                        conn.close()
                    q.put(("done", counts))
                except Exception as e:
                    q.put(("error", str(e)))

            def poll():
                finished = False
                try:
                    while True:
                        msg = q.get_nowait()
                        kind = msg[0]
                        if kind == "progress":
                            _, done, total, note = msg
                            try:
                                pb["value"] = (done * 100 / total) if total else 0
                                lbl_prog.configure(text=f"{note}  {done}/{total}")
                            except tk.TclError:
                                pass
                        elif kind == "done":
                            finished = True
                            try:
                                prog.destroy()
                            except tk.TclError:
                                pass
                            counts = msg[1]
                            if force:
                                detail = (f"强制重传 {counts['forced']} 个；"
                                          f"跳过 {counts['unchanged']} 个非疑似项")
                                total_done = counts["forced"]
                            else:
                                detail = (f"手机副本回移 {counts['phone']} 个 / 待传 {counts['pending']} 个 / "
                                          f"已确认上传 {counts['uploaded']} 个")
                                total_done = counts["phone"] + counts["pending"] + counts["uploaded"]
                            self.log(f"已{action}：{detail}（备份：{bak.name}）", "INFO")
                            messagebox.showinfo(
                                "操作完成",
                                f"已{action} {total_done} 个文件。\n{detail}\n"
                                f"备份：{bak.name}\n\n请点「开始备份」让引擎处理。")
                            self._refresh_from_db()
                        elif kind == "error":
                            finished = True
                            try:
                                prog.destroy()
                            except tk.TclError:
                                pass
                            self.log(f"{action}失败：{msg[1]}", "ERROR")
                            messagebox.showerror("操作失败", msg[1])
                except queue.Empty:
                    pass
                if not finished:
                    try:
                        prog.after(100, poll)
                    except tk.TclError:
                        pass

            threading.Thread(target=worker, daemon=True).start()
            prog.after(100, poll)

    def log(self, msg: str, level: str = "INFO"):
        ts = datetime.now().strftime("%H:%M:%S")
        self.txt.insert("end", f"[{ts}] {msg}\n", level if level in ("WARN", "ERROR", "DEBUG") else ())
        self._log_lines += 1
        if self._log_lines > 500:
            self.txt.delete("1.0", "200.0")
            self._log_lines -= 199
        self.txt.see("end")

    def _apply_progress(self, d: dict):
        total_b = d.get("total_bytes", 0) or 0
        done_b = d.get("done_bytes", 0) or 0
        total_n = d.get("total_n", 0) or 0
        done_n = d.get("done_n", 0) or 0
        pct = (done_b / total_b * 100) if total_b > 0 else 0.0
        self.pbar["value"] = pct
        self.lbl_percent.configure(text=f"{pct:.1f}%")
        self.lbl_amount.configure(
            text=f"已传 {fmt_gb(done_b)} / {fmt_gb(total_b)}  ·  {done_n:,} / {total_n:,} 个文件"
                 + (f"  ·  重复免传 {d['dup_n']:,}" if d.get("dup_n") else "")
                 + (f"  ·  失败 {d['fail_n']}" if d.get("fail_n") else ""))
        self.metrics["elapsed"].configure(text=fmt_dur(d.get("elapsed")))
        self.metrics["eta"].configure(text=fmt_dur(d.get("eta")))
        self.metrics["speed"].configure(text=fmt_speed(d.get("speed", 0)))

    # ------------------------------------------------------------------
    # 事件泵
    # ------------------------------------------------------------------
    def _drain_queue(self):
        try:
            while True:
                ev = self.q.get_nowait()
                kind = ev.get("kind")
                if kind == "log":
                    self.log(ev["msg"], ev.get("level", "INFO"))
                elif kind == "progress":
                    self._apply_progress(ev)
                elif kind == "device":
                    if ev.get("connected"):
                        txt = f"● {ev.get('model', '手机')} 已连接"
                        if ev.get("wifi") is True:
                            txt += " · Wi-Fi ✓"
                        elif ev.get("wifi") is False:
                            txt += " · 等待 Wi-Fi"
                        if ev.get("free"):
                            txt += f" · 剩余 {fmt_gb(ev['free'])}"
                        self.lbl_device.configure(text=txt, fg=GREEN)
                    else:
                        detail = ev.get("detail") or "请插上 USB 并授权调试"
                        self.lbl_device.configure(text=f"● {detail}", fg=RED)
                elif kind == "control":
                    if not ev.get("running", True):
                        self.btn_start.configure(state="normal")
                        self.btn_pause.configure(state="disabled")
                        self.btn_stop.configure(state="disabled")
                        self.btn_pause.configure(text="⏸  暂停")
                        self.metrics["status"].configure(text="已停止", fg=MUTED)
                elif kind == "finished":
                    self.metrics["status"].configure(text="全部完成", fg=GREEN)
                elif kind == "rescanned":
                    self.log(f"扫描完成，新增 {ev['added']} 个文件")
                    self._refresh_from_db()
        except queue.Empty:
            pass
        self.root.after(120, self._drain_queue)

    def _on_close(self):
        if self.engine.running:
            if not messagebox.askyesno("确认退出", "上传正在进行，退出会中断本批。\n"
                                                  "已完成的不会重复传，下次打开从这里继续。\n\n确定退出吗？"):
                return
            self.engine.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
