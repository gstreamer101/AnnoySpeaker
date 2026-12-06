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
- setup_hint:      미설치·미빌드일 때 사용자에게 보여줄 안내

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
  임시:   <file.m4a>.tmp 로 시작하는 이름만 쓴다(예: .tmp.wav). 취소(kill) 시
          GUI가 <file.m4a>와 <file.m4a>.tmp* 를 지운다.
  exit:   0 = 성공, 그 외 = 실패

음성 목록 계약:
  <voice_list_cmd...> --list-voices → stdout에 "id\\tname\\tlang\\tquality" 줄들.

스트리밍 worker 계약 (kind = pcm-stream, 재생용 상주 프로세스):
  <stream_cmd...> 로 띄우면 모델을 한 번 로드하고 요청을 기다린다.
  stdout: JSON 헤더 한 줄 + 헤더 "bytes"만큼의 바이너리 (FrameReader가 해석)
            {"event":"ready","sample_rate":N}
            {"event":"plan","job":J,"spans":[[s,e],...]}   — 문장 위치(입력 좌표)
            {"event":"audio","job":J,"index":i,"bytes":B} + PCM s16le mono
            {"event":"error","job":J,"message":"..."}
  stdin:  JSON 한 줄 요청 — {"cmd":"plan","job":J,"text":T,"voice":V},
          {"cmd":"gen","job":J,"index":i}, {"cmd":"quit"}. 응답을 받은 뒤 다음 요청.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from textproc import ui_speed_to_rate
from voices import (
    Voice,
    parse_voice_list,
    parse_voice_list_all,
    pick_default_voice,
    pick_first_voice,
)

# ---- 재생 방식(kind) --------------------------------------------------------
#
# text-sink:  GStreamer 파이프라인 `filesrc ! capsfilter(text) ! <sink_element>`.
#             sink가 텍스트를 받아 직접 합성·발화하고, 일시정지/재개 액션
#             시그널과 단어 범위 버스 메시지("annoyspeaker-word")를 제공한다.
#             (AVSpeech의 macttssink)
# pcm-stream: 상주 worker(stream_cmd)가 문장 단위 PCM을 만들고 GUI가 appsrc로
#             재생한다(Higgs, gui/pcmplayer.py). 프로토콜은 아래 "스트리밍
#             worker 계약"과 FrameReader.
KIND_TEXT_SINK = "text-sink"
KIND_PCM_STREAM = "pcm-stream"


@dataclass(frozen=True, kw_only=True)
class Engine:
    """선택 가능한 TTS 엔진 하나. 필드 의미는 모듈 docstring 참고.

    sink_element:   kind가 text-sink일 때 쓰는 GStreamer sink 엘리먼트 이름
                    (그 외 kind는 None)
    export_cmd:     None = m4a 내보내기 미지원
    voice_list_cmd: None = 음성 열거 미지원 (드롭다운에 "시스템 기본"만)
    setup_hint:     명령이 있는데 실행할 수 없을 때(미설치·미빌드) 보여줄 안내
    stream_cmd:     kind가 pcm-stream일 때 상주 worker의 argv (아래 "스트리밍
                    worker 계약"). 그 외 kind는 None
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
    setup_hint: str | None
    stream_cmd: tuple[str, ...] | None


@dataclass(frozen=True)
class HiggsInstall:
    """Higgs TTS 3 엔진 설치 위치 (tools/higgs-tts/setup.sh가 만드는 구조).

    home:   설치 루트 (기본 ~/Library/Application Support/AnnoySpeaker/higgs)
    script: worker 스크립트 higgs_tts.py (.app 번들 또는 저장소 tools/)
    """

    home: Path
    script: Path

    @property
    def python(self) -> Path:
        return self.home / "venv" / "bin" / "python"

    @property
    def model_dir(self) -> Path:
        return self.home / "models" / "higgs-tts-3-4b"

    @property
    def voices_dir(self) -> Path:
        return self.home / "voices"


# Higgs 속도 배율 범위. 후처리(soundtouch tempo)라 0은 불가 — UI 0.0~0.5x는
# 0.5x로 묶는다. 배율이 곧 속도라 AVSpeech 같은 비선형 압축은 없다.
HIGGS_MIN_SPEED = 0.5
HIGGS_MAX_SPEED = 2.0


def higgs_speed(ui_x: float) -> float:
    """UI 속도 배율 → Higgs worker의 --rate(템포 배율)."""
    return min(HIGGS_MAX_SPEED, max(HIGGS_MIN_SPEED, ui_x))


def make_engines(avspeech_tool: Path, higgs: HiggsInstall) -> list[Engine]:
    """엔진 레지스트리를 만든다. 콤보박스는 이 순서대로 채워진다.

    도구 경로는 실행 환경(.app 번들 / 개발 모드)에 따라 main.py가 정해 넘긴다.
    """
    tool = str(avspeech_tool)
    py, script = str(higgs.python), str(higgs.script)
    model, voices_dir = str(higgs.model_dir), str(higgs.voices_dir)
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
            setup_hint="kb-tts-export가 빌드되지 않았습니다 — ./scripts/setup-dev.sh (BUILD.md)",
            stream_cmd=None,
        ),
        Engine(
            # Boson AI Higgs TTS 3 (4B) — MLX 6비트, 자체 venv의 worker로 실행
            # (이슈 #70, dev-log 20). 가중치는 비상업 라이선스라 번들하지 않고
            # 사용자가 setup.sh로 설치한다.
            id="higgs",
            display_name="Higgs TTS 3 (4B · 신경망 · 로컬)",
            kind=KIND_PCM_STREAM,
            sink_element=None,
            export_cmd=(py, script, "export", "--model", model, "--voices-dir", voices_dir),
            voice_list_cmd=(py, script, "voices", "--voices-dir", voices_dir),
            stream_cmd=(py, script, "serve", "--model", model, "--voices-dir", voices_dir),
            # 음성 = 사용자가 둔 참조 클립 전부 (AVSpeech식 품질 필터 없음)
            voice_parser=parse_voice_list_all,
            default_voice_picker=pick_first_voice,
            rate_mapper=higgs_speed,
            setup_hint=(
                "Higgs TTS 3가 설치되지 않았습니다 — 터미널에서 "
                "tools/higgs-tts/setup.sh 실행 (tools/higgs-tts/README.md)"
            ),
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


def export_temp_files(out_path: Path) -> list[Path]:
    """내보내기 계약의 임시 파일(<out>.tmp*) 목록 — 취소 시 정리용.

    파일 이름의 유니코드 정규화와 무관하게 찾는다. macOS CoreFoundation 기반
    도구(afconvert, AVAudioFile — kb-tts-export 포함)는 한글 이름을 NFD(자모
    분리)로 만들고 Python은 NFC로 만들어서, 단순 glob은 한쪽을 놓친다.
    """
    prefix = unicodedata.normalize("NFC", out_path.name) + ".tmp"
    try:
        entries = list(out_path.parent.iterdir())
    except OSError:
        return []
    return sorted(p for p in entries if unicodedata.normalize("NFC", p.name).startswith(prefix))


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


def playback_ready(engine: Engine, playable_kinds: frozenset[str]) -> bool:
    """▶를 켤 수 있는지 — GUI에 그 kind의 플레이어가 있고, 상주 worker가 필요한
    kind면 그 명령이 실행 가능해야 한다(미설치면 False)."""
    if engine.kind not in playable_kinds:
        return False
    return engine.stream_cmd is None or command_available(engine.stream_cmd)


class FrameReader:
    """스트리밍 worker의 stdout(JSON 헤더 줄 + 바이너리)을 프레임 단위로 해석.

    QProcess가 주는 바이트 조각을 임의 경계로 feed()해도 된다. 헤더의 "bytes"가
    0보다 크면 그만큼의 바이너리가 이어진다. JSON이 아닌 줄은 error 이벤트로
    바꿔 돌려준다(라이브러리가 stdout에 찍은 잡음 대비).
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._pending: dict | None = None

    def feed(self, data: bytes) -> list[tuple[dict, bytes]]:
        self._buf += data
        frames: list[tuple[dict, bytes]] = []
        while True:
            if self._pending is None:
                nl = self._buf.find(b"\n")
                if nl < 0:
                    break
                line = bytes(self._buf[:nl])
                del self._buf[: nl + 1]
                if not line.strip():
                    continue
                try:
                    header = json.loads(line)
                    size = int(header.get("bytes", 0))
                except (ValueError, AttributeError, TypeError):
                    text = line.decode("utf-8", "replace")
                    frames.append(({"event": "error", "message": f"프로토콜 오류: {text}"}, b""))
                    continue
                if size <= 0:
                    frames.append((header, b""))
                    continue
                self._pending = header
            size = int(self._pending["bytes"])
            if len(self._buf) < size:
                break
            payload = bytes(self._buf[:size])
            del self._buf[:size]
            frames.append((self._pending, payload))
            self._pending = None
        return frames
