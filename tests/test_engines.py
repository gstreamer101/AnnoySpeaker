# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dlgus8648

"""엔진 레지스트리·내보내기 CLI 계약(gui/engines.py) 단위 테스트.

엔진 데이터와 명령 조립·진행률 파싱을 백엔드 없이 검증한다. 특히 내보내기
argv와 진행률 줄은 kb-tts-export와의 계약이라, 새 엔진의 export 도구도 같은
형식을 따라야 GUI 진행률 다이얼로그가 동작한다 (이슈 #71).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from engines import (
    KIND_TEXT_SINK,
    ExportProgress,
    build_export_argv,
    build_voice_list_argv,
    command_available,
    make_engines,
    parse_export_progress,
)
from textproc import ui_speed_to_rate
from voices import parse_voice_list, pick_default_voice

TOOL = Path("/opt/annoyspeaker/kb-tts-export")


def _avspeech():
    return make_engines(TOOL)[0]


def test_registry_ids_unique_and_first_is_avspeech():
    engines = make_engines(TOOL)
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
