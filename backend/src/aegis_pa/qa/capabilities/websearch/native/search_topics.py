"""业务搜索主题与网站偏好；不参与语义分类或网络调用。"""

from itertools import combinations
import re


class SearchTopicPolicy:
    TOPICS = (
        "stock_quote", "exchange_rate", "crypto_price", "international_news",
        "technology_news", "government_policy", "scientific_research",
        "company_info", "general",
    )
    MAX_TOPICS = 3
    MAX_DOMAINS = 300

    # 检查搜索主题是否合法，防止重复主题或把通用主题与其他主题混用。
    @classmethod
    def validate_topics(cls, topics: list[str]) -> list[str]:
        if (not isinstance(topics, list) or not 1 <= len(topics) <= cls.MAX_TOPICS
                or any(not isinstance(t, str) or t not in cls.TOPICS for t in topics)
                or len(set(topics)) != len(topics)
                or ("general" in topics and len(topics) != 1)):
            raise ValueError("search_topics 必须为1～3个不同合法主题，general只能单独使用")
        return topics

    # 检查每个搜索主题的网站配置，拒绝错误域名和超过数量上限的配置。
    @classmethod
    def validate_config(cls, mapping: dict) -> dict:
        if not isinstance(mapping, dict):
            raise ValueError("websearch.topic_domains 必须为映射")
        normalized = {}
        for topic, config in mapping.items():
            path = f"websearch.topic_domains.{topic}"
            if topic not in cls.TOPICS:
                raise ValueError(f"{path} 是未知主题")
            if not isinstance(config, dict) or set(config) != {"domains"}:
                raise ValueError(f"{path} 必须且只能包含domains")
            domains = config["domains"]
            if not isinstance(domains, list):
                raise ValueError(f"{path}.domains 必须为列表")
            result = []
            for i, value in enumerate(domains):
                domain = value.strip().lower() if isinstance(value, str) else ""
                if (len(domain) > 253 or not re.fullmatch(
                    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                    r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", domain
                )):
                    raise ValueError(f"{path}.domains[{i}] 必须为无协议、端口、路径的域名")
                if domain not in result:
                    result.append(domain)
            normalized[topic] = {"domains": result}
        domain_sets = [set(c["domains"]) for c in normalized.values()]
        for group in combinations(domain_sets, min(cls.MAX_TOPICS, len(domain_sets))):
            if len(set().union(*group)) > cls.MAX_DOMAINS:
                raise ValueError("websearch.topic_domains 最多3主题合并后不得超过300个域名")
        return normalized

    def __init__(self, mapping: dict):
        self.mapping = self.validate_config(mapping)

    def resolve_domains(self, topics: list[str]) -> list[str]:
        return list(dict.fromkeys(
            domain
            for topic in self.validate_topics(topics)
            for domain in self.mapping.get(topic, {"domains": []})["domains"]
        ))
