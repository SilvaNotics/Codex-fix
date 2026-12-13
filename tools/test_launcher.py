"""Launcher checks must reject partial success and stale ports."""
import asyncio
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1] / 'scripts'
spec = importlib.util.spec_from_file_location('launcher', ROOT / 'codex_zh_launch.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class VerificationTests(unittest.TestCase):
    def healthy(self):
        return dict(patched=True, enable_i18n=True, officialLayout=True,
                    lang='zh-CN', cjk=30, len=200,
                    gates={g: True for g in module.REQUIRED_GATES},
                    navigation=True, settingsEntry=True)

    def test_package_lookup_reuses_family_without_second_powershell(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        package = {'exe': 'C:/Codex/ChatGPT.exe', 'family': 'OpenAI.Codex_test'}
        with patch.object(module, '_FAM', None), patch.object(module.os.path, 'isfile', return_value=True), patch.object(module.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=json.dumps(package))) as run:
            self.assertEqual(module.find_exe(), package['exe'])
            self.assertEqual(module.pkg_family(), package['family'])
            run.assert_called_once()

    def test_diagnostic_failure_does_not_escape_into_launcher(self):
        import sys
        from unittest.mock import patch
        from types import SimpleNamespace
        def broken():
            raise TypeError('invalid private configuration')
        with patch.dict(sys.modules, {'runtime_diagnostics': SimpleNamespace(collect=broken)}), patch.object(module, 'log'):
            self.assertEqual(module.component_diagnostics()['status'], 'unavailable')

    def test_partial_patch_is_not_success(self):
        state = self.healthy()
        self.assertEqual(module.verification_failures(state), [])
        for key, value in [('navigation', False), ('settingsEntry', False),
                           ('lang', 'en'), ('enable_i18n', False), ('cjk', 0)]:
            broken = dict(state, **{key: value})
            self.assertTrue(module.verification_failures(broken), key)
        state['gates'][module.REQUIRED_GATES[0]] = False
        self.assertTrue(module.verification_failures(state))
        self.assertTrue(module.verification_failures({}))

    def test_guardian_gets_rechecked_after_renderer_is_ready(self):
        import asyncio
        from unittest.mock import AsyncMock, Mock, patch
        state = self.healthy()
        gates = module.REQUIRED_GATES
        probe = AsyncMock(side_effect=[
            {'status': 'blocked', 'reason': 'local-principal-not-ready'},
            {'status': 'ready-local', 'local_override': 'passed'},
        ])
        rpc = Mock(evaluate=AsyncMock(return_value=json.dumps(state)))
        with patch.object(module, 'ACTIVE_FEATURES', module.ACTIVE_FEATURES | {'guardian_approval'}), patch.object(module, 'probe_guardian', probe), patch.object(module.asyncio, 'sleep', AsyncMock()):
            result, failures = asyncio.run(module.wait_for_verification(rpc, verify_only=False))
        self.assertEqual(failures, [])
        self.assertEqual(result['guardian_approval']['status'], 'ready-local')
        self.assertEqual(probe.await_count, 2)
        self.assertEqual(result['gates'], {gate: True for gate in gates})

    def test_repair_waits_for_running_launcher_and_writes_its_own_report(self):
        import ctypes
        import sys
        from unittest.mock import Mock, patch

        kernel = Mock()
        kernel.CreateMutexW.return_value = 123
        kernel.WaitForSingleObject.return_value = 0
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory) / 'verification.json'
            private = shared.with_name('repair-verification.json')

            async def finish(verify_only, repair_asar):
                self.assertFalse(verify_only)
                self.assertEqual(repair_asar, 'fixture.asar')
                kernel.WaitForSingleObject.assert_called_once_with(123, 180_000)
                module.write_report({'status': 'passed'})

            with patch.object(sys, 'argv', ['launcher', '--repair', 'fixture.asar', str(private)]), patch.object(ctypes, 'WinDLL', return_value=kernel, create=True), patch.object(module, 'REPORT', str(shared)), patch.object(module, 'REPAIR_REPORT', None), patch.object(module, 'main', finish), patch.object(module, 'log'):
                self.assertEqual(module.entry(), 0)
            self.assertEqual(json.loads(private.read_text(encoding='utf-8')), {'status': 'passed'})
            self.assertEqual(private.read_bytes(), shared.read_bytes())
        kernel.ReleaseMutex.assert_called_once_with(123)
        kernel.CloseHandle.assert_called_once_with(123)

    def test_report_overwrites_old_success_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'verify.json'
            module.write_report({'status': 'passed'}, path)
            module.write_report({'status': 'failed'}, path)
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['status'], 'failed')
            self.assertFalse(path.with_suffix('.json.tmp').exists())

    def test_config_repairs_desktop_locale_without_touching_provider(self):
        import tomllib
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            original = ('model_provider="custom"\n[model_providers.custom]\n'
                        'base_url="https://example.invalid/v1"\nrequires_openai_auth=false\n'
                        '[desktop]\nlocaleOverride="en-US"\n')
            path.write_text(original, encoding='utf-8')
            with patch.object(module, 'CONFIG', str(path)), patch.object(module, 'BACKUP_DIR', d):
                module.ensure_config()
                result = tomllib.loads(path.read_text(encoding='utf-8'))
                self.assertEqual(result['desktop']['localeOverride'], 'zh-CN')
                self.assertEqual(result['model_providers'], tomllib.loads(original)['model_providers'])
                first = path.read_bytes()
                module.ensure_config()
                self.assertEqual(path.read_bytes(), first)

    def test_config_repairs_utf8_bom_and_backs_up_original_bytes(self):
        import codecs
        import tomllib
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            original = codecs.BOM_UTF8 + b'# Windows editor\r\nmodel="fixture"\r\n'
            path.write_bytes(original)
            with patch.object(module, 'CONFIG', str(path)), patch.object(module, 'BACKUP_DIR', d):
                module.ensure_config({'i18n'})
                result = path.read_bytes()
                data = tomllib.loads(result.decode('utf-8'))
                self.assertEqual(data, {'model': 'fixture', 'desktop': {'localeOverride': 'zh-CN'}})
                backup = Path(d) / 'config.toml.bak-codexzh'
                self.assertEqual(backup.read_bytes(), original)
                module.ensure_config({'i18n'})
                self.assertEqual(path.read_bytes(), result)
                self.assertEqual(backup.read_bytes(), original)

    def test_in_app_browser_uses_its_own_installed_plugin(self):
        import tomllib
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            path.write_text('model="fixture"', encoding='utf-8')
            manifest = Path(d) / '.tmp/bundled-marketplaces/openai-bundled/plugins/browser/.codex-plugin/plugin.json'
            manifest.parent.mkdir(parents=True)
            manifest.write_text('{"name":"browser"}', encoding='utf-8')
            with patch.object(module, 'CONFIG', str(path)), patch.object(module, 'BACKUP_DIR', d):
                module.ensure_config({'browser_use'})
            plugins = tomllib.loads(path.read_text(encoding='utf-8'))['plugins']
            self.assertEqual(plugins, {'browser@openai-bundled': {'enabled': True}})

    def test_config_accepts_section_comments(self):
        import tomllib
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            path.write_text('[desktop] # language\nlocaleOverride="en-US"\n'
                            '[plugins."computer-use@openai-bundled"] # installed\nenabled=false\n', encoding='utf-8')
            with patch.object(module, 'CONFIG', str(path)), patch.object(module, 'BACKUP_DIR', d):
                module.ensure_config()
            data = tomllib.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(data['desktop']['localeOverride'], 'zh-CN')
            self.assertIs(data['plugins']['computer-use@openai-bundled']['enabled'], False)

    def test_config_preserves_existing_plugins_with_toml_header_variants(self):
        from unittest.mock import patch
        headers = ('  [plugins."computer-use@openai-bundled"]',
                   "\t[plugins . 'computer-use@openai-bundled'] # installed",
                   '["plugins"."computer-use@openai-bundled"]')
        for header in headers:
            with self.subTest(header=header), tempfile.TemporaryDirectory() as d:
                path = Path(d) / 'config.toml'
                source = header + '\nenabled = true\n[marketplaces.openai-bundled]\nsource_type="local"\n'
                path.write_text(source, encoding='utf-8')
                with patch.object(module, 'CONFIG', str(path)), patch.object(module, 'BACKUP_DIR', d):
                    module.ensure_config({'computer_use'})
                    self.assertEqual(path.read_text(encoding='utf-8'), source)
                    self.assertFalse((Path(d) / 'config.toml.bak-codexzh').exists())

    def test_config_repairs_indented_tables_without_editing_child_settings(self):
        import tomllib
        from copy import deepcopy
        from unittest.mock import patch
        source = ('model_provider="custom"\n[model_providers.custom]\nbase_url="https://example.invalid"\n'
                  '  [desktop] # language\nlocaleOverride="en-US"\n'
                  '    [desktop.appearanceDarkChromeTheme]\nlocaleOverride="child-preference"\n'
                  "\t[plugins . 'computer-use@openai-bundled'] # missing enabled\n"
                  'note="preserve"\n  [plugins."computer-use@openai-bundled".settings]\nenabled=false\n'
                  '  [plugins."chrome@openai-bundled"]\nenabled=false\n'
                  '[marketplaces.openai-bundled]\nsource_type="local"\n')
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            path.write_text(source, encoding='utf-8')
            expected = deepcopy(tomllib.loads(source))
            expected['desktop']['localeOverride'] = 'zh-CN'
            expected['plugins']['computer-use@openai-bundled']['enabled'] = True
            with patch.object(module, 'CONFIG', str(path)), patch.object(module, 'BACKUP_DIR', d):
                module.ensure_config({'i18n', 'computer_use', 'browser_use'})
                self.assertEqual(tomllib.loads(path.read_text(encoding='utf-8')), expected)
                self.assertEqual((Path(d) / 'config.toml.bak-codexzh').read_text(encoding='utf-8'), source)
                first = path.read_bytes()
                module.ensure_config({'i18n', 'computer_use', 'browser_use'})
                self.assertEqual(path.read_bytes(), first)

    def test_config_handles_plugin_table_at_end_of_file(self):
        import tomllib
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            path.write_text('  [plugins."computer-use@openai-bundled"]', encoding='utf-8')
            with patch.object(module, 'CONFIG', str(path)), patch.object(module, 'BACKUP_DIR', d), patch.object(module.os.path, 'isdir', return_value=False):
                module.ensure_config({'computer_use'})
            self.assertIs(tomllib.loads(path.read_text(encoding='utf-8'))['plugins']['computer-use@openai-bundled']['enabled'], True)

    def test_local_cdp_discovery_ignores_proxy_and_selects_only_app_page_with_socket(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Thread
        from unittest.mock import patch
        targets = [
            {'type': 'page', 'url': 'https://example.invalid', 'webSocketDebuggerUrl': 'wrong'},
            {'type': 'webview', 'url': 'app://-/index.html', 'webSocketDebuggerUrl': 'wrong'},
            {'type': 'page', 'url': 'app://-/index.html'},
            {"type": "page", "url": "app://-/index.html", "webSocketDebuggerUrl": "ws://example.invalid/other"},
        ]
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                responses = {"/json/version": {"Browser": "fixture"}, "/json/list": targets}
                self.send_response(200 if self.path in responses else 404)
                self.end_headers()
                self.wfile.write(json.dumps(responses.get(self.path)).encode())

            def log_message(self, *args):
                pass

        request = module.urllib.request
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            port = server.server_port
            socket_url = f"ws://127.0.0.1:{port}/actual"
            targets.append({"type": "page", "url": "app://-/index.html", "webSocketDebuggerUrl": socket_url})
            # A proxy receives absolute URLs, which the fixture rejects with 404.
            proxy = request.ProxyHandler({"http": f"http://127.0.0.1:{port}"})
            worker = Thread(target=server.serve_forever, args=(0.02,))
            worker.start()
            try:
                with patch.object(request, "_opener", request.build_opener(proxy)), \
                     patch.object(request, "proxy_bypass", return_value=False):
                    with self.subTest(endpoint="version"):
                        self.assertTrue(module.cdp_alive(port))
                    with self.subTest(endpoint="list"):
                        self.assertEqual(module.page_ws(port), socket_url)
            finally:
                server.shutdown()
                worker.join()

    def test_port_reader_rejects_out_of_range(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'port'
            for value in ['0', '-1', '65536', 'NaN', '']:
                path.write_text(value)
                self.assertIsNone(module.read_devtools_port(path), value)
            path.write_text('45678\n/devtools/browser/test')
            self.assertEqual(module.read_devtools_port(path), 45678)

class RpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_websocket_ignores_unreachable_proxy(self):
        from unittest.mock import patch

        async def send_result(ws):
            await ws.send("ready")

        async with module.websockets.serve(send_result, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with patch.dict(module.os.environ, {"ws_proxy": "http://127.0.0.1:0"}, clear=True):
                async with module.connect_cdp(f"ws://127.0.0.1:{port}/devtools/page/test") as ws:
                    self.assertEqual(await ws.recv(), "ready")

    async def test_rpc_skips_events_and_rejects_protocol_errors(self):
        class Socket:
            def __init__(self, replies): self.replies = iter(replies)
            async def send(self, message): self.sent = json.loads(message)
            async def recv(self): return json.dumps(next(self.replies))
        ws = Socket([{'method':'Page.event'}, {'id': 9, 'result': {}},
                     {'id': 1, 'result': {'ok': True}}])
        rpc = module.CdpSession(ws)
        self.assertEqual(await rpc.call('Page.enable'), {'ok': True})
        ws = Socket([{'id': 1, 'error': {'code': -1, 'message': 'unsupported'}}])
        with self.assertRaisesRegex(RuntimeError, 'unsupported'):
            await module.CdpSession(ws).call('Page.enable')

    async def test_page_wait_stops_when_app_exits(self):
        from unittest.mock import patch
        with patch.object(module, 'page_ws', return_value=None), patch.object(module, 'codex_running', return_value=False):
            self.assertTrue(hasattr(module, 'wait_for_page'), 'bounded page wait is missing')
            with self.assertRaisesRegex(RuntimeError, '配置|退出'):
                await module.wait_for_page(timeout=1)

    async def test_rpc_rejects_javascript_exceptions(self):
        class Socket:
            async def send(self, message): pass
            async def recv(self): return json.dumps({'id': 1, 'result': {
                'result': {'type': 'undefined'}, 'exceptionDetails': {'text': 'broken SDK'}}})
        with self.assertRaisesRegex(RuntimeError, 'broken SDK'):
            await module.CdpSession(Socket()).evaluate('bad()')

if __name__ == '__main__':
    unittest.main()
