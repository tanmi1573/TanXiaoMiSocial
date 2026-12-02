import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from branding import APP_NAME
from storage import Record, encode, show_time, timestamp


def value(*options):
    for option in options:
        if isinstance(option, (str, int)) and not isinstance(option, bool) and str(option).strip():
            return str(option).strip()
    return ""


def valid_id(*options):
    return next((v for option in options if (v := value(option)) not in {"", "0", "-1"}), "")


def mapping(item):
    return item if isinstance(item, dict) else {}


def items(item):
    return item if isinstance(item, list) else []


@dataclass
class Preview:
    dataset: str
    path: Path
    records: list
    skipped: list
    source: str

    def description(self):
        scopes = sorted({(record.title, record.scope) for record in self.records})
        limits = [record.ts for record in self.records]
        span = f"{show_time(min(limits))} ～ {show_time(max(limits))}" if limits else "无有效记录"
        names = "\n".join(f"  {name}  [{scope}]" for name, scope in scopes[:12])
        if len(scopes) > 12:
            names += f"\n  另有 {len(scopes) - 12} 个"
        issues = "\n".join(f"  {issue}" for issue in self.skipped[:5])
        return (f"文件　{self.path.name}\n来源　{self.source}\n"
                f"账号　{self.records[0].account if self.records else '无'}\n"
                f"记录　{len(self.records)} 条，跳过 {len(self.skipped)} 条\n"
                f"范围　{span}\n{names}\n{issues}").strip()


def read_payload(path):
    raw = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".jsonl":
        rows = [json.loads(line) for line in raw.split("\n") if line.strip()]
        if rows and isinstance(rows[0], dict) and set(rows[0]) == {"metadata"}:
            return {"metadata": rows[0]["metadata"], "messages": rows[1:]}
        return rows
    return json.loads(raw)


def archive_details(row):
    return {key: row[key] for key in (
        "resources", "attachments", "media_status", "media_diagnostics", "likes",
        "comments", "quote", "forward", "extra", "link", "url", "location", "status",
        "title", "description"
    ) if key in row}


def preview_file(path, account="", dataset=None, session=""):
    path = Path(path).resolve()
    payload = read_payload(path)
    header = mapping(payload)
    meta = mapping(header.get("metadata"))
    if header.get("format") == "wechat-assistant/1":
        dataset = header.get("dataset")
        if dataset not in {"messages", "moments"}:
            raise ValueError("归档类别无效")
        records = []
        for row in header.get("records", []):
            record = Record(**{key: row[key] for key in Record.__dataclass_fields__})
            if not isinstance(record.details, dict) or not isinstance(record.ts, int):
                raise ValueError("归档记录的详情或时间格式无效")
            if any(not isinstance(getattr(record, key), str) for key in Record.__dataclass_fields__
                   if key not in {"ts", "details"}):
                raise ValueError("归档记录的文本字段无效")
            if not all((record.account, record.scope, record.kind, record.identity, record.source)):
                raise ValueError("归档记录缺少账号、会话或原始标识")
            show_time(record.ts)
            if account and account != record.account:
                raise ValueError("归档中的账号与所选账号不同")
            records.append(record)
        return Preview(dataset, path, records, [], f"{APP_NAME}归档")
    kind = value(header.get("category"), meta.get("category"))
    if kind and kind not in {"moments", "messages", "chat", "chats"}:
        raise ValueError("此文件类别暂不支持")
    if dataset is None:
        if kind == "moments" or "moments" in header:
            dataset = "moments"
        elif "messages" in header:
            dataset = "messages"
        elif isinstance(payload, list) and payload:
            first = mapping(payload[0])
            if (first.get("author") or first.get("author_id")) and "sender" not in first:
                dataset = "moments"
            elif any(key in first for key in ("sender", "sender_wxid", "session")):
                dataset = "messages"
        if dataset is None:
            raise ValueError("无法识别文件类别，请选用完整的聊天或朋友圈 JSON")
    if dataset not in {"messages", "moments"}:
        raise ValueError("文件类别无效")
    if (kind == "moments" and dataset != "moments") or ("messages" in header and dataset != "messages"):
        raise ValueError("文件内容与所选类别不符")
    if isinstance(payload, list):
        rows = payload
    elif dataset == "messages":
        rows = header.get("messages")
    else:
        rows = header.get("items", header.get("moments"))
    if not isinstance(rows, list):
        raise ValueError("未找到记录数组")
    if meta.get("forward"):
        raise ValueError("合并转发副本应随原聊天记录导入")
    application = value(meta.get("application"), header.get("application"))
    moect = application.casefold() == "moect" or (not application and "metadata" in header and "session" in meta)
    source = "moect" if moect else "json"
    owner = value(mapping(header.get("owner")).get("uid"), mapping(meta.get("owner")).get("uid"), meta.get("account"))
    if owner and account and owner != account:
        raise ValueError("文件账号与填写的归档账号不同")
    account = owner or account.strip()
    if not account:
        raise ValueError("文件没有账号标识，请填写此文件所属的微信号或固定归档名称")
    default_scope = value(meta.get("session"), header.get("session"), session)
    default_title = value(meta.get("name"), header.get("name"), default_scope)
    occurrences = Counter()
    records, skipped = [], []
    for number, item in enumerate(rows, 1):
        try:
            if not isinstance(item, dict):
                raise ValueError("记录不是 JSON 对象")
            records.append(normalize(item, dataset, account, default_scope, default_title, source, occurrences))
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            skipped.append(f"第 {number} 条：{exc}")
    return Preview(dataset, path, records, skipped, application or source)


def normalize(row, dataset, account, default_scope, default_title, source, occurrences):
    seconds = timestamp(valid_id(row.get("create_time"), row.get("time_str"), row.get("timestamp"),
                                 row.get("time"), row.get("ts")))
    details = archive_details(row)
    body = next((row[key] for key in ("text", "body", "content")
                 if isinstance(row.get(key), str) and row[key]), "")
    if dataset == "messages":
        scope = value(row.get("session"), row.get("session_id"), row.get("scope"), default_scope)
        title = value(row.get("session_name"), default_title if scope == default_scope else "", scope)
        if not scope:
            raise ValueError("缺少会话标识")
        actor_id = value(row.get("sender_wxid"), row.get("sender_id"))
        actor = value(row.get("sender"), row.get("sender_name"), actor_id, "未知发送者")
        kind = value(row.get("kind"), row.get("type_name"), row.get("type"), "unknown").lower()
        if kind in {"system", "系统", "系统消息", "10000", "10002"} or value(row.get("type")) in {"10000", "10002"}:
            kind = "system"
            details["system_event"] = True
        native = valid_id(row.get("server_id"), row.get("serverId"), row.get("msg_svr_id"))
        shard = value(row.get("shard"), row.get("db_index"))
        local = valid_id(row.get("local_id"))
        if native:
            identity = "server:" + native
            source = "wechat-server"
        else:
            identity = f"shard:{shard}:{local}" if shard and local else ""
            external = valid_id(row.get("message_id"), row.get("id"))
            if not identity and external:
                identity = "id:" + external
    else:
        actor_id = value(row.get("author_id"), mapping(row.get("author")).get("uid"), row.get("author"))
        actor = value(row.get("author_name"), mapping(row.get("author")).get("name"), actor_id, "未知作者")
        scope = actor_id or "name:" + actor
        title = actor
        media = items(row.get("resources"))
        if body.strip():
            kind = "text"
        elif row.get("url"):
            kind = "link"
        elif any(mapping(resource).get("kind") == "video" for resource in media):
            kind = "video"
        elif media or row.get("media_status"):
            kind = "image"
        else:
            kind = "unknown"
        native = valid_id(row.get("moment_id"), row.get("id"))
        identity = "post:" + native if native else ""
        if identity and source == "moect":
            source = "wechat-post"
    if not identity:
        seed = encode([scope, actor_id or actor, seconds, kind, body])
        occurrences[seed] += 1
        identity = f"fingerprint:{hashlib.sha256(seed.encode()).hexdigest()}:{occurrences[seed]}"
    return Record(account, scope, title, actor, actor_id, seconds, kind, body, source, identity, details)
