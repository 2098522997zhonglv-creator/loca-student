import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).with_name("loca_stude_tools.py")
MODULE_SPEC = importlib.util.spec_from_file_location("loca_stude_tools_under_test", MODULE_PATH)
loca_stude_tools = importlib.util.module_from_spec(MODULE_SPEC)
assert MODULE_SPEC and MODULE_SPEC.loader
if "requests" not in sys.modules:
    requests_stub = types.ModuleType("requests")
    requests_stub.get = lambda *args, **kwargs: None
    requests_stub.post = lambda *args, **kwargs: None
    requests_stub.patch = lambda *args, **kwargs: None
    requests_stub.delete = lambda *args, **kwargs: None
    sys.modules["requests"] = requests_stub
MODULE_SPEC.loader.exec_module(loca_stude_tools)


class _DummyResponse:
    status_code = 200
    headers = {}
    text = ""
    content = b""

    def raise_for_status(self):
        return None


class _JsonResponse(_DummyResponse):
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.headers = {"Content-Type": "application/json"}
        self.text = ""
        self.content = b"{}"

    def json(self):
        return self.payload


class _BinaryResponse(_DummyResponse):
    def __init__(self, payload: bytes, headers=None):
        self.payload = payload
        self.headers = headers or {}
        self.text = payload.decode("utf-8", errors="replace")
        self.content = payload

    def iter_content(self, chunk_size=8192):
        yield self.payload


class LocaStudeToolsScreenshotResolutionTests(unittest.TestCase):
    def _write_file(self, file_path: str):
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "wb") as f:
            f.write(b"fake-png")

    @patch.object(loca_stude_tools.requests, "post", return_value=_DummyResponse())
    def test_upload_screenshot_falls_back_to_tmp_screenshots(self, mock_post):
        with tempfile.TemporaryDirectory() as temp_root:
            screenshot_dir = os.path.join(temp_root, "skill_runtime", "screenshots", "3", "163")
            tmpdir = os.path.join(temp_root, "tmp")
            fallback_file = os.path.join(tmpdir, "screenshots", "step1.png")
            self._write_file(fallback_file)

            with patch.dict(
                os.environ,
                {"SCREENSHOT_DIR": screenshot_dir, "TMPDIR": tmpdir},
                clear=False,
            ):
                result = loca_stude_tools.upload_screenshot(3, 163, "step1.png", "登录截图")

        self.assertEqual(result, {"message": "截图 '登录截图' 上传成功"})
        mock_post.assert_called_once()

    @patch.object(loca_stude_tools.requests, "post", return_value=_DummyResponse())
    def test_upload_screenshots_falls_back_by_basename_for_missing_screen_dir_path(self, mock_post):
        with tempfile.TemporaryDirectory() as temp_root:
            screenshot_dir = os.path.join(temp_root, "skill_runtime", "screenshots", "3", "163")
            os.makedirs(screenshot_dir, exist_ok=True)
            tmpdir = os.path.join(temp_root, "tmp")
            self._write_file(os.path.join(tmpdir, "screenshots", "step1.png"))
            self._write_file(os.path.join(tmpdir, "screenshots", "step2.png"))

            stale_path_1 = os.path.join(screenshot_dir, "step1.png")
            stale_path_2 = os.path.join(screenshot_dir, "step2.png")
            with patch.dict(
                os.environ,
                {"SCREENSHOT_DIR": screenshot_dir, "TMPDIR": tmpdir},
                clear=False,
            ):
                result = loca_stude_tools.upload_screenshots(
                    3,
                    163,
                    f"{stale_path_1},{stale_path_2}",
                    "登录功能测试截图",
                )

        self.assertEqual(result, {"message": "成功上传 2 张截图"})
        mock_post.assert_called_once()

    def test_upload_screenshot_missing_error_lists_searched_dirs(self):
        with tempfile.TemporaryDirectory() as temp_root:
            screenshot_dir = os.path.join(temp_root, "skill_runtime", "screenshots", "3", "163")
            tmpdir = os.path.join(temp_root, "tmp")

            with patch.dict(
                os.environ,
                {"SCREENSHOT_DIR": screenshot_dir, "TMPDIR": tmpdir},
                clear=False,
            ):
                result = loca_stude_tools.upload_screenshot(3, 163, "missing.png", "缺失截图")

        self.assertIn("文件不存在: missing.png", result["error"])
        self.assertIn("已搜索目录", result["error"])
        self.assertIn(screenshot_dir, result["error"])
        self.assertIn(os.path.join(tmpdir, "screenshots"), result["error"])


class LocaStudeToolsAddModuleTests(unittest.TestCase):
    @patch.object(loca_stude_tools.requests, "post")
    def test_add_module_success(self, mock_post):
        class MockResponse:
            def raise_for_status(self):
                pass
            def json(self):
                return {
                    "code": 201,
                    "data": {
                        "id": 42,
                        "name": "新模块"
                    }
                }
        mock_post.return_value = MockResponse()

        result = loca_stude_tools.add_module(project_id=1, name="新模块", parent_id=10)
        self.assertEqual(result["message"], "保存成功")
        self.assertEqual(result["module"]["id"], 42)
        self.assertEqual(result["module"]["name"], "新模块")

        mock_post.assert_called_once_with(
            f"{loca_stude_tools.BASE_URL}/api/projects/1/testcase-modules/",
            headers=loca_stude_tools.HEADERS,
            json={"name": "新模块", "parent": 10}
        )

    @patch.object(loca_stude_tools.requests, "post")
    def test_add_module_failure(self, mock_post):
        class MockResponse:
            def raise_for_status(self):
                pass
            def json(self):
                return {
                    "code": 400,
                    "message": "创建失败"
                }
        mock_post.return_value = MockResponse()

        result = loca_stude_tools.add_module(project_id=1, name="新模块")
        self.assertEqual(result["message"], "保存失败")
        self.assertEqual(result["response"]["code"], 400)


class LocaStudeToolsFileManagementTests(unittest.TestCase):
    @patch.object(loca_stude_tools.requests, "get", return_value=_JsonResponse({"count": 1, "results": [{"id": 8}]}))
    def test_list_files_passes_filters(self, mock_get):
        result = loca_stude_tools.list_files(
            project_id=1,
            page=2,
            page_size=50,
            search="需求",
            status="available",
            extension=".docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ordering="original_name",
            fetch_all=False,
        )

        self.assertEqual(result["count"], 1)
        mock_get.assert_called_once_with(
            f"{loca_stude_tools.BASE_URL}/api/projects/1/files/",
            headers=loca_stude_tools.HEADERS,
            params={
                "search": "需求",
                "status": "available",
                "extension": ".docx",
                "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "ordering": "original_name",
                "page": 2,
                "page_size": 50,
            },
        )

    @patch.object(loca_stude_tools.requests, "post", return_value=_JsonResponse({"file_id": 8, "name": "需求.txt"}, 201))
    def test_upload_file_uses_multipart_files_field(self, mock_post):
        with tempfile.TemporaryDirectory() as temp_root:
            file_path = os.path.join(temp_root, "需求.txt")
            with open(file_path, "wb") as f:
                f.write(b"# doc")

            result = loca_stude_tools.upload_files(1, file_path)

        self.assertEqual(result["file_id"], 8)
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], f"{loca_stude_tools.BASE_URL}/api/projects/1/files/")
        self.assertEqual(kwargs["headers"], loca_stude_tools.HEADERS)
        self.assertEqual(kwargs["files"][0][0], "files")
        self.assertEqual(kwargs["files"][0][1][0], "需求.txt")
        self.assertEqual(kwargs["files"][0][1][2], "text/plain")

    @patch.object(loca_stude_tools.requests, "post", return_value=_JsonResponse({"valid": True, "files": []}))
    def test_validate_files_parses_csv_ids(self, mock_post):
        result = loca_stude_tools.validate_files(1, "8, 9,8")

        self.assertEqual(result, {"valid": True, "files": []})
        mock_post.assert_called_once_with(
            f"{loca_stude_tools.BASE_URL}/api/projects/1/files/validate/",
            headers=loca_stude_tools.HEADERS,
            json={"file_ids": [8, 9]},
        )

    @patch.object(
        loca_stude_tools.requests,
        "post",
        return_value=_JsonResponse({"auto_delete_on_unbind": True, "auto_delete_zero_refs": False}),
    )
    def test_update_file_settings_parses_bool_values(self, mock_post):
        result = loca_stude_tools.update_file_settings(1, "true", "false")

        self.assertTrue(result["auto_delete_on_unbind"])
        self.assertFalse(result["auto_delete_zero_refs"])
        mock_post.assert_called_once_with(
            f"{loca_stude_tools.BASE_URL}/api/projects/1/files/settings/",
            headers=loca_stude_tools.HEADERS,
            json={"auto_delete_on_unbind": True, "auto_delete_zero_refs": False},
        )

    @patch.object(loca_stude_tools.requests, "delete")
    def test_delete_file_handles_204(self, mock_delete):
        mock_delete.return_value = _JsonResponse({}, 204)

        result = loca_stude_tools.delete_file(1, 8)

        self.assertTrue(result["success"])
        mock_delete.assert_called_once_with(
            f"{loca_stude_tools.BASE_URL}/api/projects/1/files/8/",
            headers=loca_stude_tools.HEADERS,
        )

    @patch.object(loca_stude_tools.requests, "get")
    def test_download_file_saves_response_content(self, mock_get):
        mock_get.return_value = _BinaryResponse(
            b"hello",
            {
                "Content-Type": "text/plain",
                "Content-Disposition": 'attachment; filename="hello.txt"',
            },
        )
        with tempfile.TemporaryDirectory() as temp_root:
            result = loca_stude_tools.download_file(1, 8, output_dir=temp_root)
            saved_path = result["output_path"]
            with open(saved_path, "rb") as f:
                content = f.read()

        self.assertEqual(content, b"hello")
        self.assertTrue(saved_path.endswith("hello.txt"))
        mock_get.assert_called_once_with(
            f"{loca_stude_tools.BASE_URL}/api/projects/1/files/8/download/",
            headers=loca_stude_tools.HEADERS,
            stream=True,
        )


class LocaStudeToolsListPagingTests(unittest.TestCase):
    def test_limit_above_page_size_fetches_next_page(self):
        pages = {
            1: {
                "count": 32,
                "results": [{"id": i, "name": f"c{i}"} for i in range(32, 12, -1)],
            },
            2: {
                "count": 32,
                "results": [{"id": i, "name": f"c{i}"} for i in range(12, 0, -1)],
            },
        }

        def _get(url, headers=None):
            page = 1
            if "page=2" in url:
                page = 2
            return _JsonResponse(pages[page])

        with patch.object(loca_stude_tools.requests, "get", side_effect=_get):
            result = loca_stude_tools.get_testcases(
                1, 2, page_size=20, ordering="-id", limit=21
            )
        self.assertEqual(len(result["cases"]), 21)
        self.assertEqual(result["total"], 32)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["returned_ids"][0], 32)
        self.assertEqual(result["returned_ids"][-1], 12)

    def _paged_get(self, rows, page_size=20):
        def _get(url, headers=None):
            page = 1
            match = __import__("re").search(r"page=(\d+)", url or "")
            if match:
                page = int(match.group(1))
            start = (page - 1) * page_size
            chunk = rows[start : start + page_size]
            return _JsonResponse({"count": len(rows), "results": chunk})

        return _get

    def test_size_and_order_matrix(self):
        asc = [{"id": i, "name": f"c{i}"} for i in range(1, 33)]
        desc = list(reversed(asc))
        with patch.object(
            loca_stude_tools.requests, "get", side_effect=self._paged_get([])
        ):
            empty = loca_stude_tools.get_testcases(
                1, 2, page_size=20, ordering="id", limit=3
            )
        self.assertEqual(empty["cases"], [])
        self.assertEqual(empty["total"], 0)

        cases = (
            (2, "id", asc, [1, 2]),
            (20, "-id", desc, list(range(32, 12, -1))),
            (21, "id", asc, list(range(1, 22))),
            (25, "-id", desc, list(range(32, 7, -1))),
        )
        for limit, ordering, rows, expect in cases:
            with self.subTest(limit=limit, ordering=ordering):
                with patch.object(
                    loca_stude_tools.requests, "get", side_effect=self._paged_get(rows)
                ):
                    result = loca_stude_tools.get_testcases(
                        1, 2, page_size=20, ordering=ordering, limit=limit
                    )
                self.assertEqual(result["returned_ids"], expect)
                self.assertEqual(result["total"], 32)
                self.assertFalse(result["truncated"])

    def test_level_filter_is_sent_before_paging(self):
        seen = []

        def _get(url, headers=None):
            seen.append(url)
            return _JsonResponse(
                {"count": 1, "results": [{"id": 4, "name": "p0", "level": "P0"}]}
            )

        with patch.object(loca_stude_tools.requests, "get", side_effect=_get):
            result = loca_stude_tools.get_testcases(
                1, 2, level="P0", ordering="id", limit=20
            )
        self.assertTrue(any("level=P0" in url for url in seen))
        self.assertEqual(result["returned_ids"], [4])

    def test_fetch_all_covers_257(self):
        rows = [{"id": i, "name": f"c{i}", "level": "P0"} for i in range(1, 258)]
        with patch.object(
            loca_stude_tools.requests, "get", side_effect=self._paged_get(rows)
        ):
            result = loca_stude_tools.get_testcases(
                1, 2, page_size=200, ordering="id", fetch_all=True
            )
        self.assertEqual(len(result["cases"]), 257)
        self.assertEqual(result["returned_ids"][0], 1)
        self.assertEqual(result["returned_ids"][-1], 257)
        self.assertFalse(result["truncated"])

    def test_default_pages_past_twenty(self):
        rows = [{"id": i, "name": f"c{i}"} for i in range(1, 33)]
        with patch.object(
            loca_stude_tools.requests, "get", side_effect=self._paged_get(rows)
        ):
            result = loca_stude_tools.get_testcases(1, 2, page_size=20)
        self.assertEqual(result["total"], 32)
        self.assertEqual(result["returned_ids"], list(range(1, 33)))
        self.assertFalse(result["truncated"])


class LocaStudeToolsModulePagingTests(unittest.TestCase):
    def _paged_get(self, rows, page_size=20):
        def _get(url, headers=None):
            page = 1
            match = __import__("re").search(r"page=(\d+)", url or "")
            if match:
                page = int(match.group(1))
            size = page_size
            size_match = __import__("re").search(r"page_size=(\d+)", url or "")
            if size_match:
                size = int(size_match.group(1))
            start = (page - 1) * size
            chunk = rows[start : start + size]
            return _JsonResponse({"data": {"count": len(rows), "results": chunk}})

        return _get

    def test_default_fetch_all_pages_past_twenty(self):
        rows = [{"id": i, "name": f"m{i}"} for i in range(1, 46)]
        with patch.object(
            loca_stude_tools.requests, "get", side_effect=self._paged_get(rows)
        ):
            result = loca_stude_tools.get_modules(1)
        self.assertEqual(result["total"], 45)
        self.assertEqual(result["returned_ids"], list(range(1, 46)))
        self.assertFalse(result["truncated"])

    def test_limit_keeps_platform_total(self):
        rows = [{"id": i, "name": f"m{i}"} for i in range(1, 46)]
        with patch.object(
            loca_stude_tools.requests, "get", side_effect=self._paged_get(rows)
        ):
            result = loca_stude_tools.get_modules(1, limit=21)
        self.assertEqual(result["total"], 45)
        self.assertEqual(result["returned_ids"], list(range(1, 22)))
        self.assertFalse(result["truncated"])


if __name__ == "__main__":
    unittest.main()
