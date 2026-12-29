"""免费额度耗尽必须立即上报，不能在重试等待中被首字超时覆盖。"""

from typing import Any, Dict, List

import json

import httpx
import pytest

from src.core.config.schema import ModelCandidate
from src.core.llm_models import openai as openai_module
from src.core.llm_models import router as router_module
from src.core.llm_models.openai import LlmError, OpenAiChatProvider, error_hint
from src.core.llm_models.router import ModelRouter


_ERROR = {
    'code': 'AllocationQuota.FreeTierOnly',
    'message': 'Free quota exhausted. Disable the use free tier only mode.',
}


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    """保留真实 HTTP/SSE 解析，只替换传输层以避免访问外部服务。"""
    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        openai_module.httpx, 'AsyncClient',
        lambda **kwargs: client_class(transport=transport, **kwargs),
    )


@pytest.mark.parametrize('structured', [False, True])
@pytest.mark.parametrize('envelope', ['flat', 'nested', 'sse'])
async def test_free_quota_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, structured: bool, envelope: str,
) -> None:
    requests: List[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if envelope == 'sse':
            return httpx.Response(200, text='data: ' + json.dumps({'error': _ERROR}) + '\n\n')
        return httpx.Response(403, json=_ERROR if envelope == 'flat' else {'error': _ERROR})

    _install_transport(monkeypatch, respond)
    provider = OpenAiChatProvider(
        base_url='https://primary.example/v1', api_key='', model='test',
        max_retries=2, retry_interval_ms=0,
    )
    with pytest.raises(LlmError) as caught:
        _ = [chunk async for chunk in provider.stream(
            [], response_format={'type': 'json_object'} if structured else None,
        )]
    assert caught.value.kind == 'billing'
    assert 'Free quota exhausted' in str(caught.value)
    assert len(requests) == 1
    assert '免费额度' in error_hint(caught.value.kind)


@pytest.mark.parametrize('code', ['RateLimit', 'Throttling.RateQuota', ''])
async def test_temporary_rate_limit_still_retries(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    requests: List[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(429, json={'error': {'code': code, 'message': 'Too many requests'}})

    _install_transport(monkeypatch, respond)
    provider = OpenAiChatProvider(
        base_url='https://primary.example/v1', api_key='', model='test',
        max_retries=2, retry_interval_ms=0,
    )
    with pytest.raises(LlmError) as caught:
        _ = [chunk async for chunk in provider.stream([])]
    assert caught.value.kind == 'quota'
    assert len(requests) == 3


@pytest.mark.parametrize(('has_backup', 'status'), [(False, 403), (True, 403), (True, 429), (True, 503)])
async def test_router_preserves_free_quota_failure_before_deadline(
    monkeypatch: pytest.MonkeyPatch, has_backup: bool, status: int,
) -> None:
    """重试间隔长于首字窗口时，也必须保留账务错误并立即尝试备用。"""
    requests: List[str] = []
    attempts: List[Dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.host)
        if request.url.host == 'primary.example':
            return httpx.Response(status, json={'error': _ERROR} if status == 403 else {})
        delta = {'choices': [{'delta': {'content': '{"ok":true}'}}]}
        return httpx.Response(200, text='data: ' + json.dumps(delta) + '\n\ndata: [DONE]\n\n')

    _install_transport(monkeypatch, respond)
    monkeypatch.setattr(router_module, 'record_attempt', lambda **kwargs: attempts.append(kwargs))
    names = ['primary', 'backup'] if has_backup else ['primary']
    candidates = [ModelCandidate(
        name=name, provider=name, kind='openai', identifier='test',
        base_url=f'https://{name}.example/v1', api_key='',
        max_retries=2, retry_interval_ms=1_000,
    ) for name in names]
    router = ModelRouter('schedule', candidates, first_token_timeout_ms=100)
    stream = router.stream([], response_format={'type': 'json_object'})
    if has_backup:
        assert [chunk async for chunk in stream] == [{'text': '{"ok":true}'}]
    else:
        with pytest.raises(LlmError) as caught:
            _ = [chunk async for chunk in stream]
        assert caught.value.kind == 'billing'
        assert 'AllocationQuota.FreeTierOnly' in str(caught.value)
    assert requests == [f'{name}.example' for name in names]
    assert len(attempts) == 1
    assert attempts[0]['error_kind'] == {403: 'billing', 429: 'quota', 503: 'network'}[status]
    if status == 403:
        assert 'AllocationQuota.FreeTierOnly' in attempts[0]['message']


@pytest.mark.parametrize('api_format', ['openai', 'responses'])
@pytest.mark.parametrize('sse', [False, True])
async def test_insufficient_account_skips_other_families_without_retry(
    monkeypatch: pytest.MonkeyPatch, api_format: str, sse: bool,
) -> None:
    """同一账户的多个模型只尝试一次，跨厂商同名模型仍然有机会成功。"""
    requested: List[str] = []
    attempts: List[Dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.host)
        if request.url.host == 'main.example':
            error = {'error': {'code': 'insufficient_user_quota', 'message': '用户额度不足'}}
            if sse:
                return httpx.Response(200, text='data: ' + json.dumps(error) + '\n\n')
            return httpx.Response(403, json=error)
        delta = {'choices': [{'delta': {'content': '已切换'}}]}
        return httpx.Response(200, text='data: ' + json.dumps(delta) + '\n\ndata: [DONE]\n\n')

    _install_transport(monkeypatch, respond)
    monkeypatch.setattr(router_module, 'record_attempt', lambda **kwargs: attempts.append(kwargs))
    candidates = [ModelCandidate(
        name=f'{provider}-{model}', provider=provider, kind='openai', identifier=model,
        api_format=api_format if provider == 'main' else 'openai',
        base_url=f'https://{provider}.example/v1', api_key='',
        max_retries=2, retry_interval_ms=10_000,
    ) for provider, model in (('main', 'alpha'), ('main', 'beta'), ('other', 'beta'))]
    router = ModelRouter('replyer', candidates, first_token_timeout_ms=200)
    assert [chunk async for chunk in router.stream([])] == [{'text': '已切换'}]
    assert requested == ['main.example', 'other.example']
    assert [attempt['error_kind'] for attempt in attempts] == ['billing']
    assert router.order()[0].provider == 'other'


async def test_non_stream_account_failure_is_distinct_from_model_free_tier() -> None:
    candidates = [ModelCandidate(
        name=name, provider=provider, kind='openai', identifier=name,
        base_url=f'https://{provider}.example/v1', api_key='',
    ) for name, provider in (('alpha', 'main'), ('beta', 'main'), ('gamma', 'other'))]
    for code, expected in [('insufficient_user_quota', 'gamma'), ('AllocationQuota.FreeTierOnly', 'beta')]:
        async def call(candidate: ModelCandidate) -> str:
            if candidate.name == 'alpha':
                raise LlmError('billing', '余额不足', code=code)
            return candidate.name

        assert await ModelRouter('embedding', candidates).run(call) == expected
