# halliday 模块；六步职责见同目录 README，原位置：capabilities/knowledge 的产品问答。
"""产品知识的读取与检索：知识全部写在同目录的 knowledge/*.md，代码里不写任何具体知识。

换知识库只需要改这个目录里的 md：类别表、合法类别清单、章节目录和检索索引都在启动时
从 md 自动生成。md 格式不合法时启动直接失败，避免发上线才发现。

md 格式（一个文件 = 一个类别）：

    ---
    category: battery_charging          ← 类别英文名，程序和 Router 用
    description: 续航、充电时间……       ← 一句话说明这类管什么、不管什么，给 Router 选类别
    ---

    ## 续航与充电时间 {#battery_time}     ← 章节标题 + 全库唯一的章节 ID
    别名：多久充满、充多快               ← 可选，用户常见口语说法，参与检索
    正文……
"""

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

KNOWLEDGE_DIR = Path(__file__).resolve().parent / "knowledge"

# 助手身份类别：assistant_identity 直接读这一类全部章节，不经过检索。知识库必须提供这个文件。
IDENTITY_CATEGORY = "identity"
# 类别太多 Router 会选不准，分类表也会拖慢每一次路由；超过就合并类别。
MAX_CATEGORIES = 40
# 每次最多交给产品 Agent 的章节数和正文总字数。
MAX_SECTIONS = 5
MAX_EVIDENCE_CHARS = 4000
# 打分权重：标题、别名里命中的片段比正文命中更重要。
HEAD_WEIGHT = 2.0
# 同一片段在正文里重复出现，最多按这么多次计分，避免长章节靠堆字排到前面。
TF_CAP = 3
# 只要得分不低于本组第一名这个比例的章节；低分凑数的章节会把相邻章节的说法串进答案
# （200 条实测：问“停在 98%”时，相邻“充电自动开机……属于正常现象”被借用成“98% 属于正常现象”）。
MIN_RELATIVE_SCORE = 0.3

_NAME = re.compile(r"[a-z][a-z0-9_]*")
_HEADING = re.compile(r"## (?P<title>.+?) \{#(?P<id>[a-z][a-z0-9_]*)\}")
_ALIAS_PREFIX = "别名："
_ALIAS_SPLIT = re.compile(r"[、,，;；]")
# 英文和数字按整词保留（80%、2.4ghz、ip54 这种也算一个词）；中日韩文字按连续两字切片。
_ASCII_WORD = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?%?")
_CJK_RUN = re.compile(r"[㐀-鿿぀-ヿ가-힯]+")


def tokenize(text: str) -> list[str]:
    """把文字切成检索片段。

    例：「充电 80% 时间」→ 充电、80%、时间；「眼镜下滑」→ 眼镜、镜下、下滑。
    """
    text = text.casefold()
    tokens = _ASCII_WORD.findall(text)
    for run in _CJK_RUN.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


@dataclass(frozen=True, slots=True)
class Section:
    """一个可检索的章节：一条 FAQ 或一段完整说明。"""

    id: str
    category: str
    title: str
    aliases: tuple[str, ...]
    content: str
    # 标题和别名切出来的片段（集合），以及正文片段的出现次数；启动时算好。
    head_tokens: frozenset[str] = field(repr=False)
    body_tf: Counter = field(repr=False)


@dataclass(frozen=True, slots=True)
class Category:
    name: str
    description: str
    sections: tuple[Section, ...]


# 读取一个产品知识文件，检查类别说明和章节格式，整理出可检索的章节。
def _parse_file(path: Path) -> Category:
    """解析一个类别文件；格式不对直接抛错，错误信息带文件名方便定位。"""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{path.name}：文件必须以 --- 开头的文件头开始")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ValueError(f"{path.name}：文件头缺少结束的 ---") from None
    meta = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"{path.name}：文件头行必须是 key: value，实际为 {line!r}")
        meta[key.strip()] = value.strip()
    if set(meta) != {"category", "description"}:
        raise ValueError(f"{path.name}：文件头只能且必须包含 category、description，实际为 {sorted(meta)}")
    name, description = meta["category"], meta["description"]
    if not _NAME.fullmatch(name):
        raise ValueError(f"{path.name}：category 只能用小写英文、数字和下划线，实际为 {name!r}")
    if name != path.stem:
        raise ValueError(f"{path.name}：category 必须与文件名一致，实际为 {name!r}")
    if not description:
        raise ValueError(f"{path.name}：description 不能为空")

    # 正文按 "## 标题 {#id}" 切成章节；文件头和第一个章节之间不允许有游离文字，免得丢知识。
    sections = []
    current = None
    for line in lines[end + 1:]:
        if line.startswith("## "):
            match = _HEADING.fullmatch(line.strip())
            if not match:
                raise ValueError(f"{path.name}：章节标题必须写成 ## 标题 {{#章节id}}，实际为 {line!r}")
            current = {"id": match["id"], "title": match["title"].strip(), "aliases": (), "body": []}
            sections.append(current)
        elif current is None:
            if line.strip():
                raise ValueError(f"{path.name}：第一个章节之前不能有正文：{line!r}")
        # 别名只认标题下第一行有字的内容；写在正文中间的“别名：”当正文处理。
        elif (
            line.startswith(_ALIAS_PREFIX)
            and not current["aliases"]
            and not any(body_line.strip() for body_line in current["body"])
        ):
            current["aliases"] = tuple(
                alias.strip() for alias in _ALIAS_SPLIT.split(line[len(_ALIAS_PREFIX):]) if alias.strip()
            )
        else:
            current["body"].append(line)
    if not sections:
        raise ValueError(f"{path.name}：至少要有一个章节")

    parsed = []
    for item in sections:
        content = "\n".join(item["body"]).strip()
        if not content:
            raise ValueError(f"{path.name}：章节 {item['id']} 正文为空")
        parsed.append(Section(
            id=item["id"],
            category=name,
            title=item["title"],
            aliases=item["aliases"],
            content=content,
            head_tokens=frozenset(tokenize(" ".join((item["title"], *item["aliases"])))),
            body_tf=Counter(tokenize(content)),
        ))
    return Category(name, description, tuple(parsed))


# 读取全部产品知识，检查类别、章节编号和身份资料，发现错误就停止加载。
def load_categories(directory: Path = KNOWLEDGE_DIR) -> dict[str, Category]:
    """读取整个知识目录并做全库检查；任何一项不满足都启动失败。"""
    files = sorted(directory.glob("*.md"))
    if not files:
        raise ValueError(f"产品知识目录没有 md 文件：{directory}")
    categories = {}
    for path in files:
        category = _parse_file(path)
        categories[category.name] = category
    if len(categories) > MAX_CATEGORIES:
        raise ValueError(f"产品知识类别有 {len(categories)} 个，超过上限 {MAX_CATEGORIES}，请合并类别")
    if IDENTITY_CATEGORY not in categories:
        raise ValueError(f"产品知识缺少助手身份类别文件 {IDENTITY_CATEGORY}.md")
    identity_chars = sum(len(s.content) for s in categories[IDENTITY_CATEGORY].sections)
    if identity_chars > MAX_EVIDENCE_CHARS:
        raise ValueError(f"{IDENTITY_CATEGORY}.md 正文 {identity_chars} 字，超过单次证据上限 {MAX_EVIDENCE_CHARS}")
    seen = {}
    for category in categories.values():
        for section in category.sections:
            if section.id in seen:
                raise ValueError(f"章节 ID {section.id} 重复：{seen[section.id]}.md 与 {category.name}.md")
            seen[section.id] = category.name
    return categories


class KnowledgeBase:
    """启动时一次性建好的内存索引；之后只读，不需要加锁。"""

    # 加载知识时建立章节索引，供后续产品问题快速检索。
    def __init__(self, categories: dict[str, Category]):
        self.categories = categories
        self.sections = {s.id: s for c in categories.values() for s in c.sections}
        # 每个片段出现在多少个章节里（标题、别名、正文任一处出现都算）；越常见的片段分越低。
        doc_freq = Counter()
        for section in self.sections.values():
            doc_freq.update(section.head_tokens | section.body_tf.keys())
        total = len(self.sections)
        self._idf = {
            token: math.log(1 + (total - count + 0.5) / (count + 0.5))
            for token, count in doc_freq.items()
        }

    def category_prompt(self) -> str:
        """给 Router 的分类表：每类一行「英文名：说明」。"""
        return "\n".join(f"- {c.name}：{c.description}" for c in self.categories.values())

    def _score(self, section: Section, tokens: set[str]) -> float:
        """标题/别名命中按 HEAD_WEIGHT 计；正文命中按出现次数计，最多 TF_CAP 次；都乘以片段稀有度。"""
        score = 0.0
        for token in tokens:
            idf = self._idf.get(token)
            if idf is None:
                continue
            head = HEAD_WEIGHT if token in section.head_tokens else 0.0
            body = min(section.body_tf.get(token, 0), TF_CAP) / TF_CAP
            score += idf * (head + body)
        return score

    def _ranked(self, terms: list[str], pool: list[Section]) -> list[Section]:
        tokens = {token for term in terms for token in tokenize(term)}
        scored = [(self._score(s, tokens), index, s) for index, s in enumerate(pool)]
        top = max((score for score, _, _ in scored), default=0.0)
        if top <= 0:
            return []
        # 同分时保持文件里的原有顺序，结果稳定可复现；低于第一名 MIN_RELATIVE_SCORE 的不要。
        return [
            s for score, _, s in sorted(scored, key=lambda x: (-x[0], x[1]))
            if score >= top * MIN_RELATIVE_SCORE
        ]

    @staticmethod
    def _within_budget(sections: list[Section], limit_sections: bool = True) -> list[Section]:
        """按顺序装入章节，不超过总字数上限（limit_sections 时还不超过章节数）；第一章总会保留。

        整类交出时不限章节数：类别里的章节都和问题同类，按章数截断会把排在后面的
        正确章节截掉（如 overview 第 6 章“导航与出行”）；字数上限照样生效，超出的留在目录里补读。
        """
        picked, chars = [], 0
        for section in sections:
            if limit_sections and len(picked) >= MAX_SECTIONS:
                break
            if picked and chars + len(section.content) > MAX_EVIDENCE_CHARS:
                continue
            picked.append(section)
            chars += len(section.content)
        return picked

    def _merged(self, terms: list[str], pool: list[Section]) -> list[Section]:
        """每组检索词各自排序，再轮流取各组的第 1 名、第 2 名……去重合并。

        一组词通常对应一个问点。合在一起打分时，一个问点的章节可能占满全部名额，
        把另一个问点挤掉（实测：日语问“下滑能不能调 + 充到 80% 多久”，充电 5 章占满）。
        """
        rankings = [self._ranked([term], pool) for term in terms]
        merged = {}
        for rank in range(max(map(len, rankings), default=0)):
            for ranking in rankings:
                if rank < len(ranking):
                    merged.setdefault(ranking[rank].id, ranking[rank])
        return list(merged.values())

    # 在选定的产品类别中查找相关章节，交给回答模型作为依据。
    def retrieve(self, topics: list[str], terms: list[str]) -> list[Section]:
        """按类别缩小范围、按检索词排序，返回要交给产品 Agent 的章节。

        - 有类别、有检索词：在类别内打分取章节；一章都没得分时，直接按顺序交出这几类的章节。
          类别是模型按意思选的（选类别那一步），比检索词可靠；不再去全库搜，全库搜外语检索词只会捞到噪音
          （200 条实测：英文 connection 命中了无关的“Meeting Flow报错：Connection Lost”）。
        - 有类别、没有检索词：直接取这几类的章节（身份问题就是这样，整类都给）。
        """
        pool = [s for name in topics for s in self.categories[name].sections]
        ranked = self._merged(terms, pool) if terms else []
        if ranked:
            return self._within_budget(ranked)
        return self._within_budget(pool, limit_sections=False)

    def catalog(self, topics: list[str], exclude: set[str]) -> list[Section]:
        """选中类别里、本次还没交出去的章节，作为目录给产品 Agent 补读。"""
        return [
            s for name in topics for s in self.categories[name].sections if s.id not in exclude
        ]


# 模块加载即读取并校验知识目录；md 不合法时服务启动失败。
KNOWLEDGE = KnowledgeBase(load_categories())
CATEGORY_NAMES = frozenset(KNOWLEDGE.categories)
