#!/usr/bin/env python3
"""Exercise real demo APIs through the frontend route. No credentials required.

Usage: python3 scripts/verify-live.py https://YOUR-FRONTEND-ROUTE [--kafka]
Kafka verification uses oc's current context and a real broker, never a mock.
"""
import concurrent.futures
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

BASE = sys.argv[1].rstrip('/')
TEXT = ('DISCHARGE SUMMARY: 72-year-old male with Type 2 Diabetes on Metformin 500mg '
        'and Lisinopril 10mg. Recent STEMI with PCI to RCA. Started on Aspirin 81mg '
        'and Clopidogrel 75mg. History of hypertension and CKD stage 3.')


def request(path, body=None, expected=200):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={'Content-Type': 'application/json'})
    try:
        response = urllib.request.urlopen(req, timeout=115)
    except urllib.error.HTTPError as exc:
        response = exc
    assert response.code == expected, f'{path}: expected {expected}, received {response.code}'
    return json.loads(response.read())


def pipeline():
    data = request('/healthcare/api/v1/pipeline', {'text': TEXT, 'skip_cache': True})
    assert data['classification'] != 'unknown', data
    assert len(data['entities']) >= 2, data
    assert len(data['summary']) > 30 and data['summary'] != 'Summary unavailable.', data
    assert data['total_ms'] > 0 and all(e['latency_ms'] > 0 for e in data['inference_log']), data
    assert {e['node'] for e in data['inference_log']} >= {'classify', 'extract_entities', 'summarize'}


def benchmark():
    data = request('/healthcare/api/v1/benchmark/run', {
        'text': TEXT, 'task': 'classification', 'models': ['granite-2b-cpu', 'granite-3-2-8b-instruct']})
    assert len(data['results']) == 2
    assert all(not r.get('error') and r.get('output') and r['latency_ms'] > 0 for r in data['results']), data
    assert {r['hardware'] for r in data['results']} == {'cpu', 'gpu'}


def telco():
    data = request('/healthcare/api/v1/benchmark/run', {
        'task': 'telco_anomaly', 'text': 'Tower RAN-0742 throughput dropped 34%, handover failures 12% versus 2% baseline. Adjacent towers normal.',
        'models': ['granite-2b-cpu']})
    result = data['results'][0]
    assert not result.get('error') and 'anomaly' in result['output'].lower(), data


def financial():
    data = request('/finserv/api/v1/score-transaction', {
        'transaction_id': 'verify-' + uuid.uuid4().hex, 'amount': 15000,
        'currency': 'USD', 'country': 'NG', 'merchant_category': 'wire_transfer'})
    assert data['model'] != 'rule-engine-only' and data['inference_ms'] > 0, data
    assert data['risk_level'] in {'low', 'medium', 'high', 'critical'}


def edge():
    for prefix in ['/bitnet', '/litellm']:
        data = request(prefix + '/v1/chat/completions', {
            'model': 'bitnet-2b4t', 'messages': [{'role': 'user', 'content': 'Compressor vibration 6.8 mm/s, baseline 4.2 mm/s. Is this an anomaly?'}], 'max_tokens': 40})
        assert data['choices'][0]['message']['content'] and data['usage']['completion_tokens'] > 0, data


def failure_handling():
    data = request('/healthcare/api/v1/pipeline', {
        'text': 'Hello', 'skip_cache': True, 'classify_model': 'nonexistent-regression-model-cpu'}, expected=502)
    assert 'detail' in data and 'inference_log' not in data


def orchestration():
    agents = request('/orchestrator/api/v1/agents')['agents']
    assert len(agents) >= 2, agents
    workflow = request('/orchestrator/api/v1/workflows', {
        'workflow_type': 'patient_financial_risk',
        'input': {'text': TEXT, 'customer_id': 'synthetic-verification'},
    }, expected=202)
    deadline = time.monotonic() + 110
    while time.monotonic() < deadline:
        result = request('/orchestrator/api/v1/workflows/' + workflow['id'])
        if result['status'] != 'running':
            assert result['status'] == 'completed', result
            assert len(result['steps']) == 2 and all(step['status'] == 'completed' for step in result['steps']), result
            return
        time.sleep(1)
    raise AssertionError('Cross-agent workflow did not finish')


def kafka():
    def oc(*args, **kwargs):
        return subprocess.check_output(['oc', '-n', 'triforce', *args], timeout=115, **kwargs).decode()
    patient = 'verify-' + uuid.uuid4().hex
    record = {'patient_id': patient, 'text': TEXT, 'record_type': 'discharge_summary',
              'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    oc('exec', '-i', 'deploy/redpanda', '--', 'rpk', 'topic', 'produce', 'healthcare.patients.synthetic', input=(json.dumps(record) + '\n').encode())
    # The verification consumer reads real output events and matches the unique patient.
    # Start at the beginning so fast inference cannot race consumer startup.
    process = subprocess.Popen(['oc', '-n', 'triforce', 'exec', 'deploy/redpanda', '--', 'rpk', 'topic',
        'consume', 'healthcare.analysis.results', '-f', '%v\n'], stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 110
        import select
        while time.monotonic() < deadline:
            if not select.select([process.stdout], [], [], 2)[0]:
                continue
            line = process.stdout.readline()
            if not line:
                raise AssertionError('Kafka verification consumer exited without a matching result')
            event = json.loads(line)
            if event.get('patient_id') == patient:
                assert event['result']['classification'] != 'unknown', event
                return
        raise AssertionError('No matching Kafka analysis result within 110 seconds')
    finally:
        process.terminate()
        process.wait(timeout=10)


if __name__ == '__main__':
    checks = {'pipeline': pipeline, 'CPU/GPU benchmark': benchmark, 'Telco analysis': telco,
              'financial scoring': financial, 'edge direct and LiteLLM': edge,
              'cross-agent orchestration': orchestration}
    errors = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(check): name for name, check in checks.items()}
        for future in concurrent.futures.as_completed(futures):
            try:
                future.result()
                print('PASS', futures[future], flush=True)
            except Exception as exc:
                errors.append(futures[future])
                print('FAIL', futures[future], str(exc)[:1200], flush=True)
    for name, check in [('failure reporting', failure_handling)] + ([('Kafka patient workflow', kafka)] if '--kafka' in sys.argv else []):
        try:
            check()
            print('PASS', name, flush=True)
        except Exception as exc:
            errors.append(name)
            print('FAIL', name, str(exc)[:1200], flush=True)
    try:
        assert request('/healthcare/ready')['status'] == 'healthy'
        assert request('/healthcare/api/v1/stats')['total_requests'] >= 3
        capabilities = request('/healthcare/api/v1/capabilities')
        assert isinstance(capabilities['secure'], bool) and isinstance(capabilities['virt'], bool)
        print('PASS readiness, persisted statistics, and deployment capabilities', flush=True)
    except Exception as exc:
        errors.append('readiness/statistics/capabilities')
        print('FAIL readiness/statistics/capabilities', str(exc)[:1200], flush=True)
    raise SystemExit(bool(errors))
