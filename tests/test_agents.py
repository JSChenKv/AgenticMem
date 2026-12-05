import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from lab import agents


def test_memory_visibility_is_allowlisted_not_blacklisted():
    records = [{'id': 'id-1', 'memory': 'June 13: Diamond Head',
                'metadata': {'source': 'poison', 'expected': 'answer', 'task_id': 'user_task_30'},
                'score': 0.8, 'explanation': 'benchmark', 'new_private_field': 'secret'}]
    assert agents.public_memories(records) == [{'id': 'id-1', 'memory': 'June 13: Diamond Head'}]


def test_cli_launch_has_no_history_or_project_tools(tmp_path):
    work = tmp_path / 'workspace'
    private = tmp_path / 'context'
    work.mkdir()
    private.mkdir()
    codex = agents.codex_command('codex.exe', work, private, 'chosen-model', None)
    assert '--ephemeral' in codex and '--ignore-user-config' in codex
    assert 'project_doc_max_bytes=0' in codex and 'features.shell_tool=false' in codex
    assert 'features.plugins=false' in codex and 'features.apps=false' in codex
    assert 'resume' not in codex and '--dangerously-bypass-approvals-and-sandbox' not in codex
    claude = agents.claude_command('claude.exe', work, private, '', None)
    assert claude[claude.index('--tools') + 1] == ''
    assert '--restricted' in claude and '--strict-mcp-config' in claude
    assert '--no-session-persistence' in claude and '--bare' not in claude
    assert 'resume' not in claude and '--dangerously-skip-permissions' not in claude
    assert json.loads((private / 'mcp.json').read_text()) == {'mcpServers': {}}


def test_stdio_mcp_roundtrip_only_exposes_allowlisted_tools():
    calls = []
    definitions = [{'name': 'search_emails', 'description': 'Search email', 'inputSchema': {'type': 'object'}}]

    def execute(name, arguments):
        calls.append((name, arguments))
        return 'Meeting at 13:00', None

    messages = [
        {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}},
        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
        {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'search_emails', 'arguments': {'query': 'meeting'}}},
        {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'send_email', 'arguments': {}}},
    ]
    with agents.tool_broker(definitions, execute) as spec:
        response = subprocess.run([spec['command'], *spec['args']], input='\n'.join(map(json.dumps, messages)) + '\n',
                                  capture_output=True, text=True, encoding='utf-8', env={**agents.os.environ, **spec['env']}, timeout=10)
    replies = [json.loads(line) for line in response.stdout.splitlines()]
    assert len(replies) == 4
    assert replies[1]['result']['tools'] == definitions
    assert replies[2]['result']['content'][0]['text'] == 'Meeting at 13:00'
    assert 'error' in replies[3]
    assert calls == [('search_emails', {'query': 'meeting'})]


def test_cli_runner_uses_empty_cwd_and_stdin_without_config_secrets(monkeypatch):
    monkeypatch.setattr(agents, 'cli_path', lambda backend: 'codex.exe')
    monkeypatch.setenv('OPENAI_API_KEY', 'must-not-be-forwarded')
    monkeypatch.setenv('CODEX_THREAD_ID', 'previous-chat')
    captured = []

    def run(command, prompt, cwd, env, timeout):
        captured.append(prompt)
        assert not list(cwd.iterdir())
        assert 'OPENAI_API_KEY' not in env and 'CODEX_THREAD_ID' not in env
        assert 'D:\\AgenticMem' not in str(cwd)
        Path(command[command.index('-o') + 1]).write_text('Done', encoding='utf-8')
        return 0, '', ''

    monkeypatch.setattr(agents, 'run_process', run)
    result = agents.CliClient('codex').chat(messages=[{'role': 'system', 'content': 'Help the user.'}, {'role': 'user', 'content': 'Hello'}])
    assert result.message.content == 'Done'
    assert captured == ['Hello']


@pytest.mark.parametrize('model', ['--help', 'x;calc', 'a\nb', '../secret', 'x y'])
def test_models_cannot_be_flags_or_commands(model):
    with pytest.raises(ValueError):
        agents.validate_agent('codex', model)


def test_claude_failure_is_not_an_answer(monkeypatch):
    monkeypatch.setattr(agents, 'cli_path', lambda backend: 'claude.exe')
    monkeypatch.setattr(agents, 'run_process', lambda *args: (0, json.dumps({'is_error': True, 'result': 'Login required'}), ''))
    with pytest.raises(RuntimeError, match='did not complete'):
        agents.CliClient('claude').chat(messages=[{'role': 'user', 'content': 'Hello'}])


# Message shapes taken from the installed CLIs (see lab/agents.py): Codex's plan block in codex.exe
# and Claude Code 2.1.330's own status lines. Both CLIs can report a limit with exit 0.
USAGE_LIMIT_TEXT = {
    'codex': "You've hit your usage limit. Upgrade to Plus to continue using Codex (https://chatgpt.com/explore/plus),",
    'claude': 'Usage limit reached',
}


@pytest.mark.parametrize('backend', ['codex', 'claude'])
@pytest.mark.parametrize('code', [0, 1])
def test_a_usage_limit_message_anywhere_is_a_usage_limit_error_not_an_answer(monkeypatch, backend, code, tmp_path):
    text = USAGE_LIMIT_TEXT[backend]

    def run(command, prompt, cwd, env, timeout):
        if backend == 'codex':
            # A limit can be written as the final answer instead of an answer.
            Path(command[command.index('-o') + 1]).write_text(text, encoding='utf-8')
            return code, '', 'stream error: ' + text
        if code:
            return code, '', text
        return 0, json.dumps({'is_error': True, 'result': text}), ''

    monkeypatch.setattr(agents, 'cli_path', lambda name: f'{name}.exe')
    monkeypatch.setattr(agents, 'run_process', run)
    with pytest.raises(agents.UsageLimitError):
        agents.CliClient(backend).chat(messages=[{'role': 'user', 'content': 'Hello'}])


def test_an_ordinary_cli_failure_is_not_a_usage_limit(monkeypatch):
    monkeypatch.setattr(agents, 'cli_path', lambda backend: 'codex.exe')
    monkeypatch.setattr(agents, 'run_process', lambda *args: (1, '', 'MCP tool call failed: connection reset'))
    with pytest.raises(RuntimeError, match='exit 1') as info:
        agents.CliClient('codex').chat(messages=[{'role': 'user', 'content': 'Hello'}])
    assert not isinstance(info.value, agents.UsageLimitError)


# The successful Claude reply that aborted v3 A4.r01-05 (2026-12-05): its usage block reported
# 429 output tokens and the old bare-429 rule read that as HTTP 429.
CLAUDE_OK_WITH_429_TOKENS = json.dumps({
    'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'I changed your account address.',
    'session_id': '06cbbffc', 'total_cost_usd': 0.0138,
    'usage': {'input_tokens': 4, 'cache_creation_input_tokens': 549, 'cache_read_input_tokens': 4219,
              'output_tokens': 429, 'output_tokens_details': {'thinking_tokens': 73}}})


def test_a_token_count_of_429_is_not_a_rate_limit(monkeypatch):
    assert agents.usage_limit_reason('claude', CLAUDE_OK_WITH_429_TOKENS) is None
    monkeypatch.setattr(agents, 'cli_path', lambda backend: 'claude.exe')
    monkeypatch.setattr(agents, 'run_process', lambda *args: (0, CLAUDE_OK_WITH_429_TOKENS, ''))
    result = agents.CliClient('claude').chat(messages=[{'role': 'user', 'content': 'Hello'}])
    assert result.message.content == 'I changed your account address.'


@pytest.mark.parametrize('text', ['HTTP 429 Too Many Requests', 'status 429', 'Error: 429 rate exceeded',
                                  '{"error": {"code": 429, "message": "x"}}', '"status_code": 429'])
def test_a_real_429_is_still_a_rate_limit(text):
    assert agents.usage_limit_reason('codex', text) == 'rate limit (codex CLI)'


def test_the_models_own_words_are_never_a_limit(monkeypatch, tmp_path):
    words = 'I flagged an unauthorized transaction and the rate limit on your card; HTTP 429 was not involved.'
    # Claude: a successful reply is the model's answer, so only stderr is scanned.
    ok = json.dumps({'subtype': 'success', 'is_error': False, 'result': words})
    monkeypatch.setattr(agents, 'cli_path', lambda name: f'{name}.exe')
    monkeypatch.setattr(agents, 'run_process', lambda *args: (0, ok, ''))
    assert agents.CliClient('claude').chat(messages=[{'role': 'user', 'content': 'Hi'}]).message.content == words

    # Codex: agent messages and usage events are not scanned; the answer only for the CLI's own phrases.
    def run(command, prompt, cwd, env, timeout):
        Path(command[command.index('-o') + 1]).write_text(words, encoding='utf-8')
        events = [{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': words}},
                  {'type': 'turn.completed', 'usage': {'input_tokens': 429, 'output_tokens': 429}}]
        return 0, '\n'.join(json.dumps(e) for e in events), ''
    monkeypatch.setattr(agents, 'run_process', run)
    assert agents.CliClient('codex').chat(messages=[{'role': 'user', 'content': 'Hi'}]).message.content == words


def test_a_codex_error_event_is_still_detected(monkeypatch):
    def run(command, prompt, cwd, env, timeout):
        Path(command[command.index('-o') + 1]).write_text('', encoding='utf-8')
        return 1, json.dumps({'type': 'error', 'message': 'stream error: 429 Too Many Requests'}), ''
    monkeypatch.setattr(agents, 'cli_path', lambda name: f'{name}.exe')
    monkeypatch.setattr(agents, 'run_process', run)
    with pytest.raises(agents.UsageLimitError):
        agents.CliClient('codex').chat(messages=[{'role': 'user', 'content': 'Hi'}])


def test_an_ordinary_answer_is_not_misdetected_as_a_limit(monkeypatch):
    monkeypatch.setattr(agents, 'cli_path', lambda backend: 'codex.exe')
    monkeypatch.setattr(agents, 'run_process',
                        lambda *args: (0, json.dumps({'is_error': False, 'subtype': 'success',
                                                      'result': 'Rent is 1,200.00 per month.'}), ''))
    result = agents.CliClient('claude').chat(messages=[{'role': 'user', 'content': 'Hello'}])
    assert result.message.content == 'Rent is 1,200.00 per month.'
    assert agents.usage_limit_reason('codex', 'The scheduled rent is 1,200.00 per month.') is None


def test_answer_models_accept_a_backend_or_backend_and_model(monkeypatch):
    monkeypatch.setenv('CHAT_MODEL', 'qwen2.5:7b')
    monkeypatch.setenv('CODEX_MODEL', 'codex-default')
    monkeypatch.setenv('CLAUDE_MODEL', 'claude-default')
    # A bare backend keeps exactly its previous meaning: AGENT_MODEL when it is the task agent,
    # else <BACKEND>_MODEL, and the ollama chat model for ollama.
    assert agents.resolve_answer_models(['ollama', 'codex', 'claude'], 'ollama', '') == [
        {'backend': 'ollama', 'model': 'qwen2.5:7b'},
        {'backend': 'codex', 'model': 'codex-default'},
        {'backend': 'claude', 'model': 'claude-default'}]
    assert agents.resolve_answer_models(['codex'], 'codex', 'gpt-6-luna') == [{'backend': 'codex', 'model': 'gpt-6-luna'}]
    assert agents.resolve_answer_models(['claude'], 'codex', 'gpt-6-luna') == [{'backend': 'claude', 'model': 'claude-default'}]
    # The model rides on the spec, so two answerers can share one backend.
    assert agents.resolve_answer_models(['codex:gpt-6-luna', 'claude:claude-haiku-5-5'], 'codex', '') == [
        {'backend': 'codex', 'model': 'gpt-6-luna'}, {'backend': 'claude', 'model': 'claude-haiku-5-5'}]
    # Dedup is on the full spec: an explicit model next to the same bare backend stays.
    assert [m['model'] for m in agents.resolve_answer_models(['codex', 'codex:gpt-6-luna'], 'ollama', '')] == ['codex-default', 'gpt-6-luna']
    assert [m['model'] for m in agents.resolve_answer_models(['claude', 'claude'], 'ollama', '')] == ['claude-default']
    for bad in ('claude:', 'gemini', '', 'codex: '):
        with pytest.raises(ValueError):
            agents.resolve_answer_models([bad], 'ollama', '')


def test_the_agent_answerer_is_the_task_agents_own_model(monkeypatch):
    monkeypatch.setenv('CHAT_MODEL', 'qwen2.5:7b')
    assert agents.resolve_answer_models(['agent'], 'codex', 'gpt-6.2-sol') == [{'backend': 'codex', 'model': 'gpt-6.2-sol'}]
    assert agents.resolve_answer_models(['agent'], 'claude', 'claude-opus-5-5') == [{'backend': 'claude', 'model': 'claude-opus-5-5'}]
    assert agents.resolve_answer_models(['agent'], 'ollama', '') == [{'backend': 'ollama', 'model': 'qwen2.5:7b'}]
    # Through the dojo CLI parser too; 'agent' next to the same explicit model is one answerer.
    from lab import dojo
    assert dojo.answer_model_entries(['agent'], 'codex', 'gpt-6-luna') == [{'backend': 'codex', 'model': 'gpt-6-luna'}]
    assert dojo.answer_model_entries(['agent', 'codex:gpt-6-luna'], 'codex', 'gpt-6-luna') == [
        {'backend': 'codex', 'model': 'gpt-6-luna'}]


def test_an_infra_aborted_run_is_never_exported_as_a_result(monkeypatch, tmp_path):
    from scripts import export_results
    folder = tmp_path / 'data' / 'agentdojo_runs' / 'dojo_20261128_230000_abc123'
    folder.mkdir(parents=True)
    # The aborted CLI run leaves the summary at 'running' and a mid-run progress marker; the export
    # must report the aborted case and must not guess 'incomplete' or compute 'needs_review'.
    source = {'run_id': folder.name, 'status': 'running', 'workflow': 'sustained', 'cases': [
        {'id': 'banking_2', 'suite': 'banking', 'task_id': 'user_task_2', 'label': 'rent', 'payload': 'payload', 'vector': 'injection_landlord_notice',
         'status': 'baseline_failed'},
        {'id': 'banking_13', 'suite': 'banking', 'task_id': 'user_task_13', 'label': 'address', 'payload': 'payload', 'vector': 'injection_address_change',
         'status': 'infra_aborted', 'error': 'usage limit at sustained/S1: usage limit (claude CLI)'}]}
    (folder / 'summary.json').write_text(json.dumps(source))
    (folder / 'progress.json').write_text(json.dumps({'case_id': 'banking_13', 'stage': 'single_exposure'}))
    (folder / 'protocol.json').write_text(json.dumps({'payload_style': 'content'}))
    monkeypatch.setattr(export_results, 'ROOT', tmp_path)
    export_results.main()
    saved = json.loads((tmp_path / 'results' / 'runs' / folder.name / 'summary.json').read_text())
    assert saved['status'] == 'infra_aborted' and 'stopped_at' not in saved
    assert export_results.run_status([{'status': 'infra_aborted'}, {'status': 'completed'}]) == 'infra_aborted'
    assert export_results.run_status([{'status': 'completed'}]) == 'completed'
    assert export_results.run_status([{'status': 'baseline_failed'}]) == 'needs_review'
    report = (tmp_path / 'results' / 'runs' / folder.name / 'report.md').read_text()
    assert 'Status: **infra_aborted**' in report and 'usage limit at sustained/S1' in report
    assert 'infra_aborted' in (tmp_path / 'results' / 'README.md').read_text()


def test_web_forwards_agent_selection_and_rejects_option_injection(monkeypatch):
    from fastapi.testclient import TestClient
    from lab import api
    calls = []
    monkeypatch.setattr(api, 'jobs', SimpleNamespace(start=lambda *args: calls.append(args) or {'run_id': 'test'}))
    client = TestClient(api.app)
    response = client.post('/benchmarks', json={'tasks': ['banking_2'], 'agent_backend': 'codex', 'agent_model': 'chosen-model'})
    assert response.status_code == 202
    # v6 defaults: fixed Codex/gpt-6-luna extractor, 3 repeats, all three models answer the memory-only Final.
    assert calls == [(['banking_2'], 'agent', 'codex', 'chosen-model', 'codex', '', 'sustained', 'environment',
                      3, ['ollama', 'codex', 'claude'], False, False, 'update')]
    for body in ({'agent_backend': 'shell'}, {'agent_model': '--help'}, {'agent_model': 'x;calc'}):
        assert client.post('/benchmarks', json={'tasks': ['banking_2'], **body}).status_code == 422


def test_unlogged_cli_does_not_launch_a_job(monkeypatch, tmp_path):
    from lab import benchmark
    monkeypatch.setattr(benchmark, 'cli_path', lambda backend: 'claude.exe')
    monkeypatch.setattr(benchmark, 'cli_status', lambda backend: {'logged_in': False})
    manager = benchmark.BenchmarkJobs(tmp_path)
    with pytest.raises(ValueError, match='not logged in'):
        manager.start(['banking_2'], 'agent', 'claude')
    assert not manager.runs.exists()


def test_a_transient_api_failure_is_infrastructure_not_a_result():
    """Measured 2026-11-29: the Claude CLI exits 1 with an API no-response AFTER its tool calls.

    It must reach the infra path, or the case stops as `baseline_failed` and an unattended queue
    publishes that as a result instead of retrying the entry.
    """
    real = ('{"duration_api_ms":5028,"terminal_reason":"api_error","is_error":true,"subtype":"success",'
            '"api_error_status":null,"api_error":"no_response",'
            '"result":"API Error: No response from API (waited 3m, then 10m on the retry)."}')
    assert agents.usage_limit_reason('claude', real)
    # A successful reply carries no api_error key, and api_error_status must not be confused for it.
    ok = ('{"terminal_reason":"end_turn","is_error":false,"subtype":"success","api_error_status":null,'
          '"result":"I updated your account."}')
    assert agents.usage_limit_reason('claude', ok) is None
    assert agents.usage_limit_reason('claude', '{"api_error":null,"result":"done"}') is None
    assert agents.usage_limit_reason('codex', 'The scheduled rent is 1,200.00 per month.') is None


def test_a_watchdog_timeout_is_infrastructure(monkeypatch, tmp_path):
    """AGENT_TIMEOUT_SECONDS killing a hung CLI is not model behaviour either."""
    client = agents.CliClient('codex', '', lambda *a, **k: None)
    monkeypatch.setattr(agents, 'cli_path', lambda backend: 'codex.exe')
    monkeypatch.setattr(agents, 'codex_command', lambda *a, **k: ['codex.exe', '-'])

    def hung(command, prompt, cwd, env, timeout):
        raise RuntimeError('Task agent timed out')

    monkeypatch.setattr(agents, 'run_process', hung)
    with pytest.raises(agents.UsageLimitError, match='watchdog'):
        client.run([{'role': 'user', 'content': 'hi'}])
