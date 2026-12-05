"""FastAPI read layer: python -m uvicorn api.main:app"""

from fastapi import FastAPI

app = FastAPI(title="Sector Dashboard API")


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok"}
