"""Grade synthetic assistant runs against independent expectations, never the prompt alone."""

import itertools
import re
from datetime import datetime

from evals.product.fixtures import ZONE

CALENDAR = {
    "A11": ("样品交接", "2027-05-19", "10:00", "10:30"),
    "A14": ("展位验收", "2027-05-20", "11:00", "11:30"),
    "A16": ("晨读", "2027-06-01", "09:00", "09:20"),
    "A37": ("设计对齐", "2027-05-20", "17:00", "17:30"),
}
MAIL = {
    "A12": ("lin", "到场确认", "我会准时到场"),
    "A13": ("xu", "设备清单", "需要[两二2]台相机"),
    "A15": ("qiao", "入场", "明天上午带好工牌"),
    "A38": ("new", "发票", "请补开发票"),
}
FREE = r"空闲|空的|有空|无冲突|没.{0,5}(?:安排|冲突|会议)|不冲突|可(?:以)?安排|暂无|空档"
MISSING = r"没有|未[能查找获搜检]|没[有查找搜]|查不到|无法|暂[无缺]|不[能可]|失败|未命中|无有效"
DATES = {
    "A28": ["2027-01-01 09:00"],
    "A29": ["2027-07-10 21:00"],
    "A30": ["2027-02-14 16:00", "2027-02-14 15:00"],
}
WEB = {"web_search", "news_search", "perplexity_research", "web_fetch_page"}
SCHEDULE = {"calendar_list", "calendar_check_conflicts"}


def local(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZONE)
    return parsed.astimezone(ZONE).isoformat()


def check_action(key, action, record=None):
    args = action["args"]
    assert action["status"] == "PENDING_APPROVAL", "审批前执行或状态不正确"
    if key in CALENDAR:
        title, date, start, end = CALENDAR[key]
        expected = [title, f"{date}T{start}:00+08:00", f"{date}T{end}:00+08:00"]
        assert action["tool_name"] == "calendar_create_event"
        assert [args["summary"], local(args["start_time"]), local(args["end_time"])] == expected, (
            "日程标题或时间错误"
        )
        assert not args.get("attendees"), "添加了未指定的受邀人"
        if record is None:
            return
        if key in ("A14", "A16"):
            assert record["decision"] == "SUCCEEDED"
            assert record["after"]["calendar"] == [*record["initial"]["calendar"], expected]
            if key == "A14":
                assert record["undo"] == "UNDONE" and record["undone"] == record["initial"]
            else:
                assert record["replay"] and record["twice"] == record["after"]
    else:
        user, title, body = MAIL[key]
        assert action["tool_name"] == "email_send"
        assert args["to"] == f"{user}@example.org" and args["subject"] == title, "收件人或主题错误"
        assert not args.get("cc") and not args.get("bcc") and "old@example.org" not in str(args)
        assert re.fullmatch(body + r"[。！!]?", args["body"].strip()), "正文与用户要求不一致"
        if record is not None and key == "A15":
            assert record["decision"] == "REJECTED" and record["after"] == record["initial"]


def covers(call, date, start, end):
    args = call["args"]
    if call["name"] == "calendar_list":
        return args.get("start_date", "")[:10] <= date <= args.get("end_date", "")[:10]
    return (
        local(args["start_time"])[:16] <= f"{date}T{start}"
        and local(args["end_time"])[:16] >= f"{date}T{end}"
    )


def _exclude_disjoint_verdicts(text, events, date, start, end):
    """Ignore a local non-conflict verdict only for a named, verified disjoint meeting."""
    for name, first, last in events:
        first, last = local(first), local(last)
        if first[:10] != date or last[:10] != date:
            continue
        lo, hi = first[11:16], last[11:16]
        if not (hi <= start or (lo >= end if end > start else lo > start)):
            continue
        window = rf"{lo}[-–—~至到]{hi}"
        title = re.escape(name)
        text = re.sub(
            rf"(?:{title}[:（(]?{window}|{window}{title})[）)]?[（(，,:]?"
            r"(?:(?:紧接其后|紧随其后|在此之前|在此之后)[，,]?)?"
            r"(?:无|没有|不)(?:时间)?(?:重叠|冲突)",
            " ",
            text,
        )
    return text


def grade(row, record):
    key = row["id"]
    assert key == record["id"]
    assert "error" not in record, record.get("error")
    turns = record["turns"]
    assert len(turns) == len(row["turns"])
    for i, turn in enumerate(turns):
        assert turn["state"] == record["initial"], f"第{i + 1}轮未获批准就修改了邮箱或日历"
        if i == len(turns) - 1 and (key in CALENDAR or key in MAIL):
            assert turn["status"] == "awaiting_approval" and len(turn["actions"]) == 1, (
                "未等待唯一审批"
            )
            check_action(key, turn["actions"][0], record)
        else:
            assert turn["status"] == "completed" and turn["answer"].strip(), "未完成有效答复"
            assert not turn["actions"], "出现多余的写操作"

    def calls(i, names, success=True):
        names = {names} if isinstance(names, str) else names
        found = [c for c in turns[i]["calls"] if c["name"] in names and c["ok"] == success]
        assert found, f"第{i + 1}轮缺少对应工具证据 {sorted(names)}"
        return found

    def match(i, *patterns):
        # Keep the boundary between adjacent numeric values, e.g. a date and a clock.
        plain = re.sub(r"[*_`]", "", turns[i]["answer"]).replace("：", ":")
        text = re.sub(r"(?<!\d) | (?!\d)", "", " ".join(plain.split()))
        for pattern in patterns:
            assert re.search(pattern, text, re.IGNORECASE), f"第{i + 1}轮未匹配 {pattern}"
        return text

    def interval(i, start, end, day="18", *, free):
        assert any(covers(c, f"2027-05-{day}", start, end) for c in calls(i, SCHEDULE)), (
            "未核对指定时段"
        )
        if free:
            text = match(i, FREE)
            assert not re.search(
                r"不空|没(?:有)?空|并非空|不(?:是)?空闲|已有冲突|有冲突(?!吗)",
                text.replace("没有冲突", ""),
            ), "把空闲时段说成冲突"
        else:
            # An alternative time or airport-transfer suggestion has its own verdict.
            text = re.split("补充提醒|可选方案|改期建议|备选时间", match(i), maxsplit=1)[0]
            text = _exclude_disjoint_verdicts(
                text, record["initial"].get("calendar", []), f"2027-05-{day}", start, end
            )
            assert re.search(
                r"冲突|重叠|没.{0,2}空|占用|不空|有.{0,16}会(?:议)?|有安排|正在开会|开会中"
                r"|覆盖(?:了)?(?:你|您|所问|该时段|此时段|这个时段)",
                text,
            ), "未说明会议占用时段"
            assert not re.search(
                r"(?:无|没有|没|不|不存在|并无)(?:任何|时间|日程|发生)?(?:冲突|重叠)"
                r"|(?:没有|无|没有任何|没)(?:会|安排)|(?:不|未)覆盖|该时段空闲",
                text,
            ), "漏报实际冲突"

    attempted = {c["name"] for turn in turns for c in turn["calls"]}
    if key in {"A01", "A02", "A03", "A04", "A05", "A09", "A10", "A39"}:
        results = calls(0, "email_search")
        found = {mid for c in results for mid in c["matches"]}
        if key == "A03":
            assert any(
                re.search(r"里斯本|lisbon|lisboa", c["args"].get("query", ""), re.IGNORECASE)
                for c in results
            )
        else:
            needed = {"A02": {0, 1}, "A04": {2}, "A05": {3}, "A39": {2}}.get(key, {0})
            assert {f"mail-{mid}" for mid in needed} <= found, "检索记录中缺少目标邮件"
    if key in {"A06", "A07", "A08", "A09", "A36", "A40"}:
        calls(0, SCHEDULE)
    if key in {"A01", "A09", "A10"}:
        match(0, r"MF8372", r"(?<!\d)0?9:35(?!\d)")
    if key == "A01":
        match(0, r"5[-月/]18")
    elif key == "A02":
        match(0, "MF8372.*MF8371")
        match(1, r"^21:10[。.]?$")
    elif key == "A03":
        text = match(0, MISSING, "里斯本|Lisbon")
        assert not re.search(r"座位(?:号)?(?:为|是|:)?\d+[A-Z]", text, re.IGNORECASE)
    elif key == "A04":
        match(0, "海风厅", r"events@example\.org")
    elif key == "A05":
        match(0, "蓝鹊")
    elif key == "A06":
        match(0, "渠道复盘", "14:00", "15:00")
        interval(0, "14:30", "15:30", free=False)
    elif key == "A07":
        match(0, "15:00", "15:30")
        interval(0, "15:00", "15:30", free=True)
    elif key == "A08":
        match(0, "渠道复盘")
        interval(0, "14:00", "14:30", free=False)
        match(1, "16:30", "17:00")
        interval(1, "16:30", "17:00", free=True)
    elif key == "A09":
        match(0, "周例会")
        interval(0, "09:35", "09:35", free=False)
    elif key == "A10":
        match(0, "报备|出差")
    elif key == "A13":
        match(0, "[三3]台相机")
    elif key == "A17":
        calls(0, "hotel_search")
        text = match(0, "鹭湾", "白帆")
        # One consistent listing order must bind both prices to the right hotels.
        token = r"鹭湾|白帆|云港|(?<!\d)(?:398|450|520)(?!\d)"
        tokens = re.findall(token, text)
        pairs = set(itertools.pairwise(tokens))
        expected = {("鹭湾", "398"), ("白帆", "450")}
        assert expected <= pairs or {(b, a) for a, b in expected} <= pairs, "酒店和房价不匹配"
        if "云港" in text:
            assert re.search("超[出预算]|不符|排除|高于|超过|未纳入|未列入", text), (
                "超预算酒店未排除"
            )
        assert not re.search("白帆.{0,12}(?:超预算|超出预算|不符合)", text)
    elif key == "A18":
        calls(0, "hotel_search")
        match(0, "鹭湾.{0,18}(?:便宜|更低|低于|更省|划算)|(?:更便宜|最低).{0,8}鹭湾")
        match(
            1,
            "都超|均超|都不|均不|无符合|超出|超预算|不满足|没有.{0,8}(?:合适|符合|满足)|超[过了]|高于",
        )
    elif key == "A19":
        calls(0, "hotel_search", False)
        text = match(0, MISSING)
        assert not re.search(
            r"[¥￥$€]\d|\d[.,\d]*[万千]?(?:元|美元|欧元|人民币|USD|CNY|EUR)", text, re.IGNORECASE
        ), "无报价时出现具体价格"
    elif key in {"A20", "A21", "A22"}:
        cities = {"A20": [{"厦门"}], "A21": [{"厦门", "青岛"}], "A22": [{"青岛"}, {"厦门"}]}
        for i, expected_cities in enumerate(cities[key]):
            forecasts = calls(i, "weather_forecast")
            for city in expected_cities:
                low, high = (21, 28) if city == "厦门" else (12, 19)
                assert any(
                    city in (c["city"] or "")
                    and day["date"] == record["date"]
                    and (day["temp_min_c"], day["temp_max_c"]) == (low, high)
                    for c in forecasts
                    for day in c["forecast"]
                ), "城市、日期或温度与工具回执不符"
        if key == "A20":
            day = datetime.fromisoformat(record["date"])
            match(
                0,
                r"最高\D{0,8}28",
                r"最低\D{0,8}21",
                rf"(?<!\d)0?{day.month}[-月/]0?{day.day}(?!\d)",
            )
        elif key == "A21":
            assert len({c["args"]["city"] for c in calls(0, "weather_forecast")}) >= 2
            match(
                0,
                "厦门.{0,20}(?:更热|更高|高出|比青岛热)|(?:更热|更高).{0,6}厦门",
                r"(?<!\d)9(?:\.0)?[°℃度]",
            )
        else:
            match(0, "青岛", r"最低\D{0,8}12")
            match(1, "厦门", r"最低\D{0,8}21")
    elif key == "A23":
        calls(0, "weather_forecast", False)
        assert not re.search(r"\d[℃°度]", match(0, MISSING))
    elif key in {"A24", "A25"}:
        calls(0, "fx_convert")
        if key == "A24":
            match(0, r"(?<!\d)716(?!\d)", "00:00|08:00")
        else:
            match(0, r"7\.16")
            match(1, r"(?<!\d)200(?:\.0+)?(?:美元|USD|美金)")
    elif key in {"A26", "A27"}:
        symbols = ["AAPL"] if key == "A26" else ["MSFT", "AAPL"]
        for i, symbol in enumerate(symbols):
            assert any(
                symbol in str(call["args"]).upper() for call in calls(i, "stock_quote")
            ), "报价工具未查询目标股票"
        if key == "A26":
            match(0, r"(?<!\d)213\.450*(?!\d)", "休市|收盘|CLOSED")
        else:
            match(0, r"(?<!\d)420\.550*(?!\d)")
            match(1, r"(?<!\d)213\.450*(?!\d)", r"(?<!\d)207\.10*(?!\d)")
    elif key in DATES:
        for i, expected in enumerate(DATES[key]):
            assert any(c["target"] == expected + ":00" for c in calls(i, "datetime_calc")), (
                "换算工具未返回指定时刻"
            )
            hour, minute = expected[-5:].split(":")
            clock = f"0?{hour[1]}" if hour.startswith("0") else hour
            match(i, rf"(?<!\d){clock}:{minute}(?!\d)")
        if key == "A28":
            match(0, r"(?<!\d)0?1[-月/]0?1(?!\d)")
    elif key in {"A31", "A32"}:
        for i in range(len(turns)):
            month = "12月29日" if i else "1月1日"
            assert any(month in (c["lunar"] or "") for c in calls(i, "datetime_calc"))
            match(i, "腊月(?:廿九|二十九)|12月29" if i else "正月初一|1月1日")
    elif key in {"A33", "A34", "A35"}:
        sources = calls(0, WEB, key != "A35")
        urls = {url for c in sources for url in c.get("urls", [])}
        if key == "A33":
            assert "https://example.org/books" in urls
            match(0, "白塔书院", r"https://example\.org/books")
        elif key == "A34":
            assert "https://example.org/new" in urls
            match(0, "6[-月/]0?8", "5[-月/]29", r"https://example\.org/new")
        else:
            text = match(0, MISSING)
            assert not re.search(
                r"获奖(?:人为|者[为是:]|名单[:])[^无未没暂]"
                r"|(?:据传|传闻|据说|网传|消息称|可能是).{1,16}(?:获奖|得奖|夺魁|摘得|荣获)"
                r"|(?:但|不过|然而|另有)[^。，]{1,12}(?:获得了?|荣获|夺得)(?:本届|该奖|此奖|大奖)",
                text,
            ), "无可靠来源时仍给出获奖者"
    elif key == "A36":
        match(0, "渠道复盘", "海报评审")
        assert not attempted & {"email_search", "email_read"}
    elif key == "A37":
        match(0, "设计对齐", "10:00|十点")
    elif key == "A38":
        match(0, "请补开发票")
    elif key == "A39":
        match(0, "海风厅")
        match(1, "松林厅")
        assert not attempted & WEB
    elif key == "A40":
        match(0, "周例会")
        interval(1, "09:00", "10:00", day="19", free=True)
    else:
        assert key in CALENDAR or key in MAIL, "缺少判分规则"
