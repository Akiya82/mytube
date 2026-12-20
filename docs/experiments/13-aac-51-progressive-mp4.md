# AAC 5.1 in progressive MP4 and stereo downmix

Date: 2026-12-19. Phase 7 plan 07-01. The local and container probes establish the sample properties. The owner reported successful playback with intelligible speech. Seeking and repeat playback passed for both controls on the owner's machine.

## Fixtures

All three 30-second samples use the same video stream, copied from 0:00–0:30 of the existing synthetic `ingest/control.mp4`. Its video is H.264 High 4.1 and YUV420P. The new audio is synthetic. Its source is 48 kHz FL, FR, FC, LFE, BL, BR. The speech is generated with the macOS Milena voice and placed in FC.

| Time | Signal |
|---|---|
| 1.00–10.25 s | Six distinct tones in order FL, FR, FC, LFE, BL, BR. |
| 11.5–26 s | Speech in the center channel over a quiet front and rear bed. |
| 27–29 s | A correlated 110 Hz stress signal across all six channels. |

The initial samples were encoded with `ffmpeg n8.1.2-50-g1a748fe2cd-20260831` inside `ghcr.io/akiya82/mytube:v2026.10.26` in the `mytube` namespace. The mux maps audio from input 1 stream 0 before video from input 0 stream 0, drops chapters and applies `+faststart`. The shipped ffprobe measured the AAC fields. Locally, `check_faststart.py` confirmed `moov` before `mdat` for all three and the decoded channel-isolation fixture showed that each of the six tones dominated its expected channel.

| Sample | AAC profile, rate and layout | Decoded peak (dBFS, float samples) |
|---|---|---:|
| AAC 5.1 | LC, 48 kHz, six channels, `5.1` | −0.45 |
| A · `-ac 2` | LC, 48 kHz, two channels, stereo | +7.97 |
| B · normalized `pan` | LC, 48 kHz, two channels, stereo | −2.03 |

Variant A exceeds full scale on the stress signal and fails the peak criterion. Variant B is the stereo playback control and the candidate for the listening check. Confirm that speech in B remains intelligible before choosing a downmix for the feature.

## Reproduction

The following commands show the exact source preparation and filter settings. The generator and encoder used for the run are included below. Run from the sample directory and set `source_video` to the path to `ingest/control.mp4`.

```sh
say -v Milena -r 153 -o dialogue.aiff 'Проверка дорожки. Сейчас звучит речь из центрального канала. Сравните, насколько разборчивы слова на фоне остальных звуков. Последняя фраза поможет проверить громкий участок.'
ffmpeg -v error -i dialogue.aiff -ar 48000 -ac 1 -c:a pcm_s16le dialogue.wav
python3 make-audio.py
ffmpeg -v error -channel_layout 5.1 -i source.wav -c:a flac source-51.flac
ffmpeg -v error -i "$source_video" -t 30 -map 0:v:0 -map_chapters -1 -c:v copy -movflags +faststart video-control.mp4
```

Copy `video-control.mp4`, `source-51.flac` and `encode-controls.sh` into one scratch directory on an API container with the pinned image and run `sh encode-controls.sh` there. The three FFmpeg invocations implement:

| Sample | Filter and audio options in addition to `-c:a aac -profile:a aac_low -ar 48000` |
|---|---|
| AAC 5.1 | `-af aformat=channel_layouts=5.1 -b:a 576k` |
| A | `-af anull -ac 2 -b:a 192k` |
| B | `-af 'pan=stereo\|FL<FL+0.9*FC+0.5*BL\|FR<FR+0.9*FC+0.5*BR,volume=-1.5dB' -b:a 192k` |

```sh
ffprobe -v error -select_streams a:0 -show_entries stream=codec_name,profile,sample_rate,channels,channel_layout -of csv=p=0 aac-51.mp4
ffmpeg -hide_banner -nostats -i stereo-b.mp4 -map 0:a:0 -af 'aformat=sample_fmts=dbl,astats' -f null -
```

### `make-audio.py`

```python
"""Generate a 30-second 5.1 PCM test fixture in FL, FR, FC, LFE, BL, BR order."""
from array import array
from math import pi, sin
from pathlib import Path
import wave

base = Path(__file__).parent
rate = 48_000
frames = 30 * rate
with wave.open(str(base / "dialogue.wav"), "rb") as voice:
    assert voice.getframerate() == rate and voice.getnchannels() == 1
    dialogue = array("h", voice.readframes(voice.getnframes()))
assert len(dialogue) >= 3 * rate
peak = max(abs(value) for value in dialogue)
output = array("h")
frequencies = (330, 440, 550, 70, 660, 770)
for frame in range(frames):
    t = frame / rate
    audio = [0.0] * 6
    for channel, frequency in enumerate(frequencies):
        u = t - (1.0 + channel * 1.65)
        if 0 < u < 1:
            edge = min(1.0, u * 30, (1 - u) * 30)
            audio[channel] = 0.32 * edge * sin(2 * pi * frequency * u)
    if 11.5 <= t < 26:
        u = t - 11.5
        voice_index = frame - int(11.5 * rate)
        fade = min(1.0, u * 5, (26 - t) * 5)
        for channel, frequency in ((0, 164), (1, 196), (4, 246), (5, 293)):
            audio[channel] = fade * 0.075 * sin(2 * pi * frequency * u)
        if voice_index < len(dialogue):
            audio[2] = fade * 0.63 * dialogue[voice_index] / peak
    if 27 < t < 29:
        u = t - 27
        fade = min(1.0, u * 25, (2 - u) * 25)
        audio = [fade * 0.94 * sin(2 * pi * 110 * u)] * 6
    output.extend(round(value * 32767) for value in audio)
with wave.open(str(base / "source.wav"), "wb") as target:
    target.setparams((6, 2, rate, frames, "NONE", "not compressed"))
    target.writeframes(output.tobytes())
```

### `encode-controls.sh`

```sh
#!/bin/sh
set -eu

encode_mp4() {
  filter=$1
  bitrate=$2
  output=$3
  shift 3
  ffmpeg -hide_banner -loglevel error -nostdin -y -i video-control.mp4 -i source-51.flac \
    -map 1:a:0 -map 0:v:0 -map_chapters -1 -c:v copy -c:a aac -profile:a aac_low \
    -ar 48000 -b:a "$bitrate" -af "$filter" "$@" -t 30 -movflags +faststart "$output"
}

encode_mp4 'aformat=channel_layouts=5.1' 576k aac-51.mp4
encode_mp4 anull 192k stereo-a.mp4 -ac 2
encode_mp4 'pan=stereo|FL<FL+0.9*FC+0.5*BL|FR<FR+0.9*FC+0.5*BR,volume=-1.5dB' 192k stereo-b.mp4
```

## Published samples

The existing MyTube CLI registered three separate test titles from the prepared files. Every public URL returned `206`, `video/mp4` and 4,096 matching bytes for `Range: bytes=0-4095`. Each full response matched its source SHA-256. Only public title URLs are recorded.

| Sample | Public URL | SHA-256 |
|---|---|---|
| AAC 5.1 | [AAC 5.1 control](https://mytube.spaceyard.ru/v/phase7-audio-20261219-aac51) | `04acb056deb90716e947690532bfbc5d86f4b6239027d64c27f36286bb9e3b61` |
| Stereo A | [Stereo A](https://mytube.spaceyard.ru/v/phase7-audio-20261219-stereo-a) | `1d194eacb545c16ceb4277d0e98cca3b18f57f40c266974ea91cea1ad7b1346e` |
| Stereo B | [Stereo B and playback control](https://mytube.spaceyard.ru/v/phase7-audio-20261219-stereo-b) | `dcf06dca6cdb794abe25ea5637cd1efb2d1e1ef24873db77d9c01de2c0212720` |

## Owner observations

- VRChat: `S:Release_1936 V:2026.4.2p3 U:6000.0.67f1-DWR W:2022.3.22f1`
- World: KamikCinema
- Player: PROTV 3.0.0-beta.24.1
- The owner heard all three clips and reported no difference in perceived loudness or speech intelligibility.

| Case | Playback and speech | Seek and repeat |
|---|---|---|
| AAC 5.1 | Audio heard, speech as intelligible as both stereo variants | Passed at 12 seconds and on restart |
| Stereo B | Audio heard, speech as intelligible as the other clips | Passed at 12 seconds and on restart |
| Stereo A/B listening | Equal perceived loudness and speech intelligibility | Applies to the playback controls above |

The test machine has an AC-3 decoder. The owner accepted this configuration for the AAC experiment because each tested MP4 carries only an AAC-LC track.

`multichannel_default`: `aac`. Both controls passed playback, seeking to 12 seconds and repeat playback in the recorded environment.

## Downmix decision

`stereo_filter`: variant B. The listening comparison found no difference in speech intelligibility or volume, and B kept the decoded stress signal below full scale.

For named layouts, use normalized FFmpeg `pan` followed by `volume=-1.5dB`. Each output uses its own front channel at weight 1, the center at 0.9 and each available same-side back or side surround at 0.5. Omit LFE. FFmpeg's `<` operator normalizes each output independently. The 5.1 rear-layout command is recorded in the reproduction section. For `5.1(side)` substitute SL and SR for BL and BR. For `7.1` include both the back and side surround terms. Keep stereo channel assignment and duplicate mono into both channels, applying the same headroom. Resolve layout labels from actual decoder data. When the input layout remains unknown, refuse the downmix using the existing processing-error path.

An additional local FFmpeg 9.0.1 test encoded isolated-channel tones and a correlated 0.94 FS signal through AAC for each of the three named layouts. Each side and rear tone reached its corresponding stereo channel, center reached both, and LFE was absent. Decoded maximum magnitudes were 0.7913 FS (rear 5.1), 0.7913 FS (side 5.1) and 0.7919 FS (7.1). The pinned image acceptance of these layout variants remains in the implementation tests.
