"""自动回复规则：关键词与默认回复的校验、匹配、变量替换和分段；纯函数，不访问网络或数据库。"""

from __future__ import annotations

import re
from dataclasses import dataclass

SCOPE_RANK = {"item": 0, "account": 1, "global": 2}
MATCH_MODES = {"contains", "exact"}
SEGMENT_SEPARATOR = "######"
MAX_KEYWORDS = 20
MAX_KEYWORD_LENGTH = 50
MAX_REPLY_LENGTH = 2000
VARIABLES = {"{买家昵称}": "customer_name", "{账号名称}": "account_name"}
_KEYWORD_SPLIT = re.compile(r"[\n,，、|]")
# 精确匹配时忽略首尾空白和常见标点，避免“在吗？”与“在吗”判为不同。
_EDGE_PUNCTUATION = " \t\r\n？?！!。.，,~～…、；;：:"


@dataclass(frozen=True)
class Match:
    kind: str
    rule_id: str
    scope: str
    keyword: str
    reply: str


def normalize_keywords(raw) -> list[str]:
    """接受换行、逗号、顿号或竖线分隔的字符串，也接受列表；忽略大小写去重，保留首次写法。"""
    items = _KEYWORD_SPLIT.split(raw) if isinstance(raw, str) else list(raw or [])
    keywords, seen = [], set()
    for item in items:
        keyword = str(item).strip()
        if not keyword:
            continue
        if len(keyword) > MAX_KEYWORD_LENGTH:
            raise ValueError(f"关键词不能超过 {MAX_KEYWORD_LENGTH} 个字符")
        folded = keyword.casefold()
        if folded not in seen:
            seen.add(folded)
            keywords.append(keyword)
    if not keywords:
        raise ValueError("至少需要一个关键词")
    if len(keywords) > MAX_KEYWORDS:
        raise ValueError(f"每条规则最多 {MAX_KEYWORDS} 个关键词")
    return keywords


def normalize_scope(scope, account_key="", item_id="") -> tuple[str, str, str]:
    """全局规则不绑定账号和商品；账号规则必须指定账号；商品规则必须指定商品，账号可选。"""
    account_key, item_id = (account_key or "").strip(), (item_id or "").strip()
    if scope == "global":
        if account_key or item_id:
            raise ValueError("全局规则不能指定账号或商品")
    elif scope == "account":
        if not account_key or item_id:
            raise ValueError("账号规则必须且只能指定账号")
    elif scope == "item":
        if not item_id:
            raise ValueError("商品规则必须指定商品 ID")
    else:
        raise ValueError("规则范围只能是 global、account 或 item")
    return scope, account_key, item_id


def normalize_reply(reply, allow_empty=True) -> str:
    text = (reply or "").strip()
    if not text and not allow_empty:
        raise ValueError("回复内容不能为空")
    if len(text) > MAX_REPLY_LENGTH:
        raise ValueError(f"回复内容不能超过 {MAX_REPLY_LENGTH} 个字符")
    return text


def applies(rule, account_key, item_id="") -> bool:
    """判断规则是否作用于当前账号与商品；未知商品时商品规则不生效。"""
    if rule["scope"] == "global":
        return True
    if rule["scope"] == "account":
        return rule["account_key"] == account_key
    return bool(item_id) and rule["item_id"] == item_id and rule["account_key"] in ("", account_key)


def _fold_exact(text) -> str:
    return text.strip(_EDGE_PUNCTUATION).casefold()


def match_keyword(rules, text, account_key, item_id="") -> Match | None:
    """商品规则优先于账号规则，账号规则优先于全局规则；同范围内命中关键词越长越优先，再按创建先后。"""
    folded, exact = text.casefold(), _fold_exact(text)
    best = None
    for rule in rules:
        if not rule["enabled"] or not applies(rule, account_key, item_id):
            continue
        if rule["match_mode"] == "exact":
            hits = [k for k in rule["keywords"] if _fold_exact(k) == exact]
        else:
            hits = [k for k in rule["keywords"] if k.casefold() in folded]
        if not hits:
            continue
        keyword = max(hits, key=len)
        rank = (SCOPE_RANK[rule["scope"]], -len(keyword), rule["created_at"], rule["rule_id"])
        if best is None or rank < best[0]:
            best = (rank, Match("keyword", rule["rule_id"], rule["scope"], keyword, rule["reply"]))
    return best[1] if best else None


def pick_default(defaults, account_key, item_id="") -> dict | None:
    """默认回复按商品、账号、全局顺序取第一条启用项。"""
    candidates = [d for d in defaults if d["enabled"] and applies(d, account_key, item_id)]
    return min(candidates, key=lambda d: SCOPE_RANK[d["scope"]]) if candidates else None


def render(reply, customer_name="", account_name="") -> list[str]:
    """替换变量并按 ###### 拆成多条；返回空列表表示命中但不回复。"""
    values = {"customer_name": customer_name or "", "account_name": account_name or ""}
    for placeholder, field in VARIABLES.items():
        reply = reply.replace(placeholder, values[field])
    return [part.strip() for part in reply.split(SEGMENT_SEPARATOR) if part.strip()]


# 常见咨询的初始规则，仅在规则库为空时写入；话术不承诺具体时效、价格或售后条款，用户可在界面修改。
COMMON_KEYWORD_RULES = [
    {"keywords": ["在吗", "在不在", "在嘛", "有人吗", "你好", "您好", "hello", "hi"], "match_mode": "exact",
     "reply": "在的～有什么可以帮您？直接说需求就好，看到马上回复。"},
    {"keywords": ["还在吗", "还有吗", "有货吗", "还卖吗", "卖了吗", "出了吗"], "match_mode": "contains",
     "reply": "宝贝还在的，页面能拍就是有货，喜欢可以直接拍下哦～"},
    {"keywords": ["怎么买", "怎么拍", "直接拍", "能拍吗", "可以拍吗"], "match_mode": "contains",
     "reply": "可以直接拍下的，拍下后我这边尽快处理～"},
    {"keywords": ["什么时候发货", "多久发货", "几天发", "发货快吗", "今天能发", "什么时候发"], "match_mode": "contains",
     "reply": "付款后会尽快安排发货，发出后订单里能看到物流信息～"},
    {"keywords": ["包邮", "邮费", "运费"], "match_mode": "contains",
     "reply": "运费以商品页面显示为准，偏远地区可能需要补差价，拍之前可以先问我确认哦。"},
    {"keywords": ["什么快递", "哪家快递", "发顺丰", "能发顺丰"], "match_mode": "contains",
     "reply": "一般发常规快递，有指定快递需求可以拍前跟我说～"},
    {"keywords": ["面交", "自提", "同城"], "match_mode": "contains",
     "reply": "目前以快递发货为主，面交或自提需要先跟我确认时间地点哦～"},
    {"keywords": ["实拍", "细节图", "实物图", "多拍几张", "再拍"], "match_mode": "contains",
     "reply": "需要看哪个部位的细节告诉我，我稍后补拍给您～"},
    {"keywords": ["退货", "退款", "售后", "质量问题", "坏了"], "match_mode": "contains",
     "reply": "收到后有任何问题随时联系我，我会第一时间帮您处理，放心～"},
]
COMMON_DEFAULT_REPLY = {"reply": "您好，消息已收到，我稍后回复您～", "once_per_chat": True}
