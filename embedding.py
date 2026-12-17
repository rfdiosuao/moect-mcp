"""Offline Chinese embeddings. Only prepare_models() may access the network.

BAAI/bge-small-zh-v1.5 (MIT), Xenova's per-channel QInt8 ONNX export.
Python 3.11: numpy==2.4.6, onnxruntime==1.32.0, tokenizers==0.22.2.
"""
from __future__ import annotations

import hashlib
import os
import sys
import threading
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

_REPO = "Xenova/bge-small-zh-v1.5"
_REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
_HOSTS = ("https://huggingface.co", "https://hf-mirror.com")
_WEIGHTS = "onnx/model_quantized.onnx"
_TOKENIZER = "tokenizer.json"
_FILES = {
    _WEIGHTS: (24010842, "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc"),
    _TOKENIZER: (439125, "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"),
}
MODEL_ID = f"bge-small-zh-v1.5-qint8-{_REVISION[:8]}-v1"
DIM = 512
_MAX_TOKENS = 512
_MAX_CHARS = 4096  # Bound the tokenizer's work before WordPiece truncation.
_BATCH_SIZE = 16
_WINDOW = 4 * _BATCH_SIZE
_INFERENCE_LOCK = threading.Lock()


def _model_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share"
    return Path(base) / "MoectMCP" / "models" / MODEL_ID


@lru_cache(maxsize=8)
def _sha256(path: Path, mtime_ns: int, inode: int) -> str:
    # The stat fields invalidate cached checks when files change or are replaced.
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _valid(path: Path, name: str) -> bool:
    size, digest = _FILES[name]
    try:
        stat = path.stat()
        return stat.st_size == size and _sha256(path, stat.st_mtime_ns, stat.st_ino) == digest
    except OSError:
        return False


@lru_cache(maxsize=1)
def _package_issues() -> tuple[list[str], list[str]]:
    from importlib.metadata import version

    missing = [p for p in ("numpy", "onnxruntime", "tokenizers") if find_spec(p) is None]
    incompatible = []
    # Tokenizers 1.x removed Tokenizer.encode and enable_truncation.
    if "tokenizers" not in missing and not version("tokenizers").startswith("0."):
        incompatible.append("tokenizers==0.22.2")
    return missing, incompatible


def readiness() -> dict:
    """Check local files and packages without loading the runtime or model."""
    root = _model_dir()
    invalid = [name for name in _FILES if not _valid(root / name, name)]
    missing, incompatible = _package_issues()
    return {"ready": not (invalid or missing or incompatible), "model": MODEL_ID, "dim": DIM,
            "invalid_files": invalid, "missing_packages": missing.copy(),
            "incompatible_packages": incompatible.copy()}


def _download(name: str, target: Path) -> None:
    import tempfile
    from http.client import HTTPException
    from urllib.request import urlopen

    target.parent.mkdir(parents=True, exist_ok=True)
    for host in _HOSTS:
        url = f"{host}/{_REPO}/resolve/{_REVISION}/{name}"
        temp = tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False)
        part = Path(temp.name)
        try:
            with temp, urlopen(url, timeout=30) as response:
                while chunk := response.read(256 * 1024):
                    if temp.tell() + len(chunk) > _FILES[name][0]:
                        raise ValueError("oversize model file")
                    temp.write(chunk)
        except (OSError, HTTPException, ValueError):
            # Do not expose proxy details or signed download URLs to callers.
            continue
        else:
            if _valid(part, name):
                part.replace(target)
                return
        finally:
            part.unlink(missing_ok=True)
    raise RuntimeError(f"模型文件下载或校验失败，无法安装 {name}")


def prepare_models() -> dict:
    """Explicitly install the pinned assets or repair only damaged files."""
    _sha256.cache_clear()
    _package_issues.cache_clear()
    root = _model_dir()
    downloaded = []
    for name in _FILES:
        if not _valid(root / name, name):
            _download(name, root / name)
            downloaded.append(name)
    return {**readiness(), "downloaded": downloaded}


@lru_cache(maxsize=1)
def _numpy():
    # OpenBLAS otherwise starts a worker per logical CPU on first NumPy import.
    # Respect the host's configuration and leave its environment unchanged.
    limit = "numpy" not in sys.modules and "OPENBLAS_NUM_THREADS" not in os.environ
    if limit:
        os.environ["OPENBLAS_NUM_THREADS"] = "1"
    try:
        import numpy
        return numpy
    finally:
        if limit:
            os.environ.pop("OPENBLAS_NUM_THREADS", None)


@lru_cache(maxsize=1)
def _load(root: Path):
    """Called under _INFERENCE_LOCK, so concurrent first calls share one session."""
    if not readiness()["ready"]:
        raise RuntimeError("本地向量模型未就绪，请检查依赖并运行 embedding.prepare_models()")

    import onnxruntime as ort
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(root / _TOKENIZER))
    tokenizer.enable_truncation(max_length=_MAX_TOKENS)
    ort.disable_telemetry_events()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    options.log_severity_level = 3
    session = ort.InferenceSession(str(root / _WEIGHTS), sess_options=options,
                                   providers=["CPUExecutionProvider"])
    return tokenizer, session


def _encode_batch(session, rows: list[tuple[int, list[int]]]) -> np.ndarray:
    np = _numpy()

    # Rows are longest first. Pad only to this batch's actual width.
    ids = np.zeros((len(rows), len(rows[0][1])), dtype=np.int64)
    mask = np.zeros_like(ids)
    for i, (_, tokens) in enumerate(rows):
        ids[i, :len(tokens)] = tokens
        mask[i, :len(tokens)] = 1
    inputs = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
    hidden, = session.run(["last_hidden_state"], inputs)
    cls = hidden[:, 0, :]
    norms = np.linalg.norm(cls, axis=1, keepdims=True)
    if not np.all(np.isfinite(norms) & (norms > 0)):
        raise RuntimeError("本地向量模型返回了无效向量")
    return cls / norms


def embed(texts: list[str], query: bool = False) -> np.ndarray:
    """Return normalized float32 CLS vectors in input order, without network I/O.

    Use query=True for chat search and False for indexing or symmetric similarity.
    The first 4096 characters are tokenized, retaining at most 512 tokens total.
    """
    if not isinstance(texts, list) or any(not isinstance(t, str) for t in texts):
        raise TypeError("texts must be a list of strings")

    # Serialize model runs and bound both tokenization and padded attention.
    # Single-text encode avoids spawning a process-wide Rayon thread pool.
    with _INFERENCE_LOCK:
        np = _numpy()
        result = np.empty((len(texts), DIM), dtype=np.float32)
        if not texts:
            return result
        tokenizer, session = _load(_model_dir())
        for start in range(0, len(texts), _WINDOW):
            rows = []
            for i in range(start, min(start + _WINDOW, len(texts))):
                text = texts[i][:_MAX_CHARS].strip()
                # A lone UTF-16 surrogate must not break the whole batch.
                text = text.encode("utf-8", errors="replace").decode("utf-8")
                if query:
                    text = f"这段对话是关于{text}的"
                rows.append((i, tokenizer.encode(text).ids))
            rows.sort(key=lambda item: len(item[1]), reverse=True)
            offset = 0
            while offset < len(rows):
                count = min(_BATCH_SIZE, _MAX_TOKENS // len(rows[offset][1]))
                batch = rows[offset:offset + count]
                result[[i for i, _ in batch]] = _encode_batch(session, batch)
                offset += count
    return result
