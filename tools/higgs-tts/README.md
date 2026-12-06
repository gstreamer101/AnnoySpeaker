# Higgs TTS 3 엔진 (선택 설치)

Boson AI의 오픈 웨이트 신경망 TTS **Higgs TTS 3 (4B)** 를 AnnoySpeaker의 두 번째 엔진으로 씁니다. Apple Silicon에서 [MLX](https://github.com/ml-explore/mlx)(`mlx-audio`)로 **로컬 실행**합니다. 인터넷은 설치할 때만 필요합니다.

> **라이선스:** 가중치는 *Boson Higgs TTS 3 Research and Non-Commercial License*를 따릅니다. 연구·개인(취미) 등 **비상업 용도만** 허용되며, 동의 없는 목소리 복제·사칭은 금지됩니다. 가중치는 이 저장소와 `.app`에 들어 있지 않고, 설치 스크립트가 동의를 받은 뒤 Hugging Face에서 직접 받습니다. 전문: <https://huggingface.co/bosonai/higgs-tts-3-4b/blob/main/LICENSE>
>
> Built with Higgs TTS 3 licensed from Boson AI USA, Inc.

## 요구 사항

- Apple Silicon Mac (M1 이상), macOS
- 메모리 16GB 이상 권장 (6비트 모델 기준 상시 ~4GB, 피크 ~7GB)
- 디스크 약 15GB (원본 다운로드 9.3GB는 Hugging Face 캐시 `~/.cache/huggingface`, 변환 모델 3.8GB, venv 0.6GB)
- Python 3.11 이상 (`brew install python@3.12`)

## 설치

저장소 루트에서:

```bash
tools/higgs-tts/setup.sh            # 라이선스 동의를 물어봄
```

하는 일:

1. 전용 venv 생성 + `mlx-audio` 고정 버전 설치 (GUI의 venv/`.app`과 분리)
2. 모델 받기 → **6비트 양자화** → 코덱 부착 (PyTorch 불필요)
3. 기본 목소리 3개 생성 (모델이 만든 목소리 — 실존 인물 아님)

설치 위치: `~/Library/Application Support/AnnoySpeaker/higgs/` (`--home DIR` 또는 환경변수 `ANNOYSPEAKER_HIGGS_HOME`으로 변경 가능 — GUI도 같은 환경변수를 읽습니다).

옵션: `--accept-license`(비대화형), `--bits N`(기본 6), `--force`(모델·기본 목소리 다시 만들기).

> **왜 6비트인가:** M5/16GB 실측에서 bf16 원본은 실시간보다 느리고(RTF 1.6~1.9) 스왑이 생겼고, 4비트는 한국어 문장을 지어냈습니다. 6비트는 실시간보다 빠르면서(RTF 0.7~0.9) 한국어 정확도가 원본과 같았습니다.

## 사용

AnnoySpeaker를 다시 열고 **엔진: Higgs TTS 3** 를 고르면 모델을 미리 불러오고(2~3초), 음성 목록에 목소리가 나타나며 **▶ 재생**과 **내보내기(m4a)** 가 활성화됩니다.

- **▶ 재생**: 문장을 만들면서 ~1초씩 바로 흘려보내 첫 소리까지 약 2초. 일시정지·정지·속도·음높이·볼륨 동작. 단어 하이라이트는 아직 없음(#70 4단계).
- 엔진을 Higgs로 골라 둔 동안 모델이 메모리에 상주합니다(약 4GB). 다른 엔진으로 바꾸거나, 내보내기를 하거나(별도 프로세스가 모델을 따로 띄움), 앱을 닫으면 내려갑니다.
- 속도·음높이 슬라이더는 GStreamer `pitch`(soundtouch)로 적용됩니다 (속도 0.5~2.0배). 이 맥(M5) 기준 생성 속도가 실시간의 약 1.3배라, **1.3배속을 넘기면 가끔 "버퍼링"으로 잠깐 멈춥니다**.
- 내보내기는 실시간의 0.7~0.9배 시간이 걸립니다 (1시간 분량 ≈ 45~50분). 같은 텍스트·목소리면 재생과 내보내기 소리가 같습니다.

## 목소리 추가하기

Higgs는 프리셋 목소리가 없고, **참조 클립의 목소리를 따라** 읽습니다(참조가 없으면 문장마다 목소리가 바뀝니다). 목소리 하나 = 폴더 하나:

```
~/Library/Application Support/AnnoySpeaker/higgs/voices/<id>/
  ref.wav     5~15초 녹음 (잡음 적게)
  ref.txt     그 녹음의 정확한 대본 — 틀리면 따라 읽기 품질이 떨어짐
  meta.json   (선택) {"name": "드롭다운에 보일 이름", "lang": "ko-KR"}
```

본인 목소리처럼 **권리와 동의가 있는 목소리만** 쓰세요.

> **목소리가 바뀌는 것 같다면:** worker는 문장마다 따로, 매번 참조 목소리를 붙여 생성합니다. Higgs는 대화형 TTS라 여러 문장을 한 번에 넣으면 대화 상대의 대사를 다른 목소리로 연기하기 때문입니다. 참조 목소리의 **언어**도 영향을 줍니다 — 기본 목소리는 한국어로 만든 것이라 영어 문장은 억양이 조금 달라질 수 있으니, 영어를 주로 읽는다면 영어로 말한 참조 클립을 추가하세요.

모델이 새 목소리를 만들게 하려면 (seed마다 다른 목소리):

```bash
H=~/Library/Application\ Support/AnnoySpeaker/higgs
"$H/venv/bin/python" tools/higgs-tts/higgs_tts.py make-voice \
  --model "$H/models/higgs-tts-3-4b" --voices-dir "$H/voices" \
  --id voice-4 --name "목소리 4" --seed 44 \
  --text "안녕하세요. 오늘은 조용한 오후에 좋아하는 책을 소리 내어 천천히 읽어 보려고 합니다."
```

## worker CLI (`higgs_tts.py`)

GUI는 `gui/engines.py`의 **내보내기 CLI 계약**대로 이 스크립트를 부릅니다(kb-tts-export와 같은 인자·진행률 줄).

```bash
echo "안녕하세요." | "$H/venv/bin/python" tools/higgs-tts/higgs_tts.py export \
  --model "$H/models/higgs-tts-3-4b" --voices-dir "$H/voices" \
  --out hello.m4a [--rate 1.2] [--pitch 1.0] [--volume 1.0] [--voice voice-1]

"$H/venv/bin/python" tools/higgs-tts/higgs_tts.py voices --voices-dir "$H/voices" --list-voices
```

## 제거

```bash
rm -rf ~/Library/Application\ Support/AnnoySpeaker/higgs
# 원본 다운로드 캐시까지 지우려면:
rm -rf ~/.cache/huggingface/hub/models--bosonai--higgs-tts-3-4b
```
