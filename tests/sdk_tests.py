"""Official client library tests, run through tests/itest.py --sdk openai|anthropic.

They need the SDKs installed in bench/.venv (uv pip install openai anthropic).
"""
from __future__ import annotations

import json

import itest as T


def _openai(c: T.Ctx, cfg: str):
    import openai
    g = c.gate(cfg)
    return openai, openai.OpenAI(base_url=f"http://127.0.0.1:{g.port}/v1", api_key=c.master, max_retries=0), g


def openai_chat_and_stream_relay(c: T.Ctx):
    _, cl, _ = _openai(c, T.config(c.mock(chunks=5, interval="5ms")))
    r = cl.chat.completions.create(model="mock", messages=[{"role": "user", "content": "hi"}])
    assert r.choices[0].message.content == "ok" and r.usage.total_tokens == 12
    chunks = list(cl.chat.completions.create(model="mock", messages=[{"role": "user", "content": "hi"}], stream=True,
                                             stream_options={"include_usage": True}))
    assert sum(1 for ch in chunks if ch.choices and ch.choices[0].delta.content) == 5
    assert chunks[-1].usage.completion_tokens == 5 and chunks[-1].choices == []


def openai_chat_and_stream_translated_to_anthropic(c: T.Ctx):
    _, cl, _ = _openai(c, T.anthropic_config(c.mock(chunks=5, interval="5ms")))
    r = cl.chat.completions.create(model="claude", messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}], max_tokens=20)
    assert r.choices[0].message.content == "ok" and r.choices[0].finish_reason == "stop" and r.usage.prompt_tokens == 10
    text = ""
    finish = []
    for ch in cl.chat.completions.create(model="claude", messages=[{"role": "user", "content": "hi"}], stream=True):
        if ch.choices:
            text += ch.choices[0].delta.content or ""
            if ch.choices[0].finish_reason:
                finish.append(ch.choices[0].finish_reason)
    assert text.count("ts:") == 5 and finish == ["stop"], (text, finish)


def openai_errors_raise_the_right_exceptions(c: T.Ctx):
    openai, cl, g = _openai(c, T.config(c.mock()))
    bad = openai.OpenAI(base_url=f"http://127.0.0.1:{g.port}/v1", api_key="sk-wrong", max_retries=0)
    for fn, exc in ((lambda: bad.chat.completions.create(model="mock", messages=[]), openai.AuthenticationError),
                    (lambda: cl.chat.completions.create(model="nope", messages=[]), openai.NotFoundError)):
        try:
            fn()
        except exc:
            continue
        raise AssertionError(f"expected {exc.__name__}")


def openai_rate_limit_is_a_429(c: T.Ctx):
    import openai
    m = c.mock()
    extra = ("  - model_name: limited\n"
             f"    litellm_params: {{ model: openai/mock-429, api_base: \"http://localhost:{m.port}/v1\" }}\n")
    g = c.gate(T.config(m, extra_models=extra))
    cl = openai.OpenAI(base_url=f"http://127.0.0.1:{g.port}/v1", api_key=c.master, max_retries=0)
    try:
        cl.chat.completions.create(model="limited", messages=[{"role": "user", "content": "hi"}])
    except openai.RateLimitError as e:
        assert e.response.headers.get("retry-after"), "429 without Retry-After"
        return
    raise AssertionError("expected RateLimitError")


def openai_models_and_embeddings(c: T.Ctx):
    _, cl, _ = _openai(c, T.config(c.mock()))
    assert sorted(m.id for m in cl.models.list()) == ["mock", "other"]
    e = cl.embeddings.create(model="mock", input="hi")
    assert e.data[0].embedding == [0.1, 0.2, 0.3]


def _anthropic(c: T.Ctx, m: T.Mock):
    import anthropic
    g = c.gate(T.anthropic_config(m))
    return anthropic, anthropic.Anthropic(base_url=f"http://127.0.0.1:{g.port}", api_key=c.master, max_retries=0), g


def anthropic_messages_and_stream(c: T.Ctx):
    _, cl, _ = _anthropic(c, c.mock(chunks=5, interval="5ms"))
    r = cl.messages.create(model="claude", max_tokens=20, messages=[{"role": "user", "content": "hi"}])
    assert r.content[0].text == "ok" and r.usage.output_tokens == 2 and r.stop_reason == "end_turn"
    with cl.messages.stream(model="claude", max_tokens=20, messages=[{"role": "user", "content": "hi"}]) as s:
        text = "".join(s.text_stream)
        final = s.get_final_message()
    assert text.count("ts:") == 5 and final.usage.output_tokens == 5, (text, final.usage)


def anthropic_tools_reach_the_upstream_unchanged(c: T.Ctx):
    m = c.mock()
    _, cl, _ = _anthropic(c, m)
    tools = [{"name": "get_weather", "description": "Weather for a city",
              "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}]
    cl.messages.create(model="claude", max_tokens=20, tools=tools, tool_choice={"type": "auto"},
                       messages=[{"role": "user", "content": "weather in Oslo?"}])
    sent = json.loads(m.get("/_mock/last")["body"])
    assert sent["tools"] == tools and sent["tool_choice"] == {"type": "auto"} and sent["model"] == "claude-mock", sent


def anthropic_errors_raise_the_right_exceptions(c: T.Ctx):
    anthropic, cl, g = _anthropic(c, c.mock())
    bad = anthropic.Anthropic(base_url=f"http://127.0.0.1:{g.port}", api_key="sk-wrong", max_retries=0)
    try:
        bad.messages.create(model="claude", max_tokens=5, messages=[{"role": "user", "content": "hi"}])
        raise AssertionError("expected AuthenticationError")
    except anthropic.AuthenticationError as e:
        assert e.body["type"] == "error", e.body
    try:
        cl.messages.create(model="nope", max_tokens=5, messages=[{"role": "user", "content": "hi"}])
        raise AssertionError("expected NotFoundError")
    except anthropic.NotFoundError:
        pass


def cases(name: str):
    pick = {"openai": [openai_chat_and_stream_relay, openai_chat_and_stream_translated_to_anthropic,
                       openai_errors_raise_the_right_exceptions, openai_rate_limit_is_a_429, openai_models_and_embeddings],
            "anthropic": [anthropic_messages_and_stream, anthropic_tools_reach_the_upstream_unchanged,
                          anthropic_errors_raise_the_right_exceptions]}
    return [(f.__name__, f) for f in pick.get(name, [])]
