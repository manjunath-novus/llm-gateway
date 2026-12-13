from typing import Final, Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.core.config import Settings

router = APIRouter(
    prefix="/v1",
    tags=["Models"],
)


LOGICAL_MODELS: Final[tuple[str, ...]] = (
    "gateway-fast",
    "gateway-smart",
    "gateway-local",
)


class ModelInfo(BaseModel):
    id: str
    object: Literal["model"] = "model"
    created: int = 0
    owned_by: str = "llm-gateway"


class ModelListResponse(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelInfo]


def resolve_default_provider(
    model: str,
    settings: Settings,
) -> str:
    if model not in LOGICAL_MODELS:
        raise ValueError(f"Unknown logical model: {model}")

    if model == "gateway-local":
        return "ollama"

    return settings.default_provider


@router.get(
    "/models",
    response_model=ModelListResponse,
)
async def list_models() -> ModelListResponse:
    return ModelListResponse(data=[ModelInfo(id=model) for model in LOGICAL_MODELS])
