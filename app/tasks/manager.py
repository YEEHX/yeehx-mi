"""五队列任务管理器：后台跑、可暂停、关服恢复、刷新可见进度。

五队列：
  index  扫路径、对账新增/删除
  thumb  生成缩略图、套 LUT
  text   文本索引和轻量候选处理
  ai     视觉打标
  export 复制登记主文件、渲染导出图、生成清单

并发：本地 AI 默认 1 线（强机 2）/ API AI 默认 3 线（高速 5）；缩略图 2–4 线；
文本/导出可多线。暂停 AI 不影响 扫盘/缩略图/文本/导出。

持久化：tasks + task_items。刷新页面任务继续；关服当前项中断、已完成不丢；
再开把残留 running 视为可恢复，点继续只处理 剩余/失败/中断项。
"""
from __future__ import annotations
import threading
import time
import traceback
import hashlib
from contextlib import contextmanager
from queue import Queue, Empty

from app import db
from app.config import get_cfg
from app.core.ids import new_id

QUEUES = ["index", "thumb", "text", "ai", "export"]


class TaskInterrupted(RuntimeError):
    """A cooperative checkpoint stopped an item before it was completed."""


def _completion_status(done: int, failed: int) -> str:
    if failed and done:
        return "partial"
    if failed:
        return "failed"
    return "done"


def _workers(queue: str) -> int:
    cfg = get_cfg()
    return {
        "index": cfg.workers_index,
        "thumb": cfg.workers_thumb,
        "text": cfg.workers_text,
        "ai": cfg.ai_workers(),
        "export": cfg.workers_export,
    }.get(queue, 1)


class TaskManager:
    def __init__(self):
        self.handlers: dict[str, callable] = {}
        self.finalizers: dict[str, callable] = {}
        self.ai_paused = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._active: set[str] = set()
        self._started = False
        self.manual_restart: set[str] = set()
        self.kind_workers: dict[str, int] = {}

    # ── 注册某 kind 的"处理一个 item"与可选收尾 ──
    def register(self, kind: str, handler, finalize=None, *, manual_restart=False, workers=None):
        self.handlers[kind] = handler
        if manual_restart:
            self.manual_restart.add(kind)
        if workers is not None:
            self.kind_workers[kind] = max(1, int(workers))
        if finalize:
            self.finalizers[kind] = finalize

    def start(self):
        if self._started:
            return
        self._started = True
        db.init_db()
        # 恢复：上次没跑完的 running → pending（继续只处理剩余/失败项）
        def _recover(conn):
            conn.execute("UPDATE tasks SET status='cancelled' WHERE status='cancelling'")
            for kind in self.manual_restart:
                conn.execute("UPDATE tasks SET status='paused', error=? WHERE kind=? AND status IN ('pending','running')",
                             ('上次运行已中断，请打开工具核对后继续', kind))
            conn.execute("UPDATE tasks SET status='pending' WHERE status='running'")
            conn.execute("UPDATE task_items SET status='pending' WHERE status='running'")
            conn.execute(
                "UPDATE tasks SET "
                "done=(SELECT COUNT(*) FROM task_items i WHERE i.task_id=tasks.task_id AND i.status='done'),"
                "failed=(SELECT COUNT(*) FROM task_items i WHERE i.task_id=tasks.task_id AND i.status='failed') "
                "WHERE status IN ('pending','paused')"
            )
        db.write(_recover)
        for q in QUEUES:
            t = threading.Thread(target=self._pump, args=(q,), daemon=True, name=f"pump-{q}")
            t.start()
            self._threads.append(t)

    def stop(self):
        self._stop.set()

    # ── 每个队列一个泵线程：依次取该队列的待处理任务并执行 ──
    def _pump(self, queue: str):
        """泵线程是常驻基础设施：任何异常都不允许带死线程（旧版 _next_task 裸奔在
        try 外面，重置数据库的连接竞态曾把 ai 泵打死——表现为打标永远不开始，重启才好）。"""
        while not self._stop.is_set():
            task = None
            try:
                task = self._next_task(queue)
                if not task:
                    time.sleep(0.5)
                    continue
                self._run_task(task)
            except Exception:
                traceback.print_exc()
                if task:
                    try:
                        self._set_status(task["task_id"], "failed",
                                         error=traceback.format_exc()[-500:])
                    except Exception:
                        pass
                time.sleep(1.0)   # 异常后歇一拍再继续轮询，绝不退出

    def _next_task(self, queue: str) -> dict | None:
        conn = db.connect()
        r = conn.execute(
            "SELECT * FROM tasks WHERE queue=? AND status IN ('pending','running') ORDER BY created_at LIMIT 1",
            (queue,),
        ).fetchone()
        return dict(r) if r else None

    def _run_task(self, task: dict):
        tid = task["task_id"]
        # Claim and cancellation share this lock. A pump's earlier SELECT must
        # never resurrect a task cancelled while it was waiting to start.
        with self._state_lock:
            if tid in self._active:
                return
            claimed = db.write(lambda conn: conn.execute(
                "UPDATE tasks SET status='running', updated_at=? "
                "WHERE task_id=? AND status IN ('pending','running')",
                (db.now(), tid),
            ).rowcount)
            if not claimed:
                return
            self._active.add(tid)
        try:
            self._execute_task(task)
        finally:
            with self._state_lock:
                if self._task_status(tid) == "cancelling":
                    self._set_status(tid, "cancelled")
                self._active.discard(tid)

    def _execute_task(self, task: dict):
        tid = task["task_id"]
        queue = task["queue"]
        kind = task["kind"]
        handler = self.handlers.get(kind)
        if not handler:
            self._set_status(tid, "failed", error=f"无处理器: {kind}")
            return
        conn = db.connect()
        pending = [r[0] for r in conn.execute(
            "SELECT item_key FROM task_items WHERE task_id=? AND status!='done'", (tid,)).fetchall()]
        if not pending:
            self._complete(task)
            return

        q: Queue = Queue()
        for k in pending:
            q.put(k)
        n = self.kind_workers.get(kind, max(1, _workers(queue)))
        cancelled = threading.Event()

        def worker():
            while not self._stop.is_set() and not cancelled.is_set():
                try:
                    st = self._task_status(tid)
                except Exception:   # 瞬时连接竞态不杀 worker，歇一拍重查
                    time.sleep(0.5)
                    continue
                if st == "paused":
                    break   # 退出本任务（保留进度），泵会接着跑同队列的下一个任务；恢复后泵再回来
                if st in ("cancelling", "cancelled"):
                    cancelled.set()
                    break
                # Cancellation must be observable even while global AI pause is on.
                if queue == "ai" and self.ai_paused.is_set():
                    time.sleep(0.4)
                    continue
                try:
                    item = q.get_nowait()
                except Empty:
                    break
                self._run_item(task, item)

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        st = self._task_status(tid)
        if st in ("cancelling", "cancelled"):
            return
        if st == "paused":
            return   # 留着，恢复后泵会再进来
        # 还有剩余（被 stop 打断）→ 留 pending 下次继续
        remaining = conn.execute(
            "SELECT COUNT(*) FROM task_items WHERE task_id=? AND status='pending'", (tid,)).fetchone()[0]
        if remaining:
            with self._state_lock:
                # Pause/cancel may arrive after the worker status check above.
                if self._task_status(tid) not in ('paused', 'cancelling', 'cancelled'):
                    self._set_status(tid, "pending")
            return
        self._complete(task)

    def _run_item(self, task: dict, item_key: str):
        tid = task["task_id"]
        handler = self.handlers[task["kind"]]
        try:
            if self._task_status(tid) in ("cancelling", "cancelled", "paused"):
                return
            self._mark_item(tid, item_key, "running")
            handler(task, item_key)
            self._mark_item(tid, item_key, "done")
        except TaskInterrupted:
            self._mark_item(tid, item_key, "pending")
        except Exception as e:
            self._mark_item(tid, item_key, "failed", str(e)[:300])

    def _complete(self, task: dict):
        tid = task["task_id"]
        if self._task_status(tid) in ("cancelling", "cancelled", "paused"):
            return
        fin = self.finalizers.get(task["kind"])
        if fin:
            try:
                fin(task)
            except TaskInterrupted:
                if self._task_status(tid) == "running":
                    self._set_status(tid, "pending")
                return
            except Exception:
                traceback.print_exc()
                self._set_status(tid, "failed", error=traceback.format_exc()[-500:])
                return
        counts = db.connect().execute(
            "SELECT "
            "SUM(CASE WHEN status='done' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) "
            "FROM task_items WHERE task_id=?",
            (tid,),
        ).fetchone()
        done, failed = int(counts[0] or 0), int(counts[1] or 0)
        # A cancel arriving during a finalizer must not be overwritten by done.
        with self._state_lock:
            if self._task_status(tid) not in ("cancelling", "cancelled", "paused"):
                pending = db.connect().execute(
                    "SELECT 1 FROM task_items WHERE task_id=? AND status IN ('pending','running') LIMIT 1", (tid,)
                ).fetchone()
                self._set_status(tid, "pending" if pending else _completion_status(done, failed))

    def _mark_item(self, tid: str, key: str, status: str, error: str | None = None):
        with self._lock:
            def _w(conn):
                conn.execute(
                    "UPDATE task_items SET status=?, error=? WHERE task_id=? AND item_key=?",
                    (status, error, tid, key),
                )
                counts = conn.execute(
                    "SELECT "
                    "SUM(CASE WHEN status='done' THEN 1 ELSE 0 END),"
                    "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) "
                    "FROM task_items WHERE task_id=?",
                    (tid,),
                ).fetchone()
                conn.execute(
                    "UPDATE tasks SET done=?, failed=?, updated_at=? WHERE task_id=?",
                    (int(counts[0] or 0), int(counts[1] or 0), db.now(), tid),
                )
            db.write(_w)

    def _set_status(self, tid: str, status: str, error: str | None = None):
        guard = " AND status NOT IN ('cancelling','cancelled')" if status in ("failed", "done", "partial") else ""
        db.write(lambda conn: conn.execute(
            "UPDATE tasks SET status=?, error=COALESCE(?,error), updated_at=? WHERE task_id=?" + guard,
            (status, error, db.now(), tid),
        ))

    def _task_status(self, tid: str) -> str:
        r = db.connect().execute("SELECT status FROM tasks WHERE task_id=?", (tid,)).fetchone()
        return r[0] if r else "done"


MANAGER = TaskManager()


# ── 对外便捷函数 ──
def register(kind: str, handler, finalize=None, **policy):
    MANAGER.register(kind, handler, finalize, **policy)


def create_task(queue: str, kind: str, title: str, items: list[str],
                scope: dict | None = None, params: dict | None = None,
                idempotency_key: str | None = None) -> str:
    if queue not in QUEUES:
        raise ValueError(f"未知队列: {queue}")
    tid = ("task_" + hashlib.sha256(f"{queue}:{kind}:{idempotency_key}".encode()).hexdigest()[:32]
           if idempotency_key else new_id("task"))
    # task_items 的主键本来就会去重；先在内存里同步去重，避免 tasks.total 仍按
    # 重复输入计数，任务完成后永远显示不到 100%。
    items = list(dict.fromkeys(str(i) for i in (items or [])))
    params = dict(params or {})
    # Freeze the chosen connection before work is queued, including parent tasks
    # which will later enqueue AI children. Never persist a key in task JSON.
    if "ai_snapshot" not in params and (queue == "ai" or kind in {"quick_index", "quick_tree"} or params.get("mode") == "full" or params.get("next") == "fine"):
        from app.ai.connections import snapshot_for
        purpose = "reference" if kind == "reference_image_search" else "tagging"
        params["ai_snapshot"] = snapshot_for(purpose)

    def _w(conn):
        existing = conn.execute("SELECT status FROM tasks WHERE task_id=?", (tid,)).fetchone()
        if existing:
            # A parent retry can finish additional items. Merge only those new
            # children; replaying the same finalizer never reruns completed work.
            before = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO task_items(task_id,item_key,status) VALUES (?,?,'pending')",
                             [(tid, key) for key in items])
            if conn.total_changes > before:
                conn.execute(
                    "UPDATE tasks SET total=(SELECT COUNT(*) FROM task_items WHERE task_id=?), "
                    "status=CASE WHEN status IN ('done','partial','failed','dismissed') THEN 'pending' ELSE status END, "
                    "updated_at=? WHERE task_id=?", (tid, db.now(), tid),
                )
            return
        t = db.now()
        conn.execute(
            "INSERT INTO tasks(task_id,queue,kind,title,scope_json,params_json,total,done,failed,status,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,0,0,?,?,?)",
            (tid, queue, kind, title, db.jdumps(scope or {}), db.jdumps(params or {}),
             len(items), "done" if not items else "pending", t, t),
        )
        conn.executemany("INSERT OR IGNORE INTO task_items(task_id,item_key,status) VALUES (?,?,'pending')",
                         [(tid, k) for k in items])

    with MANAGER._state_lock:
        db.write(_w)
    return tid


def snapshot() -> dict:
    conn = db.connect()
    rows = conn.execute(
        "SELECT task_id,queue,kind,title,total,done,failed,status FROM tasks "
        "WHERE status IN ('pending','running','paused','cancelling') ORDER BY created_at"
    ).fetchall()
    tasks = []
    for r in rows:
        d = dict(r)
        cur = conn.execute(
            "SELECT item_key FROM task_items WHERE task_id=? AND status='running' LIMIT 1",
            (d["task_id"],),
        ).fetchone()
        d["current"] = cur[0] if cur else ""
        tasks.append(d)
    # 队列汇总
    roll = {}
    for q in QUEUES:
        agg = conn.execute(
            "SELECT COALESCE(SUM(total),0), COALESCE(SUM(done),0) FROM tasks "
            "WHERE queue=? AND status IN ('pending','running','paused','cancelling')", (q,)).fetchone()
        roll[q] = {"total": agg[0], "done": agg[1]}
    # 终态任务不能在下一次轮询里无声消失。这里只带最近的异常结果和少量错误摘要；
    # 成功任务仍按原行为收起，避免常驻面板被历史记录淹没。
    recent = []
    recent_rows = conn.execute(
        "SELECT task_id,queue,kind,title,total,done,failed,status,error,updated_at FROM tasks "
        "WHERE status IN ('failed','partial') ORDER BY updated_at DESC LIMIT 8"
    ).fetchall()
    for row in recent_rows:
        item_errors = conn.execute(
            "SELECT error FROM task_items WHERE task_id=? AND status='failed' "
            "AND error IS NOT NULL AND error!='' ORDER BY rowid DESC LIMIT 3",
            (row["task_id"],),
        ).fetchall()
        result = dict(row)
        result["errors"] = [str(item[0])[:300] for item in item_errors]
        recent.append(result)
    completed = [dict(row) for row in conn.execute(
        "SELECT task_id,queue,kind,title,total,done,failed,status,error,updated_at FROM tasks "
        "WHERE status IN ('done','cancelled') ORDER BY updated_at DESC LIMIT 8"
    ).fetchall()]
    return {"tasks": tasks, "recent": recent, "completed": completed,
            "rollup": roll, "active": len(tasks), "busy": busy(),
            "ai_paused": MANAGER.ai_paused.is_set()}


def detail(tid: str) -> dict | None:
    """Read the durable outcome; absence from the active list never means success."""
    row = db.connect().execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["scope"] = db.jloads(result.pop("scope_json", "{}"), {})
    result["params"] = db.jloads(result.pop("params_json", "{}"), {})
    result["errors"] = [dict(item) for item in db.connect().execute(
        "SELECT item_key,error FROM task_items WHERE task_id=? AND status='failed' LIMIT 20", (tid,)
    ).fetchall()]
    with MANAGER._state_lock:
        result["worker_active"] = tid in MANAGER._active
    return result


def busy() -> bool:
    """Include workers draining after cancellation, not just visible queue rows."""
    with MANAGER._state_lock:
        if MANAGER._active:
            return True
        return db.connect().execute(
            "SELECT 1 FROM tasks WHERE status IN ('pending','running','paused','cancelling') LIMIT 1"
        ).fetchone() is not None


@contextmanager
def idle_guard():
    """Keep task admission and worker claims blocked throughout maintenance."""
    with MANAGER._state_lock:
        if busy():
            raise RuntimeError("有任务尚未结束，请等待任务停止后再操作")
        yield


@contextmanager
def active_operation():
    """Track an explicit synchronous operation that may save metadata later."""
    token = new_id("operation")
    with MANAGER._state_lock:
        MANAGER._active.add(token)
    try:
        yield
    finally:
        with MANAGER._state_lock:
            MANAGER._active.discard(token)


def should_stop(tid: str) -> bool:
    return MANAGER._stop.is_set() or MANAGER._task_status(tid) in ("paused", "cancelling", "cancelled")


def checkpoint(tid: str) -> None:
    if should_stop(tid):
        raise TaskInterrupted("任务正在暂停或停止")


def pause_ai():
    MANAGER.ai_paused.set()


def resume_ai():
    MANAGER.ai_paused.clear()


def pause_task(tid: str):
    with MANAGER._state_lock:
        return bool(db.write(lambda conn: conn.execute(
            "UPDATE tasks SET status='paused',updated_at=? WHERE task_id=? "
            "AND status IN ('pending','running')", (db.now(), tid),
        ).rowcount))


def resume_task(tid: str):
    with MANAGER._state_lock:
        if tid in MANAGER._active:
            return False
        return bool(db.write(lambda conn: conn.execute(
            "UPDATE tasks SET status='pending',error=NULL,updated_at=? WHERE task_id=? "
            "AND status IN ('paused','failed','partial','cancelled','dismissed')", (db.now(), tid),
        ).rowcount))


def cancel_task(tid: str):
    with MANAGER._state_lock:
        state = "cancelling" if tid in MANAGER._active else "cancelled"
        return bool(db.write(lambda conn: conn.execute(
            "UPDATE tasks SET status=?,updated_at=? WHERE task_id=? "
            "AND status IN ('pending','running','paused','cancelling')", (state, db.now(), tid),
        ).rowcount))


def dismiss_task_result(tid: str) -> bool:
    """永久确认一条失败结果；保留任务和逐项错误历史，只退出“最近异常”。"""
    def _w(conn):
        cur = conn.execute(
            "UPDATE tasks SET status='dismissed' "
            "WHERE task_id=? AND status IN ('failed','partial')",
            (tid,),
        )
        return cur.rowcount > 0

    return bool(db.write(_w))
