# 迁移既有模拟数据：把旧 Router fixture 拆成公共决定与能力参数。
# 只适配测试替身；新增调用次数由 tests/capabilities 和 orchestrator 的测试独立检查。
import inspect
import json
from copy import copy, deepcopy
from contextvars import ContextVar
from functools import wraps
from types import SimpleNamespace

_current = ContextVar('legacy_model_fixture', default=None)


def evidence_answer(text, *, block_id="P1", source_id="S1", action="answer", missing=(),
                    limitation="", search_query=None):
    """测试显式填写证据合同，不拦截场景，也不自动把任意响应判为成功。"""
    return json.dumps({"action": action, "claims": [{"text": text, "evidence": [
        {"source_id": source_id, "block_id": block_id}]}] if text else [], "missing": list(missing),
        "limitation": limitation, "extract_source_ids": [], "search_query": search_query}, ensure_ascii=False)


def _reply(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _split(response, state):
    raw = response.choices[0].message.content if hasattr(response, 'choices') else response
    try:
        value = json.loads(raw or '')
    except (ValueError, TypeError):
        return response
    if not isinstance(value, dict) or value.get('intent') not in {'weather','time','websearch'}:
        return response
    public = {k:v for k,v in value.items() if k in {'intent','freshness','data_dependency','route','context_dependency'}}
    params = {k:v for k,v in value.items() if k not in {'freshness','data_dependency','route','context_dependency'}}
    if value['intent'] == 'websearch':
        params.pop('intent', None)
    state.update(params=params, intent=value['intent'], full=value)
    return _reply(json.dumps(public, ensure_ascii=False)) if hasattr(response, 'choices') else json.dumps(public, ensure_ascii=False)


def split_completion(completion):
    state = {}

    @wraps(completion)
    async def adapted(**kwargs):
        scene = kwargs['extra_headers']['X-Halliday-Scene']
        if scene not in {'timeweather.params','websearch.params'}:
            if scene == 'router_system':
                if 'pending' in state:
                    response = state.pop('pending')
                else:
                    response = await completion(**kwargs)
                state['router_kwargs'] = kwargs
                return _split(response, state)
            return await completion(**kwargs)
        body = json.loads(kwargs['messages'][1]['content'])
        if 'previous_output' in body:
            # 原替身用第二个 Router 响应描述重填；保留其输入习惯。
            previous = deepcopy(state['router_kwargs'])
            from qa.migration_validation import validate_router_decision
            old_errors=validate_router_decision(json.dumps(state.get('full')), previous['extra_headers'].get('X-Halliday-Out-Language','zh-CN'),
                history_turns=len(body.get('reference_history', []))).errors
            reported_errors=old_errors or body['validation_errors']
            previous['messages'][1]['content'] = json.dumps({
                'original_question': body['original_question'],
                'first_decision': json.dumps(state.get('full'), ensure_ascii=False),
                'validation_errors': reported_errors,
                'validation_feedback': [{'code': code} for code in reported_errors],
            }, ensure_ascii=False)
            response = await completion(**previous)
            try:
                value = json.loads(response.choices[0].message.content or '')
            except (TypeError, ValueError):
                return response
            if value.get('intent') != state.get('intent'):
                state['pending'] = response
                return _reply('{"result":"not_mine"}')
            _split(response, state)
        return _reply(json.dumps({'result':'params','params':state.get('params', {})}, ensure_ascii=False))
    return adapted


def split_route(pick):
    state = {'pick': pick}

    @wraps(pick)
    async def adapted(*args, **kwargs):
        raw = pick(*args, **kwargs)
        if inspect.isawaitable(raw):
            raw = await raw
        state['pick_args'], state['pick_kwargs'] = args, kwargs
        _current.set(state)
        return _split(raw, state)
    return adapted


async def fill_route_fixture(capability, request, original, history_review=None):
    from dataclasses import replace
    from aegis_pa.qa.capabilities.base import ParamsResult
    from aegis_pa.qa.service.model_gateway import ModelContentError
    state = _current.get()
    if not state or 'params' not in state:
        return await original(capability, request, history_review)
    data = state['params']
    from pydantic import ValidationError
    try:
        params = capability.params_schema.model_validate(data)
        errors = capability.validate(params, request)
    except ValidationError:
        errors = ['schema_validation_error']
    if errors:
        args, kwargs = list(state['pick_args']), dict(state['pick_kwargs'])
        repair = {'previous_output':json.dumps(state['full'],ensure_ascii=False),'errors':errors}
        if len(args)>4:
            args[4]=repair
        else:
            kwargs['repair_context']=repair
        raw=state['pick'](*args,**kwargs)
        if inspect.isawaitable(raw):
            raw=await raw
        state.pop('params', None)
        _split(raw,state)
        if 'params' not in state:
            raise ModelContentError('参数重填未返回合法 JSON')
        data=state['params']
        try:
            params=capability.params_schema.model_validate(data)
        except ValidationError as exc:
            raise ModelContentError('schema_validation_error') from exc
        errors=capability.validate(params, replace(request, params_attempt=2))
    if errors:
        raise ModelContentError(','.join(errors))
    _current.set(None)
    return ParamsResult('params', params=params)


def split_summary(summarize):
    """新增显式 scene 由新能力测试核对，旧总结替身继续使用原参数签名。"""
    async def adapted(*args, **kwargs):
        kwargs.pop('scene', None)
        return await summarize(*args, **kwargs)
    return adapted
