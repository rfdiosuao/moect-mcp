"""Evidence-backed notes for one-to-one chats. No outbound messages."""
from datetime import datetime
import json
import re

from mcp.server.fastmcp.exceptions import ToolError

from analysis import iso
from wx4 import WECHAT_TIME_ZONE

# These are candidate signals, never asserted transactions. Incoming customer
# evidence and the operator's own commitments are intentionally kept apart.
BUDGET = re.compile(r"(?:预算|最多能出|最多出|承受范围|控制在|最高能给|能接受(?:的价格)?(?:是|在)?)[^\n，。？?！!]{0,12}?"
                    r"(?:[￥¥$]?\s*\d[\d,]*(?:\.\d+)?\s*(?:[万千百wWkK元块美刀人民币]|美元|欧元)*"
                    r"|[一二两三四五六七八九十几半]+[百千万](?:元|块|美金)?)"
                    r"(?:\s*[-~～到至]\s*\d+(?:\.\d+)?\s*[万千wWkK元块]*)?(?:左右|上下|以内|以下|起)?")
NEED = re.compile(r"(?:我(?:们)?(?:这边)?(?:想要?|需要|准备|计划|打算|希望|要做)|需求(?:是|为|有)|想(?:找|买|做|定制|订|了解|咨询)|"
                  r"需(?:要|求)|能(?:否|不能|做|帮)|可以(?:帮|做|定制)|帮我(?:做|找|设计)|求购|采购|想问下)")
PRICE = re.compile(r"询价|问价|报价|什么价|多少[钱米]|多少一|怎么(?:收|卖|算)|费用|价格|单价|价位|有优惠|能便宜|预算|成本")
DELIVERY = re.compile(r"交付|交期|工期|发货|出货|好了吗|做到哪|到哪了|什么时候(?:好|能|可以|到)|多久(?:能|可以|完成|做好|发|到)|进度|上线时间|加急")
BUY = re.compile(r"怎么(?:付|拍|下单)|付(?:款|定金)方式|发(?:个|一下)?(?:收款码|合同|链接)|签(?:约|合同)|"
                 r"准备买|就(?:定|订|要)这个|可以下单|打算下单|确认下单|给我(?:下单|开单|留一)")
PAID = re.compile(r"(?:已经?|刚刚?|我)(?:付款|付好|转账|打款|付了|转了)|付过了|钱转了|款已到|付完了")
NO = re.compile(r"别再(?:发|联系)|不要(?:再)?联系|不用(?:再)?联系|不感兴趣|不(?:想|用|要|需要)(?:了|啦|谢谢)|不(?:做|买|考虑)了|不再考虑|取消(?:订单|合作)")
WAIT = re.compile(r"先不(?:做|要|考虑|买)|暂时不|再考虑|再看看|晚点再说|下次再|先放一放|先等等|以后再说|过段时间")
PROMISE = re.compile(r"(?:我(?:们)?|稍后|待会|等会|一会|明天|今天|今晚|下午|上午|下周).{0,14}(?:给你|发你|回复|报价|联系你|给您|发您|回你|跟进)")
QUESTION = re.compile(r"[?？]|吗[。！! ]*$|请问|怎么|如何|能否|可不可以|能不能|什么时候|有没有")
DOCUMENTED = {"auto", "new", "negotiating", "won", "paused", "lost"}
CLOSED = {"won", "paused", "lost"}
LABELS = {"order":"下单或付款咨询", "delivery":"交付或进度", "price":"询价",
          "need":"需求沟通", "paid":"对方提到已付款，待核实", "declined":"对方表示不再需要",
          "waiting":"对方想再考虑", "question":"待核对的问题", "promise":"我方承诺跟进"}


def _evidence(row, body, source, start=0):
    lo = max(0, start - 55)
    return dict(time=iso(row["ts"]), message_id=row["message_id"], direction=row["direction"],
                source=source, excerpt=body[lo:lo+180], ts=row["ts"])


def _state(body):
    for label, pattern in (("declined", NO), ("waiting", WAIT), ("paid", PAID), ("order", BUY),
                           ("delivery", DELIVERY), ("price", PRICE), ("need", NEED),
                           ("question", QUESTION)):
        hit = pattern.search(body)
        if hit:
            return label, hit.start()
    return None, 0


ACK = re.compile(r"^(?:嗯|哦|好的?|行|可以了|明白了?|收到(?:了)?|知道了|没问题|ok|谢谢(?:你|您)?|多谢|辛苦了|感谢|[，。！!~～、,\s])+$", re.I)


def summarize(rows):
    evidence = {}
    stage = "unknown"
    n_in = n_out = unconfirmed = 0
    last = first = signal = promise = None
    replied = False
    for row in rows:
        if row["kind"] == "system":
            continue
        direction = row["direction"]
        body = (row["extra"] if row["kind"] in ("image", "voice") else row["body"]).strip()
        source = {"image":"ocr", "voice":"asr"}.get(row["kind"], "message")
        shown = body or row["body"]
        last = _evidence(row, shown, source if body else "placeholder")
        first = first or last
        if direction not in ("incoming", "outgoing"):
            unconfirmed += 1
            continue
        if direction == "outgoing":
            n_out += 1
            replied = True
            promise = None
            if row["kind"] == "text" and PROMISE.search(body[:300]):
                promise = last
                evidence["promise"] = last
            continue
        n_in += 1
        if not ACK.fullmatch(body):
            replied = False
        # Only original direct text is used to infer a stage. Quoted messages,
        # shared cards and OCR can contain somebody else's words.
        if row["kind"] != "text" or not body:
            if row["extra"]:
                evidence["media"] = last
            continue
        match = BUDGET.search(body)
        if match and not QUESTION.search(body[max(0,match.start()-6):match.end()+3]):
            evidence["budget"] = dict(_evidence(row, body, source, match.start()), value=match.group())
        if need := NEED.search(body):
            evidence["need"] = _evidence(row, body, source, need.start())
        label, start = _state(body)
        if label:
            item = _evidence(row, body, source, start)
            evidence[label] = item
            if label != "question" or stage == "unknown":
                stage = label
                signal = item
    return dict(suggested_stage=stage, signal=signal, evidence=evidence, last=last,
                first_contact=first and first["time"], incoming=n_in, outgoing=n_out,
                unknown_direction=unconfirmed,
                possible_unanswered=bool(last and last["direction"] == "incoming" and not replied),
                open_promise=bool(promise and last == promise))


def refresh_profiles(db, dirty):
    for sid in dirty:
        if not db.execute("SELECT 1 FROM sessions WHERE session_id=? AND category='friend'", (sid,)).fetchone():
            db.execute("DELETE FROM profiles WHERE session_id=?", (sid,))
            continue
        rows = db.execute("""SELECT ts,direction,body,extra,kind,message_id FROM messages WHERE session_id=?
                          ORDER BY ts,shard,local_id""", (sid,))
        data = json.dumps(summarize(rows), ensure_ascii=False, separators=(",", ":"))
        db.execute("INSERT OR REPLACE INTO profiles VALUES(?,?)", (sid,data))


def details(row):
    info = json.loads(row["data"])
    return dict(session_id=row["session_id"], name=row["name"], **info,
                manual_stage=row["stage"] or "auto", note=row["note"] or "",
                follow_at=iso(row["follow_at"]), updated=iso(row["updated"]))


BASE = """SELECT s.name,s.session_id,p.data,u.stage,u.note,u.follow_at,u.updated
          FROM profiles p JOIN sessions s USING(session_id)
          LEFT JOIN preferences u USING(session_id)"""


def profile(db, session_id):
    row = db.execute(BASE + " WHERE p.session_id=?", (session_id,)).fetchone()
    if not row:
        raise ToolError("请使用当前账号的单聊会话 ID。")
    return details(row)


def remember(db, sid, stage, note, follow_at, now):
    original = profile(db, sid)
    if stage is not None and stage not in DOCUMENTED:
        raise ToolError("未知客户阶段。")
    db.execute("INSERT OR REPLACE INTO preferences VALUES(?,?,?,?,?)",
               (sid,stage or original["manual_stage"],original["note"] if note is None else note,
                follow_at,now))
    return profile(db, sid)


def followups(db, now, days=30, limit=20, include_questions=False):
    candidates = []
    examined = muted = snoozed = 0
    today = datetime.fromtimestamp(now,WECHAT_TIME_ZONE).date()
    for row in db.execute(BASE):
        examined += 1
        info = details(row)
        manual = info["manual_stage"]
        stage = info["suggested_stage"]
        last = info["last"]
        due = row["follow_at"]
        if manual in CLOSED or (manual == "auto" and stage == "declined"):
            muted += 1
            continue
        if due and due > now:
            snoozed += 1
            continue
        if due:
            priority, reason, proof = 100, "已到约定跟进时间", last
        elif not last or last["ts"] < now - days * 86400 or last["ts"] > now:
            continue
        elif info["open_promise"]:
            priority, reason, proof = 88, "我方有跟进承诺，核对是否完成", last
        elif info["possible_unanswered"] and stage not in ("waiting", "declined", "unknown"):
            if stage == "question" and not include_questions:
                continue
            proof = info["signal"]
            if not proof or proof["ts"] < now-days*86400:
                continue
            priority = {"order":95, "delivery":90, "price":84, "need":78, "paid":85, "question":60}[stage]
            reason = LABELS[stage] + "，最近一条来自对方"
        elif (manual == "negotiating" or stage in ("order","price","need")) and (
                last["direction"]=="outgoing" and last["ts"] <= now - 2*86400
                and info["signal"] and info["signal"]["ts"] >= now - days*86400):
            priority, reason, proof = 45, "我方回复后超过两天无新消息，可核对进展", info["signal"]
        else:
            continue
        candidates.append((priority, -(due or 0), last["ts"] if last else 0, row["session_id"],
                           dict(session_id=row["session_id"],name=row["name"],priority=priority,
                                reason=reason, manual_stage=manual, suggested_stage=stage,
                                follow_at=info["follow_at"],note=info["note"][:200],evidence=proof,
                                latest=last if last != proof else None)))
    return dict(date=str(today), evaluated_at=iso(now), reviewed=examined, muted=muted,
                deferred=snoozed, total=len(candidates),
                items=[item[-1] for item in sorted(candidates, reverse=True)[:limit]])
