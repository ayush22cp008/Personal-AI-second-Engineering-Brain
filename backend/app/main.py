import os

from dotenv import load_dotenv
from fastapi import FastAPI

load_dotenv()

app = FastAPI(
    title=os.getenv("APP_NAME", "Personal AI Engineering Brain"),
    version="0.1.0",
)


@app.get("/api/v1/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
