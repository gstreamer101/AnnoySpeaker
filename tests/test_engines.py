# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dlgus8648

"""엔진 레지스트리·내보내기 CLI 계약(gui/engines.py) 단위 테스트.

엔진 데이터와 명령 조립·진행률 파싱을 백엔드 없이 검증한다. 특히 내보내기
argv와 진행률 줄은 kb-tts-export와의 계약이라, 새 엔진의 export 도구도 같은
형식을 따라야 GUI 진행률 다이얼로그가 동작한다 (이슈 #71).
"""

from __future__ import annotations

import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest

from engines import (
    KIND_PCM_STREAM,
    KIND_TEXT_SINK,
    ExportProgress,
    FrameReader,
    HiggsInstall,
    build_export_argv,
    build_voice_list_argv,
    command_available,
    export_temp_files,
    higgs_speed,
    make_engines,
    parse_export_progress,
    playback_ready,
)
from textproc import ui_speed_to_rate
from voices import parse_voice_list, parse_voice_list_all, pick_default_voice, pick_first_voice

TOOL = Path("/opt/annoyspeaker/kb-tts-export")
HIGGS = HiggsInstall(home=Path("/opt/higgs"), script=Path("/opt/annoyspeaker/higgs_tts.py"))


def _engines():
    return make_engines(TOOL, HIGGS)


def _avspeech():
    return _engines()[0]


def _higgs():
    return next(e for e in _engines() if e.id == "higgs")


def test_registry_ids_unique_and_first_is_avspeech():
    engines = _engines()
    ids = [e.id for e in engines]
    assert len(ids) == len(set(ids))
    assert all(e.display_name for e in engines)
    assert ids[0] == "avspeech"  # 콤보박스 기본 선택 = 첫 항목


def test_avspeech_engine_keeps_previous_behavior():
    e = _avspeech()
    assert e.kind == KIND_TEXT_SINK
    assert e.sink_element == "macttssink"
    # 내보내기·음성 목록 모두 같은 kb-tts-export 바이너리
    assert e.export_cmd == (str(TOOL),)
    assert e.voice_list_cmd == (str(TOOL),)
    # 정책은 기존 AVSpeech 규칙 그대로 (dev-log 05, 13)
    assert e.voice_parser is parse_voice_list
    assert e.default_voice_picker is pick_default_voice
    assert e.rate_mapper is ui_speed_to_rate


def test_build_export_argv_matches_kb_tts_export_cli():
    argv = build_export_argv(_avspeech(), "/tmp/out.m4a", 0.5, 1.0, 0.8, "ko-KR")
    assert argv == [
        str(TOOL),
        "--out",
        "/tmp/out.m4a",
        "--rate",
        "0.50",
        "--pitch",
        "1.00",
        "--volume",
        "0.80",
        "--voice",
        "ko-KR",
    ]


@pytest.mark.parametrize("voice", [None, ""])
def test_build_export_argv_omits_voice_for_system_default(voice):
    argv = build_export_argv(_avspeech(), "/tmp/out.m4a", 0.5, 1.0, 1.0, voice)
    assert argv is not None
    assert "--voice" not in argv


def test_build_export_argv_keeps_multi_token_command_prefix():
    # Python worker처럼 (인터프리터, 스크립트, 하위명령)으로 실행되는 엔진
    worker = replace(_avspeech(), export_cmd=("/venv/bin/python", "/w/worker.py", "export"))
    argv = build_export_argv(worker, "/tmp/out.m4a", 1.0, 1.0, 1.0, None)
    assert argv[:4] == ["/venv/bin/python", "/w/worker.py", "export", "--out"]


def test_build_argv_none_when_engine_lacks_command():
    e = replace(_avspeech(), export_cmd=None, voice_list_cmd=None)
    assert build_export_argv(e, "/tmp/out.m4a", 0.5, 1.0, 1.0, None) is None
    assert build_voice_list_argv(e) is None


def test_build_voice_list_argv_appends_flag():
    assert build_voice_list_argv(_avspeech()) == [str(TOOL), "--list-voices"]


def test_command_available_checks_absolute_path_tokens(tmp_path):
    exe = tmp_path / "tool"
    exe.write_text("")
    script = tmp_path / "worker.py"
    script.write_text("")
    assert command_available((str(exe),))
    assert command_available((str(exe), str(script), "export"))  # 플래그는 검사 안 함
    assert not command_available((str(exe), str(tmp_path / "missing.py")))
    assert not command_available((str(tmp_path / "missing"),))
    assert not command_available(None)
    assert not command_available(())
    assert not command_available(("relative-only",))  # 확인할 경로가 없으면 불가


def test_export_temp_files_ignores_unicode_normalization(tmp_path):
    out = tmp_path / unicodedata.normalize("NFC", "결과 파일.m4a")
    nfd = unicodedata.normalize("NFD", out.name)
    # macOS 도구(afconvert·AVAudioFile)는 NFD, Python worker는 NFC로 임시 파일을 만든다
    (tmp_path / f"{nfd}.tmp.wav").write_bytes(b"")
    (tmp_path / f"{out.name}.tmp.proc.wav").write_bytes(b"")
    (tmp_path / f"{out.name}").write_bytes(b"")  # 결과 파일 자체는 임시 아님
    (tmp_path / "다른 파일.m4a.tmp.wav").write_bytes(b"")
    found = sorted(unicodedata.normalize("NFC", p.name) for p in export_temp_files(out))
    assert found == [f"{out.name}.tmp.proc.wav", f"{out.name}.tmp.wav"]
    assert export_temp_files(tmp_path / "없는폴더" / "x.m4a") == []


def test_higgs_engine_contract():
    e = _higgs()
    assert e.kind == KIND_PCM_STREAM and e.sink_element is None
    # 음성 = 참조 클립 전부(필터 없음), 기본 = 도구가 출력한 첫 음성
    assert e.voice_parser is parse_voice_list_all
    assert e.default_voice_picker is pick_first_voice
    assert e.rate_mapper is higgs_speed
    assert "setup.sh" in (e.setup_hint or "")


def test_higgs_commands_use_install_paths():
    e = _higgs()
    py, script = str(HIGGS.python), str(HIGGS.script)
    model, voices = str(HIGGS.model_dir), str(HIGGS.voices_dir)
    argv = build_export_argv(e, "/tmp/o.m4a", 1.25, 1.0, 1.0, "voice-1")
    assert argv[:8] == [py, script, "export", "--model", model, "--voices-dir", voices, "--out"]
    assert argv[-2:] == ["--voice", "voice-1"]
    voice_argv = build_voice_list_argv(e)
    assert voice_argv == [py, script, "voices", "--voices-dir", voices, "--list-voices"]
    assert HIGGS.python == Path("/opt/higgs/venv/bin/python")
    assert HIGGS.model_dir == Path("/opt/higgs/models/higgs-tts-3-4b")


def test_higgs_available_only_when_fully_installed(tmp_path):
    inst = HiggsInstall(home=tmp_path / "higgs", script=tmp_path / "higgs_tts.py")
    e = next(x for x in make_engines(TOOL, inst) if x.id == "higgs")
    assert not command_available(e.export_cmd)  # 아무것도 없음
    for p in (inst.python, inst.script):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    inst.voices_dir.mkdir(parents=True)
    assert command_available(e.voice_list_cmd)
    assert not command_available(e.export_cmd)  # 모델이 아직 없음
    inst.model_dir.mkdir(parents=True)
    assert command_available(e.export_cmd)


def test_higgs_speed_is_linear_and_clamped():
    assert higgs_speed(1.0) == 1.0
    assert higgs_speed(1.5) == 1.5
    assert higgs_speed(0.0) == 0.5  # 템포 0은 불가 → 하한
    assert higgs_speed(9.0) == 2.0


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # kb-tts-export.m의 실제 출력 형식
        (
            "Encoding 12 chunk(s) → /tmp/a.m4a (rate=0.50 pitch=1.00 volume=1.00 voice=ko-KR)",
            ExportProgress("start", 0, 12),
        ),
        ("Encoding 1 chunk(s) → /tmp/a.m4a", ExportProgress("start", 0, 1)),
        ("  ... 3/12 chunks", ExportProgress("chunk", 3, 12)),
        ("  ... 12/12 chunks", ExportProgress("chunk", 12, 12)),
        ("Converting WAV → m4a (AAC) ...", ExportProgress("encode", 0, 0)),
    ],
)
def test_parse_export_progress_contract_lines(line, expected):
    assert parse_export_progress(line) == expected


@pytest.mark.parametrize(
    "line",
    ["", "Saved: /tmp/a.m4a", "Warning: voice 'x' not found, using default", "Error on chunk 2/3"],
)
def test_parse_export_progress_ignores_other_lines(line):
    assert parse_export_progress(line) is None


# ---- 재생 가능 판정 / 스트리밍 worker 프레임 (#75) ----------------------------


def test_playback_ready_requires_player_and_installed_worker(tmp_path):
    kinds = frozenset({KIND_TEXT_SINK, KIND_PCM_STREAM})
    assert playback_ready(_avspeech(), kinds)  # text-sink는 상주 worker 불필요
    assert not playback_ready(_avspeech(), frozenset({KIND_PCM_STREAM}))  # 플레이어 없음
    inst = HiggsInstall(home=tmp_path / "h", script=tmp_path / "w.py")
    higgs = next(e for e in make_engines(TOOL, inst) if e.id == "higgs")
    assert not playback_ready(higgs, kinds)  # 미설치
    for p in (inst.python, inst.script):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    inst.model_dir.mkdir(parents=True)
    inst.voices_dir.mkdir(parents=True)
    assert playback_ready(higgs, kinds)
    assert higgs.stream_cmd[2:4] == ("serve", "--model")


def _frames(chunks):
    reader, out = FrameReader(), []
    for c in chunks:
        out += reader.feed(c)
    return out


STREAM = (
    b'{"event": "ready", "sample_rate": 24000, "bytes": 0}\n'
    b'{"event": "audio", "job": 1, "index": 0, "final": false, "bytes": 4}\n\x01\x02\n\x04'
    b'{"event": "audio", "job": 1, "index": 0, "final": true, "bytes": 0}\n'
)


def test_frame_reader_handles_arbitrary_split_points():
    whole = _frames([STREAM])
    assert [(h["event"], p) for h, p in whole] == [
        ("ready", b""),
        ("audio", b"\x01\x02\n\x04"),  # 페이로드 속 \n은 줄 구분이 아님
        ("audio", b""),
    ]
    for size in (1, 2, 3, 7, 13):  # 아무 데서나 잘려 와도 같은 결과
        parts = [STREAM[i : i + size] for i in range(0, len(STREAM), size)]
        assert _frames(parts) == whole


def test_frame_reader_turns_noise_lines_into_errors():
    frames = _frames([b"Some library warning\n", b'{"event": "ready", "bytes": 0}\n'])
    assert frames[0][0]["event"] == "error" and "job" not in frames[0][0]
    assert frames[1][0]["event"] == "ready"
