import shutil
from pathlib import Path


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for item in path.rglob("*"):
            if not item.is_file():
                continue
            try:
                total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _resolve_model_path(model_root: str, model_id: str) -> Path:
    if ".." in Path(model_id).parts:
        raise ValueError("拒绝路径穿越")

    parts = model_id.strip("/\\").split("/")
    if len(parts) != 3 or parts[0] != "hf":
        raise ValueError("模型 ID 无效，需为 hf/组织/仓库")
    # "." / "" segments collapse in pathlib ("hf/./." -> MODEL_ROOT/hf): reject them
    # so a delete can only ever hit one repo directory.
    if any(part in ("", ".", "..") or "\\" in part for part in parts[1:]):
        raise ValueError("拒绝路径穿越")

    root = Path(model_root).resolve()
    target = (root / Path(*parts)).resolve()
    if not target.is_relative_to(root) or target.parent.parent != root / "hf":
        raise ValueError("拒绝路径穿越")
    return target


def scan_hf_library(model_root: str) -> list[dict]:
    hf_root = Path(model_root) / "hf"
    if not hf_root.is_dir():
        return []

    items: list[dict] = []
    try:
        org_dirs = sorted(hf_root.iterdir())
    except OSError:
        return []

    for org_dir in org_dirs:
        if not org_dir.is_dir():
            continue
        try:
            repo_dirs = sorted(org_dir.iterdir())
        except OSError:
            continue
        for repo_dir in repo_dirs:
            if not repo_dir.is_dir():
                continue
            name = f"{org_dir.name}/{repo_dir.name}"
            items.append(
                {
                    "id": f"hf/{name}",
                    "name": name,
                    "path": str(repo_dir),
                    "target": "vllm",
                    "size_bytes": _dir_size_bytes(repo_dir),
                }
            )
    return items


def delete_model(model_root: str, model_id: str) -> None:
    target = _resolve_model_path(model_root, model_id)
    if not target.exists():
        raise FileNotFoundError(model_id)
    shutil.rmtree(target)
