# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dlgus8648

"""pcm-stream 재생 방식의 플레이어 — 상주 엔진 worker + GStreamer appsrc (이슈 #75).

AVSpeech(text-sink)는 sink 엘리먼트가 텍스트를 받아 스스로 발화하지만, Higgs 같은
신경망 엔진은 오디오(PCM)를 만들어 줄 뿐이다. 이 플레이어는:

1. 엔진의 상주 worker(`Engine.stream_cmd`)를 띄워 모델을 한 번만 로드해 두고
   (엔진 선택 시 미리 — warmup), 스트리밍 worker 계약(gui/engines.py)으로
   `plan`(문장 위치) → `gen`(문장 i)을 하나씩 요청한다. worker는 문장을 다
   만들기 전에 ~1초씩 오디오를 보내고(final=false), 문장 끝에 final=true를 보낸다.
2. 받은 PCM을 `appsrc ! audioconvert ! pitch ! audioconvert ! audioresample !
   volume ! osxaudiosink`로 재생한다. 속도(tempo, 음높이 보존)·음높이·볼륨은
   GStreamer `pitch`(soundtouch)·`volume`이 처리한다.
3. **미리 생성(백프레셔)**: appsrc에 쌓인 재생 대기량이 TARGET_AHEAD_S보다 적을
   때만 다음 문장을 요청한다 — 일시정지 중엔 자연히 멈춘다.
4. **시작 버퍼**: START_BUFFER_S만큼 모이면 PLAYING으로 올린다. 생성은 실시간보다
   빠르므로(RTF 0.7~0.9) 이후엔 대기량이 점점 늘어난다.

sink는 sync=false — 늦게 도착한 버퍼를 버리지 않는다(말이 잘리지 않음). 그래도 생성이
재생보다 느리면(예: 이 맥에서 생성은 실시간의 ~1.3배라 1.5배속 재생은 못 따라감)
대기량이 바닥나는데, 그때 1초 조각마다 끊기는 대신 **잠깐 멈추고 REBUFFER_S만큼
다시 모은 뒤 이어간다**(버퍼링).

모든 처리는 GUI 스레드(QProcess 시그널·QTimer)에서 일어난다. GStreamer 모듈(Gst)은
main.py가 framework 환경을 맞춰 import한 것을 주입받는다.
"""

from __future__ import annotations

import json
import sys
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from engines import Engine, FrameReader, command_available


class PcmStreamPlayer(QObject):
    """pcm-stream 플레이어. GstPlayer와 같은 플레이어 인터페이스 + warmup/shutdown."""

    wordSpoken = Signal(int, int)  # 하이라이트(4단계)에서 사용 — 지금은 방출하지 않음
    finished = Signal()
    failed = Signal(str)
    statusChanged = Signal(str)

    TARGET_AHEAD_S = 15.0  # 재생 대기량이 이보다 적으면 다음 문장을 요청
    START_BUFFER_S = 1.5  # 이만큼(실제 들리는 시간) 모이면 재생 시작
    STARVE_LEVEL_S = 0.05  # appsrc 대기량이 이보다 적으면 바닥난 것
    STARVE_GRACE_S = 0.25  # 바닥이 이만큼 이어져야 버퍼링(sink에 남은 ~0.2초가 잠깐의
    #                        바닥은 메워 주므로, 들리지 않는 짧은 바닥엔 멈추지 않음)
    REBUFFER_S = 1.0  # 버퍼링 중 이만큼(실제 들리는 시간) 다시 모이면 이어 재생
    REBUFFER_FAST_S = 2.0  # 생성보다 빠른 배속(>1.2x)에선 더 모아 멈춤 횟수를 줄임

    def __init__(
        self,
        gst,
        child_env: Callable[[], dict[str, str]],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._gst = gst
        self._child_env = child_env
        # worker 프로세스
        self._proc: QProcess | None = None
        self._proc_cmd: tuple[str, ...] | None = None
        self._ready = False
        self._quitting = False
        self._reader = FrameReader()
        self._queue: deque[dict] = deque()
        self._awaiting: dict | None = None
        self._sent_at = 0.0
        self._sample_rate = 24000
        self._stderr_tail: deque[str] = deque(maxlen=20)
        # 재생 작업
        self._job = 0
        self._active = False
        self._pipeline = None
        self._src = None
        self._tempo = 1.0
        self._spans: list[tuple[int, int]] | None = None
        self._next_index = 0
        self._pushed = 0  # 끝까지 받은 문장 수 (final)
        self._pushed_s = 0.0  # 받은 오디오 길이(원본 시간)
        self._pts = 0
        self._started = False
        self._user_paused = False
        self._rebuffering = False
        self._low_since: float | None = None
        self._starving_since: float | None = None
        self._t0 = 0.0
        self.stats: dict[str, float] = {}

        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)

    # ---- worker 수명 -----------------------------------------------------------

    def warmup(self, engine: Engine) -> None:
        """엔진 선택 시 모델을 미리 로드해 ▶ 반응을 빠르게 한다(설치돼 있을 때만)."""
        if engine.stream_cmd and command_available(engine.stream_cmd):
            self._ensure_worker(engine)

    def shutdown(self) -> None:
        """재생을 멈추고 worker를 내려 메모리(모델)를 반납한다."""
        self.stop()
        self._kill_worker()

    def _ensure_worker(self, engine: Engine) -> None:
        cmd = engine.stream_cmd
        if cmd is None:
            return
        running = self._proc is not None and self._proc.state() != QProcess.ProcessState.NotRunning
        if running and cmd == self._proc_cmd:
            return
        self._kill_worker()

        proc = QProcess(self)
        env = QProcessEnvironment()
        for key, value in self._child_env().items():
            env.insert(key, value)
        proc.setProcessEnvironment(env)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        proc.readyReadStandardOutput.connect(self._on_stdout)
        proc.readyReadStandardError.connect(self._on_stderr)
        proc.finished.connect(self._on_worker_exit)
        self._proc, self._proc_cmd = proc, cmd
        self._ready = False
        self._reader = FrameReader()
        self._queue.clear()
        self._awaiting = None
        self._stderr_tail.clear()
        proc.start(cmd[0], list(cmd[1:]))
        self.statusChanged.emit(f"{engine.display_name} — 모델 불러오는 중…")

    def _kill_worker(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._quitting = True
        if proc.state() != QProcess.ProcessState.NotRunning:
            proc.write(b'{"cmd": "quit"}\n')
            proc.closeWriteChannel()
            if not proc.waitForFinished(1500):
                proc.kill()
                proc.waitForFinished(1000)
        proc.deleteLater()
        self._proc = None
        self._proc_cmd = None
        self._ready = False
        self._awaiting = None
        self._queue.clear()
        self._quitting = False

    def _on_worker_exit(self, *_args) -> None:
        if self._quitting:
            return
        self._proc = None
        self._proc_cmd = None
        self._ready = False
        self._awaiting = None
        detail = self._stderr_tail[-1] if self._stderr_tail else "원인 불명"
        message = f"엔진 worker가 종료됐습니다: {detail}"
        if self._active:
            self._fail(message)
        else:
            self.statusChanged.emit(message)

    def _on_stderr(self) -> None:
        if self._proc is None:
            return
        text = bytes(self._proc.readAllStandardError()).decode("utf-8", "replace")
        for line in text.splitlines():
            if line.strip():
                self._stderr_tail.append(line.strip())
                print(f"[engine worker] {line}", file=sys.stderr)

    # ---- 요청 큐 (한 번에 하나) --------------------------------------------------

    def _enqueue(self, request: dict) -> None:
        self._queue.append(request)
        self._send_next()

    def _send_next(self) -> None:
        if self._proc is None or not self._ready or self._awaiting is not None or not self._queue:
            return
        request = self._queue.popleft()
        self._proc.write((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
        self._awaiting = request
        self._sent_at = time.perf_counter()

    def _on_stdout(self) -> None:
        if self._proc is None:
            return
        for header, payload in self._reader.feed(bytes(self._proc.readAllStandardOutput())):
            self._handle(header, payload)

    def _handle(self, header: dict, payload: bytes) -> None:
        event = header.get("event")
        if event == "ready":
            self._ready = True
            self._sample_rate = int(header.get("sample_rate", self._sample_rate))
            if not self._active:
                self.statusChanged.emit("준비")
            self._send_next()
            return
        if "job" not in header:  # 프로토콜 잡음(FrameReader가 만든 error) — 기록만
            self._stderr_tail.append(str(header.get("message", header)))
            return

        current = self._active and header.get("job") == self._job
        if event == "audio" and not header.get("final", True):
            # 문장 생성 중 조각 — 요청은 아직 진행 중(awaiting 유지)
            if current:
                self._push(payload)
                self._maybe_start()
            return

        self._awaiting = None  # 요청 완료 (plan / 문장 끝 / error)
        if current:
            if event == "error":
                self._fail(f"음성 생성 실패: {header.get('message')}")
                return
            if event == "plan":
                self._on_plan(header)
            elif event == "audio":
                self._on_sentence_end(payload)
        self._send_next()
        self._schedule()

    # ---- 재생 인터페이스 ------------------------------------------------------------

    def is_active(self) -> bool:
        return self._active

    def preflight(self) -> str | None:
        """▶ 가능 여부는 MainWindow가 engines.playback_ready로 이미 걸렀다."""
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
        """text_path의 읽기 문자열을 엔진 worker로 합성하며 재생.

        rate는 엔진 값(템포 배율), pitch는 음높이 배율, volume은 0~1.
        """
        self.stop()
        text = Path(text_path).read_text(encoding="utf-8")
        if not self._build_pipeline(rate, pitch, volume):
            return
        self._job += 1
        self._active = True
        self._t0 = time.perf_counter()
        self.stats = {"first_audio_s": -1.0, "starve_count": 0, "starve_s": 0.0}
        self._ensure_worker(engine)
        self._enqueue({"cmd": "plan", "job": self._job, "text": text, "voice": voice})
        self._timer.start()
        waiting = "모델 불러오는 중…" if not self._ready else "첫 문장 생성 중…"
        # MainWindow가 "재생 중…"을 쓴 뒤에 덮어쓰도록 다음 이벤트 루프에서
        QTimer.singleShot(0, lambda: self.statusChanged.emit(f"{engine.display_name} — {waiting}"))

    def pause(self) -> None:
        self._user_paused = True
        if self._pipeline is not None:
            self._pipeline.set_state(self._gst.State.PAUSED)

    def resume(self) -> None:
        self._user_paused = False
        if self._pipeline is not None and self._started and not self._rebuffering:
            self._pipeline.set_state(self._gst.State.PLAYING)

    def stop(self) -> None:
        """재생 정리. worker(모델)는 유지.

        생성 중인 문장이 있으면 worker에 취소를 보내 다음 프레임에서 멈추게 한다
        (다음 ▶가 그 문장이 끝날 때까지 기다리지 않도록). 그 응답은 도착하면 무시된다.
        """
        self._timer.stop()
        if self._active and self._awaiting is not None and self._proc is not None:
            cancel = {"cmd": "cancel", "job": self._awaiting.get("job")}
            self._proc.write((json.dumps(cancel) + "\n").encode("utf-8"))
        self._active = False
        self._queue.clear()
        if self._pipeline is not None:
            self._pipeline.set_state(self._gst.State.NULL)
        self._pipeline = None
        self._src = None
        self._spans = None
        self._started = False
        self._user_paused = False
        self._rebuffering = False
        self._starving_since = None

    # ---- 내부: 파이프라인·스케줄링 ----------------------------------------------------

    def _build_pipeline(self, rate: float, pitch: float, volume: float) -> bool:
        Gst = self._gst
        pipeline = Gst.Pipeline.new("annoyspeaker-pcm")
        names = (
            "appsrc",
            "audioconvert",
            "pitch",
            "audioconvert",
            "audioresample",
            "volume",
            "osxaudiosink",
        )
        elements = [Gst.ElementFactory.make(name, None) for name in names]
        if pipeline is None or any(el is None for el in elements):
            missing = [n for n, el in zip(names, elements, strict=True) if el is None]
            self.failed.emit(f"GStreamer 요소 생성 실패: {', '.join(missing)}")
            return False
        src, _conv1, fx, _conv2, _res, vol, sink = elements
        caps = f"audio/x-raw,format=S16LE,channels=1,rate={self._sample_rate},layout=interleaved"
        src.set_property("caps", Gst.Caps.from_string(caps))
        src.set_property("format", Gst.Format.TIME)
        src.set_property("is-live", False)
        src.set_property("max-bytes", 0)  # 문장 단위로 통째로 넣는다 — 큐 제한 없음
        fx.set_property("tempo", float(rate))
        fx.set_property("pitch", float(pitch))
        vol.set_property("volume", float(volume))
        sink.set_property("sync", False)  # 생성이 늦어도 늦은 버퍼를 버리지 않음
        for el in elements:
            pipeline.add(el)
        for a, b in zip(elements, elements[1:], strict=False):
            if not a.link(b):
                self.failed.emit("GStreamer 파이프라인 연결 실패")
                return False
        self._pipeline, self._src = pipeline, src
        self._tempo = max(0.1, float(rate))
        self._next_index = 0
        self._pushed = 0
        self._pushed_s = 0.0
        self._pts = 0
        self._started = False
        self._user_paused = False
        self._rebuffering = False
        self._starving_since = None
        pipeline.set_state(Gst.State.PAUSED)  # 시작 버퍼가 모이면 PLAYING
        return True

    def _level_s(self) -> float:
        """appsrc에 쌓여 아직 재생되지 않은 오디오(원본 시간, 초)."""
        if self._src is None:
            return 0.0
        return self._src.get_property("current-level-time") / 1e9

    def _schedule(self) -> None:
        """백프레셔: 재생 대기량이 목표보다 적고 요청 중인 생성이 없으면 다음 문장 요청."""
        if not self._active or self._spans is None or self._next_index >= len(self._spans):
            return
        if self._awaiting is not None or any(q.get("cmd") == "gen" for q in self._queue):
            return
        if self._level_s() < self.TARGET_AHEAD_S:
            self._enqueue({"cmd": "gen", "job": self._job, "index": self._next_index})
            self._next_index += 1

    def _on_plan(self, header: dict) -> None:
        self._spans = [(int(s), int(e)) for s, e in header.get("spans", [])]
        if header.get("warning"):
            self.statusChanged.emit(f"경고: {header['warning']}")
        if not self._spans:  # 읽을 문장이 없음
            self._src.emit("end-of-stream")
            self._start()

    def _push(self, pcm: bytes) -> None:
        """PCM 조각을 appsrc에 넣는다(타임스탬프 연속)."""
        if not pcm:
            return
        Gst = self._gst
        seconds = len(pcm) / 2 / self._sample_rate
        buf = Gst.Buffer.new_wrapped(pcm)
        duration = int(seconds * Gst.SECOND)
        buf.pts = self._pts
        buf.duration = duration
        self._pts += duration
        self._src.emit("push-buffer", buf)
        self._pushed_s += seconds
        self._maybe_end_rebuffer()

    def _maybe_end_rebuffer(self, force: bool = False) -> None:
        """버퍼링 중 REBUFFER_S만큼 다시 모였으면(또는 다 받았으면) 이어 재생."""
        if not self._rebuffering:
            return
        target = self.REBUFFER_FAST_S if self._tempo > 1.2 else self.REBUFFER_S
        if not force and self._level_s() / self._tempo < target:
            return
        self._rebuffering = False
        if self._starving_since is not None:
            self.stats["starve_s"] += time.perf_counter() - self._starving_since
            self._starving_since = None
        if not self._user_paused and self._pipeline is not None:
            self._pipeline.set_state(self._gst.State.PLAYING)
            self.statusChanged.emit("재생 중…")

    def _on_sentence_end(self, tail: bytes) -> None:
        """문장 하나 끝(final) — 문장 사이 무음을 넣고, 마지막이면 스트림을 닫는다."""
        self._push(tail)
        self._pushed += 1
        if self._pushed >= len(self._spans):
            self._src.emit("end-of-stream")
            self._maybe_end_rebuffer(force=True)
        self._maybe_start()

    def _maybe_start(self) -> None:
        """시작 버퍼(START_BUFFER_S, 실제 들리는 시간)가 모이거나 다 받으면 PLAYING."""
        if self._started or not self._active or self._spans is None:
            return
        all_done = self._pushed >= len(self._spans)
        if all_done or self._pushed_s / self._tempo >= self.START_BUFFER_S:
            self._start()

    def _start(self) -> None:
        self._started = True
        self.stats["first_audio_s"] = time.perf_counter() - self._t0
        if not self._user_paused and self._pipeline is not None:
            self._pipeline.set_state(self._gst.State.PLAYING)
            self.statusChanged.emit("재생 중…")

    def _tick(self) -> None:
        if self._pipeline is None:
            return
        Gst = self._gst
        bus = self._pipeline.get_bus()
        while True:
            msg = bus.timed_pop_filtered(0, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is None:
                break
            if msg.type == Gst.MessageType.EOS:
                self.stop()
                self.finished.emit()
                return
            err, _dbg = msg.parse_error()
            self._fail(str(err))
            return
        self._schedule()
        # 바닥(starve) 감지: 재생 중인데 대기열이 STARVE_GRACE_S 넘게 비었고 남은
        # 문장이 있음 → 버퍼링
        pending = self._spans is not None and self._pushed < len(self._spans)
        playing = self._started and not self._user_paused and not self._rebuffering
        low = playing and pending and self._level_s() < self.STARVE_LEVEL_S
        now = time.perf_counter()
        if not low:
            self._low_since = None
        elif self._low_since is None:
            self._low_since = now
        elif now - self._low_since >= self.STARVE_GRACE_S:
            self._low_since = None
            self._rebuffering = True
            self._starving_since = now
            self.stats["starve_count"] += 1
            self._pipeline.set_state(Gst.State.PAUSED)
            self.statusChanged.emit("음성 생성 대기 중(버퍼링)…")

    def _fail(self, message: str) -> None:
        self.stop()
        self.failed.emit(message)
