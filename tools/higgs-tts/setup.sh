#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dlgus8648
#
# Higgs TTS 3 (4B) 엔진 설치 — AnnoySpeaker의 두 번째 엔진 (이슈 #70, #73).
#
# 하는 일:
#   1. 라이선스 동의 확인 (Boson Higgs TTS 3 Research and Non-Commercial License)
#   2. 전용 venv 생성 + mlx-audio 고정 버전 설치 (GUI의 venv/.app과 분리)
#   3. 모델 받기 → N비트 양자화 → 코덱 부착 (PyTorch 불필요)
#   4. 기본 목소리(모델이 만든 음성) 생성 — 참조 음성 없으면 문장마다 목소리가 바뀜
#
# 사용법:
#   tools/higgs-tts/setup.sh                    # 대화형 (라이선스 동의 질문)
#   tools/higgs-tts/setup.sh --accept-license   # 비대화형
#   옵션: --home DIR (기본: ~/Library/Application Support/AnnoySpeaker/higgs)
#         --bits N   (기본 6 — M5/16GB 실측 권장값. 4는 한국어가 무너짐, dev-log 20)
#         --force    (모델·기본 목소리를 다시 만듦)
#
# 결과 구조 (gui/engines.py의 HiggsInstall과 같아야 함):
#   <home>/venv/                     mlx-audio 실행 환경
#   <home>/models/higgs-tts-3-4b/    양자화 모델 + codec.safetensors
#   <home>/voices/<id>/              ref.wav + ref.txt + meta.json

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKER="$SCRIPT_DIR/higgs_tts.py"

HIGGS_HOME="${ANNOYSPEAKER_HIGGS_HOME:-$HOME/Library/Application Support/AnnoySpeaker/higgs}"
BITS=6
ACCEPT=0
FORCE=0
MLX_AUDIO_VERSION="0.6.9"   # 실측(dev-log 20)한 버전으로 고정
REPO="bosonai/higgs-tts-3-4b"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --accept-license) ACCEPT=1 ;;
    --home) HIGGS_HOME="$2"; shift ;;
    --bits) BITS="$2"; shift ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
    *) echo "알 수 없는 옵션: $1" >&2; exit 1 ;;
  esac
  shift
done

VENV="$HIGGS_HOME/venv"
PY="$VENV/bin/python"
MODEL_DIR="$HIGGS_HOME/models/higgs-tts-3-4b"
VOICES_DIR="$HIGGS_HOME/voices"

step() { printf '\n==> %s\n' "$*"; }

# ---- 0. 플랫폼 ----------------------------------------------------------------
if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
  echo "Higgs 엔진은 Apple Silicon macOS(MLX)에서만 동작합니다." >&2
  exit 1
fi

# ---- 1. 라이선스 ----------------------------------------------------------------
step "1/4 라이선스 확인"
cat <<'EOF'
Higgs TTS 3 가중치는 Boson AI의 "Boson Higgs TTS 3 Research and Non-Commercial
License"를 따릅니다. 이 스크립트는 가중치를 Hugging Face에서 직접 받아 이
컴퓨터에만 둡니다(AnnoySpeaker 저장소·.app에는 들어 있지 않음).

  - 연구·개인(취미) 등 비상업 용도만 허용됩니다.
  - 동의 없는 목소리 복제·사칭은 금지됩니다.
  - 수익 콘텐츠에 쓰려면 Creator Use Grant 조건(출처 표기)을 따라야 합니다.
  전문: https://huggingface.co/bosonai/higgs-tts-3-4b/blob/main/LICENSE
EOF
if [[ $ACCEPT -ne 1 ]]; then
  read -r -p "라이선스에 동의하고 계속하시겠습니까? [y/N] " answer
  [[ "$answer" == "y" || "$answer" == "Y" ]] || { echo "취소했습니다."; exit 1; }
fi

# ---- 2. venv + mlx-audio --------------------------------------------------------
step "2/4 실행 환경: $VENV"
if [[ ! -x "$PY" ]]; then
  PYTHON=""
  for cand in python3.12 python3.13 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1 &&
       "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
      PYTHON="$(command -v "$cand")"
      break
    fi
  done
  [[ -n "$PYTHON" ]] || { echo "Python 3.11 이상이 필요합니다 (brew install python@3.12)." >&2; exit 1; }
  echo "Python: $PYTHON"
  mkdir -p "$HIGGS_HOME"
  "$PYTHON" -m venv "$VENV"
fi
"$PY" -m pip install -q --upgrade pip
"$PY" -m pip install -q "mlx-audio==$MLX_AUDIO_VERSION"
"$PY" -c 'import mlx_audio, mlx.core as mx; print("mlx-audio", mlx_audio.__version__ if hasattr(mlx_audio, "__version__") else "?", "/", mx.device_info()["device_name"])'

# ---- 3. 모델 ----------------------------------------------------------------------
step "3/4 모델: $REPO → ${BITS}비트 → $MODEL_DIR"
if [[ -f "$MODEL_DIR/codec.safetensors" && $FORCE -ne 1 ]]; then
  echo "이미 있습니다 (다시 만들려면 --force)."
else
  echo "처음이면 약 9.3GB를 내려받습니다."
  "$PY" "$WORKER" convert --repo "$REPO" --out "$MODEL_DIR" --bits "$BITS"
fi

# ---- 4. 기본 목소리 ----------------------------------------------------------------
step "4/4 기본 목소리: $VOICES_DIR"
# 모델이 참조 없이 만든 목소리(실존 인물 아님)를 seed로 고정해 참조 음성으로 쓴다.
VOICE_TEXT="안녕하세요. 오늘은 조용한 오후에 좋아하는 책을 소리 내어 천천히 읽어 보려고 합니다."
make_voice() {  # id name seed
  if [[ -f "$VOICES_DIR/$1/ref.wav" && $FORCE -ne 1 ]]; then
    echo "  $1: 이미 있음"
  else
    "$PY" "$WORKER" make-voice --model "$MODEL_DIR" --voices-dir "$VOICES_DIR" \
      --id "$1" --name "$2" --lang ko-KR --text "$VOICE_TEXT" --seed "$3"
  fi
}
mkdir -p "$VOICES_DIR"
make_voice voice-1 "목소리 1 (Higgs 생성)" 11
make_voice voice-2 "목소리 2 (Higgs 생성)" 22
make_voice voice-3 "목소리 3 (Higgs 생성)" 33

step "완료"
du -sh "$VENV" "$MODEL_DIR" 2>/dev/null || true
cat <<EOF

AnnoySpeaker를 다시 열고 엔진에서 "Higgs TTS 3"를 고르세요.
  - 지금은 m4a 내보내기만 됩니다 (▶ 재생은 다음 단계).
  - 내 목소리를 쓰려면 $VOICES_DIR/<id>/ 에 ref.wav(5~15초) + ref.txt(그 대본)를 넣으세요.
  - 공개 앱·콘텐츠에는 "Built with Higgs TTS 3 licensed from Boson AI USA, Inc." 표기가 필요합니다.
EOF
