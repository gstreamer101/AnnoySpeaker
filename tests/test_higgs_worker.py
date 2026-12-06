# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dlgus8648

"""Higgs TTS 3 worker(tools/higgs-tts/higgs_tts.py)의 순수 로직 단위 테스트.

모델(mlx) 없이 검증 가능한 부분 — 문장 청크 분할, 생성 프레임 상한, 참조 음성
폴더 목록, 속도/음높이 후처리 명령, safetensors 코덱 텐서 읽기·bf16 변환,
CLI 계약(음성 목록 출력·빈 입력 거부) (이슈 #73). bf16 변환만 numpy가 필요해
없으면 skip.
"""

from __future__ import annotations

import io
import json
import struct
from pathlib import Path

import pytest

import higgs_tts
from higgs_tts import (
    MAX_CHUNK_CHARS,
    frame_limit,
    list_voices,
    needs_postprocess,
    postprocess_argv,
    read_safetensors_prefixed,
    split_chunks,
)


def _alnum(text: str) -> list[str]:
    return [c for c in text if c.isalnum()]


# ---- split_chunks ------------------------------------------------------------


@pytest.mark.parametrize("text", ["", "   ", "\n\n\t "])
def test_split_chunks_empty_input(text):
    assert split_chunks(text) == []


def test_split_chunks_one_sentence_per_chunk():
    # 문장끼리 합치지 않는다 — 합치면 모델이 대화 상대를 다른 목소리로 연기함
    text = "안녕하세요. Hello, Kim Riyeon. What's your name? 안녕, James. 내 이름은 김이현이야."
    assert split_chunks(text) == [
        "안녕하세요.",
        "Hello, Kim Riyeon.",
        "What's your name?",
        "안녕, James.",
        "내 이름은 김이현이야.",
    ]


def test_split_chunks_keeps_closing_quote_with_sentence():
    text = "\u201c그만 거둘까?\u201d \u201c잘 생각했네.\u201d 그가 말했다(정말로). 끝!"
    assert split_chunks(text) == [
        "\u201c그만 거둘까?\u201d",
        "\u201c잘 생각했네.\u201d",
        "그가 말했다(정말로).",
        "끝!",
    ]


def test_split_chunks_respects_max_and_keeps_every_letter(long_text):
    chunks = split_chunks(long_text)
    assert len(chunks) > 1
    assert all(len(c) <= MAX_CHUNK_CHARS for c in chunks)
    # 글자·숫자는 하나도 잃지 않는다 (부호만 있는 조각만 버림)
    assert _alnum("".join(chunks)) == _alnum(long_text)


def test_split_chunks_cuts_overlong_sentence_at_spaces():
    words = [f"단어{i}" for i in range(80)]  # 종결부호 없는 긴 문장
    chunks = split_chunks(" ".join(words), max_chars=50)
    assert all(len(c) <= 50 for c in chunks)
    assert " ".join(chunks).split() == words  # 단어가 잘리지 않음


def test_split_chunks_forces_cut_without_spaces():
    chunks = split_chunks("가" * 120, max_chars=50)
    assert [len(c) for c in chunks] == [50, 50, 20]


def test_split_chunks_drops_punctuation_only_pieces():
    assert split_chunks("... !!! 안녕.") == ["안녕."]


def test_export_defaults_use_recommended_cloning_sampling():
    # 모델 AGENTS.md의 음성 복제 권장값 (temperature 0.8, top_k 50)
    args = higgs_tts.build_parser().parse_args(
        ["export", "--model", "m", "--voices-dir", "v", "--out", "o.m4a"]
    )
    assert (args.temperature, args.top_k) == (0.8, 50)


def test_frame_limit_scales_with_length_and_caps():
    assert frame_limit("가") < frame_limit("가" * 50)
    assert frame_limit("가" * 10_000) == 2048


# ---- 참조 음성 폴더 -------------------------------------------------------------


def _voice(root, ident, meta=None, text=True):
    d = root / ident
    d.mkdir()
    (d / "ref.wav").write_bytes(b"RIFF")
    if text:
        (d / "ref.txt").write_text("대본", encoding="utf-8")
    if meta is not None:
        (d / "meta.json").write_text(meta, encoding="utf-8")


def test_list_voices_reads_reference_folders(tmp_path):
    _voice(tmp_path, "b-voice")  # meta 없음 → name=id, lang=multi
    _voice(tmp_path, "a-voice", json.dumps({"name": "목소리 A", "lang": "ko-KR"}))
    _voice(tmp_path, "c-broken-meta", "{not json")
    _voice(tmp_path, "d-no-text", text=False)  # ref.txt 없음 → 제외
    (tmp_path / "stray.txt").write_text("폴더 아님")
    assert list_voices(tmp_path) == [
        ("a-voice", "목소리 A", "ko-KR", "reference"),
        ("b-voice", "b-voice", "multi", "reference"),
        ("c-broken-meta", "c-broken-meta", "multi", "reference"),
    ]


def test_list_voices_missing_dir_is_empty(tmp_path):
    assert list_voices(tmp_path / "nope") == []


def test_cli_voices_prints_contract_lines(tmp_path, capsys):
    _voice(tmp_path, "v1", json.dumps({"name": "탭\t섞인 이름"}))
    assert higgs_tts.main(["voices", "--voices-dir", str(tmp_path), "--list-voices"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["v1\t탭 섞인 이름\tmulti\treference"]  # 이름 속 탭은 공백으로


def test_cli_export_rejects_empty_stdin(tmp_path, monkeypatch, capsys):
    # 빈 입력은 모델을 불러오기 전에 실패해야 한다 (mlx 없이 검증 가능)
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"  \n ")))
    rc = higgs_tts.main(
        ["export", "--model", str(tmp_path), "--voices-dir", str(tmp_path), "--out", "x.m4a"]
    )
    assert rc == 1
    assert "empty text" in capsys.readouterr().err


# ---- 후처리 ------------------------------------------------------------------


def test_needs_postprocess_only_when_tempo_or_pitch_changes():
    assert not needs_postprocess(1.0, 1.0)
    assert needs_postprocess(1.3, 1.0)
    assert needs_postprocess(1.0, 0.8)


def test_postprocess_argv_passes_spaced_paths_as_single_tokens(tmp_path):
    src, dst = tmp_path / "a b.tmp.wav", tmp_path / "c d.tmp.proc.wav"
    argv = postprocess_argv(src, dst, 1.25, 0.9)
    assert f"location={src}" in argv
    assert f"location={dst}" in argv
    assert "tempo=1.250" in argv and "pitch=0.900" in argv
    assert argv[argv.index("pitch") - 2] == "audioconvert"  # wavparse ! audioconvert ! pitch


# ---- safetensors 코덱 텐서 -------------------------------------------------------


def _write_safetensors(path, tensors):
    """tensors: {name: (dtype, shape, raw_bytes)} → 최소 safetensors 파일."""
    header, blob = {"__metadata__": {"format": "pt"}}, b""
    for name, (dtype, shape, raw) in tensors.items():
        offsets = [len(blob), len(blob) + len(raw)]
        header[name] = {"dtype": dtype, "shape": shape, "data_offsets": offsets}
        blob += raw
    hdr = json.dumps(header).encode()
    path.write_bytes(struct.pack("<Q", len(hdr)) + hdr + blob)


BF16_ONE_MINUS_TWO = struct.pack("<HH", 0x3F80, 0xC000)  # [1.0, -2.0]


def test_read_safetensors_prefixed_reads_only_prefix(tmp_path):
    f = tmp_path / "m.safetensors"
    _write_safetensors(
        f,
        {
            "codec.w": ("BF16", [2], BF16_ONE_MINUS_TWO),
            "body.w": ("F32", [1], struct.pack("<f", 3.5)),
        },
    )
    assert read_safetensors_prefixed(f, "codec.") == {"codec.w": ("BF16", [2], BF16_ONE_MINUS_TWO)}


def test_tensor_to_f32_expands_bf16_and_keeps_shape():
    np = pytest.importorskip("numpy")
    arr = higgs_tts.tensor_to_f32("BF16", [1, 2], BF16_ONE_MINUS_TWO)
    assert arr.dtype == np.float32 and arr.shape == (1, 2)
    assert arr.tolist() == [[1.0, -2.0]]
    with pytest.raises(ValueError):
        higgs_tts.tensor_to_f32("I8", [1], b"\x01")


# ---- 문장 span / 상주(serve) 프로토콜 (#75) -------------------------------------


def test_sentence_spans_point_into_original_text():
    text = "  첫 문장.   두 번째\n문장!  “셋?”  "
    spans = higgs_tts.sentence_spans(text)
    assert [text[s:e] for s, e in spans] == ["첫 문장.", "두 번째\n문장!", "“셋?”"]
    assert [higgs_tts.chunk_text(text, sp) for sp in spans] == split_chunks(text)
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:], strict=False))  # 겹치지 않음


class _FakeModel:
    sample_rate = 100  # 무음 간격 0.25초 = 25샘플 = 50바이트

    def encode_reference_audio(self, path):
        return f"codes:{Path(path).parent.name}"


def _fake_parts(model, text, *, ref_kw, temperature, top_k, seed, should_stop):
    np = pytest.importorskip("numpy")
    assert ref_kw["ref_audio_codes"] == "codes:v1" and (temperature, top_k) == (0.8, 50)
    for n in (3, 2):  # 문장마다 조각 두 개
        if should_stop():
            return
        yield np.zeros(n, dtype=np.float32)


def _serve(tmp_path, lines):
    from engines import FrameReader

    pytest.importorskip("numpy")
    _voice(tmp_path, "v1")
    out = io.BytesIO()
    inp = io.BytesIO(b"".join(json.dumps(x).encode() + b"\n" for x in lines))
    higgs_tts.serve_loop(
        _FakeModel(), tmp_path, inp, out, seed=1, temperature=0.8, top_k=50, parts_fn=_fake_parts
    )
    return FrameReader().feed(out.getvalue())


def test_serve_streams_parts_then_final_per_sentence(tmp_path):
    frames = _serve(
        tmp_path,
        [
            {"cmd": "plan", "job": 1, "text": "하나. 둘.", "voice": "v1"},
            {"cmd": "gen", "job": 1, "index": 0},
            {"cmd": "gen", "job": 1, "index": 1},
            {"cmd": "quit"},
        ],
    )
    got = [(h["event"], h.get("index"), h.get("final"), len(p)) for h, p in frames]
    assert got == [
        ("ready", None, None, 0),
        ("plan", None, None, 0),
        ("audio", 0, False, 6),  # 3샘플 × 2바이트
        ("audio", 0, False, 4),
        ("audio", 0, True, 50),  # 문장 사이 무음
        ("audio", 1, False, 6),
        ("audio", 1, False, 4),
        ("audio", 1, True, 0),  # 마지막 문장은 무음 없음
    ]
    assert frames[1][0]["spans"] == [[0, 3], [4, 6]] and frames[1][0]["voice"] == "v1"


def test_serve_cancel_and_errors(tmp_path):
    frames = _serve(
        tmp_path,
        [
            {"cmd": "plan", "job": 7, "text": "하나.", "voice": "v1"},
            {"cmd": "cancel", "job": 7},  # 응답 없음 — 생성 중인 job 7을 멈춤
            {"cmd": "gen", "job": 7, "index": 0},
            {"cmd": "gen", "job": 99, "index": 0},  # 모르는 job
            {"cmd": "nope"},
        ],  # quit 없이 stdin이 닫혀도 종료
    )
    events = [h for h, _p in frames[2:]]
    assert events[0]["final"] is True and events[0].get("cancelled") is True
    assert events[1]["event"] == "error" and events[1]["job"] == 99
    assert events[2]["event"] == "error" and "unknown cmd" in events[2]["message"]
