"""Healthcare Agent — LangGraph-powered FastAPI application with A2A protocol.

Multi-step clinical NLP agent: classify → extract entities → check drug
interactions (conditional) → summarize. All inference on Intel Xeon 6 CPU
via MAAS/LiteLLM. MCP tools provide FHIR data and drug interaction checking.
"""

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from contextlib import suppress

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

import config
import db
import models

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("healthcare-agent")

kafka_pipeline = None
healthcare_graph = None

SERVICE_PORT = int(os.environ.get("SERVICE_PORT", "8081"))


async def run_graph(text: str, patient_id: str = None, skip_cache: bool = False, **model_overrides) -> dict:
    """Execute the full LangGraph pipeline on a clinical text."""
    global healthcare_graph
    if healthcare_graph is None:
        from graph import build_graph
        healthcare_graph = await build_graph()

    result = await healthcare_graph.ainvoke({
        "messages": [],
        "patient_id": patient_id or str(uuid.uuid4()),
        "text": text,
        "classification": None,
        "entities": [],
        "drug_interactions": [],
        "summary": None,
        "inference_log": [],
        "skip_cache": skip_cache,
        **model_overrides,
    })

    for entry in result.get("inference_log", []):
        await db.log_inference(
            agent_name="healthcare-agent",
            model=entry.get("model", "unknown"),
            task_type=entry.get("node", "unknown"),
            latency_ms=entry.get("latency_ms", 0),
            accelerator=entry.get("accelerator", "cpu"),
            kv_cache_hit=entry.get("kv_cache_hit", False),
        )

    return result


@asynccontextmanager
async def lifespan(app):
    global kafka_pipeline, healthcare_graph
    await db.init_pool()

    import adaptive_cache
    await adaptive_cache.init_cache()

    from attestation import get_litellm_api_key, is_running_in_tdx
    api_key = await get_litellm_api_key()
    if api_key:
        from graph import set_api_key
        set_api_key(api_key)

    in_tdx = await is_running_in_tdx()
    if in_tdx:
        logger.info("Running inside TDX Trust Domain — inference data is hardware-encrypted")
    else:
        logger.info("Running in standard mode (no TDX)")

    from graph import build_graph
    healthcare_graph = await build_graph()
    logger.info("LangGraph healthcare pipeline compiled")

    kafka_servers = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "")
    kafka_task = None
    if kafka_servers:
        from kafka_consumer import HealthcareKafkaPipeline
        kafka_pipeline = HealthcareKafkaPipeline(graph_fn=run_graph)
        kafka_task = asyncio.create_task(kafka_pipeline.run())
        logger.info("Kafka pipeline started")

    yield

    if kafka_pipeline:
        await kafka_pipeline.stop()
    if kafka_task:
        kafka_task.cancel()
        with suppress(asyncio.CancelledError):
            await kafka_task
    await db.close_pool()


app = FastAPI(title="Triforce Healthcare Agent", version=config.TRIFORCE_VERSION, lifespan=lifespan)


from graph import InferenceError


@app.exception_handler(InferenceError)
async def inference_error_handler(request, exc):
    logger.warning("Inference failed: %s", exc)
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.get("/ready")
async def readiness():
    import httpx
    dependencies = {"postgres": "down", "kafka": "down", "litellm": "down"}
    try:
        if db._pool:
            await db._pool.fetchval("SELECT COUNT(*) FROM inference_log")
            dependencies["postgres"] = "up"
    except Exception:
        pass
    if kafka_pipeline and kafka_pipeline._running:
        topics = await kafka_pipeline.consumer.topics()
        if "healthcare.patients.synthetic" in topics and kafka_pipeline.consumer.partitions_for_topic("healthcare.patients.synthetic"):
            dependencies["kafka"] = "up"
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(config.LITELLM_API_BASE.rstrip("/") + "/v1/models",
                headers={"Authorization": "Bearer " + config.LITELLM_API_KEY})
            if response.status_code == 200:
                dependencies["litellm"] = "up"
    except Exception:
        pass
    healthy = all(v == "up" for v in dependencies.values())
    return JSONResponse(status_code=200 if healthy else 503, content={
        "status": "healthy" if healthy else "degraded",
        "dependencies": dependencies,
    })


@app.get("/api/v1/capabilities")
async def capabilities():
    # These flags are set by Helm only when the corresponding workloads are enabled.
    return {
        "secure": os.environ.get("CONFIDENTIAL_ENABLED", "false").lower() == "true",
        "virt": os.environ.get("VIRTUALIZATION_ENABLED", "false").lower() == "true",
        "version": config.TRIFORCE_VERSION,
    }


# --- Health ---

@app.get("/health")
async def health():
    return models.HealthResponse(status=models.HealthStatus.healthy)


# --- A2A Protocol ---

@app.get("/.well-known/agent-card.json")
async def agent_card():
    card = models.AgentCard(url=f"http://localhost:{SERVICE_PORT}")
    return card.model_dump()


@app.post("/a2a")
async def a2a_endpoint(request: models.JsonRpcRequest):
    if request.method == "tasks/send":
        params = request.params or {}
        task_id = params.get("id", str(uuid.uuid4()))
        message = params.get("message", {})
        parts = message.get("parts", [])
        text = parts[0].get("text", "") if parts else ""
        task_state = "completed"
        try:
            result = await run_graph(text, patient_id=task_id)
            artifacts = []

            if result.get("classification"):
                artifacts.append(models.Artifact(
                    parts=[models.Part(text=f"Classification: {result['classification']}")]
                ))

            if result.get("entities"):
                entity_text = json.dumps(result["entities"][:10])
                artifacts.append(models.Artifact(
                    parts=[models.Part(text=f"Entities: {entity_text}")]
                ))

            if result.get("drug_interactions"):
                interaction_text = json.dumps(result["drug_interactions"])
                artifacts.append(models.Artifact(
                    parts=[models.Part(text=f"Drug Interactions: {interaction_text}")]
                ))

            if result.get("summary"):
                artifacts.append(models.Artifact(
                    parts=[models.Part(text=result["summary"])]
                ))

            if not artifacts:
                artifacts = [models.Artifact(parts=[models.Part(text="Analysis complete")])]

            steps = len(result.get("inference_log", []))
            logger.info("A2A task %s completed: %d graph steps", task_id, steps)

        except Exception as e:
            logger.error("A2A task %s failed: %s", task_id, e)
            task_state = "failed"
            artifacts = [models.Artifact(parts=[models.Part(text=f"Error: {e}")])]

        return models.JsonRpcResponse(
            id=request.id,
            result=models.Task(
                id=task_id,
                contextId=str(uuid.uuid4()),
                status=models.TaskStatus(state=task_state),
                artifacts=artifacts,
            ),
        )

    if request.method == "tasks/get":
        task_id = (request.params or {}).get("id", "unknown")
        return models.JsonRpcResponse(
            id=request.id,
            result=models.Task(
                id=task_id,
                status=models.TaskStatus(state="completed"),
            ),
        )

    if request.method == "tasks/cancel":
        task_id = (request.params or {}).get("id", "unknown")
        return models.JsonRpcResponse(
            id=request.id,
            result=models.Task(
                id=task_id,
                status=models.TaskStatus(state="failed"),
            ),
        )

    return JSONResponse(
        content={
            "jsonrpc": "2.0",
            "id": request.id,
            "error": {"code": -32601, "message": f"Method not found: {request.method}"},
        }
    )


# --- Clinical NLP Endpoints (graph-powered) ---

def _to_medical_entities(raw_entities: list) -> list:
    valid_types = [t.value for t in models.EntityType]
    entities = []
    for e in raw_entities:
        entity_type = e.get("type", "condition")
        if entity_type in valid_types:
            entities.append(models.MedicalEntity(
                text=e["text"],
                type=models.EntityType(entity_type),
                start=e.get("start", 0),
                end=e.get("end", len(e["text"])),
            ))
    return entities


def _model_for_node(result: dict, node: str) -> str:
    """Extract the actual model used for a pipeline node from inference_log."""
    return next(
        (e.get("model", "unknown") for e in result.get("inference_log", []) if e.get("node") == node),
        "unknown",
    )


def _hardware_for_node(result: dict, node: str) -> str:
    """Extract the hardware (cpu/gpu) used for a pipeline node from inference_log."""
    return next(
        (e.get("accelerator", "cpu") for e in result.get("inference_log", []) if e.get("node") == node),
        "cpu",
    )


@app.post("/api/v1/classify")
async def classify_document(req: models.ClassifyRequest):
    result = await run_graph(req.text)
    total_ms = sum(e.get("latency_ms", 0) for e in result.get("inference_log", []) if e.get("node") == "classify")

    return models.ClassifyResponse(
        classification=models.DocumentType(result.get("classification", "unknown")),
        confidence=None,
        model=_model_for_node(result, "classify"),
        accelerator=_hardware_for_node(result, "classify"),
        inference_ms=total_ms,
    )


@app.post("/api/v1/extract-entities")
async def extract_entities(req: models.ExtractEntitiesRequest):
    result = await run_graph(req.text)
    total_ms = sum(e.get("latency_ms", 0) for e in result.get("inference_log", []) if e.get("node") == "extract_entities")

    entities = _to_medical_entities(result.get("entities", []))

    return models.ExtractEntitiesResponse(
        entities=entities,
        model=_model_for_node(result, "extract_entities"),
        accelerator=_hardware_for_node(result, "extract_entities"),
        inference_ms=total_ms,
    )


@app.post("/api/v1/summarize")
async def summarize_record(req: models.SummarizeRequest):
    result = await run_graph(req.text)
    total_ms = sum(e.get("latency_ms", 0) for e in result.get("inference_log", []) if e.get("node") == "summarize")

    return models.SummarizeResponse(
        summary=result.get("summary", "Summary unavailable."),
        model=_model_for_node(result, "summarize"),
        accelerator=_hardware_for_node(result, "summarize"),
        inference_ms=total_ms,
    )


async def _run_pipeline_with_models(text: str, patient_id: str = None,
                                     classify_model: str = None, ner_model: str = None,
                                     summarize_model: str = None,
                                     skip_cache: bool = False) -> models.PipelineResponse:
    """Run pipeline with optional model overrides."""
    result = await run_graph(
        text, patient_id=patient_id, skip_cache=skip_cache,
        classify_model=classify_model, ner_model=ner_model,
        summarize_model=summarize_model,
    )

    inference_log = result.get("inference_log", [])
    total_ms = sum(e.get("latency_ms", 0) for e in inference_log)

    AVG_TOKENS = {"classify": 90, "extract_entities": 200, "summarize": 300}
    gpu_tokens = sum(
        AVG_TOKENS.get(e.get("node", ""), 100)
        for e in inference_log
        if e.get("accelerator") == "gpu"
    )
    cost_per_req = gpu_tokens * config.GPU_COST_PER_TOKEN
    cost_monthly = round(cost_per_req * config.DEFAULT_DAILY_REQUESTS * config.DAYS_PER_MONTH, 2)

    entities = _to_medical_entities(result.get("entities", []))

    return models.PipelineResponse(
        classification=result.get("classification", "unknown"),
        entities=entities,
        drug_interactions=result.get("drug_interactions", []),
        summary=result.get("summary", "Summary unavailable."),
        inference_log=[models.PipelineStepLog(**e) for e in inference_log],
        total_ms=total_ms,
        cost_monthly=cost_monthly,
    )


@app.post("/api/v1/pipeline")
async def run_pipeline(req: models.PipelineRequest):
    return await _run_pipeline_with_models(
        req.text, req.patient_id,
        req.classify_model, req.ner_model, req.summarize_model,
        skip_cache=req.skip_cache,
    )


@app.post("/api/v1/pipeline/compare")
async def compare_pipelines(req: models.PipelineRequest):
    import adaptive_cache
    await adaptive_cache.reset()
    baseline = await _run_pipeline_with_models(req.text, req.patient_id)

    await adaptive_cache.reset()
    optimized = await _run_pipeline_with_models(
        req.text, req.patient_id,
        req.classify_model, req.ner_model, req.summarize_model,
    )

    delta = baseline.total_ms - optimized.total_ms
    speedup = f"{baseline.total_ms / optimized.total_ms:.1f}x" if optimized.total_ms > 0 else "N/A"

    return models.PipelineCompareResponse(
        baseline=baseline,
        optimized=optimized,
        delta_ms=delta,
        speedup=speedup,
    )


@app.get("/api/v1/stats")
async def inference_stats():
    return await db.get_inference_stats()


@app.get("/api/v1/adaptive/stats")
async def adaptive_stats():
    import adaptive_cache
    return adaptive_cache.get_stats()


@app.post("/api/v1/adaptive/reset")
async def adaptive_reset():
    import adaptive_cache
    await adaptive_cache.reset()
    return {"status": "reset", "cache_size": 0}


@app.get("/api/v1/modules")
async def list_modules():
    enabled = [m.strip() for m in os.environ.get("MODULES_ENABLED", "").split(",") if m.strip()]
    return {"enabled": enabled, "count": len(enabled)}


@app.get("/api/v1/benchmark/models")
async def benchmark_models():
    import benchmark
    return benchmark.list_available_models()


@app.post("/api/v1/benchmark/run")
async def benchmark_run(req: dict):
    import benchmark
    task = req.get("task", "classification")
    text = req.get("text", "")
    models = req.get("models", ["granite-2b-cpu"])
    if not text:
        raise HTTPException(422, "text is required")
    if task not in benchmark.TASK_PROMPTS:
        raise HTTPException(422, "Unsupported benchmark task")
    return await benchmark.run_comparison(task, text, models)


@app.get("/api/v1/speculative/status")
async def speculative_status():
    import speculative
    return speculative.status()


@app.post("/api/v1/speculative/run")
async def speculative_run(req: dict):
    import speculative
    text = req.get("text", "")
    if not text:
        raise HTTPException(422, "text is required")
    return await speculative.run(
        text=text,
        task=req.get("task", "summarization"),
        max_tokens=req.get("max_tokens"),
    )


@app.post("/api/v1/fusion")
async def fusion_endpoint(req: dict):
    import fusion
    prompt = req.get("prompt", "")
    task = req.get("task", "general")
    if not prompt:
        return {"error": "prompt is required"}
    return await fusion.run_fusion(prompt, task)


@app.post("/api/v1/benchmark/guidellm")
async def guidellm_start(req: dict):
    import guidellm_runner
    model = req.get("model", "granite-2b-cpu")
    job_id = await guidellm_runner.start_benchmark(
        model=model,
        rate_type=req.get("rate_type", "synchronous"),
        max_requests=req.get("max_requests", 10),
        max_seconds=req.get("max_seconds", 60),
    )
    return {"job_id": job_id, "status": "queued", "model": model}


@app.get("/api/v1/benchmark/guidellm/{job_id}")
async def guidellm_status(job_id: str):
    import guidellm_runner
    job = guidellm_runner.get_job(job_id)
    if not job:
        return {"error": "Job not found", "job_id": job_id}
    return job


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=SERVICE_PORT)
