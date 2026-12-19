"""固定基线实际请求字节，保护 Chat 字段顺序及 extra_body 的覆盖语义。"""

import json

import httpx

from src.core.llm_models.openai import OpenAiChatProvider


async def test_chat_request_bytes_unchanged(monkeypatch):
    original = httpx.AsyncClient
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, text='data: [DONE]\n\n')

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=transport, **kw))
    client = OpenAiChatProvider(
        'https://example.invalid/v1', 'fake', 'original',
        extra_body={'model': 'override', 'temperature': 0.7, 'max_tokens': 99, 'custom': True},
    )
    chunks = [chunk async for chunk in client.stream(
        [{'role': 'user', 'content': 'hello'}], temperature=0.3, max_tokens=80,
        response_format={'type': 'json_object'},
        tools=[{'type': 'function', 'function': {'name': 'send'}}],
    )]
    assert chunks == []
    assert requests[0].content == (
        b'{"model":"override","messages":[{"role":"user","content":"hello"}],'
        b'"stream":true,"stream_options":{"include_usage":true},'
        b'"temperature":0.7,"max_tokens":80,"custom":true,'
        b'"response_format":{"type":"json_object"},'
        b'"tools":[{"type":"function","function":{"name":"send"}}]}'
    )


async def test_required_choice_is_scoped_to_decision_requests(monkeypatch):
    """两种接口只在决策携带工具时要求调用，尊重显式的渠道设置。"""
    original = httpx.AsyncClient
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        if request.url.path.endswith('/responses'):
            return httpx.Response(200, text='data: {"type":"response.completed"}\n\n')
        return httpx.Response(200, text='data: [DONE]\n\n')

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=transport, **kw))
    for api_format in ('openai', 'responses'):
        for extra in ({}, {'tool_choice': 'auto'}):
            client = OpenAiChatProvider(
                'https://example.invalid/v1', 'fake', 'original',
                require_tool_call=True, api_format=api_format, extra_body=extra,
            )
            async for _ in client.stream(
                [{'role': 'user', 'content': '在吗'}],
                tools=[{'type': 'function', 'function': {'name': 'reply'}}],
            ):
                pass
            assert bodies[-1]['tool_choice'] == extra.get('tool_choice', 'required')
