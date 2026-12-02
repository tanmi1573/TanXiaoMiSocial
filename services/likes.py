from collections import Counter

from sources.windows import ConnectionChanged

STATE_LABELS = {"ready": "可点赞", "review": "待复核", "skipped": "已跳过",
                "done": "已点赞", "running": "待复核"}


class Likes:
    def __init__(self, archive, adapter, allow):
        self.archive = archive
        self.adapter = adapter
        self.allow = frozenset(allow)
        if not self.allow:
            raise ValueError("请填写至少一个允许点赞的好友微信号")

    def preview(self):
        binding, items, unread = self.adapter.read_posts()
        counts = Counter(item.key for item in items)
        result = []
        with self.archive.connection() as db:
            previous = {row["target"]: (row["state"], row["note"]) for row in db.execute("""
                SELECT target,state,note FROM like_jobs WHERE account=? AND profile=?
            """, (self.adapter.account, self.adapter.profile_id))}
        for item in items:
            if item.author_id not in self.allow:
                continue
            if unread or counts[item.key] != 1:
                state, note = "review", "页面有无法识别的记录或动态重复"
            elif not item.body.strip():
                state, note = "review", "缺少可匹配正文"
            else:
                state, note = previous.get(item.key, ("ready", ""))
                if state == "running":
                    note = "上次运行未登记结果，请复核"
            result.append((item, state, note))
        return binding, result, unread

    def execute(self, target, expected, stopped):
        if stopped():
            raise ConnectionChanged("点赞任务已暂停")
        binding, candidates, _ = self.preview()
        if binding != expected:
            raise ConnectionChanged("微信窗口、账号或进程已经变化")
        matches = [(item, state) for item, state, _ in candidates if item.key == target.key]
        if len(matches) != 1 or matches[0][1] != "ready":
            raise ConnectionChanged("所选动态已变化或需要复核")
        details = (self.adapter.account, self.adapter.profile_id, target.key)
        with self.archive.connection() as db:
            job = db.execute("""
                INSERT INTO like_jobs(account,profile,target,state,updated_at) VALUES(?,?,?,'running',unixepoch())
                ON CONFLICT(account,profile,target) DO NOTHING RETURNING id
            """, details).fetchone()
        if job is None:
            raise ConnectionChanged("此动态已有任务记录")
        try:
            state, note = self.adapter.action(target, binding, stopped)
        except ConnectionChanged as error:
            state, note = "review", str(error)
        except Exception:
            state, note = "review", "微信控件操作中断，请复核原动态"
        with self.archive.connection() as db:
            db.execute("UPDATE like_jobs SET state=?,note=?,updated_at=unixepoch() WHERE id=?",
                       (state, note, job[0]))
        return state, note

    def review(self, target, expected, stopped):
        if target.author_id not in self.allow:
            raise ConnectionChanged("好友不在当前允许名单内")
        details = (self.adapter.account, self.adapter.profile_id, target.key)
        with self.archive.connection() as db:
            row = db.execute("SELECT state FROM like_jobs WHERE account=? AND profile=? AND target=?", details).fetchone()
        if not row or row["state"] not in {"review", "running"}:
            raise ValueError("没有可复核的操作记录")
        _, liked = self.adapter.read_state(target, expected, stopped)
        with self.archive.connection() as db:
            if liked:
                db.execute("""
                    UPDATE like_jobs SET state='done',note='人工发起状态复核，当前已赞',updated_at=unixepoch()
                    WHERE account=? AND profile=? AND target=? AND state IN ('review','running')
                """, details)
                return "已复核为已赞"
            # A live job may still be running in another app instance. Leave it for manual handling.
            if row["state"] == "running":
                return "当前未赞。上次任务状态未结算，请在微信中手动处理"
            db.execute("DELETE FROM like_jobs WHERE account=? AND profile=? AND target=? AND state='review'", details)
            return "已复核为未赞，可以重新试赞"
