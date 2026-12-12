"""Local GPU bge-m3 Embedding Service (FastAPI, port 8090)."""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import torch
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sentence_transformers import SentenceTransformer

logger = logging.getLogger("embedding_svc")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

ROOT_ENV = Path(__file__).resolve().parent.parent / ".env"


class EmbeddingSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_ENV) if ROOT_ENV.exists() else None,
        extra="ignore",
    )

    embedding_model_name: str = Field(default="BAAI/bge-m3", alias="EMBEDDING_MODEL_NAME")
    embedding_device: str = Field(default="cuda", alias="EMBEDDING_DEVICE")
    embedding_batch_size: int = Field(default=32, alias="EMBEDDING_BATCH_SIZE")
    embedding_max_length: int = Field(default=512, alias="EMBEDDING_MAX_LENGTH")


settings = EmbeddingSettings()


class _ModelState:
    model: SentenceTransformer | None = None
    device: str = "cpu"
    dim: int = 1024
    load_seconds: float = 0.0


state = _ModelState()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    start = time.perf_counter()
    req_device = settings.embedding_device
    if req_device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError(
            "EMBEDDING_DEVICE=cuda requested, but torch.cuda.is_available() is False. "
            "Verify PyTorch CUDA wheel installation."
        )
    device = req_device if req_device != "cuda" else "cuda"
    model_kwargs: dict[str, Any] = {}
    if device.startswith("cuda"):
        model_kwargs["torch_dtype"] = torch.float16

    logger.info(
        "Loading %s on %s (fp16=%s, max_length=%s, batch_size=%s)...",
        settings.embedding_model_name,
        device,
        device.startswith("cuda"),
        settings.embedding_max_length,
        settings.embedding_batch_size,
    )
    model = SentenceTransformer(
        settings.embedding_model_name,
        device=device,
        model_kwargs=model_kwargs,
    )
    model.max_seq_length = settings.embedding_max_length
    state.model = model
    state.device = str(model.device)
    get_dim = getattr(model, "get_embedding_dimension", None) or model.get_sentence_embedding_dimension
    state.dim = int(get_dim() or 1024)
    state.load_seconds = round(time.perf_counter() - start, 2)
    logger.info("Loaded %s on %s (dim=%d) in %.2fs", settings.embedding_model_name, state.device, state.dim, state.load_seconds)
    yield
    state.model = None
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


app = FastAPI(title="ChatBI bge-m3 Embedding Service", version="0.1.0", lifespan=lifespan)


class EmbedRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1, max_length=256)
    normalize: bool = True


class EmbedResponse(BaseModel):
    model: str
    device: str
    dim: int
    count: int
    embeddings: list[list[float]]
    elapsed_ms: float


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    cuda_mem_mb = (
        round(torch.cuda.memory_allocated() / (1024 * 1024), 1)
        if torch.cuda.is_available()
        else 0.0
    )
    return {
        "status": "ok" if state.model is not None else "loading",
        "model": settings.embedding_model_name,
        "device": state.device,
        "cuda_available": torch.cuda.is_available(),
        "gpu_name": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
        "cuda_mem_allocated_mb": cuda_mem_mb,
        "dim": state.dim,
        "load_seconds": state.load_seconds,
        "pid": os.getpid(),
    }


@app.post("/embed", response_model=EmbedResponse)
def embed(req: EmbedRequest) -> EmbedResponse:
    if state.model is None:
        raise HTTPException(status_code=503, detail="Embedding model not ready")
    t0 = time.perf_counter()
    with torch.inference_mode():
        vectors = state.model.encode(
            req.texts,
            batch_size=settings.embedding_batch_size,
            normalize_embeddings=req.normalize,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return EmbedResponse(
        model=settings.embedding_model_name,
        device=state.device,
        dim=int(vectors.shape[1]),
        count=int(vectors.shape[0]),
        embeddings=vectors.astype("float32").tolist(),
        elapsed_ms=elapsed_ms,
    )
