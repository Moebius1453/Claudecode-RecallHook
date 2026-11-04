""

import json
import pathlib
from unittest.mock import patch
from io import BytesIO
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

import screen
from memlib import llm


def run_tests():
    data = {"classification": "fact", "topic": "路径", "summary": r"D:\Tookit\Datasheets"}
    valid = json.dumps(data, ensure_ascii=False)
    assert llm.extract_json(valid) == data
    assert llm.extract_json("```json\n" + valid + "\n```") == data
    assert llm.extract_json("说明：" + valid + "结束") == data
    invalid = r'{"classification":"fact","summary":"D:\Tookit\Datasheets"}'
    assert llm.extract_json(invalid) is None
    assert "Invalid \\escape" in llm.json_failure_reason(invalid)
    truncated = '{"classification":"fact","summary":"未闭合'
    assert llm.extract_json(truncated) is None
    assert "Unterminated string" in llm.json_failure_reason(truncated)
    assert llm.json_failure_reason("说明文字") == "missing_object"
    assert llm.json_failure_reason("") == "empty"
    secret = invalid.replace("Datasheets", "SYNTHETIC_SECRET")
    reason = screen.parse_reply(llm.JsonReply("malformed", None, secret))[2]
    assert "SYNTHETIC_SECRET" not in reason and "D:" not in reason
    assert screen.parse_reply(llm.JsonReply("ok", None, ""))[1] is None
    for key in ("topic", "summary", "why"):
        malformed = dict(data, **{key: ["不应强转字符串"]})
        assert screen.parse_reply(llm.JsonReply("ok", malformed, ""))[2] == f"malformed:field_type:{key}"
    assert screen.parse_reply(llm.JsonReply("ok", {"classification": []}, ""))[1] is None
    assert screen.parse_reply(llm.JsonReply("ok", {"classification": "discard"}, ""))[0] == "discard"
    client = llm.LlamaClient("http://unused.invalid")
    for finish, raw, expected_kind in (("stop", valid, "ok"),
                                       (None, valid, "ok"),
                                       ("length", truncated, "malformed"),
                                       ("length", valid, "malformed"),
                                       ("length", "", "malformed"),
                                       ("stop", invalid, "malformed")):
        body = {"choices": [{"message": {"content": raw}, "finish_reason": finish}]}
        response = BytesIO(json.dumps(body).encode("utf-8"))
        with patch.object(llm.urllib.request, "urlopen", return_value=response) as request:
            reply = client.chat_json_reply("合成测试")
            assert request.call_count == 1
        assert reply.kind == expected_kind and reply.finish_reason == finish
        if finish == "length":
            assert reply.data is None
            assert screen.parse_reply(reply)[2] == "truncated:finish_reason=length"
    for schema in (None, screen.CARD_SCHEMA):
        body = {"choices": [{"message": {"content": valid}, "finish_reason": "stop"}]}
        with patch.object(llm.urllib.request, "urlopen",
                          return_value=BytesIO(json.dumps(body).encode())) as request:
            client.chat_json_reply("合成测试", schema=schema)
            payload = json.loads(request.call_args.args[0].data)
            if schema is None:
                assert "response_format" not in payload
            else:
                assert payload["response_format"] == {"type": "json_object", "schema": schema}
    with patch.object(llm.urllib.request, "urlopen", side_effect=OSError("合成服务拒绝")) as request:
        try:
            client.chat_json_reply("合成测试", schema=screen.CARD_SCHEMA)
        except OSError:
            pass
        else:
            raise AssertionError("服务拒绝应向调用方报告")
        assert request.call_count == 1
    with patch.object(client, "_chat_response", return_value=("普通字符串", "stop")):
        assert client.chat("测试") == "普通字符串"
    print("PASS 合法路径、围栏、解释、非法转义、截断、字段类型及诊断不含响应正文")


if __name__ == "__main__":
    run_tests()
