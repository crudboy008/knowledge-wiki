"""桌面产品入口及启动边界的离线反例。"""

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase
from unittest.mock import create_autospec, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.wiki import main
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.build_funds import BuildFunds, BuildFundsError
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import PRODUCTION_STREAM
from scripts import private_web


def _open_fixture_funds(store: KnowledgeStore) -> BuildFunds | None:
    """仅供旧版费用账本和构建回归夹具。"""
    path = store.data_dir / "build-funds.sqlite"
    with store.transaction() as connection:
        bound = connection.execute("SELECT 1 FROM build_funds_binding").fetchone() is not None
        if path.is_symlink() or (bound and not path.is_file()):
            return None
        try:
            funds = BuildFunds(path)
        except (BuildFundsError, OSError):
            return None
        if not bound:
            connection.execute("INSERT INTO build_funds_binding (singleton) VALUES (1)")
    return funds


def _deny_network(_request: httpx.Request) -> httpx.Response:
    raise AssertionError("离线测试夹具禁止模型联网")


def create_fixture_app(
    *, data_dir: Path, sample_root: Path, retry_from: Path | None = None,
    model_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """仅在显式指定合成目录的离线测试中复用装配。"""
    def make_model() -> tuple[ApplicationModel, str | None]:
        connection = main.application_connection(main.project_key)
        transport = model_transport if model_transport is not None else httpx.MockTransport(_deny_network)
        model = main.ApplicationModel(stream=PRODUCTION_STREAM, connection=connection, transport=transport, concurrency=5)
        return model, connection.destination_digest if connection is not None else None

    return main._assemble_app(
        data_dir=data_dir, sample_root=sample_root, model_factory=make_model, batch_chars=main._batch_chars,
        retry_from=retry_from, funds_factory=None if main.COMPAT_MODE else _open_fixture_funds,
    )


class OneEntryTests(TestCase):
    def test_no_default_asgi_application(self) -> None:
        self.assertFalse(hasattr(main, "app"), "旧 ASGI 导入地址仍可启动")
        script = dedent("""
            import subprocess
            import sys
            from pathlib import Path
            from unittest.mock import patch
            import fastapi
            import httpx
            import sqlite3

            exists = Path.exists
            is_symlink = Path.is_symlink

            def verify(frame, event, _argument):
                if event == "call" and frame.f_code.co_qualname in (
                    "ApplicationModel.__init__", "KnowledgeStore.__init__", "PrivateWebRoot.hold",
                ):
                    raise AssertionError(frame.f_code.co_qualname)

            with (
                patch.object(Path, "exists", lambda path: path.name != ".env" and exists(path)),
                patch.object(Path, "is_symlink", lambda path: path.name != ".env" and is_symlink(path)),
                patch.object(Path, "mkdir", side_effect=AssertionError("创建运行目录")),
                patch.object(fastapi, "FastAPI", side_effect=AssertionError("装配应用")),
                patch.object(sqlite3, "connect", side_effect=AssertionError("连接数据")),
                patch.object(httpx, "AsyncClient", side_effect=AssertionError("初始化模型客户端")),
                patch.object(subprocess, "Popen", side_effect=AssertionError("启动网关")),
            ):
                sys.setprofile(verify)
                try:
                    from backend.wiki import main
                    assert callable(main.create_app) and not hasattr(main, "app")
                    assert "scripts.bank_channel" not in sys.modules
                finally:
                    sys.setprofile(None)
        """)
        environment = {name: os.environ[name] for name in ("SystemRoot", "TEMP", "TMP", "TMPDIR") if name in os.environ}
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", script],
            cwd=main.PROJECT_DIR, env=environment, capture_output=True, encoding="utf-8", check=False, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_factory_requires_product_root_or_frozen_bank_channel(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with patch.object(main, "BANK_EVAL", False):
                rejected: dict[str, Callable[[], FastAPI]] = {
                    "no_args": main.create_app,
                    "data_dir": lambda: main.create_app(data_dir=root / "data"),
                    "sample_root": lambda: main.create_app(data_dir=root / "data", sample_root=root / "samples"),
                    "retry_from": lambda: main.create_app(retry_from=root / "old"),
                }
                for name, create in rejected.items():
                    with self.subTest(name=name), self.assertRaises(ValueError):
                        create()
            self.assertEqual(list(root.iterdir()), [])

    def test_windows_launcher_delegates_to_the_product_module(self) -> None:
        launcher = (main.PROJECT_DIR / "启动演示.cmd").read_text(encoding="utf-8")
        self.assertEqual(launcher.count("-m scripts.private_web"), 1)
        self.assertIn("-m scripts.private_web --private-web --desktop-defaults %*", launcher)
        self.assertNotIn("backend.wiki.main:app", launcher)

    def test_runtime_launchers_do_not_reference_old_asgi_application(self) -> None:
        root = main.PROJECT_DIR
        legacy = re.compile(r"(?:backend\.)?wiki\.main(?::app\b|\.app\b|\s+import\s+app\b)")
        for old in ("uvicorn backend.wiki.main:app", "wiki.main.app", "from backend.wiki.main import app"):
            with self.subTest(old=old):
                self.assertIsNotNone(legacy.search(old))
        candidates = sorted((*root.glob("*.cmd"), *(root / "scripts").rglob("*.py")))
        self.assertIn(root / "scripts" / "private_web.py", candidates)
        self.assertIn(root / "启动演示.cmd", candidates)
        for script in candidates:
            with self.subTest(path=script.relative_to(root)):
                self.assertIsNone(legacy.search(script.read_text(encoding="utf-8")))

    def test_frozen_bank_rejects_product_data_and_samples(self) -> None:
        with TemporaryDirectory() as folder:
            sandbox = Path(folder).resolve()
            product = PrivateWebRoot(sandbox / "桌面")
            with product.hold(main.PROJECT_DIR):
                pass

            channel = create_autospec(ApplicationModel, instance=True)
            with patch.object(main, "BANK_EVAL", True), patch.object(main, "_assemble_app") as assemble:
                for data_dir, sample_root in (
                    (product.data, sandbox / "空样例"),
                    (product.data / ".." / "data" / "子目录", sandbox / "空样例"),
                    (sandbox / "评测", product.samples),
                ):
                    with self.subTest(data=data_dir, samples=sample_root), self.assertRaisesRegex(ValueError, "桌面产品根"):
                        main.create_app(data_dir=data_dir, sample_root=sample_root, bank_channel=channel)
                assemble.assert_not_called()

            self.assertEqual(list(product.data.iterdir()), [])
            self.assertEqual(list(product.samples.iterdir()), [])
            self.assertFalse((sandbox / "评测").exists())

    def test_frozen_bank_accepts_explicit_independent_channel_and_product_refuses_it(self) -> None:
        with TemporaryDirectory() as folder:
            bank_root = Path(folder).resolve() / "独立评测"
            bank_root.mkdir()
            data_dir = bank_root / "data"
            channel = create_autospec(ApplicationModel, instance=True)
            channel.ready = True
            with (
                patch.object(main, "BANK_EVAL", True),
                patch.object(main, "_product_model", side_effect=AssertionError("串入桌面渠道")),
                patch.object(main, "ToolLoop", wraps=ToolLoop) as loop,
            ):
                with self.assertRaisesRegex(ValueError, "禁止混用评测"):
                    main.create_app(private_web=PrivateWebRoot(bank_root), bank_channel=channel)
                app = main.create_app(data_dir=data_dir, sample_root=bank_root / "空样例", bank_channel=channel)
                with TestClient(app, base_url="http://127.0.0.1") as client:
                    self.assertEqual(client.get("/api/v1/runs").json(), [])
                self.assertEqual(loop.call_count, 2)
                self.assertTrue(all(call.args[0] is channel for call in loop.call_args_list))

            with (
                patch.object(main, "BANK_EVAL", False), patch.object(main, "MAGPIE_MODE", True),
                patch.dict(os.environ, {"WIKI_BANK_EVAL": ""}),
                patch.object(main, "_product_model") as product_model,
                self.assertRaisesRegex(ValueError, "首次只能使用空目录"),
            ):
                with TestClient(main.create_app(private_web=PrivateWebRoot(bank_root)), base_url="http://127.0.0.1"):
                    self.fail("桌面入口接入独立评测数据")
            product_model.assert_not_called()
            channel.receive.assert_not_called()
            self.assertTrue((data_dir / "knowledge.sqlite").is_file())

    def test_refused_model_connection_rejects_build_before_creating_run(self) -> None:
        with TemporaryDirectory() as folder:
            root = PrivateWebRoot(Path(folder).resolve() / "桌面")
            channel = create_autospec(ApplicationModel, instance=True)
            channel.ready = True
            with (
                patch.object(main, "BANK_EVAL", False),
                patch.dict(os.environ, {"WIKI_BANK_EVAL": ""}),
                patch.object(main, "_product_model", return_value=(channel, None)),
                TestClient(main.create_app(private_web=root), base_url="http://127.0.0.1") as client,
            ):
                channel.ready = False
                response = client.post(
                    "/api/v1/runs", headers={"Idempotency-Key": "stopped-synthetic"},
                    data={"confirmed": "true", "version_name": "合成资料"},
                    files={"files": ("synthetic.md", b"# Synthetic\\nSynthetic fact.", "text/markdown")},
                )
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json()["code"], "ACCESS_DENIED")
                self.assertEqual(client.get("/api/v1/runs").json(), [])
            channel.receive.assert_not_called()

    def test_cli_passes_only_product_root_and_explicit_settings(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "合成库"
            flags = ["private_web", "--private-web", "--root", str(root), "--port", "18480"]
            defaults = PrivateWebRoot(root)
            for overrides, expected in (([], defaults), (
                ["--batch-chars", "1234", "--trace-max-gib", "32"],
                PrivateWebRoot(root, batch_chars=1234, trace_max_gib=32),
            )):
                with (
                    self.subTest(overrides=overrides), patch.object(sys, "argv", flags + overrides),
                    patch.dict("os.environ", {"WIKI_BANK_EVAL": "", "WIKI_BATCH_CHARS": "1"}),
                    patch.object(main, "create_app") as factory, patch("uvicorn.run") as run,
                ):
                    private_web.main()
                    factory.assert_called_once_with(private_web=expected)
                    run.assert_called_once_with(factory.return_value, host="127.0.0.1", port=18480,
                                                workers=1, reload=False, proxy_headers=False, server_header=False)
            self.assertFalse(root.exists())

    def test_desktop_settings_and_cli_overrides(self) -> None:
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"LOCALAPPDATA": folder}):
            app_data = Path(folder).resolve()
            file = app_data / "KnowledgeWiki" / "desktop.json"
            file.parent.mkdir()
            root = app_data / "合成桌面库"
            default_args = ["private_web", "--private-web", "--desktop-defaults"]
            with patch.object(sys, "argv", default_args):
                args = private_web._arguments()
                self.assertEqual((args.root, args.port, args.concurrency), (app_data / "KnowledgeWiki-Desktop", 8000, 5))

            file.write_text(json.dumps({"root": str(root), "port": 18480, "concurrency": 3}), encoding="utf-8")
            with patch.object(sys, "argv", default_args):
                args = private_web._arguments()
                self.assertEqual((args.root, args.port, args.concurrency), (root, 18480, 3))
            override_root = app_data / "另一桌面库"
            with patch.object(sys, "argv", default_args + ["--root", str(override_root), "--concurrency", "2"]):
                args = private_web._arguments()
                self.assertEqual((args.root, args.port, args.concurrency), (override_root, 18480, 2))
            with patch.object(sys, "argv", default_args + ["--port", "18481"]):
                self.assertEqual(private_web._arguments().port, 18481)

            file.write_text('{"root":"relative","port":18480,"concurrency":true}', encoding="utf-8")
            with patch.object(sys, "argv", default_args), self.assertRaises(SystemExit):
                private_web._arguments()
            with patch.object(sys, "argv", default_args + ["--root", str(override_root), "--port", "18481", "--concurrency", "2"]):
                args = private_web._arguments()
                self.assertEqual((args.root, args.port, args.concurrency), (override_root, 18481, 2))

    def test_cli_rejects_invalid_parameters_and_bank_mode_before_application(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "合成库"
            flags = ["private_web", "--private-web", "--root", str(root), "--port", "18480"]
            for extra, bank in (
                (["--port", "80"], ""), (["--batch-chars", "0"], ""), (["--trace-max-gib", "65"], ""),
                (["--concurrency", "0"], ""),
                (["--trial-resume", "r-synthetic"], ""), ([], "1"),
            ):
                with (
                    self.subTest(extra=extra, bank=bank), patch.object(sys, "argv", flags + extra),
                    patch.dict(os.environ, {"WIKI_BANK_EVAL": bank}),
                    patch.object(main, "create_app") as factory, patch("uvicorn.run") as run,
                    self.assertRaises(SystemExit),
                ):
                    private_web.main()
                factory.assert_not_called()
                run.assert_not_called()
            self.assertFalse(root.exists())

    def test_cli_import_has_no_app_or_runtime_configuration(self) -> None:
        # 解析器和启动包装可独立导入。入口真正启动时才导入应用与模型配置。
        result = subprocess.run(
            [sys.executable, "-B", "-c", "import sys; import scripts.private_web; "
             "assert 'backend.wiki.main' not in sys.modules; "
             "assert 'backend.wiki.model_route' not in sys.modules"],
            cwd=main.PROJECT_DIR, capture_output=True, check=False, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(callable(private_web.main))
