"""「授权订单相关操作」须识别为写入授权（lease_held 收口已由 #164 覆盖）。"""

from __future__ import annotations

from django.test import SimpleTestCase

from orchestrator_integration.builtin_tools.skill_tools import detect_user_write_approval


class WriteAuthOrderOperationsTests(SimpleTestCase):
    def test_write_auth_order_operations(self):
        msg = "继续流程，授权订单相关操作，若登录需输入验证码即截图给我"
        self.assertTrue(detect_user_write_approval(msg), msg)
        self.assertFalse(detect_user_write_approval("继续"))
        self.assertFalse(detect_user_write_approval("先不要授权订单操作"))
        self.assertTrue(detect_user_write_approval("授权修改并保存"))
