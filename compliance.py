"""Anti-exaggeration compliance checker and sanitizer for OPC market stalls.

Red-line guard: product descriptions must NOT exaggerate or use advertising-law
prohibited superlatives / unverified medical or absolute claims.
"""
from __future__ import annotations

import copy
import re
from typing import Any

# Ordered from more specific phrases to shorter tokens so longer matches win cleanly.
_EXACT_RULES: list[tuple[str, str, str]] = [
    ("纯天然无副作用", "选材自然温和", "禁止绝对化无副作用承诺"),
    ("无任何副作用", "使用前可现场了解材质与注意事项", "禁止绝对化无副作用承诺"),
    ("零添加无害", "配料表清晰透明", "禁止绝对化无害宣称"),
    ("零副作用", "温和日常使用", "禁止绝对化无副作用承诺"),
    ("全网最低价", "市集透明实价", "禁止全网最低价夸大"),
    ("全网最低", "市集透明实价", "禁止全网最低价夸大"),
    ("史上最低", "市集透明实价", "禁止绝对化低价夸大"),
    ("最低价", "透明实价", "禁止绝对化低价夸大"),
    ("永久不坏", "正常使用下较耐用", "禁止永久不坏夸大"),
    ("永不褪色", "日常养护下不易褪色", "禁止绝对化品质承诺"),
    ("终身不变形", "正常存放下不易变形", "禁止绝对化品质承诺"),
    ("零缺点", "细节已尽力打磨", "禁止绝对化完美承诺"),
    ("百分之百", "实料制作", "禁止100%绝对化表述"),
    ("100%", "实料制作", "禁止100%绝对化表述"),
    ("最正宗", "传统风味", "禁止最高级夸大用词"),
    ("国家级", "传统工艺", "禁止冒用国家级背书"),
    ("国家认证", "规范制作", "禁止未经核实权威背书"),
    ("独家秘方", "自家风味配方", "禁止独家秘方夸大"),
    ("绝对正宗", "用心还原风味", "禁止绝对化用词"),
    ("绝对安全", "注重日常安心选材", "禁止绝对化安全承诺"),
    ("绝对", "尽量", "禁止绝对化用词"),
    ("第一名", "人气款", "禁止第一名排他性夸大"),
    ("全网第一", "人气口碑款", "禁止排他性第一夸大"),
    ("销量第一", "摊位热卖款", "禁止排他性第一夸大"),
    ("第一", "招牌", "禁止排他性第一夸大"),
    ("顶级", "精选", "禁止顶级夸大用词"),
    ("顶配", "高配用料", "禁止夸大用词"),
    ("极品", "精选款", "禁止极品夸大用词"),
    ("天花板", "人气口碑款", "禁止夸大网络极限词"),
    ("无敌", "表现扎实", "禁止无敌极限词"),
    ("秒杀", "颇具特色", "禁止拉踩夸大用词"),
    ("吊打", "各有特色", "禁止拉踩夸大用词"),
    ("必买", "推荐尝鲜", "禁止诱导性必买用词"),
    ("闭眼冲", "欢迎现场试看", "禁止盲目诱导用词"),
    ("不买后悔", "欢迎按需选购", "禁止焦虑诱导用词"),
    ("神效", "舒缓体验", "禁止夸大功效宣称"),
    ("奇效", "温和体验", "禁止夸大功效宣称"),
    ("特效", "细致护理", "禁止医疗化功效宣称"),
    ("根治", "日常舒缓参考（非医疗用途）", "禁止医疗疗效宣称"),
    ("治愈", "舒心陪伴", "禁止医疗治愈宣称"),
    ("药效", "日常风味体验（非药用）", "禁止药效宣称"),
    ("疗效", "日常体验（非医疗用途）", "禁止医疗疗效宣称"),
    ("防癌", "日常饮食搭配", "禁止疾病预防宣称"),
    ("抗衰", "日常温和打理", "禁止医疗美容功效宣称"),
    ("唯一", "小众特色", "禁止唯一排他性用词"),
]

_SUPERLATIVE_RE = re.compile(
    r"最(好吃|好喝|好看|划算|便宜|佳|优|强|火爆|受欢迎|牛|赞|棒|香|甜|美|值)"
)
_SUPERLATIVE_MAP = {
    "好吃": "风味自然",
    "好喝": "口感清爽",
    "好看": "耐看雅致",
    "划算": "价格实在",
    "便宜": "定价亲民",
    "佳": "优选",
    "优": "细致",
    "强": "扎实",
    "火爆": "人气颇高",
    "受欢迎": "挺受欢迎",
    "牛": "用心",
    "赞": "不错",
    "棒": "很不错",
    "香": "香气柔和",
    "甜": "清甜适口",
    "美": "别致",
    "值": "实在",
}


def compliance_check_and_sanitize(text: str, field: str = "text") -> tuple[str, list[dict[str, str]]]:
    """Detect and rewrite exaggerated/prohibited advertising terms in text.

    Returns (sanitized_text, hits).
    """
    if not text:
        return "", []

    clean = str(text)
    hits: list[dict[str, str]] = []

    for term, replacement, reason in _EXACT_RULES:
        if term in clean:
            count = clean.count(term)
            clean = clean.replace(term, replacement)
            for _ in range(count):
                hits.append(
                    {
                        "field": field,
                        "original": term,
                        "replacement": replacement,
                        "reason": reason,
                    }
                )

    def _replace_superlative(match: re.Match[str]) -> str:
        orig = match.group(0)
        suffix = match.group(1)
        rep = _SUPERLATIVE_MAP.get(suffix, "颇为" + suffix)
        hits.append(
            {
                "field": field,
                "original": orig,
                "replacement": rep,
                "reason": "禁止最高级夸大用词",
            }
        )
        return rep

    clean = _SUPERLATIVE_RE.sub(_replace_superlative, clean)
    return clean, hits


def sanitize_shop_data(
    shop: dict[str, Any],
    *,
    raw_sentences: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Sanitize all user-facing text fields of a shop payload and build an audit report."""
    cleaned = copy.deepcopy(shop)
    all_hits: list[dict[str, str]] = []

    def _clean_field(container: dict[str, Any], key: str, label: str) -> None:
        val = container.get(key)
        if isinstance(val, str) and val.strip():
            new_val, hits = compliance_check_and_sanitize(val, field=label)
            container[key] = new_val
            all_hits.extend(hits)

    for key, label in [
        ("name", "店铺名称"),
        ("tagline", "店铺简介"),
        ("story", "摊主故事"),
        ("welcome_message", "客服欢迎语"),
        ("rules", "售卖规则"),
    ]:
        _clean_field(cleaned, key, label)

    for idx, prod in enumerate(cleaned.get("products", []), start=1):
        prefix = f"商品{idx}"
        for key, suffix in [
            ("name", "名称"),
            ("tag", "标签"),
            ("desc", "描述"),
            ("materials", "原料/材质"),
            ("notes", "说明/提示"),
            ("lead_time", "制作时间"),
        ]:
            _clean_field(prod, key, f"{prefix}·{suffix}")

    for idx, faq in enumerate(cleaned.get("faqs", []), start=1):
        _clean_field(faq, "q", f"常见问答{idx}·问")
        _clean_field(faq, "a", f"常见问答{idx}·答")

    # Also inspect raw vendor input sentences so compliance audit reflects intercepted source terms
    # even when the LLM already softened them during generation.
    source_hits: list[dict[str, str]] = []
    if raw_sentences:
        existing_originals = {h["original"] for h in all_hits}
        for i, sent in enumerate(raw_sentences, start=1):
            _, s_hits = compliance_check_and_sanitize(sent, field=f"摊主原话第{i}句")
            for h in s_hits:
                if h["original"] not in existing_originals:
                    source_hits.append(h)

    combined_hits = all_hits + source_hits
    count = len(combined_hits)
    audit = {
        "passed": True,
        "intercepted_count": count,
        "hits": combined_hits,
        "summary": (
            "0 项夸大用词 · 已通过校验"
            if count == 0
            else f"已拦截并改写 {count} 项夸大用词 · 已合规"
        ),
    }
    cleaned["compliance_audit"] = audit
    return cleaned, audit
