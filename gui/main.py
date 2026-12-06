# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dlgus8648

"""AnnoySpeaker GUI — PySide6 frontend over pluggable TTS engines.

Layout follows the Windows Balabolka style at a high level: toolbar with
play/stop/export, an engine selector combobox, a voice selector combobox,
rate/pitch/volume sliders, a large text edit, and a status bar.

The engine combobox is backed by the ENGINES registry (gui/engines.py). An
engine decides its playback kind (which player makes the sound), its export
and voice-list commands, and its per-engine policies (voice filter/default,
UI speed → rate mapping). Selecting an entry swaps all of these at once.
Currently AVSpeechSynthesizer (text-sink kind, macttssink) is the only engine.

The voice combobox is filled per-engine from `<voice_list_cmd> --list-voices`
(for AVSpeech, the kb-tts-export binary). On macOS each voice is bound to a
language, so the list is sorted by language; the selected voice identifier is
passed to both playback (the sink's `voice` property) and export (`--voice`).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QKeySequence, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QProgressDialog,
    QSlider,
    QStatusBar,
    QStyle,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

# 순수 로직(텍스트 처리·음성 필터·엔진 레지스트리)은 백엔드/UI 의존이 없는
# 모듈로 분리해 헤드리스 CI에서 단위 테스트한다(이슈 #16, #71). 여기선 그걸
# 가져다 쓴다.
from engines import (
    KIND_PCM_STREAM,
    KIND_TEXT_SINK,
    Engine,
    HiggsInstall,
    build_export_argv,
    build_voice_list_argv,
    command_available,
    export_temp_files,
    make_engines,
    parse_export_progress,
    playback_ready,
)
from pcmplayer import PcmStreamPlayer
from textproc import (
    TAIL_PADDING,
    build_spoken_text,
    map_spoken_range,
    preprocess_for_speech,
)


def _is_frozen_bundle() -> bool:
    """PyInstaller .app 번들 환경인지 여부."""
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


if _is_frozen_bundle():
    # .app 번들: PyInstaller가 추가 리소스/바이너리를 _MEIPASS 아래에 풀어둠
    # --add-binary "src:dest" 의 dest는 폴더라서 binary는 dest 안에 들어감
    _BUNDLE_ROOT = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    PLUGIN_DIR = _BUNDLE_ROOT / "plugin"
    EXPORT_TOOL = _BUNDLE_ROOT / "tools" / "kb-tts-export" / "kb-tts-export"
    HIGGS_SCRIPT = _BUNDLE_ROOT / "tools" / "higgs-tts" / "higgs_tts.py"
else:
    # 개발 모드 (python main.py)
    PROJECT_ROOT = Path(__file__).resolve().parent.parent
    PLUGIN_DIR = PROJECT_ROOT / "plugin" / "builddir"
    EXPORT_TOOL = PROJECT_ROOT / "tools" / "kb-tts-export" / "kb-tts-export"
    HIGGS_SCRIPT = PROJECT_ROOT / "tools" / "higgs-tts" / "higgs_tts.py"

# Higgs TTS 3 엔진 설치 위치 (tools/higgs-tts/setup.sh가 만듦). venv·모델은
# 크고 라이선스상 번들할 수 없어 사용자 폴더에 둔다. 환경변수로 바꿀 수 있다.
HIGGS_HOME = Path(
    os.environ.get(
        "ANNOYSPEAKER_HIGGS_HOME",
        Path.home() / "Library" / "Application Support" / "AnnoySpeaker" / "higgs",
    )
)

# GStreamer Framework는 시스템 의존 (번들 안 함). 공식 .pkg 필요.
GSTREAMER_FRAMEWORK = Path("/Library/Frameworks/GStreamer.framework/Versions/1.0")


def _setup_gstreamer_env() -> None:
    """gi/Gst import 전에 framework의 typelib·dylib·plugin 경로를 환경에 주입.

    공식 framework가 번들한 PyGObject는 python3.9용이라 우리 3.12 venv에선
    별도 설치한 pygobject(3.50.0 고정)를 쓰되, typelib/dylib은 framework
    것을 가리켜야 한다. 셸 환경변수나 re-exec 없이 os.environ 설정만으로
    macOS에서 로드됨(Phase 0/4에서 실측). 자세한 내막은 dev-log 14 참고.
    """
    fw = GSTREAMER_FRAMEWORK
    os.environ.setdefault("GI_TYPELIB_PATH", str(fw / "lib" / "girepository-1.0"))
    dyld = str(fw / "lib")
    existing = os.environ.get("DYLD_FALLBACK_LIBRARY_PATH", "")
    if dyld not in existing.split(":"):
        os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = dyld + (f":{existing}" if existing else "")
    # 플러그인 경로: 우리 macttssink(PLUGIN_DIR) + 시스템 framework의 코어
    # 플러그인(filesrc, capsfilter 등). .app에선 GST_PLUGIN_PATH를 명시하면
    # 기본 시스템 경로 스캔이 빠질 수 있어 framework 경로를 함께 지정한다.
    os.environ["GST_PLUGIN_PATH"] = os.pathsep.join(
        [str(PLUGIN_DIR), str(fw / "lib" / "gstreamer-1.0")]
    )
    scanner = fw / "libexec" / "gstreamer-1.0" / "gst-plugin-scanner"
    if scanner.exists():
        os.environ["GST_PLUGIN_SCANNER"] = str(scanner)


_setup_gstreamer_env()

# .app(frozen) 한정: macOS dyld는 DYLD_* 환경변수를 "프로세스 시작 시점"에만
# 읽는다. 번들 gi(_gi.so)의 @rpath 의존성(libgirepository 등)을 시스템
# framework로 폴백시키려면 그 환경이 시작 때 있어야 한다. os.environ 설정만으론
# 이미 시작된 dyld에 안 먹히므로, 환경을 세팅한 뒤 한 번 재실행(execv)해 새
# 프로세스가 시작 시점에 이 환경을 갖게 한다. (dev 모드는 framework가 기본
# 경로라 불필요.)
if _is_frozen_bundle() and os.environ.get("ANNOYSPEAKER_REEXEC") != "1":
    os.environ["ANNOYSPEAKER_REEXEC"] = "1"
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])

try:
    # 동적 import: PyInstaller의 gi 자동 훅이 우리 pygobject(3.50)+공식
    # framework 조합과 비호환이라 .app 빌드 시 크래시(Gst.init(None) 등)한다.
    # 모듈명을 변수로 줘서 정적 분석에 안 걸리게 우회하고, gi는 spec에서 수동
    # 수집한다. 런타임 typelib/dylib은 _setup_gstreamer_env()가 가리키는 시스템
    # framework에서 로드된다.
    import importlib

    _gi_mod = "gi"
    gi = importlib.import_module(_gi_mod)
    gi.require_version("Gst", "1.0")
    Gst = importlib.import_module(_gi_mod + ".repository.Gst")

    Gst.init([])
    GST_AVAILABLE = True
    GST_IMPORT_ERROR = ""
except Exception as gst_err:  # framework 미설치/연결 실패 등 — 재생 시 안내
    Gst = None
    GST_AVAILABLE = False
    GST_IMPORT_ERROR = str(gst_err)


# ---- TTS 엔진 레지스트리 ---------------------------------------------------
#
# 엔진 데이터(재생 방식 kind·내보내기/음성 목록 명령·엔진별 정책)와 내보내기
# CLI 계약은 순수 모듈 engines.py에 있다. 여기선 실행 환경(.app/개발 모드)에
# 맞는 도구 경로로 레지스트리를 만든다. 콤보박스는 이 순서대로 채워진다.
ENGINES: list[Engine] = make_engines(EXPORT_TOOL, HiggsInstall(HIGGS_HOME, HIGGS_SCRIPT))


def _child_env() -> dict[str, str]:
    """엔진 도구(subprocess) 실행용 환경변수.

    .app(PyInstaller)이나 활성화된 venv의 Python 관련 변수가 엔진 worker의
    자체 venv Python을 오염시키지 않도록 뺀다. GStreamer 경로 등은 그대로 둔다.
    """
    drop = ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "VIRTUAL_ENV")
    return {
        k: v for k, v in os.environ.items() if k not in drop and not k.startswith(("_PYI", "_MEI"))
    }


# GUI가 플레이어를 구현해 둔 재생 방식(kind). 여기 없는 kind의 엔진은 ▶가
# 비활성화된다(내보내기는 export_cmd만 있으면 동작). 새 kind는 플레이어를
# 구현하고 MainWindow._players에 등록한 뒤 여기에 추가한다.
PLAYABLE_KINDS = frozenset({KIND_TEXT_SINK, KIND_PCM_STREAM})


class LabeledSlider(QWidget):
    """라벨 + 가로 슬라이더. 값이 바뀌면 라벨에 현재 값 표시.

    내부 값은 정수(min..max). 표시 포맷은 formatter로 커스터마이즈
    (기본은 "v%"). plugin에 넘길 float 매핑은 호출자가 따로 계산.
    """

    def __init__(
        self,
        title: str,
        lo: int,
        hi: int,
        default: int,
        formatter=None,
    ) -> None:
        super().__init__()
        self._title = title
        self._formatter = formatter or (lambda v: f"{v}%")

        self.label = QLabel()
        self.label.setStyleSheet("color: #444;")

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setMinimum(lo)
        self.slider.setMaximum(hi)
        self.slider.setValue(default)
        self.slider.valueChanged.connect(self._on_value_changed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(self.label)
        layout.addWidget(self.slider)

        self._on_value_changed(default)

    def _on_value_changed(self, v: int) -> None:
        self.label.setText(f"{self._title}: {self._formatter(v)}")

    def value(self) -> int:
        return self.slider.value()


class GstPlayer(QObject):
    """text-sink 재생 방식(KIND_TEXT_SINK)의 인프로세스 GStreamer 플레이어 (PyGObject).

    파이프라인(filesrc ! capsfilter ! <엔진의 sink_element>)을 GUI 프로세스 안에서 직접
    구동한다. 그래야 (a) macttssink가 버스에 올리는 단어 범위 메시지를
    QTimer 폴링으로 받아 실시간 하이라이트에 쓰고, (b) 일시정지/재개/정지를
    엘리먼트에 직접 보낼 수 있다 — gst-launch 서브프로세스로는 불가능. 자세한
    설계 배경은 dev-log 14 참고.

    버스는 GLib 메인루프 대신 QTimer로 폴링한다(Qt 이벤트 루프와 자연스럽게
    통합). 메시지는 스트리밍/메인 스레드에서 post되지만 폴링·시그널 방출은
    모두 GUI 스레드라 UI 접근이 안전하다.
    """

    wordSpoken = Signal(int, int)  # 읽기 문자열의 단어 범위 (start, end)
    finished = Signal()
    failed = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pipeline = None
        self._sink = None
        self._timer = QTimer(self)
        self._timer.setInterval(20)
        self._timer.timeout.connect(self._poll_bus)

    def is_active(self) -> bool:
        return self._pipeline is not None

    def preflight(self) -> str | None:
        """재생을 시작할 수 없는 이유(사용자 안내 문구). 문제없으면 None."""
        if not PLUGIN_DIR.exists():
            return f"플러그인 빌드 폴더를 찾을 수 없음: {PLUGIN_DIR}"
        return None

    def play(
        self,
        engine: Engine,
        text_path: str,
        rate: float,
        pitch: float,
        volume: float,
        voice: str | None,
    ) -> None:
        """text_path의 읽기 문자열을 engine의 sink 엘리먼트로 재생.

        rate/pitch/volume은 엔진 값(rate_mapper를 거친 값). 플레이어 공통
        인터페이스 — 다른 kind의 플레이어도 같은 시그니처를 따른다.
        """
        self.stop()
        sink_element = engine.sink_element or ""
        pipeline = Gst.Pipeline.new("annoyspeaker")
        src = Gst.ElementFactory.make("filesrc", "src")
        capsf = Gst.ElementFactory.make("capsfilter", "caps")
        sink = Gst.ElementFactory.make(sink_element, "tts")
        if not (pipeline and src and capsf and sink):
            self.failed.emit(f"GStreamer 요소 생성 실패 ('{sink_element}' 플러그인 확인)")
            return

        src.set_property("location", text_path)
        src.set_property("blocksize", 104857600)  # 100MB - 어떤 길이든 한 buffer로
        capsf.set_property("caps", Gst.Caps.from_string("text/x-raw,format=utf8"))
        sink.set_property("rate", rate)
        sink.set_property("pitch", pitch)
        sink.set_property("volume", volume)
        if voice:
            sink.set_property("voice", voice)

        for el in (src, capsf, sink):
            pipeline.add(el)
        src.link(capsf)
        capsf.link(sink)

        self._pipeline = pipeline
        self._sink = sink
        pipeline.set_state(Gst.State.PLAYING)
        self._timer.start()

    def pause(self) -> None:
        if self._sink is not None:
            self._sink.emit("pause")

    def resume(self) -> None:
        if self._sink is not None:
            self._sink.emit("resume")

    def stop(self) -> None:
        self._teardown()

    def _teardown(self) -> None:
        self._timer.stop()
        if self._pipeline is not None:
            # unlock()이 블록된 render()를 깨워 즉시 NULL로 내려간다 (데드락 없음).
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None
            self._sink = None

    def _poll_bus(self) -> None:
        if self._pipeline is None:
            return
        bus = self._pipeline.get_bus()
        types = Gst.MessageType.ELEMENT | Gst.MessageType.ERROR | Gst.MessageType.EOS
        while True:
            msg = bus.timed_pop_filtered(0, types)
            if msg is None:
                break
            if msg.type == Gst.MessageType.ELEMENT:
                s = msg.get_structure()
                if s is None:
                    continue
                name = s.get_name()
                if name == "annoyspeaker-word":
                    self.wordSpoken.emit(s.get_value("start"), s.get_value("end"))
                elif name == "annoyspeaker-done":
                    self._teardown()
                    self.finished.emit()
                    return
            elif msg.type == Gst.MessageType.EOS:
                self._teardown()
                self.finished.emit()
                return
            elif msg.type == Gst.MessageType.ERROR:
                err, _dbg = msg.parse_error()
                self._teardown()
                self.failed.emit(str(err))
                return


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("AnnoySpeaker")
        self.resize(760, 560)

        self._export_process: QProcess | None = None
        self._export_dialog: QProgressDialog | None = None
        self._export_buf: str = ""  # stderr 줄바꿈 경계 버퍼
        self._export_canceled: bool = False
        self._tmp_text_path: str | None = None
        self._current_engine: Engine = ENGINES[0]
        self._has_voices: bool = False
        self._play_supported: bool = True  # 현재 엔진의 kind에 플레이어가 있는가
        self._omap: list[int] = []  # 읽기 문자열 → 원본 위치 매핑 (현재 재생)
        self._hl_start: int | None = None  # 누적 하이라이트 시작 위치
        self._playback_state = "idle"  # idle / playing / paused

        # 재생 방식(kind)별 플레이어. 현재 엔진의 kind로 골라 쓴다
        # (_active_player). 재생/일시정지 중엔 엔진 콤보박스가 잠기므로 "현재
        # 엔진의 플레이어 = 재생 중인 플레이어"가 항상 성립한다.
        # text-sink:  인프로세스 GStreamer(PyGObject) — framework 미연결이면 없음.
        # pcm-stream: 상주 엔진 worker + appsrc (Higgs, gui/pcmplayer.py).
        self._players: dict[str, GstPlayer | PcmStreamPlayer] = {}
        if GST_AVAILABLE:
            self._players[KIND_TEXT_SINK] = self._connect_player(GstPlayer(self))
            self._players[KIND_PCM_STREAM] = self._connect_player(
                PcmStreamPlayer(Gst, _child_env, self)
            )

        self._build_toolbar()
        self._build_central()
        self._build_statusbar()

        self._update_char_count()
        self._on_engine_changed(0)

    def _connect_player(self, player):
        """플레이어 공통 시그널(단어 범위·완료·실패, 있으면 상태 문구)을 창에 연결."""
        player.wordSpoken.connect(self._on_word)
        player.finished.connect(self._on_play_finished)
        player.failed.connect(self._on_play_failed)
        if hasattr(player, "statusChanged"):
            player.statusChanged.connect(self._on_player_status)
        return player

    def _active_player(self) -> GstPlayer | PcmStreamPlayer | None:
        """현재 엔진의 재생 방식에 맞는 플레이어. 없으면 None."""
        return self._players.get(self._current_engine.kind)

    def _on_player_status(self, text: str) -> None:
        """플레이어의 진행 문구(모델 로딩·생성 대기 등). 내보내는 중엔 표시하지 않음."""
        if self._export_process is None:
            self.status_label.setText(text)

    def _release_engine_workers(self, keep_kind: str | None = None) -> None:
        """상주 worker(모델)를 가진 플레이어를 내려 메모리를 반납 (keep_kind 제외)."""
        for kind, player in self._players.items():
            if kind != keep_kind and hasattr(player, "shutdown"):
                player.shutdown()

    def closeEvent(self, event) -> None:  # noqa: N802 — Qt 오버라이드
        self._release_engine_workers()
        super().closeEvent(event)

    # ---- UI construction ---------------------------------------------------

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Main")
        toolbar.setMovable(False)
        toolbar.setIconSize(toolbar.iconSize() * 1.1)
        self.addToolBar(toolbar)

        style = self.style()

        self.play_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_MediaPlay),
            "재생",
            self,
        )
        self.play_action.setShortcut(QKeySequence("Ctrl+Return"))
        self.play_action.setToolTip("재생: 처음부터 / 일시정지 중이면 이어재생 (Cmd+Enter)")
        self.play_action.triggered.connect(self._on_play)
        toolbar.addAction(self.play_action)

        # 일시정지 (재생 ▶ 와 정지 ■ 사이). 일시정지 전용 — 아이콘 안 바뀌고,
        # 일시정지하면 비활성화된다(재개는 ▶ 재생 버튼이 담당).
        self.pause_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_MediaPause), "일시정지", self
        )
        self.pause_action.setShortcut(QKeySequence("Ctrl+P"))
        self.pause_action.setToolTip("일시정지 (Cmd+P)")
        self.pause_action.triggered.connect(self._do_pause)
        self.pause_action.setEnabled(False)
        toolbar.addAction(self.pause_action)

        self.stop_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_MediaStop),
            "정지",
            self,
        )
        self.stop_action.setShortcut(QKeySequence("Ctrl+."))
        self.stop_action.setToolTip("재생 중지 (Cmd+.)")
        self.stop_action.triggered.connect(self._on_stop)
        self.stop_action.setEnabled(False)
        toolbar.addAction(self.stop_action)

        toolbar.addSeparator()

        self.export_action = QAction(
            style.standardIcon(QStyle.StandardPixmap.SP_DialogSaveButton),
            "내보내기",
            self,
        )
        self.export_action.setShortcut(QKeySequence("Ctrl+S"))
        self.export_action.setToolTip(
            "현재 텍스트와 슬라이더 설정대로 .m4a 음성 파일로 저장 (Cmd+S)"
        )
        self.export_action.triggered.connect(self._on_export)
        toolbar.addAction(self.export_action)

    def _build_central(self) -> None:
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # 엔진 선택 row: "엔진:" 라벨 + 콤보박스 (Balabolka의 엔진 탭에 해당)
        engine_row = QWidget()
        engine_row_layout = QHBoxLayout(engine_row)
        engine_row_layout.setContentsMargins(4, 2, 4, 2)
        engine_row_layout.setSpacing(8)

        engine_caption = QLabel("엔진:")
        engine_caption.setStyleSheet("color: #555;")

        self.engine_combo = QComboBox()
        for engine in ENGINES:
            self.engine_combo.addItem(engine.display_name, engine.id)
        self.engine_combo.setToolTip("음성 합성에 사용할 TTS 엔진 선택")
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)

        engine_row_layout.addWidget(engine_caption)
        engine_row_layout.addWidget(self.engine_combo, stretch=1)
        layout.addWidget(engine_row)

        # 음성 선택 row: "음성:" 라벨 + 콤보박스 (Balabolka의 voice 드롭다운에 해당)
        # 음성은 언어에 묶여 있다 — 한국어 텍스트엔 한국어 음성(Yuna), 영어엔
        # 영어 음성(Samantha 등). 선택 엔진이 바뀌면 목록을 다시 채운다.
        voice_row = QWidget()
        voice_row_layout = QHBoxLayout(voice_row)
        voice_row_layout.setContentsMargins(4, 2, 4, 2)
        voice_row_layout.setSpacing(8)

        voice_caption = QLabel("음성:")
        voice_caption.setStyleSheet("color: #555;")

        self.voice_combo = QComboBox()
        self.voice_combo.setToolTip(
            "읽을 음성 선택. 텍스트 언어에 맞는 음성을 고르세요 (예: 한국어 → Yuna)."
        )

        voice_row_layout.addWidget(voice_caption)
        voice_row_layout.addWidget(self.voice_combo, stretch=1)
        layout.addWidget(voice_row)

        # 슬라이더 row: 속도 / 음높이 / 볼륨
        # 내부 값(정수) → 표시 → plugin float 매핑:
        #   속도   0..20  → "0.0x"..."2.0x"  → rate   v/20   (0.00..1.00)
        #   음높이 50..200 → "50%"..."200%"   → pitch  v/100  (0.50..2.00)
        #   볼륨   0..100 → "0%"..."100%"    → volume v/100  (0.00..1.00)
        sliders_row = QWidget()
        sliders_layout = QHBoxLayout(sliders_row)
        sliders_layout.setContentsMargins(4, 4, 4, 4)
        sliders_layout.setSpacing(16)

        self.rate_slider = LabeledSlider("속도", 0, 20, 10, formatter=lambda v: f"{v / 10:.1f}x")
        self.pitch_slider = LabeledSlider("음높이", 50, 200, 100)
        self.volume_slider = LabeledSlider("볼륨", 0, 100, 100)

        sliders_layout.addWidget(self.rate_slider)
        sliders_layout.addWidget(self.pitch_slider)
        sliders_layout.addWidget(self.volume_slider)
        layout.addWidget(sliders_row)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlaceholderText("여기에 읽을 텍스트를 붙여넣으세요…")
        self.text_edit.textChanged.connect(self._on_text_changed)
        layout.addWidget(self.text_edit, stretch=1)

        self.setCentralWidget(central)

    def _build_statusbar(self) -> None:
        bar = QStatusBar()
        self.setStatusBar(bar)

        self.status_label = QLabel("준비")
        self.engine_status = QLabel("macttssink")
        self.engine_status.setStyleSheet("color: #777;")
        self.char_label = QLabel("글자: 0")

        bar.addWidget(self.status_label, stretch=1)
        bar.addPermanentWidget(self.engine_status)
        bar.addPermanentWidget(QLabel("│"))
        bar.addPermanentWidget(self.char_label)

    # ---- Actions -----------------------------------------------------------

    def _update_char_count(self) -> None:
        n = len(self.text_edit.toPlainText())
        self.char_label.setText(f"글자: {n}")

    def _on_text_changed(self) -> None:
        self._update_char_count()
        # 재생/일시정지 중 사용자가 텍스트를 편집하면 문서 위치가 밀려 현재 재생의
        # 위치 매핑(omap)이 어긋나 하이라이트 싱크가 깨지고, 편집한 글자는 지금
        # 재생엔 포함도 안 된다. 그래서 편집은 "정지"와 동일하게 처리한다 —
        # 멈추고 하이라이트를 지운 뒤, 새 내용은 ▶로 처음부터 듣게 한다.
        if self._playback_state in ("playing", "paused"):
            self._on_stop()

    def _on_engine_changed(self, index: int) -> None:
        """콤보박스에서 엔진을 바꾸면 현재 엔진을 교체하고 UI를 갱신.

        재생 플레이어(kind)·내보내기 명령·음성 목록·속도 매핑이 이 엔진을 따라간다.
        """
        if not (0 <= index < len(ENGINES)):
            return
        engine = ENGINES[index]
        self._current_engine = engine

        # 상태바에 현재 엔진의 sink 엘리먼트(없으면 재생 방식) 표시
        self.engine_status.setText(engine.sink_element or engine.kind)

        # 플레이어가 없는 재생 방식이거나 상주 worker가 미설치면 ▶ 비활성화
        # (내보내기는 별개로 판단)
        self._play_supported = playback_ready(engine, PLAYABLE_KINDS)
        self.play_action.setEnabled(self._play_supported)
        if self._play_supported:
            play_tip = "재생: 처음부터 / 일시정지 중이면 이어재생 (Cmd+Enter)"
        elif engine.kind in PLAYABLE_KINDS:
            play_tip = engine.setup_hint or "재생 엔진을 찾을 수 없습니다."
        else:
            play_tip = "이 엔진은 아직 재생을 지원하지 않습니다."
        self.play_action.setToolTip(play_tip)

        # export 명령이 없는(또는 빌드·설치 안 된) 엔진이면 내보내기 비활성화
        export_ok = command_available(engine.export_cmd)
        self.export_action.setEnabled(export_ok)
        if export_ok:
            tip = "현재 텍스트와 슬라이더 설정대로 .m4a 음성 파일로 저장 (Cmd+S)"
        elif engine.export_cmd is None:
            tip = "이 엔진은 m4a 내보내기를 지원하지 않습니다."
        else:
            tip = engine.setup_hint or "내보내기 도구를 찾을 수 없습니다."
        self.export_action.setToolTip(tip)

        # 미설치 엔진이면 상태바에도 설치 안내 (툴팁만으론 눈에 안 띔)
        installed = command_available(engine.export_cmd or engine.voice_list_cmd)
        if engine.setup_hint and not installed:
            self.status_label.setText(engine.setup_hint)
        elif self._playback_state == "idle":
            self.status_label.setText("준비")

        # 엔진별 음성 목록 갱신
        self._populate_voices()

        # 다른 엔진의 상주 worker는 내리고(메모리 반납), 이 엔진은 미리 로드
        self._release_engine_workers(keep_kind=engine.kind)
        player = self._active_player()
        if self._play_supported and hasattr(player, "warmup"):
            player.warmup(engine)

    def _populate_voices(self) -> None:
        """선택 엔진의 설치 음성으로 음성 콤보박스를 채운다.

        `<voice_list_cmd> --list-voices` 출력(id\\tname\\tlang\\tquality)을
        엔진의 voice_parser로 걸러 정렬한 순서대로 넣고, default_voice_picker로
        기본 선택을 고른다. 남는 음성이 하나도 없으면(명령 실패·미설치·음성
        열거 미지원) "시스템 기본"으로 폴백한다.
        """
        self.voice_combo.clear()

        # 명령 실행(subprocess)만 여기서 하고, 파싱·필터·정렬·기본선택은 엔진
        # 정책(순수 함수)에 위임 — 그쪽이 단위 테스트 대상이다.
        engine = self._current_engine
        argv = build_voice_list_argv(engine)
        voices: list[tuple[str, str, str, str]] = []  # (lang, name, identifier, quality)
        if argv is not None and command_available(engine.voice_list_cmd):
            try:
                result = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    env=_child_env(),
                )
                voices = engine.voice_parser(result.stdout)
            except (OSError, subprocess.SubprocessError):
                pass  # 실패해도 아래 폴백으로 계속 동작

        for lang, name, ident, _quality in voices:
            # name이 이미 "(Premium)"/"(Enhanced)"를 포함하므로 그대로 표시
            self.voice_combo.addItem(f"{name} · {lang}", ident)

        best_ident = engine.default_voice_picker(voices)

        # 음성이 하나도 없으면 시스템 기본으로 폴백
        self._has_voices = self.voice_combo.count() > 0
        if not self._has_voices:
            self.voice_combo.addItem("시스템 기본", None)
        self.voice_combo.setEnabled(self._has_voices)
        if best_ident is not None:
            idx = self.voice_combo.findData(best_ident)
            if idx >= 0:
                self.voice_combo.setCurrentIndex(idx)

    def _selected_voice(self) -> str | None:
        """현재 선택된 음성 identifier. "시스템 기본"이면 None."""
        return self.voice_combo.currentData()

    def _slider_values(self) -> tuple[float, float, float]:
        """슬라이더 정수값을 엔진이 받는 float로 매핑.

        속도는 엔진의 rate_mapper로 변환 (AVSpeech는 비선형성 때문에
        ui_speed_to_rate()로 압축 — 0.0..2.0x → 0.00..0.70).
        """
        ui_x = self.rate_slider.value() / 10.0  # 0.0..2.0 (사용자 표시)
        rate = self._current_engine.rate_mapper(ui_x)
        pitch = self.pitch_slider.value() / 100.0  # 0.50..2.00
        volume = self.volume_slider.value() / 100.0  # 0.00..1.00
        return rate, pitch, volume

    def _on_play(self) -> None:
        """재생 버튼: 일시정지 중이면 이어재생, 아니면 처음부터 재생."""
        if self._playback_state == "paused":
            self._do_resume()
        else:
            self._start_playback()

    def _start_playback(self) -> None:
        engine = self._current_engine
        player = self._active_player()
        if player is None:
            if engine.kind == KIND_TEXT_SINK and not GST_AVAILABLE:
                self._fail(f"GStreamer를 불러올 수 없습니다 (framework 확인). {GST_IMPORT_ERROR}")
            else:
                self._fail(f"'{engine.display_name}' 엔진은 아직 재생을 지원하지 않습니다.")
            return
        if player.is_active():
            player.stop()  # 만약을 위한 정리

        # 읽기 문자열 + 원본 위치 매핑. spoken은 preprocess+패딩과 바이트 동일이라
        # 오디오는 그대로고, omap으로 단어 범위를 원본에 되돌려 하이라이트한다.
        spoken, omap = build_spoken_text(self.text_edit.toPlainText())
        if not spoken:
            self.status_label.setText("입력된 텍스트가 없습니다.")
            return
        reason = player.preflight()
        if reason is not None:
            self._fail(reason)
            return

        # 긴 텍스트도 한 buffer로 처리되도록 임시 파일 + filesrc 사용.
        try:
            tmp_fd, self._tmp_text_path = tempfile.mkstemp(suffix=".txt", prefix="kb-tts-")
            with os.fdopen(tmp_fd, "wb") as f:
                f.write(spoken.encode("utf-8"))
        except OSError as e:
            self._fail(f"임시 파일 생성 실패: {e}")
            return

        self._omap = omap
        self._clear_highlight()
        rate, pitch, volume = self._slider_values()
        player.play(
            engine,
            self._tmp_text_path,
            rate,
            pitch,
            volume,
            self._selected_voice(),
        )

        self._apply_state("playing")
        ui_x = self.rate_slider.value() / 10.0
        self.status_label.setText(
            f"재생 중… (속도 {ui_x:.1f}x · rate {rate:.2f}, "
            f"음높이 {int(pitch * 100)}%, 볼륨 {int(volume * 100)}%)"
        )

    # ---- 하이라이트 ---------------------------------------------------------

    def _on_word(self, start: int, end: int) -> None:
        """macttssink가 보낸 단어 범위(읽기 문자열 기준)를 원본 위치로 되돌려
        누적 하이라이트. (범위는 UTF-16 코드유닛; BMP=한/영은 코드포인트와 1:1.)"""
        mapped = map_spoken_range(self._omap, start, end)
        if mapped is None:
            return
        lo, hi = mapped
        if self._hl_start is None:
            self._hl_start = lo
        self._apply_highlight(self._hl_start, hi)

    def _apply_highlight(self, lo: int, hi: int) -> None:
        sel = QTextEdit.ExtraSelection()
        fmt = QTextCharFormat()
        fmt.setBackground(QColor("#2d6cdf"))
        fmt.setForeground(QColor("white"))
        cursor = QTextCursor(self.text_edit.document())
        cursor.setPosition(lo)
        cursor.setPosition(hi, QTextCursor.MoveMode.KeepAnchor)
        sel.cursor = cursor
        sel.format = fmt
        self.text_edit.setExtraSelections([sel])

    def _clear_highlight(self) -> None:
        self._hl_start = None
        self.text_edit.setExtraSelections([])

    def _on_export(self) -> None:
        if self._export_process is not None:
            return  # 이미 내보내는 중

        engine = self._current_engine
        if engine.export_cmd is None:
            self._fail(f"'{engine.display_name}' 엔진은 m4a 내보내기를 지원하지 않습니다.")
            return
        if not command_available(engine.export_cmd):
            self._fail(
                f"내보내기 도구를 찾을 수 없습니다: {engine.export_cmd[0]} "
                "(빌드 필요 — BUILD.md 참고)"
            )
            return

        text = preprocess_for_speech(self.text_edit.toPlainText())
        if not text:
            self.status_label.setText("입력된 텍스트가 없습니다.")
            return
        # 라이브 재생과 동일한 한국어 안전 패딩 적용 (무음 공백)
        text = text + TAIL_PADDING

        # 파일 경로 받기
        path, _ = QFileDialog.getSaveFileName(
            self,
            "음성 파일로 저장",
            "untitled.m4a",
            "Audio (*.m4a)",
        )
        if not path:
            return  # 사용자 취소
        if not path.lower().endswith(".m4a"):
            path += ".m4a"

        # 상주 worker를 가진 엔진(Higgs)은 내보내기가 별도 프로세스로 모델을 또
        # 띄운다 → 두 모델이 동시에 메모리에 있지 않도록 재생을 멈추고 worker를
        # 내린다(끝나면 _on_export_finished에서 다시 미리 로드).
        player = self._active_player()
        if hasattr(player, "shutdown"):
            if self._playback_state != "idle":
                self._on_stop()
            player.shutdown()

        # 내보내기 CLI 계약(engines.py)대로 argv 조립 — 엔진 명령 접두 + 공통 인자
        rate, pitch, volume = self._slider_values()
        argv = build_export_argv(engine, path, rate, pitch, volume, self._selected_voice())
        if argv is None:  # 위에서 걸렀지만 타입상 방어
            return

        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        env = QProcessEnvironment()
        for key, value in _child_env().items():
            env.insert(key, value)
        proc.setProcessEnvironment(env)
        proc.finished.connect(
            lambda code, status, p=path: self._on_export_finished(p, code, status)
        )
        proc.errorOccurred.connect(self._on_error)
        proc.readyReadStandardOutput.connect(self._on_export_output)

        self._export_buf = ""
        self._export_canceled = False
        self._export_process = proc
        proc.start(argv[0], argv[1:])
        if not proc.waitForStarted(3000):
            self._fail(f"내보내기 도구 시작 실패: {Path(argv[0]).name}")
            self._export_process = None
            return

        proc.write(text.encode("utf-8"))
        proc.closeWriteChannel()

        # 변환이 끝날 때까지 텍스트 입력을 막고 진행률을 모달로 표시
        self.export_action.setEnabled(False)
        self.engine_combo.setEnabled(False)
        self.voice_combo.setEnabled(False)
        self.text_edit.setReadOnly(True)

        # 총 청크 수를 아직 모르므로 0~0(바쁨 표시)로 시작 → "Encoding N" 수신 시 확정
        dlg = QProgressDialog("내보내기 준비 중…", "취소", 0, 0, self)
        dlg.setWindowTitle("음성 파일로 저장")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.canceled.connect(self._on_export_cancel)
        self._export_dialog = dlg
        dlg.show()
        self.status_label.setText(f"내보내는 중… → {path}")

    def _on_export_output(self) -> None:
        """내보내기 도구의 stderr(병합됨)를 줄 단위로 읽어 진행률 갱신."""
        proc = self._export_process
        if proc is None:
            return
        self._export_buf += bytes(proc.readAllStandardOutput()).decode("utf-8", "replace")
        *lines, self._export_buf = self._export_buf.split("\n")
        for line in lines:
            self._parse_export_line(line)

    def _parse_export_line(self, line: str) -> None:
        dlg = self._export_dialog
        if dlg is None:
            return
        # 줄 해석은 내보내기 CLI 계약의 순수 함수(engines.parse_export_progress)
        progress = parse_export_progress(line)
        if progress is None:
            return
        stage, done, total = progress
        if stage == "start":
            dlg.setRange(0, total)
            dlg.setValue(0)
            dlg.setLabelText(f"음성 합성 중…  0/{total}")
        elif stage == "chunk":
            if total:
                dlg.setRange(0, total)
                dlg.setValue(done)
                pct = round(done * 100 / total)
                dlg.setLabelText(f"음성 합성 중…  {done}/{total} ({pct}%)")
        elif stage == "encode":
            # 마지막 m4a 인코딩 단계 — 길이를 알 수 없어 바쁨 표시로 전환
            dlg.setRange(0, 0)
            dlg.setLabelText("오디오 인코딩 중…  (m4a)")

    def _on_export_cancel(self) -> None:
        self._export_canceled = True
        proc = self._export_process
        if proc is not None:
            proc.kill()  # finished 콜백에서 미완성 파일 정리

    def _on_export_finished(
        self, path: str, exit_code: int, exit_status: QProcess.ExitStatus
    ) -> None:
        self._export_process = None
        self.export_action.setEnabled(True)
        self.engine_combo.setEnabled(True)
        self.voice_combo.setEnabled(self._has_voices)
        self.text_edit.setReadOnly(False)
        # 취소 여부를 먼저 확정한 뒤 다이얼로그를 닫는다. close()가 canceled를
        # 재발생시켜 정상 완료를 취소로 오인(→ 파일 삭제)하지 않도록 시그널을
        # 끊고 플래그도 로컬에 캡처한다.
        canceled = self._export_canceled
        self._export_canceled = False
        if self._export_dialog is not None:
            dlg = self._export_dialog
            self._export_dialog = None
            dlg.canceled.disconnect(self._on_export_cancel)
            dlg.close()

        if canceled:
            # 사용자가 취소 → 미완성 산출물 정리: <path>와 <path>.tmp* (내보내기
            # CLI 계약 — 엔진 도구는 임시 파일을 이 접두로만 만든다)
            out = Path(path)
            for p in (out, *export_temp_files(out)):
                try:
                    p.unlink()
                except OSError:
                    pass
            self.status_label.setText("내보내기 취소됨")
            self._rewarm_engine_worker()
            return

        self._rewarm_engine_worker()
        if exit_status == QProcess.ExitStatus.CrashExit:
            self.status_label.setText("내보내기 중단됨")
        elif exit_code != 0:
            self.status_label.setText(f"내보내기 실패 (exit {exit_code})")
        else:
            self.status_label.setText(f"저장됨: {path}")

    def _rewarm_engine_worker(self) -> None:
        """내보내기로 내렸던 상주 worker를 다시 미리 로드 (재생 가능한 엔진일 때)."""
        player = self._active_player()
        if self._play_supported and hasattr(player, "warmup"):
            player.warmup(self._current_engine)

    def _on_stop(self) -> None:
        player = self._active_player()
        if player is not None:
            player.stop()  # unlock()이 즉시 NULL로 내려 매달림 없음
        self._cleanup_tmp_text()
        self._clear_highlight()
        self._apply_state("idle")
        self.status_label.setText("정지됨")

    def _on_play_finished(self) -> None:
        # 자연 완료: 하이라이트는 남겨둠(완독 표시), 다음 재생 시 초기화.
        self._cleanup_tmp_text()
        self._apply_state("idle")
        self.status_label.setText("준비")

    def _on_play_failed(self, message: str) -> None:
        self._cleanup_tmp_text()
        self._clear_highlight()
        self._fail(message)

    # ---- 일시정지 / 재개 ----------------------------------------------------

    def _do_pause(self) -> None:
        """일시정지 버튼. 일시정지하면 이 버튼은 비활성화되고, 재개는 ▶가 맡는다."""
        player = self._active_player()
        if player is not None:
            player.pause()
        self._apply_state("paused")
        self.status_label.setText("일시정지됨")

    def _do_resume(self) -> None:
        """▶가 paused 상태에서 호출 → 멈춘 위치부터 이어재생."""
        player = self._active_player()
        if player is not None:
            player.resume()
        self._apply_state("playing")
        self.status_label.setText("재생 중…")

    def _cleanup_tmp_text(self) -> None:
        if self._tmp_text_path:
            try:
                os.unlink(self._tmp_text_path)
            except OSError:
                pass
            self._tmp_text_path = None

    def _apply_state(self, state: str) -> None:
        """재생 상태(idle/playing/paused)에 맞춰 버튼·콤보박스 활성화를 설정.

        - idle:    ▶ on,  ‖ off, ■ off  (처음부터 재생 가능)
        - playing: ▶ off, ‖ on,  ■ on
        - paused:  ▶ on,  ‖ off, ■ on   (▶는 이어재생, ‖는 비활성화)

        ▶는 현재 엔진의 재생 방식에 플레이어가 있을 때만 켠다.
        """
        self._playback_state = state
        playing = state == "playing"
        active = state in ("playing", "paused")
        self.play_action.setEnabled(not playing and self._play_supported)
        self.pause_action.setEnabled(playing)
        self.stop_action.setEnabled(active)
        self.engine_combo.setEnabled(not active)
        self.voice_combo.setEnabled(self._has_voices and not active)

    def _on_error(self, err: QProcess.ProcessError) -> None:
        # 내보내기(QProcess) 에러 경로
        if self._export_canceled:
            return  # 취소로 인한 kill — finished 콜백이 정리/상태표시 담당
        self._fail(f"프로세스 에러: {err}")

    def _fail(self, message: str) -> None:
        self._apply_state("idle")
        self.status_label.setText(message)


def _selftest() -> int:
    """GStreamer 연결 자가진단. `AnnoySpeaker --selftest`로 호출.

    번들(.app)에서도 gi가 로드되고 macttssink 요소가 만들어지는지 확인 —
    "두 개의 glib" 같은 패키징 문제를 조기에 잡는다. 정상 0, 실패 1.
    """
    if not GST_AVAILABLE:
        print(f"SELFTEST FAIL: GStreamer 사용 불가 — {GST_IMPORT_ERROR}")
        return 1
    print(f"SELFTEST: GStreamer {Gst.version_string()}")
    el = Gst.ElementFactory.make(ENGINES[0].sink_element, "t")
    if el is None:
        print(f"SELFTEST FAIL: '{ENGINES[0].sink_element}' 요소 생성 실패 (플러그인 경로 확인)")
        return 1
    print(f"SELFTEST: {ENGINES[0].sink_element} 인스턴스화 OK (rate={el.get_property('rate')})")

    # 실제 재생까지 — 요소 생성만으론 "두 glib" 같은 런타임 충돌(무음)을 못 잡는다.
    # 짧은 텍스트를 끝까지 합성해 단어 이벤트/완료가 오는지 본다.
    app = QApplication([])
    player = GstPlayer()
    state = {"words": 0, "done": False, "fail": None}
    player.wordSpoken.connect(lambda s, e: state.__setitem__("words", state["words"] + 1))
    player.finished.connect(lambda: (state.__setitem__("done", True), app.quit()))
    player.failed.connect(lambda m: (state.__setitem__("fail", m), app.quit()))

    fd, path = tempfile.mkstemp(suffix=".txt", prefix="selftest-")
    with os.fdopen(fd, "wb") as f:
        f.write("자가진단 문장 하나 둘 셋".encode())
    player.play(ENGINES[0], path, 0.5, 1.0, 1.0, None)
    QTimer.singleShot(12000, app.quit)
    app.exec()
    try:
        os.unlink(path)
    except OSError:
        pass

    if state["fail"]:
        print(f"SELFTEST SPEAK FAIL: {state['fail']}")
        return 1
    if not state["done"] or state["words"] == 0:
        print(f"SELFTEST SPEAK FAIL: 재생 미완료 (단어 {state['words']}개, done={state['done']})")
        return 1
    print(f"SELFTEST SPEAK OK: 단어 {state['words']}개 수신 + 완료 (소리 정상일 가능성 높음)")
    _selftest_optional_engines()
    return 0


def _selftest_optional_engines() -> None:
    """선택 설치 엔진(Higgs 등) 상태 보고 — 정보용, 종료 코드엔 영향 없음.

    번들에서 worker 스크립트 경로가 맞는지, 정리한 환경(_child_env)으로 엔진의
    자체 venv Python이 실제로 실행되는지(음성 목록 계약)를 확인한다.
    """
    for engine in ENGINES:
        if engine.kind == KIND_TEXT_SINK:
            continue
        argv = build_voice_list_argv(engine)
        if argv is None or not command_available(engine.voice_list_cmd):
            print(f"SELFTEST INFO: {engine.id} 미설치 ({engine.setup_hint})")
            continue
        try:
            out = subprocess.run(
                argv, capture_output=True, text=True, timeout=10, env=_child_env()
            ).stdout
            voices = engine.voice_parser(out)
        except (OSError, subprocess.SubprocessError) as err:
            print(f"SELFTEST INFO: {engine.id} 음성 목록 실패 — {err}")
            continue
        export_ready = command_available(engine.export_cmd)
        print(
            f"SELFTEST INFO: {engine.id} 음성 {len(voices)}개, "
            f"내보내기 {'가능' if export_ready else '불가(모델 없음)'}"
        )


def main() -> int:
    if "--selftest" in sys.argv:
        return _selftest()
    app = QApplication(sys.argv)
    app.setApplicationName("AnnoySpeaker")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
