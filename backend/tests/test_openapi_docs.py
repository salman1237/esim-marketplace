"""Swagger's Authorize box must take a pasted bearer token (docs only)."""
from fastapi.testclient import TestClient

from app.main import app


def test_openapi_uses_one_pasteable_bearer_scheme():
    schema = TestClient(app).get("/openapi.json").json()
    assert schema["components"]["securitySchemes"] == {
        "BearerToken": schema["components"]["securitySchemes"]["BearerToken"]
    }
    assert schema["components"]["securitySchemes"]["BearerToken"]["type"] == "http"
    assert schema["components"]["securitySchemes"]["BearerToken"]["scheme"] == "bearer"
    secured = [
        (path, method)
        for path, item in schema["paths"].items()
        for method, op in item.items()
        if isinstance(op, dict) and op.get("security")
    ]
    assert ("/api/v1/auth/me", "get") in secured
    assert ("/api/v1/partner/me", "get") in secured
    for path, method in secured:
        assert schema["paths"][path][method]["security"] == [{"BearerToken": []}]
    # The public login route stays unauthenticated.
    assert not schema["paths"]["/api/v1/auth/login"]["post"].get("security")
