import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from branding import APP_NAME

BEIJING = timezone(timedelta(hours=8))


def data_dir():
    override = os.environ.get("TANXIAOMI_SOCIAL_DATA") or os.environ.get("WECHAT_ASSISTANT_DATA")
    if override:
        return Path(override).expanduser()
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "WeChatAssistant"


def timestamp(value):
    if isinstance(value, bool) or value is None or value == "":
        raise ValueError("缺少有效时间")
    if isinstance(value, (int, float)) or str(value).lstrip("-").isdigit():
        seconds = int(value)
        if abs(seconds) >= 100_000_000_000:
            seconds //= 1000
        datetime.fromtimestamp(seconds, BEIJING)
        return seconds
    parsed = datetime.fromisoformat(str(value).strip())
    return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)).timestamp())


def show_time(seconds):
    return datetime.fromtimestamp(seconds, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def uid(kind, number):
    return ("M" if kind == "messages" else "P") + str(number)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class Record:
    account: str
    scope: str
    title: str
    actor: str
    actor_id: str
    ts: int
    kind: str
    body: str
    source: str
    identity: str
    details: dict


@dataclass(frozen=True)
class Filters:
    account: str = ""
    scopes: tuple = ()
    start: str = ""
    end: str = ""
    keyword: str = ""
    kind: str = ""

    @property
    def dates(self):
        start = date.fromisoformat(self.start) if self.start else None
        end = date.fromisoformat(self.end) if self.end else None
        if start and end and start > end:
            raise ValueError("开始日期应早于或等于结束日期")
        lower = timestamp(start.isoformat()) if start else None
        upper = timestamp((end + timedelta(days=1)).isoformat()) if end else None
        return lower, upper


SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_state (
    dataset TEXT NOT NULL, account TEXT NOT NULL, scope TEXT NOT NULL,
    newest INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    PRIMARY KEY (dataset, account, scope)
);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY, dataset TEXT NOT NULL, created_at INTEGER NOT NULL,
    model TEXT NOT NULL, filters TEXT NOT NULL, report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS like_jobs (
    id INTEGER PRIMARY KEY, account TEXT NOT NULL, profile TEXT NOT NULL,
    target TEXT NOT NULL, state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL, UNIQUE (account, profile, target)
);
CREATE TABLE IF NOT EXISTS friend_evidence (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id), status TEXT NOT NULL
);
"""

RECORD_SCHEMA = """
CREATE TABLE IF NOT EXISTS {table} (
    id INTEGER PRIMARY KEY, account TEXT NOT NULL, scope TEXT NOT NULL, title TEXT NOT NULL,
    actor TEXT NOT NULL, actor_id TEXT NOT NULL, ts INTEGER NOT NULL, kind TEXT NOT NULL,
    body TEXT NOT NULL, source TEXT NOT NULL, identity TEXT NOT NULL, details TEXT NOT NULL,
    UNIQUE (account, scope, source, identity)
);
CREATE INDEX IF NOT EXISTS {table}_scope_time ON {table}(account, scope, ts, id);
"""


def table_name(dataset):
    if dataset not in {"messages", "moments"}:
        raise ValueError("记录类别无效")
    return dataset


class Archive:
    def __init__(self, path=None):
        self.path = Path(path) if path else data_dir() / "archive.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise ValueError(f"归档由较新版本创建，请更新{APP_NAME}")
            if version == 0:
                schema = "".join(RECORD_SCHEMA.format(table=t) for t in ("messages", "moments"))
                db.executescript("BEGIN;\n" + schema + SCHEMA + "\nPRAGMA user_version=1;\nCOMMIT;")
            db.execute("""CREATE TABLE IF NOT EXISTS visual_chats (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, conversation TEXT NOT NULL,
                pages TEXT NOT NULL, updated_at INTEGER NOT NULL
            )""")
            db.execute("CREATE TABLE IF NOT EXISTS archive_accounts (account TEXT PRIMARY KEY NOT NULL)")

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.create_function("casefold", 1, str.casefold, deterministic=True)
            yield db

    def ingest(self, dataset, records, *, update_visual=False):
        table = table_name(dataset)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            count = 0
            newest = {}
            for record in records:
                values = asdict(record)
                values["details"] = encode(record.details)
                result = db.execute(f"""
                    INSERT INTO {table}(account,scope,title,actor,actor_id,ts,kind,body,source,identity,details)
                    VALUES (:account,:scope,:title,:actor,:actor_id,:ts,:kind,:body,:source,:identity,:details)
                    ON CONFLICT(account,scope,source,identity) DO NOTHING RETURNING id
                """, values).fetchone()
                if result:
                    count += 1
                    if dataset == "messages" and record.kind == "system" and record.details.get("system_event"):
                        evidence = friend_status(record.body)
                        if evidence:
                            db.execute("INSERT INTO friend_evidence VALUES (?,?)", (result[0], evidence))
                elif update_visual and dataset == "moments" and record.source == "vision":
                    db.execute("""
                        UPDATE moments SET details=:details
                        WHERE account=:account AND scope=:scope AND source=:source AND identity=:identity
                    """, values)
                key = (record.account, record.scope)
                newest[key] = max(record.ts, newest.get(key, record.ts))
            db.executemany("""
                INSERT INTO sync_state VALUES (?,?,?,?,unixepoch())
                ON CONFLICT(dataset,account,scope) DO UPDATE
                SET newest=max(sync_state.newest,excluded.newest), updated_at=unixepoch()
            """, ((dataset, account, scope, ts) for (account, scope), ts in newest.items()))
        return count

    def delete_moments(self, rows):
        """Delete the displayed records, including when other writers are active."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.executemany("""
                DELETE FROM moments WHERE id=:id AND account=:account AND scope=:scope
                    AND source=:source AND identity=:identity
            """, rows).rowcount
            for account, scope in {(r["account"], r["scope"]) for r in rows}:
                key = (account, scope)
                newest = db.execute("SELECT max(ts) FROM moments WHERE account=? AND scope=?", key).fetchone()[0]
                if newest is None:
                    db.execute("DELETE FROM sync_state WHERE dataset='moments' AND account=? AND scope=?", key)
                else:
                    db.execute("UPDATE sync_state SET newest=?, updated_at=unixepoch() "
                               "WHERE dataset='moments' AND account=? AND scope=?", (newest, *key))
            return count

    def scopes(self, dataset, account=""):
        table = table_name(dataset)
        with self.connection() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT account,scope,title,count FROM (
                    SELECT account,scope,title,
                        count(*) OVER(PARTITION BY account,scope) AS count,
                        row_number() OVER(PARTITION BY account,scope ORDER BY ts DESC,id DESC) AS position
                    FROM {table} WHERE (?='' OR account=?)
                ) WHERE position=1 ORDER BY account,title
            """, (account, account))]

    def accounts(self):
        with self.connection() as db:
            return [row[0] for row in db.execute(
                "SELECT account FROM archive_accounts UNION SELECT account FROM sync_state ORDER BY account")]

    def add_account(self, name):
        name = name.strip()
        if not name:
            raise ValueError("请输入本地归档名称")
        with self.connection() as db:
            db.execute("INSERT INTO archive_accounts(account) VALUES (?) ON CONFLICT(account) DO NOTHING", (name,))
        return name

    def query(self, dataset, filters=Filters(), limit=None):
        table = table_name(dataset)
        lower, upper = filters.dates
        terms = ["(?='' OR account=?)"]
        values = [filters.account, filters.account]
        if filters.scopes:
            terms.append("scope IN (" + ",".join("?" for _ in filters.scopes) + ")")
            values.extend(filters.scopes)
        if lower is not None:
            terms.append("ts>=?")
            values.append(lower)
        if upper is not None:
            terms.append("ts<?")
            values.append(upper)
        if filters.keyword:
            terms.append("(instr(casefold(body),?) OR instr(casefold(actor),?) OR instr(casefold(title),?))")
            values.extend([filters.keyword.casefold()] * 3)
        if filters.kind:
            terms.append("kind=?")
            values.append(filters.kind)
        sql = f"SELECT * FROM {table} WHERE " + " AND ".join(terms) + " ORDER BY ts DESC,id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            values.append(limit)
        with self.connection() as db:
            return [self._row(row, dataset) for row in db.execute(sql, values)]

    @staticmethod
    def _row(row, dataset):
        return {**dict(row), "ref": uid(dataset, row["id"]), "time": show_time(row["ts"]),
                "details": json.loads(row["details"])}

    def context(self, ref):
        if len(ref) < 2 or ref[0] not in "MP" or not ref[1:].isascii() or not ref[1:].isdecimal():
            raise ValueError("引用格式无效")
        table = "messages" if ref[0] == "M" else "moments"
        with self.connection() as db:
            row = db.execute(f"SELECT * FROM {table} WHERE id=?", (int(ref[1:]),)).fetchone()
            if row is None:
                return []
            args = (row["account"], row["scope"], row["ts"], row["id"])
            select = f"SELECT * FROM {table} WHERE account=? AND scope=? AND (ts,id)"
            before = list(db.execute(select + "<(?,?) ORDER BY ts DESC,id DESC LIMIT 2", args))
            after = list(db.execute(select + ">(?,?) ORDER BY ts,id LIMIT 2", args))
            return [self._row(item, table) for item in [*reversed(before), row, *after]]

    def evidence(self, account=""):
        with self.connection() as db:
            return [self._row(row, "messages") for row in db.execute("""
                SELECT m.*,e.status FROM friend_evidence e JOIN messages m ON e.message_id=m.id
                WHERE (?='' OR m.account=?) ORDER BY m.ts DESC,m.id DESC
            """, (account, account))]

    def save_summary(self, dataset, filters, model, report):
        with self.connection() as db:
            return db.execute("INSERT INTO summaries VALUES(NULL,?,unixepoch(),?,?,?)",
                              (table_name(dataset), model, encode(asdict(filters)), encode(report))).lastrowid

    def summaries(self, dataset, account=""):
        with self.connection() as db:
            return [dict(row) for row in db.execute("""
                SELECT id,created_at,model,filters FROM summaries
                WHERE dataset=? AND (?='' OR json_extract(filters, '$.account')=?)
                ORDER BY id DESC
            """, (table_name(dataset), account, account))]

    def summary(self, number):
        with self.connection() as db:
            row = db.execute("SELECT report FROM summaries WHERE id=?", (number,)).fetchone()
            return json.loads(row[0]) if row else None

    def visual_chats(self):
        with self.connection() as db:
            return [tuple(row) for row in db.execute(
                "SELECT id,title FROM visual_chats ORDER BY updated_at DESC,id DESC")]

    def visual_chat(self, number):
        with self.connection() as db:
            row = db.execute("SELECT title,conversation,pages FROM visual_chats WHERE id=?", (number,)).fetchone()
            return (row["title"], row["conversation"], json.loads(row["pages"])) if row else None

    def save_visual_chat(self, number, title, conversation, pages):
        with self.connection() as db:
            if number is None:
                return db.execute("INSERT INTO visual_chats VALUES(NULL,?,?,?,unixepoch())",
                                  (title, conversation, encode(pages))).lastrowid
            db.execute("UPDATE visual_chats SET title=?,conversation=?,pages=?,updated_at=unixepoch() WHERE id=?",
                       (title, conversation, encode(pages), number))
            return number


def friend_status(body):
    compact = "".join(body.split())
    if any(phrase in compact for phrase in ("开启了朋友验证", "需要发送朋友验证", "请先发送朋友验证请求")):
        return "需朋友验证 · 待复核"
    if "消息已发出，但被对方拒收了" in compact or "消息被拒收" in compact:
        return "消息被拒收 · 待复核"
    return ""
