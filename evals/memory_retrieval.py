"""无网络的多语种匹配回归。合成关键词任务不用于推断真实语义模型精度。"""

import argparse
import asyncio
import itertools
import json
import tempfile
import unicodedata
from pathlib import Path
from statistics import fmean

from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.memory.knowledge_base import KnowledgeBaseIndex
from aegis_pa.text_terms import terms

# 每语种十个主体、五个议题。每条查询都有四篇主体相同、九篇议题相同的干扰项。
LABELS = {
    "zh": ("上海 广州 深圳 杭州 武汉 长沙 成都 青岛 重庆 海口", "住宿 航线 采购 工资 资产"),
    "ja": (
        "さくら ひかり あさひ つばさ すみれ なつめ くるみ ことり ゆうき まこと",
        "ほてる れっしゃ にもつ りょこう まつり",
    ),
    "ko": ("서울 인천 광주 대구 부산 울산 청주 제주 대전 수원", "숙박 항공 구매 급여 자산"),
    "ar": (
        "الرياض جدة دبي الدوحة مسقط القاهرة تونس بيروت دمشق طرابلس",
        "السكن الطيران المشتريات الرواتب الأصول",
    ),
    "ru": (
        "Москва Омск Казань Тула Уфа Сочи Томск Саратов Иркутск Калуга",
        "гостиницы перелёты закупки зарплаты активы",
    ),
    "fr": (
        "Brest Paris Nantes Bordeaux Metz Montpellier Lille Lyon Toulouse Marseille",
        "hôtel aérien équipement rémunération biens",
    ),
    "es": (
        "Málaga Cádiz León Sevilla Córdoba Alicante Valencia Oviedo Toledo Burgos",
        "alojamiento aviación compras nóminas bienes",
    ),
    "en": (
        "Houston Glasgow London Liverpool Leeds Newcastle Oxford Cambridge York Bristol",
        "lodging flights purchases salaries assets",
    ),
}


async def evaluate(*, samples=50):
    rows, queries = [], []
    for lang, (subjects, topics) in LABELS.items():
        pairs = itertools.product(subjects.split(), topics.split())
        for i, (subject, topic) in enumerate(itertools.islice(pairs, samples)):
            key = f"{lang}-{i}"
            rows.append(
                dict(
                    doc_id=key,
                    title=subject,
                    question=topic,
                    answer=subject + " " + topic,
                    keywords=[],
                    acl_role="public",
                )
            )
            queries.append((lang, key, unicodedata.normalize("NFD", f"{topic} {subject}").upper()))
    encoder = LocalEmbeddingService(enable_onnx=False)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "docs.json"
            path.write_text(json.dumps(rows))
            index = KnowledgeBaseIndex(encoder, path=path)
        report = {
            "dataset": "synthetic-term-pairs",
            "encoder": encoder.space,
            "documents": len(rows),
            "queries": len(queries),
            "languages": {},
        }
        for lang in LABELS:
            cases = [(key, q) for l, key, q in queries if l == lang]
            group = {"n": len(cases), "empty_rate": fmean(not terms(q) for _, q in cases)}
            for mode in ("lexical", "vector", "hybrid_rrf"):
                ranks, misses = [], []
                for target, q in cases:
                    result = await index.search(q, mode=mode, limit=5)
                    keys = [x["doc_id"] for x in result["hits"]]
                    if target not in keys:
                        misses.append(target)
                    ranks.append(1 / (1 + keys.index(target)) if target in keys else 0)
                group[mode] = {
                    "Recall@5": 1 - len(misses) / len(cases),
                    "MRR@5": fmean(ranks),
                    "missed": misses,
                }
            report["languages"][lang] = group
        return report
    finally:
        encoder.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(evaluate())
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(result, ensure_ascii=False))
