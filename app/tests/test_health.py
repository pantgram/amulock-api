async def test_health(client):
    response = await client.get("/api/v1/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert "timestamp" in body


async def test_readiness(client):
    response = await client.get("/api/v1/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert "timestamp" in body


async def test_readiness_reports_a_database_problem(client, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import AsyncSession

    async def failing_execute(self, *args, **kwargs):
        raise SQLAlchemyError("connection refused")

    monkeypatch.setattr(AsyncSession, "execute", failing_execute)
    response = await client.get("/api/v1/health/ready")

    # 503, not 500: a dependency outage is not an app bug (liveness /health never touches the DB).
    assert response.status_code == 503
    assert response.json() == {"error": "ServiceUnavailableError", "message": "Database not ready"}
