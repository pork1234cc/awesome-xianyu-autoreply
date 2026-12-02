"""自动回复调度：在主进程轮询中决定回复来源并入队；AI 在线程池执行，不阻塞主循环。"""

from __future__ import annotations

import logging
import time

from goofish_bridge.ai_client import AiError, generate_reply
from goofish_bridge.messages import CARD_SUMMARIES
from goofish_bridge.reply_rules import match_keyword, pick_default, render
from goofish_bridge.store import HUMAN_WAIT_SECONDS

REPLYABLE_TYPES = frozenset({"text", "text_or_summary"})
NON_TEXT = CARD_SUMMARIES | {"[图片]"}
MAX_INFLIGHT = 5
# AI 上下文只取最近 30 分钟，避免翻出很早以前已处理过的旧问题。
CONTEXT_WINDOW = 1800

log = logging.getLogger("goofish_bridge")


def item_context(note):
    """商品资料库条目转为 AI 提示词中的商品信息；没有资料时 AI 按“确认后回复”处理。
    闲鱼描述是同步商品时读到的发布描述，补充资料是本人手写的内容。"""
    if not note:
        return ""
    description = note.get("description") or ""
    notes = note["notes"]
    lines = [f"标题：{note['title']}" if note["title"] else "",
             f"价格：¥{note['price']}" if note["price"] else "",
             f"闲鱼描述：{description}" if description else "",
             f"补充资料：{notes}" if notes and description else notes]
    return "\n".join(line for line in lines if line)


class AutoReplier:
    """商品信息只取本地商品资料库（手填，或“同步商品”经比特窗口页面读取标题、价格与闲鱼描述）；
    2026-11-20 程序直连商品详情接口曾触发风控，已移除。"""

    def __init__(self, store, settings, executor, ttl=600, quiet_seconds=5, max_age=300,
                 human_wait=HUMAN_WAIT_SECONDS, reloader=None, knowledge=None):
        self.store, self.settings, self.executor = store, settings, executor
        self.ttl, self.quiet_seconds, self.max_age = ttl, quiet_seconds, max_age
        self.human_wait = human_wait
        # 界面在服务运行中改了 AI 设置时，每轮调度前取最新值；已发出的 AI 请求仍用旧设置完成。
        self.reloader = reloader
        # 店铺知识库（knowledge.KnowledgeLoader）；每次调用 AI 前取最新内容，为空时不带知识库。
        self.knowledge = knowledge
        self.inflight = {}

    def tick(self, now=None):
        now = time.time() if now is None else now
        if self.reloader:
            self.settings = self.reloader.current()
        self._collect(now)
        for inbox in self.store.pending_auto_replies(now, self.quiet_seconds, self.max_age, self.human_wait):
            if inbox["id"] in self.inflight:
                continue
            if len(self.inflight) >= MAX_INFLIGHT:
                break
            self._decide(inbox, now)

    def _collect(self, now):
        for inbox_id, (future, inbox) in list(self.inflight.items()):
            if not future.done():
                continue
            del self.inflight[inbox_id]
            if not self.store.auto_reply_enabled(inbox["account_key"]):
                # 生成期间账号被界面关闭，丢弃结果，不回退默认回复。
                self.store.skip_auto_reply(inbox_id, "AUTO_REPLY_OFF", now)
                continue
            try:
                reply = future.result()
            except AiError as exc:
                self._fallback(inbox, now, f"AI_{exc.code}")
                continue
            except Exception as exc:
                # 线程内任意异常都落为可见的回退原因，避免消息停留在未决策状态。
                self._fallback(inbox, now, f"AI_ERROR:{type(exc).__name__}")
                continue
            if reply.knowledge_read:
                log.info("AI 查阅知识库：%s", "、".join(reply.knowledge_read))
            self._enqueue(inbox, [reply.text], reply.source if reply.source == "bargain_limit" else "ai",
                          now, detail=reply.intent, bargain_round=reply.bargain_round if reply.intent == "price" else 0)

    def _decide(self, inbox, now):
        key, uid, cid, text = inbox["account_key"], inbox["account_uid"], inbox["cid"], inbox["text"]
        if not self.store.auto_reply_enabled(key):
            # 关闭期间的消息直接记为未回复，之后开启也不补回这些消息。
            self.store.skip_auto_reply(inbox["id"], "AUTO_REPLY_OFF", now)
            return
        if inbox["message_type"] not in REPLYABLE_TYPES or text in NON_TEXT or not text.strip():
            self.store.skip_auto_reply(inbox["id"], "UNSUPPORTED_TYPE", now)
            return
        if self.store.chat_paused(key, uid, cid, now):
            self.store.skip_auto_reply(inbox["id"], "PAUSED", now)
            return
        item_id = inbox.get("item_id") or self.store.chat_item(key, uid, cid)
        match = match_keyword(self.store.keyword_rules(), text, key, item_id)
        if match:
            self._enqueue(inbox, self._render(inbox, match.reply), "keyword", now, rule_id=match.rule_id)
            return
        if not self.settings.enabled:
            self._fallback(inbox, now, "AI_DISABLED")
            return
        context = self.store.chat_context(key, uid, cid, self.settings.context_messages + 1,
                                          since=now - CONTEXT_WINDOW)
        if context and context[-1] == {"role": "buyer", "text": text}:
            context = context[:-1]
        note = self.store.item_note(item_id) if item_id else None
        self.inflight[inbox["id"]] = (self.executor.submit(
            generate_reply, self.settings, text, item_summary=item_context(note),
            context=context, bargain_count=self.store.bargain_count(key, uid, cid),
            knowledge=self.knowledge.current() if self.knowledge else None), inbox)

    def _render(self, inbox, reply):
        return render(reply, inbox["customer_name"], self.store.account(inbox["account_key"])["name"])

    def _fallback(self, inbox, now, reason):
        key, uid, cid = inbox["account_key"], inbox["account_uid"], inbox["cid"]
        item_id = inbox.get("item_id") or self.store.chat_item(key, uid, cid)
        default = pick_default(self.store.default_replies(), key, item_id)
        if not default or (default["once_per_chat"] and self.store.default_reply_used(key, uid, cid)):
            self.store.skip_auto_reply(inbox["id"], f"NO_REPLY:{reason}", now)
            log.info("自动回复跳过：%s", reason)
            return
        self._enqueue(inbox, self._render(inbox, default["reply"]), "default", now, detail=reason)

    def _enqueue(self, inbox, segments, decision, now, detail="", rule_id="", bargain_round=0):
        tasks = self.store.enqueue_auto_reply(inbox["id"], segments, decision, detail=detail, rule_id=rule_id,
                                              bargain_round=bargain_round, ttl=self.ttl, now=now)
        log.info("自动回复决策：%s %s，入队 %d 条", decision, detail, len(tasks))
