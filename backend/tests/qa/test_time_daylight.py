from qa.model_fixtures import split_summary
"""昼夜合同→第三方日出日落→确定性回答；禁止摘要/语种模型参与。"""

from qa.finish_support import _finish as finish_answer
from qa.finish_support import legacy_decision_to_pick
from aegis_pa.qa.capabilities.common import summary as common_summary
from aegis_pa.qa.capabilities.common import postprocess
import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from aegis_pa.qa.capabilities.timeweather import time_weather as capability

from qa.migration_validation import validate_router_decision
from aegis_pa.qa.capabilities.timeweather.templates import render_time

SYDNEY = ZoneInfo('Australia/Sydney')
NOW = datetime(2026, 9, 15, 16, 56, tzinfo=SYDNEY)
REF = {'type': 'named', 'location': 'Sydney,AU', 'display_name': 'Sydney'}
SOLAR = {'sunrise': '2026-09-15T06:00:00+10:00', 'sunset': '2026-09-15T18:00:00+10:00'}


def decision(fields=None, **extra):
    return dict(intent='time', route='time', freshness='current', data_dependency='public',
                operation='current_time', target_location=REF,
                requested_fields=fields or ['daylight', 'time'], answer_language='en-US') | extra


def arguments(value=None, language='en-US'):
    validation = validate_router_decision(json.dumps(value or decision()), language)
    assert not validation.errors, validation.errors
    return legacy_decision_to_pick(validation.decision, language)[1]


def weather_raw(solar=SOLAR):
    return {'coord': {'lat': -33.86785, 'lon': 151.20732}, 'timezone': 36000,
            'dt': int(NOW.timestamp()), 'weather': [{'description': 'clear sky'}],
            'main': {'temp': 20}, 'sys': {k: int(datetime.fromisoformat(v).timestamp()) for k,v in solar.items()}}


@pytest.mark.parametrize('hour,minute,status', [(5,59,'night'), (6,0,'day'), (16,56,'day'), (17,59,'day'), (18,0,'night'), (23,59,'night')])
def test_solar_boundaries(hour, minute, status):
    result = capability._daylight_at(NOW.replace(hour=hour, minute=minute), SOLAR)
    assert result['status'] == status


@pytest.mark.parametrize('solar', [{}, {'sunrise': SOLAR['sunrise']},
    {**SOLAR, 'sunset': None}, {**SOLAR, 'sunrise': 'bad'},
    {**SOLAR, 'sunrise': '2026-09-15T06:00:00'},
    {**SOLAR, 'sunset': SOLAR['sunrise']},
    {'sunrise': SOLAR['sunset'], 'sunset': SOLAR['sunrise']},
    {k:v.replace('09-15','09-14') for k,v in SOLAR.items()}])
def test_missing_stale_or_polar_solar_times_are_unknown(solar):
    assert capability._daylight_at(NOW, solar)['status'] == 'unknown'


def test_local_day_not_utc_day():
    assert capability._daylight_at(NOW, {'sunrise':'2026-09-14T20:00:00+00:00', 'sunset':'2026-09-15T08:00:00+00:00'})['status'] == 'day'
    assert capability._daylight_at(NOW + timedelta(days=1), SOLAR)['status'] == 'unknown'


# 地名由填参直接写成目标语种（display_name），模板原样使用，不再经过翻译；西语按支持语种表用 es-US。
@pytest.mark.parametrize('lang,name,word', [('zh-CN','悉尼','白天'), ('en-US','Sydney','daytime'), ('es-US','Sídney','de día'), ('ja-JP','シドニー','昼間'), ('fr-FR','Sydney','jour')])
def test_full_execution_uses_template_without_model(monkeypatch, lang, name, word):
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=weather_raw())
    async def forbidden(*args, **kwargs):
        raise AssertionError('daylight must not call a summary or language model')
    monkeypatch.setattr(common_summary, "_summarize", split_summary(forbidden))
    # 模板答案直接交付：翻译压缩一步也不能被调用。
    monkeypatch.setattr(postprocess, "translate", forbidden)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            args = arguments(decision(['daylight'], target_location=REF | {'display_name':name}), lang)
            data = await capability._execute_time(**args, request_timezone=None, language=lang, now=NOW,
                                                  client=client, user_id='daylight-user', request_id='daylight-test')
            assert data['daylight']['status'] == 'day'
            assert data['time'] == '16:56'
            result = await finish_answer('daylight-test', 0, '白天还是晚上', 'summary', 'time', 'datetime', data, lang)
            assert word in result['answer'] and name in result['answer']
            assert result['route'] == 'time'
    asyncio.run(run())
    assert len(calls) == 1 and calls[0]['product'] == 'current_weather'
    assert calls[0]['userId'] == 'daylight-user'
    assert calls[0]['parameters']['latitude'] == pytest.approx(-33.86785, abs=.01)


@pytest.mark.parametrize('status_code,solar', [(503,SOLAR), (200,{}), (200,{k:v.replace('09-15','09-14') for k,v in SOLAR.items()})])
def test_daylight_failure_keeps_time_and_unknown(monkeypatch, status_code, solar):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(status_code,json=weather_raw(solar)))) as client:
            data = await capability._execute_time(**arguments(), request_timezone=None, language='en-US', now=NOW, client=client, user_id='daylight-user')
        assert data['time'] == '16:56'
        assert data['daylight']['status'] == 'unknown'
        assert 'cannot confirm' in render_time(data,'en-US')
        assert '无法确认' in render_time(data,'zh-CN')
    asyncio.run(run())


def test_plain_time_does_not_query_weather():
    def forbidden(request):
        raise AssertionError('ordinary named current time must not query weather')
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
            data = await capability._execute_time(**arguments(decision(['time'])), request_timezone=None, language='en-US', now=NOW, client=client)
            assert data['time'] == '16:56' and 'daylight' not in data
    asyncio.run(run())


def test_current_location_reuses_timezone_weather_response():
    calls=[]
    def handler(request):
        calls.append(request)
        return httpx.Response(200,json=weather_raw())
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            data=await capability._execute_time(**arguments(decision(target_location={'type':'request_timezone'})), request_timezone=None, language='en-US', now=NOW, client=client,user_id='daylight-user')
            assert data['daylight']['status']=='day' and data['time']=='16:56'
    asyncio.run(run())
    assert len(calls)==1


def test_fixed_offset_cannot_determine_solar_day():
    data=asyncio.run(capability._execute_time(**arguments(decision(target_location={'type':'fixed_offset','offset':'UTC+10:00'})),request_timezone=None,language='en-US',now=NOW))
    assert data['daylight']['status']=='unknown'


def test_non_current_daylight_rejected():
    value=decision(operation='calendar_dates',date_expressions=[{'type':'current'}])
    assert 'requested_fields_conflict' in validate_router_decision(json.dumps(value),'en-US').errors


def test_multi_city_preserves_individual_status_and_partial_failure(monkeypatch):
    async def weather(lon,lat,location,*args,**kwargs):
        if location=='New York City,US':raise capability.TimeWeatherError('UPSTREAM_ERROR')
        return {'weather':SOLAR}
    monkeypatch.setattr(capability,'get_weather',weather)
    value=decision();del value['target_location']
    value['target_locations']=[REF,{'type':'named','location':'New York City,US','display_name':'New York'}]
    data=asyncio.run(capability._execute_time(**arguments(value),request_timezone=None,language='en-US',now=NOW))
    assert [r['daylight']['status'] for r in data['results']]==['day','unknown']
    assert 'daytime in Sydney' in render_time(data,'en-US')
    assert 'cannot confirm' in render_time(data,'en-US')
