#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""带进度回调 / 暂停 / 停止的上传引擎，供 GUI 调用。

复用 auto_upload.py 里已经真机验证过的底层能力（ADB、媒体扫描、释放空间
校验），只重写调度层：把阻塞式主循环改造成可中断、可上报进度的状态机。
断点续传依赖 state.db：已 uploaded 的文件永久跳过，pushed/failed 会重试。
"""

from __future__ import annotations

import queue
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import auto_upload as au

GB = au.GB


class UploadEngine:
    """在后台线程执行上传，通过 queue 向 GUI 推送事件。"""

    def __init__(self, cfg: dict, q: queue.Queue):
        self.cfg = cfg
        self.q = q
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.conn = None
        self.adb = None
        # 计时
        self.session_start = 0.0
        self.session_uploaded0 = 0
        self.session_bytes0 = 0
        self.paused_total = 0.0
        self._paused_at = 0.0
        self.speed = 0.0          # 字节/秒（指数平滑）
        self.last_progress = 0.0

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------
    def _emit(self, kind: str, **kw) -> None:
        self.q.put({"kind": kind, "ts": datetime.now(), **kw})

    def log(self, msg: str, level: str = "INFO") -> None:
        au.log(msg, level)
        self._emit("log", msg=msg, level=level)

    # ------------------------------------------------------------------
    # 控制
    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    def start(self) -> bool:
        if self.running:
            return False
        self._stop.clear()
        self._pause.clear()
        self.paused_total = 0.0
        self._paused_at = 0.0
        self.session_start = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True, name="upload-worker")
        self._thread.start()
        self._emit("control", running=True, paused=False)
        return True

    def set_paused(self, paused: bool) -> None:
        if paused and not self._pause.is_set():
            self._pause.set()
            self._paused_at = time.time()
            self.log("已暂停（当前批次处理完后停下）", "WARN")
            self._emit("control", running=self.running, paused=True)
        elif not paused and self._pause.is_set():
            self._pause.clear()
            if self._paused_at:
                self.paused_total += time.time() - self._paused_at
                self._paused_at = 0.0
            self.log("已继续")
            self._emit("control", running=self.running, paused=False)

    def stop(self) -> None:
        self._stop.set()
        if self._pause.is_set():
            self.set_paused(False)  # 解除暂停让线程能走到退出检查点
        self.log("正在停止，等待当前文件处理完…", "WARN")

    def _wait_if_paused(self) -> None:
        """暂停时阻塞，直到恢复或收到停止信号。"""
        while self._pause.is_set() and not self._stop.is_set():
            time.sleep(0.4)
        if self._pause.is_set():  # 期间累计暂停时长
            self._paused_at = time.time()

    def _check_stop(self) -> bool:
        return self._stop.is_set()

    # ------------------------------------------------------------------
    # 统计与进度
    # ------------------------------------------------------------------
    def _stats(self) -> dict:
        """统计当前配置源目录范围内的文件状态。"""
        dirs = self.cfg.get("source_dirs", [])
        where, args = "", []
        if dirs:
            parts = []
            for d in dirs:
                nd = str(Path(d)).lower()
                parts.append("lower(src_path) LIKE ?")
                args.append(nd + "%")
            where = " AND (" + " OR ".join(parts) + ")"
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS bytes, "
            "SUM(CASE WHEN status='uploaded' THEN 1 ELSE 0 END) AS done_n, "
            "COALESCE(SUM(CASE WHEN status='uploaded' THEN size ELSE 0 END),0) AS done_bytes, "
            "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS fail_n, "
            "SUM(CASE WHEN status='pushed' THEN 1 ELSE 0 END) AS push_n, "
            "SUM(CASE WHEN status='duplicate' THEN 1 ELSE 0 END) AS dup_n "
            "FROM files WHERE 1=1" + where,
            args,
        ).fetchone()
        return {
            "total_n": row["n"] or 0,
            "total_bytes": row["bytes"] or 0,
            "done_n": row["done_n"] or 0,
            "done_bytes": row["done_bytes"] or 0,
            "fail_n": row["fail_n"] or 0,
            "push_n": row["push_n"] or 0,
            "dup_n": row["dup_n"] or 0,
        }

    def uploaded_total(self) -> tuple[int, int, float]:
        """返回 (本次会话已上传数, 目录内已上传总数, 目录内文件总数)。"""
        try:
            st = self._stats()
        except Exception:
            return (0, 0, 0.0)
        session_done = max(0, st["done_n"] - self.session_uploaded0)
        return (session_done, st["done_n"], st["done_bytes"])

    def _global_queue_stats(self) -> str:
        """手机内待上传实时数量：当前还在手机里等相册上传的文件数(pushed)。
        相册上传成功、副本自动释放后，这个数字实时下降——这就是用户要看的实时进度。"""
        try:
            n = self.conn.execute(
                "SELECT COUNT(*) FROM files WHERE status='pushed'"
            ).fetchone()[0]
            return f"📱 手机内待上传：{n:,} 个（相册上传成功后副本自动释放，实时下降）"
        except Exception as e:
            return f"手机内待上传读取失败：{e}"

    def _confirm_released_pushed(self) -> int:
        """扫描【全库】pushed 文件，把手机副本已消失的确认 uploaded。

        手机副本消失 == 相册已上传到云端并释放本地副本。原来只在当前批次窗口
        内做这个确认，窗口外的历史 pushed 文件即使释放了空间也永远卡在 pushed、
        进不了指纹清单。改为全库批量复核（一次 ls 目录 + 内存比对，避免逐个
        adb 调用拖慢），返回本轮确认数量。
        """
        cfg = self.cfg
        try:
            out = self.adb.shell(f"ls {cfg['phone_folder']} 2>/dev/null", timeout=30)
            phone = {x.strip() for x in (out or "").splitlines() if x.strip()}
        except Exception as e:
            self.log(f"  全库复核：读取手机副本清单失败，本轮跳过: {e}", "WARN")
            return 0
        rows = self.conn.execute(
            "SELECT id, src_path, remote_name FROM files WHERE status='pushed'"
        ).fetchall()
        if not rows:
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        gone = []
        for r in rows:
            remote = r["remote_name"] or au.safe_remote_name(r["id"], Path(r["src_path"]))
            if remote not in phone:
                gone.append((r["id"], r["src_path"]))
        if not gone:
            return 0
        for fid, src in gone:
            self.conn.execute(
                "UPDATE files SET status='uploaded', uploaded_at=?, last_error=NULL, "
                "force_reupload=0 WHERE id=?",
                (now, fid),
            )
            self.log(f"  已确认上传（全库复核）: {Path(src).name}", "DEBUG")
        self.conn.commit()
        self.log(f"  ✅ 全库复核确认 {len(gone)} 个已释放副本 → uploaded（含窗口外文件）")
        return len(gone)

    def _pick_batch(self, cfg: dict, free_bytes: int,
                    only_pending: bool = False, max_files_override: int = 0):
        """选批；only_pending=True 时只取未推送的新文件，用于卡住补量。"""
        limit_bytes = min(
            float(cfg.get("batch_max_gb", 80)) * GB,
            max(0.0, free_bytes - float(cfg.get("phone_reserve_gb", 8)) * GB),
        )
        max_files = int(max_files_override or cfg.get("batch_max_files", 300))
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
        # 图片优先（可选）：默认关闭，视频图片无优先级，按 id 自然顺序；
        # 界面勾选「图片优先」后 cfg.image_first=true，非视频排前、视频沉后。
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
            statuses = ("'pending'" if only_pending else "'pending','failed','pushed'")
            cand_where = (
                f"SELECT * FROM files WHERE status IN ({statuses}) "
                "AND attempts < ? "
                "AND (last_error IS NULL OR last_error NOT LIKE '%单个文件%') "
                + defer_cond
                + where + order
            )
            return self.conn.execute(cand_where, [max_attempts] + args).fetchall()

        # 严格沉底：普通队列(deferred=0)非空时绝不选沉底文件；空了才回头处理
        rows = _candidates("AND COALESCE(deferred,0)=0")
        if not rows and not only_pending:
            rows = _candidates("AND COALESCE(deferred,0)>0")
            if rows:
                self.log(f"普通队列已空，开始处理 {len(rows)} 个沉底的滞留文件", "INFO")
        # 查重放到推送循环逐个做，避免选批时算几百个大文件哈希阻塞
        out, total = [], 0
        for r in rows:
            size = int(r["size"] or 0)
            if out and total + size > limit_bytes:
                continue
            if total + size > limit_bytes:
                self.conn.execute(
                    "UPDATE files SET status='failed', last_error=? WHERE id=?",
                    ("单个文件大于单批可用空间", r["id"]),
                )
                continue
            if len(out) >= max_files:
                break
            out.append(r)
            total += size
        self.conn.commit()
        return out

    def emit_progress(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.last_progress < 1.0:
            return
        self.last_progress = now
        try:
            st = self._stats()
        except Exception:
            return
        elapsed = max(0.0, now - self.session_start - self.paused_total)
        delta_bytes = max(0, st["done_bytes"] - self.session_bytes0)
        if elapsed >= 5:
            instant = delta_bytes / elapsed
            self.speed = instant if self.speed <= 0 else self.speed * 0.6 + instant * 0.4
        remain_bytes = max(0, st["total_bytes"] - st["done_bytes"])
        eta = remain_bytes / self.speed if self.speed > 0 else None
        self._emit("progress", elapsed=elapsed, speed=self.speed, eta=eta, **st)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def _run(self) -> None:
        self.conn = au.db_connect()
        self.adb = au.Adb(self.cfg)
        try:
            added = au.scan_sources(self.conn, self.cfg)
            if added:
                self.log(f"扫描到 {added} 个新文件")
            st = self._stats()
            self.session_uploaded0 = st["done_n"]
            self.session_bytes0 = st["done_bytes"]
            self.emit_progress(force=True)
            self.log(f"📊 {self._global_queue_stats()}")
            self.log(f"📊 本目录（当前文件夹）已上传 {st['done_n']} 个（{st['done_bytes'] / GB:.2f} GB）；"
                     f"按批次上传，每批约 {int(self.cfg.get('batch_max_files', 200))} 个，"
                     f"卡住超过 {int(self.cfg.get('stall_refill_minutes', 60))} 分钟无新增才补量")

            poll = int(self.cfg.get("poll_seconds", 30))
            while not self._check_stop():
                self._wait_if_paused()
                if self._check_stop():
                    break

                devices = self.adb.devices()
                if not devices:
                    self._emit("device", connected=False, detail="未检测到手机，请插上 USB 并授权调试")
                    time.sleep(3)
                    continue
                serial = devices[0]
                model = self.adb.model()
                self._emit("device", connected=True, serial=serial, model=model)

                if self.cfg.get("require_wifi", True) and not self.adb.wifi_connected():
                    self.log("手机未连 Wi-Fi，等待网络", "WARN")
                    self._emit("device", connected=True, serial=serial, model=model, wifi=False)
                    time.sleep(poll)
                    continue

                free = self.adb.free_bytes()
                self.adb.prepare_device(self.cfg)
                batch = self._pick_batch(self.cfg, free)
                if not batch:
                    self.emit_progress(force=True)
                    self.log("当前文件夹已全部处理完成")
                    self._emit("finished")
                    break

                self._emit("device", connected=True, serial=serial, model=model,
                           wifi=True, free=free)
                self._process_batch(batch, free_bytes=free)
                self.emit_progress(force=True)
                if not self._check_stop():
                    time.sleep(poll)
        except Exception as exc:  # noqa: BLE001
            self.log(f"上传出错：{exc}", "ERROR")
            au.db_event(self.conn, "ERROR", str(exc)[:500])
        finally:
            self._emit("control", running=False, paused=False)
            try:
                self.conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 推送单文件 / 卡住补量
    # ------------------------------------------------------------------
    def _push_one(self, r, cfg) -> str:
        """推送一个待传文件，返回 remote_name；强制标记会保留到云端确认。"""
        src = Path(r["src_path"])
        remote_name = r["remote_name"] or au.safe_remote_name(r["id"], src)
        if not src.exists():
            raise RuntimeError("源文件已不存在")
        force_reupload = int(r["force_reupload"] or 0) == 1
        if cfg.get("duplicate_enabled", True) and not force_reupload:
            md5 = r["content_md5"]
            if not md5:
                md5 = au.file_md5(src)
                self.conn.execute("UPDATE files SET content_md5=? WHERE id=?", (md5, r["id"]))
                self.conn.commit()
            if au.is_cloud_duplicate(self.conn, md5, r["id"]):
                au.mark_duplicate(self.conn, r["id"], "与已备份文件哈希相同，云端去重无需上传")
                self.conn.commit()
                raise RuntimeError("HASH_DUPLICATE")
        self.adb.push_file(src, remote_name, cfg)
        self.conn.execute(
            "UPDATE files SET remote_name=?, status='pushed', pushed_at=?, last_error=NULL, "
            "force_reupload=? WHERE id=?",
            (remote_name, datetime.now().isoformat(timespec="seconds"),
             1 if force_reupload else 0, r["id"]),
        )
        self.conn.commit()
        return remote_name

    def _top_up(self, pending: dict, pushed: list, cfg: dict, free_bytes: int) -> int:
        """卡住补量：连续无确认超过阈值时，把在传数量补到 target。正常按批次流转不调用。"""
        if not cfg.get("rolling_enabled", True):
            return 0
        target = int(cfg.get("rolling_target_files", cfg.get("batch_max_files", 200)))
        need = max(0, target - len(pending))
        if need <= 0:
            return 0
        rows = self._pick_batch(cfg, free_bytes, only_pending=True, max_files_override=need)
        if not rows:
            return 0
        added = []
        for r in rows:
            if self._check_stop():
                break
            self._wait_if_paused()
            try:
                remote = self._push_one(r, cfg)
            except RuntimeError as e:
                # 哈希重复不算失败，正常归档；其它错误沿用原失败处理
                if str(e) == "HASH_DUPLICATE":
                    self.log(f"  补量时重复免传: {Path(r['src_path']).name}", "DEBUG")
                    continue
                self.conn.execute(
                    "UPDATE files SET status='failed', attempts=attempts+1, last_error=? WHERE id=?",
                    (str(e)[:500], r["id"]),
                )
                self.conn.commit()
                self.log(f"  补量推送失败 {Path(r['src_path']).name}: {e}", "WARN")
                continue
            except Exception as e:  # noqa: BLE001
                self.conn.execute(
                    "UPDATE files SET status='failed', attempts=attempts+1, last_error=? WHERE id=?",
                    (str(e)[:500], r["id"]),
                )
                self.conn.commit()
                self.log(f"  补量推送失败 {Path(r['src_path']).name}: {e}", "WARN")
                continue
            added.append((r["id"], remote))
        if not added:
            return 0
        self.adb.media_scan_folder(cfg)
        self.adb.shell("input keyevent KEYCODE_WAKEUP", timeout=15)
        au.launch_photos(self.adb)
        pushed.extend(added)
        pending.update(added)
        self.log(f"  卡住补量：新加入 {len(added)} 个，当前在手机上 {len(pending)} 个", "INFO")
        return len(added)

    # ------------------------------------------------------------------
    # 单批处理（可中断；按批次，卡住才补量）
    # ------------------------------------------------------------------
    def _process_batch(self, batch, free_bytes: int = 0) -> None:
        cfg = self.cfg
        total = sum(r["size"] or 0 for r in batch)
        self.log(f"开始处理 {len(batch)} 个文件，合计 {total / GB:.2f} GB")
        pushed = []
        pending = {}  # file_id -> remote_name，当前批次窗口内的文件
        skipped = 0
        for r in batch:
            if self._check_stop():
                break
            self._wait_if_paused()
            if self._check_stop():
                break
            src = Path(r["src_path"])
            remote_name = r["remote_name"] or au.safe_remote_name(r["id"], src)
            # 已在手机的文件绝不重推，只确认/等待
            if r["status"] == "pushed":
                try:
                    on_phone = self.adb.remote_exists(remote_name, cfg)
                except Exception as e:
                    self.log(f"  手机副本检查失败，保留等待: {src.name}: {e}", "WARN")
                    on_phone = True
                if not on_phone:
                    self.conn.execute(
                        "UPDATE files SET status='uploaded', uploaded_at=?, last_error=NULL, "
                        "force_reupload=0 WHERE id=?",
                        (datetime.now().isoformat(timespec="seconds"), r["id"]),
                    )
                    self.conn.commit()
                    self.log(f"  已确认上传（本地已释放）: {src.name}", "DEBUG")
                else:
                    skipped += 1
                    pushed.append((r["id"], remote_name))
                    pending[r["id"]] = remote_name
                continue
            try:
                remote = self._push_one(r, cfg)
                pushed.append((r["id"], remote))
                pending[r["id"]] = remote
                self.log(f"  已推送 {src.name}", "DEBUG")
            except RuntimeError as e:
                if str(e) == "HASH_DUPLICATE":
                    self.log(f"  重复免传: {src.name}", "DEBUG")
                    continue
                self.conn.execute(
                    "UPDATE files SET status='failed', attempts=attempts+1, last_error=? WHERE id=?",
                    (str(e)[:500], r["id"]),
                )
                self.conn.commit()
                self.log(f"  推送失败 {src.name}: {e}", "WARN")
            except Exception as e:  # noqa: BLE001
                self.conn.execute(
                    "UPDATE files SET status='failed', attempts=attempts+1, last_error=? WHERE id=?",
                    (str(e)[:500], r["id"]),
                )
                self.conn.commit()
                self.log(f"  推送失败 {src.name}: {e}", "WARN")
        if not pending and not cfg.get("rolling_enabled", True):
            return
        if pending:
            self.adb.media_scan_folder(cfg)
            self.adb.shell("input keyevent KEYCODE_WAKEUP", timeout=15)
            au.launch_photos(self.adb)
            time.sleep(3)

        interval = max(int(cfg.get("check_interval_seconds", 120)), 1)
        min_wait = int(cfg.get("min_batch_wait_seconds", 180))
        deadline = time.time() + max(int(cfg.get("max_wait_hours", 6)) * 3600, 60)
        waited = 0
        # 按批次模式：一批推上去后等相册确认，中途不补量；只有连续
        # stall_refill_minutes 分钟没有任何文件被确认（数量不变=卡住），
        # 才补新文件进窗口、把在传数量补到 target。
        stall_sec = max(1, int(cfg.get("stall_refill_minutes", 60))) * 60
        target = int(cfg.get("rolling_target_files", cfg.get("batch_max_files", 200)))
        last_change_ts = time.time()   # 最近一次「数量变化」（有文件被确认/判重）的时刻
        self.log(f"  按批次：本批 {len(pending)} 个（新推送 {len(pushed) - skipped} / 跳过重推 {skipped}）；"
                 f"先等 {min_wait // 60} 分钟让相册启动；之后每轮按哈希铁证判重、未命中一直等；"
                 f"连续 {stall_sec // 60} 分钟无确认才补量到 {target} 个")

        # 最短启动等待（可中断）
        while waited < min_wait and time.time() < deadline:
            if self._check_stop():
                break
            self._wait_if_paused()
            if self._check_stop():
                break
            step = min(10, min_wait - waited)
            time.sleep(step)
            waited += step

        while time.time() < deadline and not self._check_stop():
            self._wait_if_paused()
            if self._check_stop():
                break
            if cfg.get("rolling_enabled", True):
                try:
                    free_bytes = self.adb.free_bytes()
                except Exception:
                    pass
            try:
                au.release_backed_up(self.adb)
            except Exception as e:
                self.log(f"  释放空间检查失败: {e}", "WARN")

            # 全库复核（含窗口外的历史 pushed）：副本已释放即确认 uploaded。
            confirmed_now = self._confirm_released_pushed()
            if confirmed_now:
                # 窗口内被确认的文件要从 pending 移除，让本批能正常收尾。
                for fid in list(pending):
                    row = self.conn.execute(
                        "SELECT status FROM files WHERE id=?", (fid,)
                    ).fetchone()
                    if row and row["status"] == "uploaded":
                        pending.pop(fid, None)
                last_change_ts = time.time()   # 有确认 = 数量发生变化，卡住计时归零
                total_session, total_done, done_bytes = self.uploaded_total()
                self.log(f"  ✅ 本轮确认 {confirmed_now} 个 → 累计已上传 {total_done} 个"
                         f"（本次会话新增 {total_session} 个，{done_bytes / GB:.2f} GB）")
                self.emit_progress()

            # 哈希铁证判重：每轮执行，命中已备份/清单即判重复；未命中一律继续等。
            # 不做停滞/小文件/无可释放空间等猜测式判重，也不沉底。
            if cfg.get("duplicate_enabled", True) and pending:
                dups = au.resolve_as_duplicates(self.adb, self.conn, cfg, pending)
                if dups:
                    for fid in list(pending):
                        row = self.conn.execute("SELECT status FROM files WHERE id=?", (fid,)).fetchone()
                        if row and row["status"] == "duplicate":
                            pending.pop(fid, None)
                    last_change_ts = time.time()   # 判重也让数量变化
                    self.log(f"  判重完成：{dups} 个重复免传，窗口剩余 {len(pending)} 个")

            # 卡住补量：仅当连续 stall_sec 秒无任何确认（数量不变）且窗口未满时，
            # 才补新文件把在传数量顶到 target。正常按批次流转时这里不触发。
            idle_sec = time.time() - last_change_ts
            if cfg.get("rolling_enabled", True) and idle_sec >= stall_sec and len(pending) < target:
                self.log(f"  ⏳ 已连续 {int(idle_sec // 60)} 分钟无确认（判定卡住），补量到 {target} 个", "WARN")
                added = self._top_up(pending, pushed, cfg, free_bytes)
                if added:
                    last_change_ts = time.time()
                    self.emit_progress()

            _sess, _done, _bytes = self.uploaded_total()
            self.log(f"  {self._global_queue_stats()}")
            self.log(f"  释放空间检查：已上传累计 {_done} 个（本次 +{_sess}，{_bytes / GB:.2f} GB）｜"
                     f"本批剩余 {len(pending)} 个 / 累计推送 {len(pushed)} 个"
                     f"（已等待 {waited // 60} 分钟，距上次数量变化 {int(idle_sec // 60)} 分钟）")
            if not pending:
                # 本批全部确认完毕，直接结束本批，由外层 _run 拉下一批（按批次流转）
                break

            self._emit("waiting", minutes=waited // 60)
            waited_this = 0
            while waited_this < interval:
                if self._check_stop() or self._pause.is_set():
                    break
                time.sleep(0.5)
                waited_this += 0.5
            if self._check_stop() or self._pause.is_set():
                break
            waited += interval

        # 收尾复核（全库，含窗口外的历史 pushed）：已释放的确认上传；
        # 副本仍在手机的滞留文件保持 pushed 一直等，不再沉底/标失败。
        self._confirm_released_pushed()
        au.wal_checkpoint(self.conn)
        # 每批收尾自动刷新备份清单：把本批新确认上传的文件指纹写入清单文件，
        # 换电脑导入后即可免传。清单更新失败不影响上传主流程。
        try:
            path, n = au.export_manifest(self.conn, cfg)
            self.log(f"📋 备份清单已自动更新：{n:,} 条指纹（{path.name}）")
        except Exception as e:
            self.log(f"备份清单自动更新失败（不影响上传）：{e}", "WARN")
