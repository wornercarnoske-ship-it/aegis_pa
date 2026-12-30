# Perplexity 用量记账：每次真正发出 Perplexity 请求后调用 record_call()，开关 websearch_usage.enabled。
#
# 做两件事：
#   1. 结算计数（同步）：Perplexity 返回了 usage，就在 QA 回复 Oasis 之前，把 input_tokens + output_tokens
#      加进 Oasis 结算读的 Redis 计数。key 和写法照抄 Model 服务 audit/service.py 的 _increment_recipe_tokens：
#      有 recipe_run_id 记 recipe_tokens，否则有 pre_request_id 记 pre_tokens，都没有不计数；Oasis 不用改。
#      只给 tokens，不给费用（2026-11-04 与导师确认：Oasis 计费还没建完，先这样过渡）。
#      按 Perplexity 返回的 id 去重，同一次调用不会加两遍。
#   2. 明细入库（异步）：每次调用（含失败）的完整请求、完整返回、tokens、金额、工具次数放进内存队列，
#      后台批量写 MySQL 表 oasis_websearch_call_audit（表名照 Model 的 oasis_llm_call_audit）；不等写库。
#      websearch_usage.mysql_url 留空就只计数和打日志，不写库（同 Model 的 audit.mysql_url）。
#      写库失败、队列满或服务停止时没写完的行转存 Redis 待补列表，后台定时重试。
#
# 问答原文加密（2026-11-05，海外上线合规）：请求和返回里有用户问题和答案，写进队列前就用 AES-256-GCM 加密成
# request_ciphertext / response_ciphertext，内存队列、Redis 待补列表和数据库里都只有密文；做法和配置同 Model 服务
# （顶层 data_encryption 段），见 usage_crypto.py。tokens、费用、模型、档位不是个人数据，明文放 usage_json，SQL 里能直接查和求和。
# data_encryption 关着或没配密钥时原文不入库（两列为空），计数和用量照常。
#
# 每行另打一条 “websearch_usage {...}” 结构化日志兜底（不含请求、返回原文）。
# 记账出任何问题都只记日志，不影响回答。

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path

import aiomysql
import httpx

from aegis_pa.qa.config import settings
from urllib.parse import unquote, urlsplit
from aegis_pa.qa.service.model_gateway import ModelCallContext
from aegis_pa.qa.service.redis_client import get_redis
from .usage_crypto import current_keyring, encrypt

logger = logging.getLogger(__name__)

TABLE = "oasis_websearch_call_audit"
# 建表语句只放在 sql/ 目录这一份（DBA 执行用同一个文件），启动时读取，写法同 knowledge_base/store.py。
_SQL_FILE = Path(__file__).with_name("audit.sql")
_SQL_TEXT = _SQL_FILE.read_text(encoding="utf-8")
# 去掉文件开头的说明注释和结尾分号，只留 CREATE TABLE 这一条语句。
CREATE_TABLE = _SQL_TEXT[_SQL_TEXT.index("CREATE TABLE"):].strip().rstrip(";")

# 列含义见 sql 文件里每列的 COMMENT（2026-11-05 按导师意见删了重复列、改成一眼能看懂的列名；同日原文列改为密文）。
_COLUMNS = (
    "call_id", "perplexity_response_id", "qa_rid", "user_id", "session_id", "app_name",
    "recipe_run_id", "pre_request_id", "call_status", "oasis_billed_tokens",
    "latency_ms", "usage_json", "request_ciphertext", "response_ciphertext", "error_message",
)
# 这一列是 JSON，写库前序列化；两个密文列本身就是字符串。
_JSON_COLUMNS = ("usage_json",)
# 旧版本的列名 → 新列名：升级前转存在 Redis 待补列表里的旧行，补写时先换成新列名（已删的列直接丢弃）；
# 旧行里的明文 request_body / response_body 在 _upgrade 里加密后才写库。
_OLD_COLUMN_NAMES = {
    "vendor_request_id": "perplexity_response_id", "rid": "qa_rid",
    "status": "call_status", "counted_tokens": "oasis_billed_tokens",
    "request_json": "request_body", "response_json": "response_body",
}
# 按 call_id 幂等：待补列表重试时同一行重复写入只会覆盖，不会多出一行。
# 用行别名 new 引用新值（MySQL 8.0.19+）；旧写法 VALUES(col) 在 8.0.20 起废弃，灰度日志里会打警告。
UPSERT = (
    f"INSERT INTO `{TABLE}` ({', '.join(_COLUMNS)}) VALUES ({', '.join(['%s'] * len(_COLUMNS))}) AS new "
    "ON DUPLICATE KEY UPDATE "
    + ", ".join(f"{column}=new.{column}" for column in _COLUMNS if column != "call_id")
)

# 计数 key 的有效期和写法与 Model 一致；Oasis 读完 pre_tokens 会 GETDEL。
_COUNTER_TTL_SECONDS = 7 * 86400
# {websearch_usage} 是 Redis 集群哈希标签。去重标记和计数 key 不在同一槽，所以分两步写，不放一个事务。
_COUNTED_KEY = "halliday:qa:{websearch_usage}:counted:%s"
_PENDING_KEY = "halliday:qa:{websearch_usage}:pending"
# 失败调用的错误体最多存这么多字符，够看清原因。
_ERROR_BODY_CHARS = 4000
# 后台每轮最多从待补列表取多少行重试。
_PENDING_BATCH = 100

_queue: asyncio.Queue | None = None
_writer: asyncio.Task | None = None
_pool: aiomysql.Pool | None = None
# 后台已从队列取出、还没写完的行。
_inflight: list[dict] = []


def _counter_key(context: ModelCallContext | None) -> str | None:
    """和 Model 的 _increment_recipe_tokens 选同一个 key；关联字段不全就不计数。"""
    if context is None:
        return None
    if context.recipe_run_id and all((context.app_name, context.user_id, context.session_id)):
        return (f"halliday:sched:recipe_tokens:{context.app_name}:{context.user_id}:"
                f"{context.session_id}:{context.recipe_run_id}")
    if context.pre_request_id and all((context.user_id, context.session_id)):
        return f"halliday:sched:pre_tokens:{context.user_id}:{context.session_id}:{context.pre_request_id}"
    return None


def _int(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _usage(payload: dict | None) -> dict:
    """Perplexity 返回里的 usage（输入 / 输出 tokens、费用明细）；失败或格式不对时为空。"""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    return usage if isinstance(usage, dict) else {}


def _payload_tokens(payload: dict | None) -> int:
    """要计入 Oasis 结算的 tokens = 输入 + 输出（同 Model，缓存命中的输入也算在输入里）。"""
    usage = _usage(payload)
    return (_int(usage.get("input_tokens")) or 0) + (_int(usage.get("output_tokens")) or 0)


def _error_response(error: Exception | None) -> dict | None:
    """HTTP 错误时存 Perplexity 返回的错误体；超时、网络错误没有返回。"""
    response = getattr(error, "response", None)
    if not isinstance(response, httpx.Response):
        return None
    try:
        return {"error_body": response.text[:_ERROR_BODY_CHARS]}
    except Exception:
        return None


def _error_message(error: Exception | None) -> str:
    """Only retain the error class and HTTP status. Exceptions can include raw URLs."""
    if error is None:
        return ""
    if isinstance(error, httpx.HTTPStatusError):
        return f"{type(error).__name__}: {error.response.status_code}"
    return type(error).__name__


def _usage_summary(payload) -> dict | None:
    """明文的用量信息（不是个人数据）：实际模型、带版本档位、状态和 usage（tokens、费用、搜索次数）。失败时为 None。"""
    if not isinstance(payload, dict):
        return None
    return {"model": payload.get("model"), "effort": payload.get("effort"), "status": payload.get("status"),
            "usage": _usage(payload) or None}


def _seal(call_id: str, request_body, response_body) -> dict:
    """问答原文加密成两列密文；data_encryption 关着或没配密钥时不存原文（两列为空），绝不明文入库。"""
    keyring = current_keyring()
    if keyring is None:
        return {"request_ciphertext": None, "response_ciphertext": None}
    return {
        "request_ciphertext": encrypt(keyring, request_body, call_id=call_id, column="request_ciphertext"),
        "response_ciphertext": encrypt(keyring, response_body, call_id=call_id, column="response_ciphertext"),
    }


def build_row(*, request, body: dict, status: str, latency_ms: float,
              payload: dict | None, error: Exception | None) -> dict:
    """把一次调用整理成表里的一行；payload 是 Perplexity 完整返回，失败时为 None。原文在这里就加密，行里不留明文。"""
    context = request.model_context or ModelCallContext()
    call_id = uuid.uuid4().hex
    return {
        "call_id": call_id,
        "perplexity_response_id": str((payload or {}).get("id") or "")[:128],
        "qa_rid": str(request.rid or "")[:64],
        "user_id": context.user_id or str(request.user_id or ""),
        "session_id": context.session_id,
        "app_name": context.app_name,
        "recipe_run_id": context.recipe_run_id,
        "pre_request_id": context.pre_request_id,
        "call_status": status[:32],
        "oasis_billed_tokens": 0,
        "latency_ms": round(latency_ms),
        "usage_json": _usage_summary(payload),
        # 请求体里只有消息、提示词和档位（Perplexity 的 API 密钥在请求头里，不进这里）；返回失败时存错误体。
        **_seal(call_id, body, payload if payload is not None else _error_response(error)),
        "error_message": _error_message(error),
    }


async def _count_tokens(row: dict, tokens: int, context: ModelCallContext | None) -> int:
    """同步加 Oasis 结算计数，返回实际加了多少；Redis 出问题按 0 处理并告警。"""
    key = _counter_key(context)
    if tokens <= 0 or key is None:
        return 0
    dedupe = row["perplexity_response_id"] or row["call_id"]
    try:
        redis = get_redis()
        if not await redis.set(_COUNTED_KEY % dedupe, row["call_id"], nx=True, ex=_COUNTER_TTL_SECONDS):
            return 0
        try:
            pipeline = redis.pipeline(transaction=True)
            pipeline.incrby(key, tokens)
            pipeline.expire(key, _COUNTER_TTL_SECONDS)
            await pipeline.execute()
        except Exception:
            # 没加上就撤掉去重标记，免得以后补记时被当成已计数。
            await redis.delete(_COUNTED_KEY % dedupe)
            raise
    except Exception as exc:
        logger.warning("Perplexity 记账 | 结算计数失败，本次 tokens 未计入 | rid=%s tokens=%s error=%s",
                       row["qa_rid"], tokens, type(exc).__name__)
        return 0
    return tokens


def _summary(row: dict) -> str:
    """结构化日志：除密文和用量 JSON 外的全部列，另带 Perplexity 的 tokens 和费用（兜底对账要用）。"""
    brief = {key: value for key, value in row.items()
             if key not in ("usage_json", "request_ciphertext", "response_ciphertext", "user_id", "session_id")}
    usage = (row["usage_json"] or {}).get("usage") or {}
    cost = usage.get("cost") if isinstance(usage.get("cost"), dict) else {}
    brief.update(input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                 cost_usd=cost.get("total_cost"))
    return json.dumps(brief, ensure_ascii=False, default=str)


async def record_call(*, request, body: dict, status: str, started: float,
                      payload: dict | None = None, error: Exception | None = None) -> None:
    """记一次 Perplexity 调用；在回复 Oasis 之前 await，保证计数先写好。从不抛异常。"""
    if not settings.WEBSEARCH_USAGE_ENABLED:
        return
    try:
        row = build_row(request=request, body=body, status=status,
                        latency_ms=(time.perf_counter() - started) * 1000, payload=payload, error=error)
        row["oasis_billed_tokens"] = await _count_tokens(row, _payload_tokens(payload), request.model_context)
        logger.info("websearch_usage %s", _summary(row))
        if _queue is None:
            return
        try:
            _queue.put_nowait(row)
        except asyncio.QueueFull:
            await _push_pending([row])
    except Exception:
        logger.exception("Perplexity 记账 | 记录失败 | rid=%s", getattr(request, "rid", "-"))


def _encode(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, default=str)


def _params(row: dict) -> tuple:
    values = []
    for column in _COLUMNS:
        value = row.get(column)
        if column in _JSON_COLUMNS:
            value = None if value is None else json.dumps(value, ensure_ascii=False, default=str)
        values.append(value)
    return tuple(values)


async def _push_pending(rows: list[dict]) -> None:
    """写不进 MySQL 的行放进 Redis 待补列表；Redis 也不行就只剩结构化日志。"""
    if not rows:
        return
    try:
        await get_redis().rpush(_PENDING_KEY, *(_encode(row) for row in rows))
    except Exception as exc:
        logger.error("Perplexity 记账 | 转存待补列表失败，%s 行只剩日志 | error=%s", len(rows), type(exc).__name__)


def mysql_connection_kwargs(url: str, *, autocommit: bool) -> dict:
    parsed = urlsplit(url)
    database = unquote(parsed.path.lstrip("/"))
    if parsed.scheme != "mysql" or not parsed.hostname or not parsed.username or not database:
        raise ValueError("WEBSEARCH_USAGE_MYSQL_URL 必须是 mysql://user:password@host:port/database")
    return {
        "host": parsed.hostname,
        "port": parsed.port or 3306,
        "user": unquote(parsed.username),
        "password": unquote(parsed.password or ""),
        "db": database,
        "charset": "utf8mb4",
        "autocommit": autocommit,
    }


async def _ensure_pool() -> aiomysql.Pool:
    """第一次写或上次连接失败后重新建连接池，并建表（已存在就跳过）。"""
    global _pool
    if _pool is None:
        pool = await aiomysql.create_pool(
            **mysql_connection_kwargs(settings.WEBSEARCH_USAGE_MYSQL_URL, autocommit=True), minsize=1, maxsize=2)
        try:
            async with pool.acquire() as connection:
                async with connection.cursor() as cursor:
                    await cursor.execute(CREATE_TABLE)
        except Exception:
            pool.close()
            await pool.wait_closed()
            raise
        _pool = pool
    return _pool


async def _write(rows: list[dict]) -> None:
    pool = await _ensure_pool()
    async with pool.acquire() as connection:
        async with connection.cursor() as cursor:
            await cursor.executemany(UPSERT, [_params(row) for row in rows])


async def _write_or_park(rows: list[dict]) -> bool:
    try:
        await _write(rows)
        return True
    except Exception as exc:
        logger.warning("Perplexity 记账 | 写库失败，%s 行转存待补列表 | error=%s", len(rows), type(exc).__name__)
        await _push_pending(rows)
        return False


def _upgrade(row: dict) -> dict:
    """待补列表里升级前的旧行：旧列名换成新列名，明文原文加密（没有密钥就丢弃原文），已删掉的列丢弃。新行原样返回。"""
    renamed = {_OLD_COLUMN_NAMES.get(key, key): value for key, value in row.items()}
    if "request_body" in renamed or "response_body" in renamed:
        response_body = renamed.get("response_body")
        renamed.setdefault("usage_json", _usage_summary(response_body))
        renamed.update(_seal(str(renamed.get("call_id") or ""), renamed.get("request_body"), response_body))
    return {key: value for key, value in renamed.items() if key in _COLUMNS}


async def _retry_pending() -> None:
    """从待补列表取一批重写；写失败会放回列表，下一轮再试。"""
    try:
        raw = await get_redis().lpop(_PENDING_KEY, _PENDING_BATCH)
    except Exception:
        return
    rows = []
    for item in raw or []:
        try:
            rows.append(_upgrade(json.loads(item)))
        except (TypeError, ValueError):
            logger.error("Perplexity 记账 | 待补列表里有无法解析的行，已丢弃")
    if rows:
        await _write_or_park(rows)


async def _take_batch() -> None:
    """等第一行最多 retry_seconds，再在 flush_seconds 内凑满 batch_size；取出的行先放 _inflight，停服务时不丢。"""
    try:
        _inflight.append(await asyncio.wait_for(_queue.get(), settings.WEBSEARCH_USAGE_RETRY_SECONDS))
    except TimeoutError:
        return
    deadline = time.monotonic() + settings.WEBSEARCH_USAGE_FLUSH_SECONDS
    while len(_inflight) < settings.WEBSEARCH_USAGE_BATCH_SIZE:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            _inflight.append(await asyncio.wait_for(_queue.get(), remaining))
        except TimeoutError:
            break


async def _run() -> None:
    while True:
        await _take_batch()
        if _inflight:
            written = await _write_or_park(list(_inflight))
            _inflight.clear()
            if not written:
                continue
        # 刚写成功或空闲时顺手重试待补列表；写库正失败时不重试，免得来回搬。
        await _retry_pending()


async def open_usage_writer() -> None:
    """服务启动时调用：配了 mysql_url 才启动后台写入，并先试一次建连接池、建表。连不上只告警，不影响启动。"""
    global _queue, _writer
    if not settings.WEBSEARCH_USAGE_ENABLED or not settings.WEBSEARCH_USAGE_MYSQL_URL or _writer is not None:
        return
    if current_keyring() is None:
        logger.warning("Perplexity 记账 | data_encryption 没开或没配密钥，问答原文不入库（计数和用量照常）")
    try:
        await _ensure_pool()
    except Exception as exc:
        # 库不可用时仍启动后台任务：行先进待补列表，后台重试时自动重连补写。
        logger.error("Perplexity 记账 | 连接用量库或建表失败，先转存待补列表 | error=%s", type(exc).__name__)
    _queue = asyncio.Queue(maxsize=settings.WEBSEARCH_USAGE_QUEUE_MAX)
    _writer = asyncio.create_task(_run(), name="websearch-usage-writer")


async def close_usage_writer(timeout: float = 5.0) -> None:
    """服务停止时调用：限时把队列和正在写的批次写完，写不完的转存待补列表。"""
    global _queue, _writer, _pool
    if _writer is None:
        return
    writer, queue, _writer, _queue = _writer, _queue, None, None
    writer.cancel()
    try:
        await writer
    except asyncio.CancelledError:
        pass
    # 被取消时正在写的那批可能已写入，再写一次也只是按 call_id 覆盖。
    rows, _inflight[:] = list(_inflight), []
    while not queue.empty():
        rows.append(queue.get_nowait())
    if rows:
        try:
            await asyncio.wait_for(_write_or_park(rows), timeout)
        except TimeoutError:
            await _push_pending(rows)
    if _pool is not None:
        pool, _pool = _pool, None
        pool.close()
        await pool.wait_closed()
