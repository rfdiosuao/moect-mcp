"""Local MCP tools that consume one verified revision."""
from __future__ import annotations

from base64 import urlsafe_b64encode, urlsafe_b64decode
from contextlib import closing
import hashlib
import json
import time
from typing import Annotated, Any, Literal

from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

import attachments
from catalog import indexed, location, meta, open_db, set_meta
import customers
import queries
from refresh import public_info, snapshot, refresh
import vectors

Category = Literal["all","friend","group","official","other"]
Direction = Literal["all","incoming","outgoing","unknown","system"]
Date = Annotated[str, Field(max_length=40)]
Limit = Annotated[int, Field(ge=1, le=50)]
Session = Annotated[str, Field(min_length=1,max_length=256)]
IDs = Annotated[list[Session], Field(min_length=1,max_length=1000)]
Result = dict[str,Any]


def choose(config, refresh_first, revision, timeout=45):
    if refresh_first and revision:
        raise ToolError("锁定版本时请关闭刷新。")
    if refresh_first or (refresh_first is None and not revision):
        return refresh(config,timeout)["revision"]
    return revision


def bounds(parse, start, end):
    first, last = parse(start), parse(end, end=True)
    if first is not None and last is not None and first > last:
        raise ToolError("开始时间不能晚于结束时间。")
    return first,last


def _state(db):
    import embedding
    stats = json.loads(meta(db,"stats") or "{}")
    total, latest = db.execute("SELECT count(*),max(ts) FROM messages").fetchone()
    return dict(messages=total, latest_message=customers.iso(latest),
                sessions=db.execute("SELECT count(*) FROM sessions").fetchone()[0],
                profiles=db.execute("SELECT count(*) FROM profiles").fetchone()[0],
                media=attachments.summary(db),semantic=vectors.coverage(db,embedding.MODEL_ID),
                last_change=stats)


def _cursor(cursor, scope):
    try:
        saved, key = json.loads(urlsafe_b64decode(cursor))
        if saved != scope or len(key)!=2 or any(type(v) is not int or not -2**63<=v<2**63 for v in key):
            raise ValueError()
        return key
    except (ValueError, TypeError) as error:
        raise ToolError("分页游标与快照、识别结果或筛选条件不匹配。") from error


def register(server, config, parse, read_only):
    @server.tool(annotations=read_only)
    def index_status() -> Result:
        """查看本机模型、索引覆盖率和本账号的媒体导入目录。不会刷新或建立索引。"""
        import media, embedding
        answer = dict(semantic_model=embedding.readiness(),media_models=media.readiness())
        try:
            lib = snapshot(config)
        except ToolError:
            return dict(**answer, status="no_snapshot")
        path = location(config,lib)
        answer.update(**public_info(lib),media_import_dir=str(path.with_suffix(".media")))
        if not path.is_file():
            return dict(**answer,status="not_built")
        with closing(open_db(path)) as db:
            db.execute("BEGIN")
            state = _state(db)
            current = meta(db,"revision") == lib["revision"]
        return dict(**answer,status="current" if current else "stale",**state)

    @server.tool()
    def sync_index(refresh_first:bool|None=None, revision:str|None=None,
                   media_seconds:Annotated[int,Field(ge=0,le=600)]=8,
                   vector_seconds:Annotated[int,Field(ge=0,le=600)]=10,
                   recheck:bool=False,timeout:Annotated[int,Field(ge=5,le=180)]=45) -> Result:
        """先刷新后增量更新全文和单聊记忆，再限时补充媒体与语义向量。设置秒数为 0 跳过该项。
        同批次传 revision 接续，离线指定 refresh_first=false。recheck 强制逐行复核源记录。
        返回覆盖情况和今日跟进数量。媒体与向量分批提交，时间预算不含基础索引和刷新。"""
        target = choose(config,refresh_first,revision,timeout)
        with indexed(config,target,rebuild=recheck) as ix:
            media = attachments.ingest(ix,None,"all",None,None,10000,media_seconds) if media_seconds else None
            vector = None
            if vector_seconds:
                import embedding
                vector = vectors.fill(ix,vector_seconds) if embedding.readiness()["ready"] else dict(error="模型未就绪")
            daily = customers.followups(ix.db,int(time.time()),limit=0)
            return dict(**public_info(ix.lib),index=ix.stats,**_state(ix.db),
                        media_batch=media,vector_batch=vector,daily_followups=daily["total"])

    @server.tool()
    def search_history(query:Annotated[str,Field(min_length=1,max_length=200)],
                       mode:Literal["exact","semantic"]="exact", session_ids:IDs|None=None,
                       category:Category="all",direction:Direction="all",start:Date|None=None,
                       end:Date|None=None,limit:Limit=20, cursor:Annotated[str,Field(max_length=256)]|None=None,
                       refresh_first:bool|None=None, revision:str|None=None,
                       vector_seconds:Annotated[int,Field(ge=0,le=120)]=15) -> Result:
        """跨会话查原文、OCR 或语音文本。默认先刷新。exact 为连续子串，可用游标翻页。
        semantic 为本地向量相似度，同会话相同文本仅展示最近一条。相似度不是概率。
        coverage.remaining>0 时只查了部分内容，用同一 revision 反复接续或运行 sync_index。"""
        query = query.strip()
        if not query:
            raise ToolError("请输入查询文字。")
        if cursor and (mode!="exact" or refresh_first):
            raise ToolError("只有精确检索可在同一快照上翻页。")
        first,last = bounds(parse,start,end)
        target = choose(config,False if cursor else refresh_first,revision)
        with indexed(config,target) as ix:
            next_cursor = None
            coverage = None
            if mode=="semantic":
                items,coverage = vectors.search(ix,query,session_ids,category,first,last,direction,limit,vector_seconds)
            else:
                fingerprint = [ix.lib["revision"],meta(ix.db,"content_id"),query,session_ids,category,first,last,direction]
                key = hashlib.sha256(json.dumps(fingerprint).encode()).hexdigest()[:24]
                before = _cursor(cursor,key) if cursor else None
                items,more = queries.exact_search(ix.db,query,session_ids,category,first,last,direction,limit,before)
                if more:
                    next_cursor = urlsafe_b64encode(json.dumps([key,more]).encode()).decode()
            return dict(**public_info(ix.lib), mode=mode, items=items, coverage=coverage,
                        next_cursor=next_cursor,index=ix.stats)

    @server.tool()
    def customer_profile(session_id:Session,revision:str|None=None) -> Result:
        """单聊的长期记录，含人工备注、需求、预算线索和消息出处。使用当前快照。
        suggested_stage 仅为规则提示，不等于成交或付款确认。未确认方向与引用不用于推断。"""
        with indexed(config,revision) as ix:
            return dict(**public_info(ix.lib),**customers.profile(ix.db,session_id))

    @server.tool()
    def update_customer(session_id:Session, revision:str,
                        stage:Literal["auto","new","negotiating","won","paused","lost"]|None=None,
                        note:Annotated[str,Field(max_length=2000)]|None=None,
                        follow_at:Date|None=None) -> Result:
        """按用户明确要求修改本地单聊备注、阶段或下次跟进日期。先从 customer_profile 取得 revision。
        未提供的字段保留，空字符串清除备注或日期。won、paused、lost 移出跟进队列。不发消息。"""
        if not revision or all(x is None for x in (stage,note,follow_at)):
            raise ToolError("请提供快照版本和要修改的项目。")
        with indexed(config,revision,write=True) as ix:
            if follow_at is None:
                when = parse(customers.profile(ix.db,session_id)["follow_at"])
            else:
                when = parse(follow_at) if follow_at else None
            info=customers.remember(ix.db,session_id,stage,note,when,int(time.time()))
            return dict(**public_info(ix.lib),**info)

    @server.tool()
    def follow_up_today(days:Annotated[int,Field(ge=1,le=3650)]=30,limit:Limit=20,
                        include_questions:bool=False, refresh_first:bool|None=None,
                        revision:str|None=None) -> Result:
        """按北京时间自动筛选到期、待回复和我方承诺。默认先刷新。
        只分析单聊，默认近 30 天，已到期的人工跟进不受天数限制。优先级非概率，不发送。"""
        target = choose(config,refresh_first,revision)
        with indexed(config,target) as ix:
            return dict(**public_info(ix.lib),**customers.followups(ix.db,int(time.time()),days,limit,include_questions))

    @server.tool()
    def analyze_media(kind:Literal["all","image","voice"]="all",session_ids:IDs|None=None,
                      category:Category="all",start:Date|None=None,end:Date|None=None,
                      limit:Annotated[int,Field(ge=1,le=10000)]=100,
                      seconds:Annotated[int,Field(ge=1,le=600)]=20,
                      retry:bool=False,revision:str|None=None) -> Result:
        """在当前快照本地识别图片文字和中文语音，结果加入全文索引。默认先查未处理项。
        新增附件后用 retry=true 重试失败或缺失项。coverage 按状态分别计数，已识别内容不重复处理。"""
        first,last=bounds(parse,start,end)
        with indexed(config,revision) as ix:
            report=attachments.ingest(ix,session_ids,kind,first,last,limit,seconds,retry,category)
            return dict(**public_info(ix.lib),**report)
