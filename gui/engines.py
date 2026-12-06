# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dlgus8648

"""TTS 엔진 레지스트리와 엔진별 정책 — 백엔드(GStreamer)·UI(PySide6) 비의존.

Balabolka가 SAPI4 / SAPI5 / MS Speech Platform을 갈아끼우듯, AnnoySpeaker도
엔진을 콤보박스로 고른다. 엔진 하나가 결정하는 것:

- kind:            재생 방식 = 어떤 플레이어가 소리를 내는가 (main.py가 kind로
                   플레이어를 고른다)
- export_cmd:      m4a 내보내기 명령의 argv 접두 (아래 "내보내기 CLI 계약")
- voice_list_cmd:  음성 목록 명령의 argv 접두 (아래 "음성 목록 계약")
- voice_parser / default_voice_picker:
                   음성 목록 출력의 필터·정렬과 기본 선택 규칙 (엔진마다 다름)
- rate_mapper:     UI 속도 배율(0.0~2.0x) → 엔진이 받는 rate 값

명령을 "실행 파일 경로 하나"가 아니라 argv 접두(tuple)로 두는 이유: Python
worker 같은 엔진은 `(인터프리터, 스크립트)`처럼 여러 토큰으로 실행된다.

main.py는 이 데이터만 보고 동작하므로, 엔진 추가 = ENGINES에 항목 하나 +
(새 kind라면) 그 kind의 플레이어 구현이다. 판단 로직(명령 조립·진행률 파싱)은
여기 순수 함수로 두어 헤드리스 CI에서 단위 테스트한다(tests/test_engines.py).

내보내기 CLI 계약 (kb-tts-export가 따르는 형식 — 새 엔진의 export 도구도 동일):
  argv:   <export_cmd...> --out <file.m4a> --rate <f> --pitch <f> --volume <f>
          [--voice <id>]   (rate는 rate_mapper를 거친 엔진 값, 소수 둘째 자리)
  stdin:  읽을 텍스트 (UTF-8). GUI가 쓴 뒤 닫는다.
  stderr: 진행률 줄 (stdout과 병합해 읽음)
            "Encoding <N> chunk(s) ..."  — 시작, 총 청크 수 확정
            "  ... <i>/<N> chunks"        — 청크마다 1줄 (fflush)
            "Converting WAV ..."          — 마지막 m4a 인코딩 단계 시작
  임시:   <file.m4a>.tmp.wav — 취소(kill) 시 GUI가 <file.m4a>와 함께 지운다.
  exit:   0 = 성공, 그 외 = 실패

음성 목록 계약:
  <voice_list_cmd...> --list-voices → stdout에 "id\\tname\\tlang\\tquality" 줄들.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from textproc import ui_speed_to_rate
from voices import Voice, parse_voice_list, pick_default_voice

# ---- 재생 방식(kind) --------------------------------------------------------
#
# text-sink: GStreamer 파이프라인 `filesrc ! capsfilter(text) ! <sink_element>`.
#            sink가 텍스트를 받아 직접 합성·발화하고, 일시정지/재개 액션
#            시그널과 단어 범위 버스 메시지("annoyspeaker-word")를 제공한다.
#            (AVSpeech의 macttssink)
# 다음 kind(예: PCM을 받아 appsrc로 재생하는 신경망 엔진)는 이슈 #70 3단계에서
# 플레이어와 함께 추가한다.
KIND_TEXT_SINK = "text-sink"


@dataclass(frozen=True, kw_only=True)
class Engine:
    """선택 가능한 TTS 엔진 하나. 필드 의미는 모듈 docstring 참고.

    sink_element:   kind가 text-sink일 때 쓰는 GStreamer sink 엘리먼트 이름
                    (그 외 kind는 None)
    export_cmd:     None = m4a 내보내기 미지원
    voice_list_cmd: None = 음성 열거 미지원 (드롭다운에 "시스템 기본"만)
    """

    id: str
    display_name: str
    kind: str
    sink_element: str | None
    export_cmd: tuple[str, ...] | None
    voice_list_cmd: tuple[str, ...] | None
    voice_parser: Callable[[str], list[Voice]]
    default_voice_picker: Callable[[list[Voice]], str | None]
    rate_mapper: Callable[[float], float]


def make_engines(avspeech_tool: Path) -> list[Engine]:
    """엔진 레지스트리를 만든다. 콤보박스는 이 순서대로 채워진다.

    도구 경로는 실행 환경(.app 번들 / 개발 모드)에 따라 main.py가 정해 넘긴다.
    """
    tool = str(avspeech_tool)
    return [
        Engine(
            id="avspeech",
            display_name="macOS AVSpeechSynthesizer",
            kind=KIND_TEXT_SINK,
            sink_element="macttssink",
            export_cmd=(tool,),
            # AVSpeech 음성 열거는 export 도구의 --list-voices를 재사용
            # (같은 AVFoundation 바이너리라 .app에 이미 번들됨).
            voice_list_cmd=(tool,),
            # 다운로드한 enhanced/premium + baseline(Samantha/Yuna)만, 기본은
            # 최고 품질 Yuna (dev-log 13).
            voice_parser=parse_voice_list,
            default_voice_picker=pick_default_voice,
            # AVSpeech rate는 0.5 위 구간이 급격해 비선형 압축 (dev-log 05).
            rate_mapper=ui_speed_to_rate,
        ),
    ]


def command_available(cmd: tuple[str, ...] | None) -> bool:
    """명령을 실행할 수 있는 상태인지 (파일 존재 기준).

    argv 토큰 중 절대 경로인 것(실행 파일·스크립트 등)이 모두 존재해야 True.
    플래그 같은 나머지 토큰은 검사하지 않는다. cmd가 None/빈 값이면 False.
    """
    if not cmd:
        return False
    paths = [Path(tok) for tok in cmd if Path(tok).is_absolute()]
    return bool(paths) and all(p.exists() for p in paths)


def build_export_argv(
    engine: Engine,
    out_path: str,
    rate: float,
    pitch: float,
    volume: float,
    voice: str | None,
) -> list[str] | None:
    """내보내기 CLI 계약대로 전체 argv를 만든다. 내보내기 미지원 엔진이면 None.

    rate/pitch/volume은 이미 엔진 값으로 매핑된 float. voice가 None/빈 문자열
    이면 --voice를 빼서 엔진 기본 음성을 쓰게 한다.
    """
    if engine.export_cmd is None:
        return None
    argv = [
        *engine.export_cmd,
        "--out",
        out_path,
        "--rate",
        f"{rate:.2f}",
        "--pitch",
        f"{pitch:.2f}",
        "--volume",
        f"{volume:.2f}",
    ]
    if voice:
        argv += ["--voice", voice]
    return argv


def build_voice_list_argv(engine: Engine) -> list[str] | None:
    """음성 목록 계약의 argv. 음성 열거 미지원 엔진이면 None."""
    if engine.voice_list_cmd is None:
        return None
    return [*engine.voice_list_cmd, "--list-voices"]


class ExportProgress(NamedTuple):
    """내보내기 진행률 줄 하나를 해석한 결과.

    stage: "start"  — 총 청크 수 확정 (done=0)
           "chunk"  — 청크 하나 완료 (done/total)
           "encode" — 마지막 m4a 인코딩 단계 (길이 모름; done/total=0)
    """

    stage: str
    done: int
    total: int


_RE_START = re.compile(r"Encoding (\d+) chunk")
_RE_CHUNK = re.compile(r"\.\.\. (\d+)/(\d+) chunks")


def parse_export_progress(line: str) -> ExportProgress | None:
    """내보내기 도구의 stderr 한 줄을 진행률로 해석. 진행률 줄이 아니면 None."""
    m = _RE_START.search(line)
    if m:
        return ExportProgress("start", 0, int(m.group(1)))
    m = _RE_CHUNK.search(line)
    if m:
        return ExportProgress("chunk", int(m.group(1)), int(m.group(2)))
    if "Converting WAV" in line:
        return ExportProgress("encode", 0, 0)
    return None
