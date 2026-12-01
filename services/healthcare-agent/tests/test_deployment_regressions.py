"""Regressions found while exercising the deployed demo."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest


def test_shared_url_uses_cpu_key_for_cpu_route(monkeypatch):
    import graph
    monkeypatch.setattr(graph, "LITELLM_API_KEY", "cpu-test")
    monkeypatch.setattr(graph, "GPU_API_KEY", "gpu-test")
    monkeypatch.setattr(graph, "_resolve_api_base", lambda *args: ("https://same", "cpu-model", "cpu"))
    assert graph._get_llm().openai_api_key.get_secret_value() == "cpu-test"


@pytest.mark.asyncio
async def test_inference_failure_is_not_a_success():
    import graph
    with patch.object(graph, "_get_llm") as factory:
        factory.return_value.ainvoke = AsyncMock(side_effect=RuntimeError("unauthorized"))
        with pytest.raises(graph.InferenceError):
            await graph.classify_node({"text": "failure regression", "skip_cache": True})


@pytest.mark.asyncio
async def test_model_overrides_are_request_local():
    import agent, graph
    seen = []
    async def invoke(state):
        await asyncio.sleep(0)
        seen.append(state["classify_model"])
        return {"classification": "progress_note", "entities": [], "summary": "ok", "inference_log": []}
    with patch.object(agent, "healthcare_graph") as compiled:
        compiled.ainvoke.side_effect = invoke
        before = graph.CLASSIFY_MODEL
        await asyncio.gather(
            agent._run_pipeline_with_models("one", classify_model="model-a"),
            agent._run_pipeline_with_models("two", classify_model="model-b"),
        )
        assert set(seen) == {"model-a", "model-b"}
        assert graph.CLASSIFY_MODEL == before


@pytest.mark.asyncio
async def test_explicit_model_is_not_rerouted(monkeypatch):
    import graph
    monkeypatch.setattr(graph, '_resolve_api_base', lambda *args: (_ for _ in ()).throw(AssertionError('explicit model was rerouted')))
    route = await graph._route_model({'ner_model': 'granite-2b-cpu'}, 'ner_model', 'default')
    assert route[1:] == ('granite-2b-cpu', 'cpu')


def test_domain_benchmark_prompts_are_explicit():
    import benchmark
    assert "network" in benchmark.TASK_PROMPTS["telco_anomaly"]["system"].lower()
    assert "scada" in benchmark.TASK_PROMPTS["energy_scada"]["system"].lower()


@pytest.mark.asyncio
async def test_unknown_benchmark_task_rejected():
    import benchmark
    with pytest.raises(ValueError):
        await benchmark.run_single("cpu", "typo", "test")


@pytest.mark.asyncio
async def test_explicit_cpu_model_does_not_use_gpu_endpoint(monkeypatch):
    import config, llm_client
    monkeypatch.setattr(config, "GPU_API_BASE", "https://gpu.invalid")
    with patch("httpx.AsyncClient") as client:
        response = client.return_value.__aenter__.return_value.post
        response.side_effect = RuntimeError("stop after capture")
        await llm_client.call_llm("granite-2b-int8", "test", api_base="https://cpu.invalid", api_key="cpu")
        assert response.call_args.args[0] == "https://cpu.invalid/v1/chat/completions"


def test_pipeline_endpoint_reports_upstream_failure(monkeypatch):
    import agent, graph
    from fastapi.testclient import TestClient
    monkeypatch.setattr(agent, "run_graph", AsyncMock(side_effect=graph.InferenceError("Document classification failed")))
    response = TestClient(agent.app).post("/api/v1/pipeline", json={"text": "test"})
    assert response.status_code == 502
    assert response.json() == {"detail": "Document classification failed"}


def test_a2a_does_not_complete_a_failed_inference(monkeypatch):
    import agent, graph
    from fastapi.testclient import TestClient
    monkeypatch.setattr(agent, "run_graph", AsyncMock(side_effect=graph.InferenceError("Inference failed")))
    response = TestClient(agent.app).post('/a2a', json={
        'id': 'regression', 'method': 'tasks/send', 'params': {'id': 'task', 'message': {'parts': [{'text': 'test'}]}},
    })
    assert response.json()['result']['status']['state'] == 'failed'


@pytest.mark.asyncio
async def test_kafka_retries_startup_failure():
    from kafka_consumer import HealthcareKafkaPipeline
    pipeline = HealthcareKafkaPipeline()
    async def start():
        if pipeline.start.await_count == 1:
            raise ConnectionError('broker starting')
        pipeline._stopping = True
        pipeline.consumer = AsyncMock()
        pipeline.consumer.__aiter__.return_value = []
    pipeline.start = AsyncMock(side_effect=start)
    pipeline._disconnect = AsyncMock()
    await pipeline.run()
    assert pipeline.start.await_count == 2


@pytest.mark.asyncio
async def test_readiness_awaits_kafka_metadata(monkeypatch):
    import agent, db
    from unittest.mock import MagicMock
    pipeline = MagicMock(_running=True)
    pipeline.consumer.topics = AsyncMock(return_value={'healthcare.patients.synthetic'})
    pipeline.consumer.partitions_for_topic.return_value = {0}
    monkeypatch.setattr(agent, 'kafka_pipeline', pipeline)
    monkeypatch.setattr(db, '_pool', MagicMock(fetchval=AsyncMock(return_value=0)))
    with patch('httpx.AsyncClient') as client:
        client.return_value.__aenter__.return_value.get = AsyncMock(return_value=MagicMock(status_code=200))
        response = await agent.readiness()
    assert response.status_code == 200
    pipeline.consumer.topics.assert_awaited_once()
