"""The 500 handler for unhandled exceptions answers a database outage with 503."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.core.errors import PROBLEM_MEDIA_TYPE
from app.core.security_headers import server_error_handler


def _app_failing_with(exc: Exception) -> FastAPI:
    test_app = FastAPI()
    test_app.add_exception_handler(Exception, server_error_handler)

    @test_app.get("/boom")
    async def boom():
        raise exc

    return test_app


def test_database_outage_outside_the_session_dependency_is_503_with_retry_after():
    outage = OperationalError("SELECT 1", {}, Exception("connection refused"))
    with TestClient(_app_failing_with(outage), raise_server_exceptions=False) as client:
        response = client.get("/boom")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.headers["content-type"] == PROBLEM_MEDIA_TYPE
    assert response.json()["detail"] == "The database is temporarily unavailable, please retry"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_any_other_unhandled_exception_is_500_without_retry_after():
    with TestClient(_app_failing_with(RuntimeError("bug")), raise_server_exceptions=False) as client:
        response = client.get("/boom")
    assert response.status_code == 500
    assert "Retry-After" not in response.headers
