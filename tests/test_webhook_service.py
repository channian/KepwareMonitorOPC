"""
針對 webhook_service.py 的 token 遮蔽測試。

背景：BodyTemplate 以 {{$token}} 帶入推播 token，送出的 Body 因此含有真實 token。
這段文字曾經會原樣寫進：資料庫 webhook_log.request_body、INFO 等級的 log、
以及網頁「測試推播」回傳給管理員的畫面。這裡確認每一條路徑都已遮蔽。
"""
import json
import logging
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webhook_service import WebhookService

TOKEN = "tok_SECRET_0123456789abcdef"
TEMPLATE = '{"token": "{{$token}}", "push_para": {"message": "{{$message}}"}}'


def _service(token=TOKEN, template=TEMPLATE):
    return WebhookService(url="https://push.example.com/api", token=token,
                          body_template=template, enable=True, timeout=3,
                          verify_ssl=False, use_proxy=False)


def _ok_response():
    resp = MagicMock()
    resp.status_code = 200
    resp.text = '{"status": true}'
    resp.json.return_value = {"status": True}
    resp.headers = {}
    return resp


class TestMaskSecret:
    def test_masks_plain_token(self):
        svc = _service()
        assert TOKEN not in svc._mask_secret(f"before {TOKEN} after")
        assert "***" in svc._mask_secret(f"before {TOKEN} after")

    def test_masks_json_escaped_token(self):
        """token 含雙引號或反斜線時，範本渲染會做 JSON 跳脫，兩種寫法都要遮。"""
        token = 'ab"cd\\efgh'
        svc = _service(token=token)
        escaped = json.dumps(token)[1:-1]
        assert escaped != token
        masked = svc._mask_secret(f"x {escaped} y {token} z")
        assert escaped not in masked and token not in masked

    def test_short_token_is_not_masked_to_avoid_wiping_normal_text(self):
        svc = _service(token="1")
        assert svc._mask_secret("共 1 台、第 1 筆") == "共 1 台、第 1 筆"

    def test_empty_inputs_are_safe(self):
        svc = _service(token="")
        assert svc._mask_secret("abc") == "abc"
        assert _service()._mask_secret("") == ""
        assert _service()._mask_secret(None) is None


class TestTokenNeverLeaks:
    def _run_send(self, caplog):
        svc = _service()
        db = MagicMock()
        variables = {"message": "[異常] 水塔液位計"}
        with patch("webhook_service.requests.post", return_value=_ok_response()) as post, \
                caplog.at_level(logging.DEBUG):
            svc.send(variables, db_service=db, server_name="kepware_a",
                     device_name="水塔液位計")
        return svc, db, post

    def test_request_actually_carries_the_real_token(self, caplog):
        """遮蔽只能影響「紀錄」，真正送出去的請求必須仍帶真實 token，否則推播會失敗。"""
        _, _, post = self._run_send(caplog)
        sent = post.call_args.kwargs["data"].decode("utf-8")
        assert TOKEN in sent

    def test_database_record_does_not_contain_token(self, caplog):
        _, db, _ = self._run_send(caplog)
        kwargs = db.write_webhook_log.call_args.kwargs
        assert TOKEN not in kwargs["request_body"]
        assert "***" in kwargs["request_body"]
        assert TOKEN not in kwargs["url"]

    def test_log_output_does_not_contain_token(self, caplog):
        self._run_send(caplog)
        assert TOKEN not in caplog.text

    def test_template_parse_failure_log_does_not_contain_token(self, caplog):
        broken = '{"token": "{{$token}}", '   # 非合法 JSON
        svc = _service(template=broken)
        with patch("webhook_service.requests.post", return_value=_ok_response()), \
                caplog.at_level(logging.DEBUG):
            svc.send({"message": "x"}, db_service=MagicMock())
        assert TOKEN not in caplog.text

    def test_test_send_result_shown_to_admin_does_not_contain_token(self):
        svc = _service()
        with patch("webhook_service.requests.post", return_value=_ok_response()):
            ok, detail = svc.test_send()
        assert ok is True
        assert TOKEN not in detail
        assert "***" in detail
