from pathlib import Path
import yaml

def test_readiness_and_capabilities_documented():
    spec = yaml.safe_load((Path(__file__).parents[2] / "contracts/openapi/healthcare-agent.yaml").read_text())
    assert "/ready" in spec["paths"]
    assert "/api/v1/capabilities" in spec["paths"]
    confidence = spec["components"]["schemas"]["ClassifyResponse"]["properties"]["confidence"]
    assert "null" in confidence["type"]
