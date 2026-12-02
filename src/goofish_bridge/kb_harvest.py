"""知识库待补充的“整理”：把没答上的买家问题和本人亲手回答的问答交给 AI 去重、去个人信息、改写成通用问答，
并判断归属（全店知识库或某个商品资料）。只生成建议，由本人在知识库页采纳后才写入。"""

from __future__ import annotations

import dataclasses
import json

import requests

from goofish_bridge.ai_client import CONTACT_PATTERN, AiError, AiSettings, complete

MAX_QUESTION_CHARS = 200
MAX_ANSWER_CHARS = 500
MAX_SUGGESTIONS = 50
# 一次整理的输入较多，放宽超时与输出上限；低温度让整理结果稳定。
ORGANIZE_TIMEOUT = 120
ORGANIZE_MAX_TOKENS = 8192
# 每次调用交给模型的材料条数；2026-11-26 实测 77 条一次整理时输出超过 8192 被截断。
BATCH_SIZE = 30
# 截断时对半拆分，拆到不超过这么多条仍截断就报错。
MIN_SPLIT = 4

PROMPT = """你在帮闲鱼卖家整理客服知识库。下面是最近买家问过的问题：“未答上”是自动回复没能回答的问题，“人工回答”是卖家亲手回复的内容。
请整理成可以长期复用的问答建议，只输出 JSON：{"suggestions": [{"target": "knowledge" 或 "item", "item_id": "商品 ID，target 为 knowledge 时为空", "question": "通用问法", "answer": "通用回答，未答上的问题留空", "asked": 被问次数, "conflict": "与现有知识库或商品信息矛盾时说明矛盾之处，否则为空"}]}

规则：
1. 意思相同的问题合并为一条，asked 为合并的条数。
2. question、answer 去掉买家昵称、订单号、地址、手机号等个人信息，改写成对所有买家都适用的说法；answer 不超过 100 字。
3. 不要收录：打招呼、闲聊、催发货或问某个订单进度、只适用于一次的情况（如“今天快递停了”）、对个别买家的让价或优惠承诺、站外联系方式。
4. 问题只和某个商品有关（规格、成色、功能、配件等）时 target 为 item，item_id 用该条材料的商品 ID；适用于全店的（发货、快递、售后、交易方式等）target 为 knowledge。材料没有商品 ID 时只能是 knowledge。
5. 现有知识库或该商品信息已经回答了的问题不要收录；卖家的回答与它们矛盾时仍收录，并在 conflict 里说明。
6. “已有待审或已忽略的问题”里意思相同的不要再提出。
7. 没有值得收录的内容时输出 {"suggestions": []}。

现有知识库：
{knowledge}

相关商品信息：
{items}

已有待审或已忽略的问题：
{known}"""


def build_messages(candidates: list[dict], knowledge_text: str, items: dict[str, str], known: list[str]) -> list[dict]:
    item_text = "\n\n".join(f"商品 ID {item_id}：\n{summary}" for item_id, summary in items.items() if summary)
    system = (PROMPT.replace("{knowledge}", knowledge_text or "（空）").replace("{items}", item_text or "（无）")
              .replace("{known}", "\n".join(f"- {q}" for q in known) or "（无）"))
    lines = []
    for index, c in enumerate(candidates, 1):
        kind = "人工回答" if c["kind"] == "answered" else "未答上"
        line = f"[{index}] {kind} | 商品 ID：{c['item_id'] or '无'} | 问：{c['question'][:MAX_QUESTION_CHARS]}"
        if c["answer"]:
            line += f" | 答：{c['answer'][:MAX_ANSWER_CHARS]}"
        lines.append(line)
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n".join(lines)}]


def parse_suggestions(content, item_ids: set[str]) -> list[dict]:
    """校验 AI 输出：归属、商品 ID 必须来自材料，问题不能为空；含站外联系方式的答案清空，由本人重填。"""
    try:
        raw = json.loads(content).get("suggestions")
    except (TypeError, ValueError, AttributeError) as exc:
        raise AiError("BAD_RESPONSE", "整理结果格式无法解析") from exc
    if not isinstance(raw, list):
        raise AiError("BAD_RESPONSE", "整理结果格式无法解析")
    result = []
    for entry in raw[:MAX_SUGGESTIONS]:
        if not isinstance(entry, dict):
            continue
        target, item_id = entry.get("target"), str(entry.get("item_id") or "").strip()
        question = " ".join(str(entry.get("question") or "").split())[:MAX_QUESTION_CHARS]
        answer = str(entry.get("answer") or "").strip()[:MAX_ANSWER_CHARS]
        if target == "item" and item_id not in item_ids:
            target, item_id = "knowledge", ""
        if target not in {"knowledge", "item"} or not question:
            continue
        if target == "knowledge":
            item_id = ""
        if CONTACT_PATTERN.search(answer):
            answer = ""
        try:
            asked = max(1, int(entry.get("asked") or 1))
        except (TypeError, ValueError):
            asked = 1
        result.append({"target": target, "item_id": item_id, "question": question, "answer": answer,
                       "asked": asked, "conflict": str(entry.get("conflict") or "").strip()[:200]})
    return result


def organize(settings: AiSettings, candidates: list[dict], knowledge_text: str, items: dict[str, str],
             known: list[str], session: requests.Session | None = None) -> list[dict]:
    """分批调用模型整理（每批 BATCH_SIZE 条）；前面批次整理出的问题告诉后面的批次，避免重复。
    失败抛 AiError（消息可直接给使用者看）。"""
    if not settings.enabled:
        raise AiError("DISABLED", "AI 未设置，请先到“系统设置 → AI 模型”填写")
    settings = dataclasses.replace(settings, timeout=ORGANIZE_TIMEOUT, max_tokens=ORGANIZE_MAX_TOKENS)
    http = session or requests.Session()
    # 与自动回复一样直连模型接口，不继承系统代理。
    http.trust_env = False
    known, result = list(known), []
    try:
        for start in range(0, len(candidates), BATCH_SIZE):
            batch = _organize_batch(http, settings, candidates[start:start + BATCH_SIZE], knowledge_text, items, known)
            result += batch
            known += [s["question"] for s in batch]
    finally:
        if session is None:
            http.close()
    return result


def _organize_batch(http, settings, candidates, knowledge_text, items, known) -> list[dict]:
    """推理模型的思考过程也计入输出上限：一批仍被截断时对半拆开再整理，拆到很少仍截断才报错。"""
    batch_items = {i: items[i] for i in {c["item_id"] for c in candidates} if i in items}
    payload = {"model": settings.model, "temperature": 0.2, "stream": False, "max_tokens": settings.max_tokens,
               "response_format": {"type": "json_object"},
               "messages": build_messages(candidates, knowledge_text, batch_items, known)}
    try:
        message = complete(http, settings, payload)
    except AiError as exc:
        if exc.code != "TRUNCATED":
            raise
        if len(candidates) <= MIN_SPLIT:
            raise AiError("TRUNCATED", "整理结果过长被截断，请稍后重试") from exc
        half = len(candidates) // 2
        first = _organize_batch(http, settings, candidates[:half], knowledge_text, items, known)
        return first + _organize_batch(http, settings, candidates[half:], knowledge_text, items,
                                       known + [s["question"] for s in first])
    return parse_suggestions(message.get("content"), {c["item_id"] for c in candidates if c["item_id"]})
