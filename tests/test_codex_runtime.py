"""Offline pinned app-server regression; run in a disposable --network none container.

Only this fixture substitutes a loopback SSE provider for subscription inference.
Production auth/config validation is never relaxed to accept this provider.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version
from pathlib import Path

from openai_codex.client import CodexClient, CodexConfig
from openai_codex.generated.v2_all import ConfigReadResponse

from local_factory.agents import WorkerError, WorkspaceTools
from local_factory.codex_auth import _BASE_OVERRIDES, validate_runtime_config
from local_factory.codex_worker import CodexStageSession, _wire


class RuntimeTests(unittest.TestCase):
    def test_production_effective_config_passes_without_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            client = CodexClient(CodexConfig(
                cwd=directory, env={'CODEX_HOME': directory}, config_overrides=_BASE_OVERRIDES))
            timer = threading.Timer(30, client.close)
            timer.start()
            try:
                client.start()
                client.initialize()
                validate_runtime_config(client)
                self.assertIsNone(client.account_read({'refreshToken': False}).account)
            finally:
                timer.cancel()
                client.close()

    def probe(self, script='text(await tools.factory_list_files({}));', *, host=True,
              direct=False, writable=False, budget=8):
        self.assertEqual(version('openai-codex'), '0.163.0')
        self.assertEqual(version('openai-codex-cli-bin'), '0.163.0')
        requests, callbacks, responses = [], [], []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                number = len(requests)
                events = [('response.created', {'response': {'id': f'response_{number}'}})]
                if number == 1:
                    item = ({'type': 'function_call', 'id': 'item_1', 'call_id': 'call_1',
                             'name': 'factory_list_files', 'arguments': '{}'} if direct else
                            {'type': 'custom_tool_call', 'id': 'item_1', 'call_id': 'call_1',
                             'name': 'exec', 'namespace': 'functions', 'input': script})
                    events += [(kind, {'output_index': 0, 'item': item}) for kind in
                               ('response.output_item.added', 'response.output_item.done')]
                events.append(('response.completed', {'response': {
                    'id': f'response_{number}', 'status': 'completed', 'output': [],
                    'usage': {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2}}}))
                body = ''.join(f'event: {kind}\ndata: {json.dumps({"type": kind, **data})}\n\n'
                               for kind, data in events).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate, scratch, profile = (root / name for name in ('candidate', 'scratch', 'profile'))
            for path in (candidate, scratch, profile):
                path.mkdir()
            (candidate / 'visible.txt').write_text('candidate content')
            tools = WorkspaceTools(candidate, writable=writable, budget=budget)
            session = CodexStageSession(tools, deadline=time.monotonic() + 30)

            def callback(method, params):
                callbacks.append((method, params))
                result = session.handle_server_request(method, params)
                responses.append(result)
                return result

            server = HTTPServer(('127.0.0.1', 0), Handler)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            overrides = tuple(value for value in _BASE_OVERRIDES if not value.startswith(
                ('forced_login_method=', 'model_provider=', 'features.code_mode_host='))) + (
                f'features.code_mode_host={str(host).lower()}', 'model_provider="offline"',
                'model_providers.offline.name="Offline regression"',
                f'model_providers.offline.base_url="http://127.0.0.1:{server.server_port}/v1"',
                'model_providers.offline.wire_api="responses"',
                'model_providers.offline.requires_openai_auth=false',
                'model_providers.offline.request_max_retries=0',
                'model_providers.offline.stream_max_retries=0',
            )
            client = CodexClient(CodexConfig(cwd=str(scratch), env={'CODEX_HOME': str(profile)},
                                           config_overrides=overrides, experimental_api=True),
                                 approval_handler=callback)
            # SDK RPC waits have no timeout. Close the subprocess to release them.
            timer = threading.Timer(30, client.close)
            timer.start()
            try:
                client.start()
                client.initialize()
                config = client.request('config/read', {'includeLayers': False},
                                        response_model=ConfigReadResponse).config.model_dump()
                self.assertIs(config['features']['code_mode_host'], host)
                self.assertIs(config['features']['code_mode'], False)
                with self.assertRaises(WorkerError):
                    validate_runtime_config(client)  # offline provider is test-only
                started = _wire(client.thread_start({
                    'cwd': str(scratch), 'ephemeral': True, 'modelProvider': 'offline',
                    'model': 'gpt-5.4' if direct else 'gpt-6.1-sol',
                    'approvalPolicy': 'on-request', 'approvalsReviewer': 'user',
                    'sandbox': 'read-only', 'environments': [], 'runtimeWorkspaceRoots': [],
                    'selectedCapabilityRoots': [], 'dynamicTools': [
                        {'type': 'function', 'name': tool['name'], 'description': tool['description'],
                         'inputSchema': tool['parameters'], 'deferLoading': False}
                        for tool in tools.tool_definitions()],
                }))
                self.assertEqual(started['thread']['cliVersion'], '0.163.0')
                self.assertEqual(started['sandbox']['type'], 'readOnly')
                self.assertFalse(started['sandbox'].get('networkAccess', False))
                session.thread_id = started['thread']['id']
                session._starting_turn = True
                turn = _wire(client.turn_start(session.thread_id, 'Offline fixture', {
                    'environments': [], 'approvalPolicy': 'on-request', 'approvalsReviewer': 'user',
                    'sandboxPolicy': {'type': 'readOnly', 'networkAccess': False},
                }))['turn']['id']
                if session.turn_id is not None:
                    self.assertEqual(session.turn_id, turn)
                session.turn_id = turn
                session._starting_turn = False
                while True:
                    event = client.next_turn_notification(turn)
                    if event.method == 'turn/completed':
                        self.assertEqual(_wire(event.payload)['turn']['status'], 'completed')
                        break
                self.assertEqual(sorted(p.name for p in candidate.iterdir()), ['visible.txt'])
                self.assertEqual((candidate / 'visible.txt').read_text(), 'candidate content')
                return requests, callbacks, responses, tools
            finally:
                timer.cancel()
                client.close()
                server.shutdown()
                server.server_close()
                server_thread.join(timeout=2)

    def test_wrapper_dispatches_to_real_factory_callback(self):
        requests, calls, responses, tools = self.probe()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'item/tool/call')
        self.assertIsNone(calls[0][1]['namespace'])
        self.assertEqual(calls[0][1]['tool'], 'factory_list_files')
        self.assertTrue(responses[0]['success'])
        self.assertIn('visible.txt', responses[0]['contentItems'][0]['text'])
        self.assertEqual(tools.calls, 1)
        self.assertIn('additional_tools', json.dumps(requests[0]))
        self.assertIn('Script completed', json.dumps(requests[1]['input']))

    def test_disabled_host_reproduces_missing_callback(self):
        requests, calls, _, tools = self.probe(host=False)
        self.assertEqual(calls, [])
        self.assertEqual(tools.calls, 0)
        self.assertIn('code-mode host is disabled', json.dumps(requests[1]['input']))

    def test_direct_tool_model_still_dispatches(self):
        _, calls, responses, tools = self.probe(direct=True)
        self.assertEqual(len(calls), 1)
        self.assertTrue(responses[0]['success'])
        self.assertEqual(tools.calls, 1)

    def test_wrapper_cannot_escape_candidate(self):
        _, calls, responses, _ = self.probe('text(await tools.factory_read_file({path:"../outside"}));')
        self.assertEqual(len(calls), 1)
        self.assertFalse(responses[0]['success'])

    def test_wrapper_cannot_exceed_factory_budget(self):
        _, calls, responses, tools = self.probe(
            'text(await tools.factory_list_files({})); text(await tools.factory_list_files({}));', budget=1)
        self.assertEqual(len(calls), 2)
        self.assertTrue(responses[0]['success'])
        self.assertFalse(responses[1]['success'])
        self.assertTrue(tools.budget_exhausted)

    def test_wrapper_does_not_expose_native_shell_or_readonly_writes(self):
        for script in ('text(await tools.exec_command({cmd:"touch forbidden"}));',
                       'text(await tools.factory_write_file({path:"forbidden",content:"no"}));'):
            with self.subTest(script=script):
                requests, calls, _, tools = self.probe(script)
                self.assertEqual(calls, [])
                self.assertEqual(tools.calls, 0)
                self.assertNotIn('"name": "exec_command"', json.dumps(requests[0]))


if __name__ == '__main__':
    unittest.main()
