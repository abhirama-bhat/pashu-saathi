from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from app import db
from app.config import settings


CLIP_MODEL_ID = "openai/clip-vit-base-patch32"


def _projected_image_features(model, torch, inputs):
    output = model.get_image_features(**inputs)
    # Transformers versions differ: older versions returned the projected
    # tensor directly, while newer versions return a model-output object.
    if hasattr(output, "pooler_output"):
        output = output.pooler_output
    elif isinstance(output, tuple):
        output = output[0]
    return torch.nn.functional.normalize(output, dim=-1)


@lru_cache(maxsize=1)
def _clip():
    try:
        import torch
        from transformers import CLIPModel, CLIPProcessor
    except ImportError as exc:
        raise RuntimeError("Install the project requirements to enable CLIP suggestions.") from exc
    cache_dir = settings.model_cache_path / "clip"
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Photo matching must run locally. Once the model weights are cached, do not
    # contact the model hub while handling a caretaker's photo.
    processor = CLIPProcessor.from_pretrained(
        CLIP_MODEL_ID,
        cache_dir=str(cache_dir),
        local_files_only=True,
    )
    model = CLIPModel.from_pretrained(
        CLIP_MODEL_ID,
        cache_dir=str(cache_dir),
        local_files_only=True,
    )
    model.eval()
    return torch, processor, model


def suggest_matches(query_path: Path, top_k: int = 3, household_id: int | None = None) -> list[dict]:
    """Rank photo candidates. Similarity scores are internal, never probabilities."""
    from PIL import Image

    photos = db.animal_photos(household_id=household_id)
    existing = [row for row in photos if Path(row["path"]).is_file()]
    if not existing:
        return []

    torch, processor, model = _clip()
    with Image.open(query_path) as image:
        query_inputs = processor(images=image.convert("RGB"), return_tensors="pt")
    with torch.inference_mode():
        query_features = _projected_image_features(model, torch, query_inputs)

    best_by_animal: dict[int, dict] = {}
    for row in existing:
        try:
            with Image.open(row["path"]) as image:
                inputs = processor(images=image.convert("RGB"), return_tensors="pt")
            with torch.inference_mode():
                feature = _projected_image_features(model, torch, inputs)
                score = float((query_features @ feature.T).item())
        except Exception:
            continue
        animal_id = int(row["animal_id"])
        if animal_id not in best_by_animal or score > best_by_animal[animal_id]["score"]:
            best_by_animal[animal_id] = {
                "animal_id": animal_id,
                "nickname": row["nickname"],
                "score": score,
            }
    return sorted(best_by_animal.values(), key=lambda item: item["score"], reverse=True)[: max(1, top_k)]
