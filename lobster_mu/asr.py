"""本地离线语音识别（sherpa-onnx + Paraformer 中文）。

零外部依赖：不调用任何云服务 API，模型首次使用时自动下载（优先 hf-mirror，
国内可直连），之后完全离线在 CPU 上运行。输入为 16kHz 单声道 int16 PCM。

模型下载到 data/private/models/ 下，随 ./data 卷持久化，容器重建不丢。
"""

import os
import threading
import time
import urllib.request
from pathlib import Path

from lobster_mu.db import BASE_DIR
from utils.logger import logger

MODEL_NAME = "sherpa-onnx-paraformer-zh-2024-03-09"
MODEL_DIR = Path(BASE_DIR) / "data" / "private" / "models" / MODEL_NAME

# Paraformer 离线识别只需这两个文件；分开下载，避免拉整个 tar 包
_MODEL_FILES = ("model.int8.onnx", "tokens.txt")

# 下载源按顺序回退：hf-mirror 国内可直连，huggingface 作为海外环境兜底
_MIRRORS = (
    f"https://hf-mirror.com/csukuangfj/{MODEL_NAME}/resolve/main",
    f"https://huggingface.co/csukuangfj/{MODEL_NAME}/resolve/main",
)

SAMPLE_RATE = 16000

_lock = threading.Lock()
_recognizer = None
_state = {"ready": False, "loading": False, "error": "", "downloading": False}


def model_paths_ready() -> bool:
    return all((MODEL_DIR / n).is_file() and (MODEL_DIR / n).stat().st_size > 0
               for n in _MODEL_FILES)


def _download(url: str, dest: Path, timeout: int = 60) -> None:
    """下载单个文件到 dest（先写 .part 再改名，避免半截文件被当成可用模型）。"""
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "lobster-mu/1.0"})
    downloaded = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        last_log = 0.0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            downloaded += len(chunk)
            now = time.time()
            if now - last_log > 5:
                last_log = now
                pct = f"{downloaded * 100 // total}%" if total else f"{downloaded >> 20}MB"
                logger.info(f"[asr] 下载 {dest.name} … {pct}")
    if dest.exists():
        dest.unlink()
    os.replace(tmp, dest)


def ensure_model() -> None:
    """确保模型文件就绪，缺失则依次尝试各镜像下载。"""
    if model_paths_ready():
        return
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    _state["downloading"] = True
    try:
        for name in _MODEL_FILES:
            dest = MODEL_DIR / name
            if dest.is_file() and dest.stat().st_size > 0:
                continue
            last_err = None
            for base in _MIRRORS:
                try:
                    logger.info(f"[asr] 首次使用，下载模型文件 {name}（来源 {base}）")
                    _download(f"{base}/{name}", dest, timeout=120)
                    last_err = None
                    break
                except Exception as e:  # 换下一个镜像
                    last_err = e
                    logger.warning(f"[asr] 从 {base} 下载 {name} 失败: {e}")
            if last_err is not None:
                raise RuntimeError(f"模型文件 {name} 下载失败: {last_err}")
    finally:
        _state["downloading"] = False


def _build_recognizer():
    import sherpa_onnx

    return sherpa_onnx.OfflineRecognizer.from_paraformer(
        paraformer=str(MODEL_DIR / "model.int8.onnx"),
        tokens=str(MODEL_DIR / "tokens.txt"),
        num_threads=2,
        sample_rate=SAMPLE_RATE,
        feature_dim=80,
        decoding_method="greedy_search",
        debug=False,
    )


def get_recognizer():
    """懒加载识别器（含模型下载）。并发调用只加载一次。"""
    global _recognizer
    if _recognizer is not None:
        return _recognizer
    with _lock:
        if _recognizer is not None:
            return _recognizer
        _state["loading"] = True
        _state["error"] = ""
        try:
            ensure_model()
            t0 = time.time()
            _recognizer = _build_recognizer()
            _state["ready"] = True
            logger.info(f"[asr] Paraformer 模型加载完成，耗时 {time.time() - t0:.1f}s")
        except Exception as e:
            _state["error"] = str(e)
            logger.error(f"[asr] 初始化失败: {e}")
            raise
        finally:
            _state["loading"] = False
    return _recognizer


def warmup_async() -> None:
    """后台预热：服务启动后即下载/加载模型，用户点击时无需等待。"""
    def _run():
        try:
            get_recognizer()
        except Exception:
            pass  # 已记录日志，不阻断服务启动

    threading.Thread(target=_run, name="asr-warmup", daemon=True).start()


def transcribe_pcm16(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> str:
    """识别 16bit 单声道 PCM。sample_rate 非 16k 时由调用方保证已重采样。"""
    import numpy as np

    if not pcm:
        return ""
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size < SAMPLE_RATE * 0.3:
        return ""
    # 静音/底噪兜底：Paraformer 在纯静音上会吐出 "hello" 之类的幻觉词
    rms = float(np.sqrt(np.mean(np.square(samples)))) if samples.size else 0.0
    if rms < 0.004:
        return ""
    rec = get_recognizer()
    stream = rec.create_stream()
    stream.accept_waveform(sample_rate or SAMPLE_RATE, samples)
    rec.decode_stream(stream)
    return (stream.result.text or "").strip()


def status() -> dict:
    return {
        "ready": bool(_state["ready"]),
        "loading": bool(_state["loading"]),
        "downloading": bool(_state["downloading"]),
        "error": _state["error"],
        "model": MODEL_NAME,
        "installed": model_paths_ready(),
    }
