# Parity with LiteLLM 1.115.1

`tests/parity.py` sends the same requests through LiteLLM 1.115.1 and bloodgate, against the same
mock provider, and compares the normalized replies field by field. Ids, timestamps, and the mock's
per-chunk send times are removed before comparing. Any difference that is not listed below fails
the test.

## Cases compared

| Case | Path | What is compared |
|---|---|---|
| `chat` | chat completions, OpenAI-format upstream | role, content, finish reason, token counts |
| `chat_stream_no_usage`, `chat_stream_usage` | the same, streamed, with and without `stream_options.include_usage` | text, finish reasons, `[DONE]`, the usage chunk and its `choices` |
| `claude_chat` | chat completions translated to an Anthropic upstream | as `chat` |
| `claude_stream_no_usage`, `claude_stream_usage` | the same, streamed | as the streamed cases |
| `messages`, `messages_stream` | `/v1/messages` relayed to an Anthropic upstream | text, stop reason, token counts, the event sequence |
| `unknown_model`, `bad_key` | error replies | status and whether an error message is present |

## Intended differences

| Case | LiteLLM | bloodgate | Why |
|---|---|---|---|
| Unknown model | 400 | 404 | The model is a resource the server does not have. bloodgate keeps 400 for malformed requests |

## Checked and not different

The plan expected one more difference: LiteLLM issue
[28735](https://github.com/BerriAI/litellm/issues/28735), a usage chunk the client did not ask
for. It did not appear with LiteLLM 1.115.1 against our mock, on either the relayed or the
translated path, so it is not listed as a difference. Both gateways send the usage chunk only when
asked, with `choices: []`.

## Not compared yet

Tool calls, images, and reasoning content are covered by the golden tests in
`core/golden_tests.blood`, but not by parity, because the mock never returns them.
