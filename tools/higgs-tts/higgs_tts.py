#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dlgus8648

"""higgs_tts — AnnoySpeaker의 Higgs TTS 3 (4B) 엔진 worker.

GUI와 같은 프로세스가 아니라 **자체 venv(mlx-audio)** 에서 따로 실행되는 CLI다.
GUI는 gui/engines.py의 계약대로 이 스크립트를 부른다(이슈 #70, #73).

하위 명령:
  export      내보내기 CLI 계약 — stdin 텍스트를 m4a로 (kb-tts-export와 같은
              인자·진행률 줄). 문장 단위로 생성해 WAV에 누적한 뒤 afconvert.
  voices      음성 목록 계약 — `--list-voices`로 "id\\tname\\tlang\\tquality".
              음성 = <voices-dir>/<id>/{ref.wav, ref.txt, meta.json} 참조 클립.
  convert     (설치용) 모델을 받아 N비트로 양자화하고 코덱 텐서를 붙인다.
  make-voice  (설치용) 참조 없이 한 문장을 생성해 새 참조 음성으로 저장.

설계 메모 (측정 근거는 dev-log 20):
- Higgs는 프리셋 음성이 없고 참조 없이 생성하면 문장마다 화자가 바뀐다 →
  export는 항상 참조 클립으로 목소리를 고정한다.
- 연속 속도/음높이 제어가 없다 → GStreamer `pitch`(soundtouch)로 후처리.
- mlx_audio.convert는 코덱 텐서를 빠뜨리고, 원본 코덱 로딩엔 PyTorch가 든다
  → 코덱은 safetensors에서 직접 읽어 bf16→fp32로 붙인다(torch 불필요).

모듈 최상위는 표준 라이브러리만 import한다 — 순수 함수(문장 분할·음성 폴더·
후처리 명령·safetensors 파싱)를 mlx 없는 CI에서 단위 테스트하기 위해서다
(tests/test_higgs_worker.py). numpy·mlx·mlx_audio는 쓰는 함수 안에서 import.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path

DEFAULT_REPO = "bosonai/higgs-tts-3-4b"
CODEC_PREFIX = "tied.embedding.modality_embeddings.0.model."
GST_LAUNCH = os.environ.get(
    "ANNOYSPEAKER_GST_LAUNCH",
    "/Library/Frameworks/GStreamer.framework/Versions/1.0/bin/gst-launch-1.0",
)
AFCONVERT = "/usr/bin/afconvert"

# 한 번의 generate()에 넣을 최대 글자 수 — 이보다 긴 문장만 공백에서 자른다.
# 문장끼리는 합치지 않는다: Higgs는 대화형 TTS라 여러 문장을 한 번에 넣으면
# 대화의 상대 대사를 다른 목소리로 "연기"한다(실측 — 같은 파일 안에서 화자가
# 바뀜, dev-log 22). 문장마다 참조 음성을 다시 붙여 생성하면 목소리가 고정된다.
MAX_CHUNK_CHARS = 150
# 음성 복제 권장 샘플링 (모델 AGENTS.md: temperature 0.8, top_k 50)
DEFAULT_TEMPERATURE = 0.8
DEFAULT_TOP_K = 50
# 청크 사이 무음 (AVSpeech 경로의 postUtteranceDelay 0.25초와 맞춤)
CHUNK_GAP_S = 0.25
# 생성 프레임 상한 = 기본 + 글자당. Higgs는 25fps이고 한국어는 초당 6~7자라
# 글자당 ~4프레임이면 충분 — 10프레임은 2.5배 여유. 모델이 멈추지 않고
# 헛소리를 이어가는 경우(runaway)를 이 상한이 막는다.
_FRAMES_BASE = 75
_FRAMES_PER_CHAR = 10
_FRAMES_MAX = 2048

# 문장 = 종결부호(+ 바로 뒤 닫는 따옴표·괄호)까지. 닫는 따옴표가 다음 문장
# 앞에 붙지 않게 함께 묶는다: “그만 거둘까?” → 한 문장.
_SENTENCE_RE = re.compile(r".+?(?:[.!?…。！？]+[\"'”’）)\]」』]*|$)")


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr, flush=True)


# ---- 순수 함수 (표준 라이브러리만) -------------------------------------------


def split_chunks(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """텍스트를 생성 단위 청크(= 문장)로 나눈다.

    공백을 정리하고 문장 종결부호(.!?… 등, 뒤따르는 닫는 따옴표 포함) 뒤에서
    자른다. **문장끼리는 합치지 않는다** — 한 번에 여러 문장을 넣으면 모델이
    대화 상대를 다른 목소리로 연기한다(MAX_CHUNK_CHARS 주석). 한 문장이
    max_chars를 넘으면 마지막 공백에서(공백이 너무 앞이면 강제로) 자른다.
    글자·숫자가 없는 조각(부호만)은 버린다.
    """
    flat = re.sub(r"\s+", " ", text).strip()
    if not flat:
        return []

    pieces: list[str] = []
    for sentence in (m.group(0).strip() for m in _SENTENCE_RE.finditer(flat)):
        while len(sentence) > max_chars:
            cut = sentence.rfind(" ", 0, max_chars + 1)
            if cut <= max_chars // 3:
                cut = max_chars
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if sentence:
            pieces.append(sentence)

    return [p for p in pieces if any(ch.isalnum() for ch in p)]


def frame_limit(chunk: str) -> int:
    """청크 하나에 허용할 최대 생성 프레임 수."""
    return min(_FRAMES_MAX, _FRAMES_BASE + _FRAMES_PER_CHAR * len(chunk))


def list_voices(voices_dir: Path) -> list[tuple[str, str, str, str]]:
    """참조 음성 폴더를 (id, name, lang, quality) 목록으로. id 순 정렬.

    <voices_dir>/<id>/ref.wav + ref.txt가 있어야 음성으로 인정한다.
    meta.json(선택)의 name/lang을 쓰고, 없으면 name=id, lang="multi".
    """
    voices: list[tuple[str, str, str, str]] = []
    if not voices_dir.is_dir():
        return voices
    for d in sorted(p for p in voices_dir.iterdir() if p.is_dir()):
        if not ((d / "ref.wav").is_file() and (d / "ref.txt").is_file()):
            continue
        meta: dict = {}
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        name = str(meta.get("name") or d.name).replace("\t", " ")
        lang = str(meta.get("lang") or "multi").replace("\t", " ")
        voices.append((d.name, name, lang, "reference"))
    return voices


def needs_postprocess(tempo: float, pitch: float) -> bool:
    """속도/음높이 후처리(GStreamer pitch)가 필요한지."""
    return abs(tempo - 1.0) > 1e-3 or abs(pitch - 1.0) > 1e-3


def postprocess_argv(src: Path, dst: Path, tempo: float, pitch: float) -> list[str]:
    """WAV에 속도(tempo, 음높이 보존)·음높이(pitch 배율)를 적용하는 gst-launch argv.

    gst-launch는 argv 토큰을 각각 이스케이프하므로 공백 있는 경로도 한 토큰으로
    넘기면 된다(셸을 거치지 않음).
    """
    return [
        GST_LAUNCH,
        "-q",
        "filesrc",
        f"location={src}",
        "!",
        "wavparse",
        "!",
        "audioconvert",
        "!",
        "pitch",
        f"tempo={tempo:.3f}",
        f"pitch={pitch:.3f}",
        "!",
        "audioconvert",
        "!",
        "audio/x-raw,format=S16LE",
        "!",
        "wavenc",
        "!",
        "filesink",
        f"location={dst}",
    ]


def read_safetensors_prefixed(path: Path, prefix: str) -> dict[str, tuple[str, list[int], bytes]]:
    """safetensors 파일에서 prefix로 시작하는 텐서만 (dtype, shape, raw bytes)로 읽는다.

    형식: [u64 LE 헤더 길이][JSON 헤더][데이터]. 전체를 메모리에 올리지 않고
    필요한 텐서 구간만 seek해서 읽는다(9GB 체크포인트에서 코덱 ~400MB만).
    """
    out: dict[str, tuple[str, list[int], bytes]] = {}
    with open(path, "rb") as f:
        (header_len,) = struct.unpack("<Q", f.read(8))
        header = json.loads(f.read(header_len))
        base = 8 + header_len
        for key, meta in header.items():
            if key == "__metadata__" or not key.startswith(prefix):
                continue
            start, end = meta["data_offsets"]
            f.seek(base + start)
            out[key] = (meta["dtype"], list(meta["shape"]), f.read(end - start))
    return out


def tensor_to_f32(dtype: str, shape: list[int], raw: bytes):
    """safetensors raw bytes → float32 numpy 배열. BF16은 상위 16비트로 확장."""
    import numpy as np

    if dtype == "BF16":
        u16 = np.frombuffer(raw, dtype="<u2")
        arr = (u16.astype(np.uint32) << 16).view(np.float32)
    elif dtype == "F16":
        arr = np.frombuffer(raw, dtype="<f2").astype(np.float32)
    elif dtype == "F32":
        arr = np.frombuffer(raw, dtype="<f4")
    else:
        raise ValueError(f"unsupported codec tensor dtype: {dtype}")
    return arr.reshape(shape)


# ---- 오디오 입출력 -----------------------------------------------------------


def _pcm16(samples, volume: float = 1.0) -> bytes:
    import numpy as np

    a = np.asarray(samples, dtype=np.float32).reshape(-1) * float(volume)
    return (np.clip(a, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def _open_wav(path: Path, sample_rate: int) -> wave.Wave_write:
    w = wave.open(str(path), "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(sample_rate)
    return w


def _load_model(model_dir: Path):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")  # 로컬 모델만 — 네트워크 조회 금지
    from mlx_audio.tts.utils import load

    return load(str(model_dir))


def _generate(model, text: str, **kw):
    return next(model.generate(text=text, max_new_tokens=frame_limit(text), **kw))


# ---- 하위 명령 ---------------------------------------------------------------


def cmd_voices(args: argparse.Namespace) -> int:
    for ident, name, lang, quality in list_voices(Path(args.voices_dir)):
        print(f"{ident}\t{name}\t{lang}\t{quality}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    out = Path(args.out)
    raw_wav = Path(f"{out}.tmp.wav")
    proc_wav = Path(f"{out}.tmp.proc.wav")
    voices_dir = Path(args.voices_dir)

    text = sys.stdin.buffer.read().decode("utf-8", "replace")
    chunks = split_chunks(text)
    if not chunks:
        eprint("Error: empty text on stdin")
        return 1

    voices = list_voices(voices_dir)
    voice_id = args.voice or (voices[0][0] if voices else None)
    eprint(
        f"Encoding {len(chunks)} chunk(s) → {out} (rate={args.rate:.2f} "
        f"pitch={args.pitch:.2f} volume={args.volume:.2f} voice={voice_id or '(none)'})"
    )
    for p in (out, raw_wav, proc_wav):
        p.unlink(missing_ok=True)

    model = _load_model(Path(args.model))

    ref_kw: dict = {}
    if voice_id and (voices_dir / voice_id / "ref.wav").is_file():
        vdir = voices_dir / voice_id
        ref_kw = {
            "ref_audio_codes": model.encode_reference_audio(str(vdir / "ref.wav")),
            "ref_text": (vdir / "ref.txt").read_text(encoding="utf-8").strip(),
        }
    else:
        eprint(f"Warning: voice '{voice_id}' not found — 참조 없이 생성(문장마다 목소리가 바뀜)")

    gap = b"\x00\x00" * int(model.sample_rate * CHUNK_GAP_S)
    with _open_wav(raw_wav, model.sample_rate) as w:
        for i, chunk in enumerate(chunks):
            result = _generate(
                model,
                chunk,
                temperature=args.temperature,
                top_k=args.top_k,
                seed=args.seed + i,
                **ref_kw,
            )
            w.writeframes(_pcm16(result.audio, args.volume))
            if i + 1 < len(chunks):
                w.writeframes(gap)
            eprint(f"  ... {i + 1}/{len(chunks)} chunks")

    src = raw_wav
    if needs_postprocess(args.rate, args.pitch):
        subprocess.run(postprocess_argv(raw_wav, proc_wav, args.rate, args.pitch), check=True)
        src = proc_wav

    eprint("Converting WAV → m4a (AAC) ...")
    subprocess.run([AFCONVERT, "-f", "m4af", "-d", "aac", str(src), str(out)], check=True)
    for p in (raw_wav, proc_wav):
        p.unlink(missing_ok=True)
    eprint(f"Saved: {out}")
    return 0


def cmd_convert(args: argparse.Namespace) -> int:
    """모델 다운로드 → N비트 양자화 → 코덱 텐서 부착. 실패 시 대상 폴더를 남기지 않는다."""
    from huggingface_hub import snapshot_download

    out = Path(args.out)
    partial = out.with_name(out.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)

    eprint(f"[1/3] 모델 받기: {args.repo} (이미 받았으면 캐시 사용)")
    snapshot = Path(snapshot_download(args.repo))

    eprint(f"[2/3] {args.bits}비트 양자화 → {out}")
    # 양자화엔 코덱이 필요 없다. 원본 코덱 로딩(post_load_hook)은 bf16 때문에
    # PyTorch를 요구하므로 변환 동안만 건너뛰고, 코덱은 아래에서 직접 붙인다.
    from mlx_audio.convert import convert
    from mlx_audio.tts.models.higgs_audio_v3 import model as higgs_model

    higgs_model.Model.post_load_hook = classmethod(lambda cls, m, _path: m)
    convert(hf_path=args.repo, mlx_path=str(partial), quantize=True, q_bits=args.bits)

    eprint("[3/3] 코덱 텐서 부착 (bf16 → fp32)")
    import mlx.core as mx

    raw = read_safetensors_prefixed(snapshot / "model.safetensors", CODEC_PREFIX)
    if not raw:
        eprint(f"Error: 코덱 텐서({CODEC_PREFIX}*)를 찾지 못했습니다: {snapshot}")
        return 1
    tensors = {k: mx.array(tensor_to_f32(*v)) for k, v in raw.items()}
    mx.save_safetensors(str(partial / "codec.safetensors"), tensors)
    index_path = partial / "model.safetensors.index.json"
    index = json.loads(index_path.read_text())
    for key in tensors:
        index["weight_map"][key] = "codec.safetensors"
    index_path.write_text(json.dumps(index, indent=2))
    (partial / "annoyspeaker.json").write_text(
        json.dumps({"repo": args.repo, "bits": args.bits}, indent=2)
    )

    shutil.rmtree(out, ignore_errors=True)
    partial.rename(out)
    eprint(f"완료: {out}")
    return 0


def cmd_make_voice(args: argparse.Namespace) -> int:
    """참조 없이 한 문장을 생성해 <voices-dir>/<id>/에 참조 음성으로 저장."""
    vdir = Path(args.voices_dir) / args.id
    partial = vdir.with_name(vdir.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)

    model = _load_model(Path(args.model))
    result = _generate(model, args.text, temperature=1.0, seed=args.seed)
    with _open_wav(partial / "ref.wav", model.sample_rate) as w:
        w.writeframes(_pcm16(result.audio))
    (partial / "ref.txt").write_text(args.text + "\n", encoding="utf-8")
    meta = {"name": args.name, "lang": args.lang, "seed": args.seed, "source": "higgs-generated"}
    (partial / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))

    shutil.rmtree(vdir, ignore_errors=True)
    partial.rename(vdir)
    eprint(f"음성 저장: {vdir} ({result.samples / model.sample_rate:.1f}초)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="higgs_tts", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("export", help="stdin 텍스트 → m4a (내보내기 CLI 계약)")
    e.add_argument("--model", required=True)
    e.add_argument("--voices-dir", required=True)
    e.add_argument("--out", required=True)
    e.add_argument("--rate", type=float, default=1.0, help="속도 배율(음높이 보존)")
    e.add_argument("--pitch", type=float, default=1.0, help="음높이 배율")
    e.add_argument("--volume", type=float, default=1.0)
    e.add_argument("--voice", help="참조 음성 id (기본: 첫 음성)")
    e.add_argument("--temperature", type=float, default=DEFAULT_TEMPERATURE)
    e.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    e.add_argument("--seed", type=int, default=1234)
    e.set_defaults(func=cmd_export)

    v = sub.add_parser("voices", help="음성 목록 (음성 목록 계약)")
    v.add_argument("--voices-dir", required=True)
    v.add_argument("--list-voices", action="store_true", required=True)
    v.set_defaults(func=cmd_voices)

    c = sub.add_parser("convert", help="(설치) 모델 받기 + 양자화 + 코덱 부착")
    c.add_argument("--repo", default=DEFAULT_REPO)
    c.add_argument("--out", required=True)
    c.add_argument("--bits", type=int, default=6)
    c.set_defaults(func=cmd_convert)

    m = sub.add_parser("make-voice", help="(설치) 모델이 만든 목소리를 참조 음성으로 저장")
    m.add_argument("--model", required=True)
    m.add_argument("--voices-dir", required=True)
    m.add_argument("--id", required=True)
    m.add_argument("--name", required=True)
    m.add_argument("--lang", default="ko-KR")
    m.add_argument("--text", required=True)
    m.add_argument("--seed", type=int, required=True)
    m.set_defaults(func=cmd_make_voice)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except subprocess.CalledProcessError as err:
        eprint(f"Error: {Path(str(err.cmd[0])).name} 실패 (exit {err.returncode})")
        return 1
    except Exception as err:  # GUI 진행률 창에 한 줄로 보고하고 실패 코드
        eprint(f"Error: {type(err).__name__}: {err}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
