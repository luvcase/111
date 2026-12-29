"""Capture one utterance from a Windows microphone or WASAPI loopback."""

import asyncio
import io
import time
import wave
from array import array
from collections import deque
from queue import Empty, Full, Queue

from .provider import ProviderError

BLOCKS_PER_SECOND = 20
WAIT_SECONDS = 15
MAX_SECONDS = 45
SILENCE_SECONDS = 1.2


class Utterance:
    """Keep 300 ms of pre-roll and finish after a sustained pause."""

    def __init__(self, rate, channels):
        self.rate = rate
        self.channels = channels
        self.pre_roll = deque(maxlen=6)
        self.frames = bytearray()
        self.voiced = 0
        self.quiet = 0

    def add(self, data):
        samples = memoryview(data).cast("h")
        if self.channels > 1:
            samples = array(
                "h",
                (
                    sum(frame) // self.channels
                    for frame in zip(*(iter(samples),) * self.channels, strict=True)
                ),
            )
        pcm = samples.tobytes()
        loud = sum(s * s for s in samples) > 220**2 * len(samples)
        if loud:
            self.voiced += 1
            self.quiet = 0
        elif not self.voiced:
            self.pre_roll.append(pcm)
            return
        else:
            self.quiet += 1
        if not self.frames:
            self.frames.extend(b"".join(self.pre_roll))
        self.frames.extend(pcm)
        if self.quiet >= SILENCE_SECONDS * BLOCKS_PER_SECOND and self.voiced < 4:
            # Discard short clicks instead of sending them for transcription.
            self.frames.clear()
            self.pre_roll.clear()
            self.voiced = self.quiet = 0

    @property
    def done(self):
        return (
            self.quiet >= SILENCE_SECONDS * BLOCKS_PER_SECOND
            or len(self.frames) >= MAX_SECONDS * self.rate * 2
        )

    def wav(self):
        if self.voiced < 4:
            raise ProviderError("没有检测到清晰语音，请检查音源、音量或麦克风权限。")
        output = io.BytesIO()
        with wave.open(output, "wb") as file:
            file.setparams((1, 2, self.rate, 0, "NONE", "not compressed"))
            file.writeframes(self.frames)
        return output.getvalue()


async def record_question(loopback, finish, emit):
    # A callback avoids a blocking read when the default output is completely idle.
    chunks = Queue(maxsize=2 * BLOCKS_PER_SECOND)

    def callback(data, count, timing, flags):
        try:
            chunks.put_nowait(data)
        except Full:
            return None, pa.paAbort
        return None, pa.paContinue

    try:
        import pyaudiowpatch as pa

        with pa.PyAudio() as device:
            info = (
                device.get_default_wasapi_loopback()
                if loopback
                else device.get_default_input_device_info()
            )
            rate = int(info["defaultSampleRate"]) if loopback else 16000
            channels = int(info["maxInputChannels"]) if loopback else 1
            if not 8000 <= rate <= 96000 or not 1 <= channels <= 16:
                raise ProviderError("请在 Windows 声音设置中选择 44.1 或 48 kHz 的播放设备。")
            utterance = Utterance(rate, channels)
            with device.open(
                format=pa.paInt16,
                input=True,
                input_device_index=info["index"],
                channels=channels,
                rate=rate,
                frames_per_buffer=rate // BLOCKS_PER_SECOND,
                stream_callback=callback,
            ) as stream:
                emit("record", "正在听 · 请说出问题，停顿约 1.2 秒自动提交")
                started = last_frame = time.monotonic()
                while not finish.is_set() and not utterance.done:
                    now = time.monotonic()
                    if not utterance.voiced and now - started >= WAIT_SECONDS:
                        break
                    if now - started >= WAIT_SECONDS + MAX_SECONDS:
                        break
                    if not stream.is_active():
                        raise ProviderError("音源已断开，请检查 Windows 默认设备。")
                    try:
                        data = chunks.get_nowait()
                    except Empty:
                        if utterance.voiced and now - last_frame >= SILENCE_SECONDS:
                            break
                        await asyncio.sleep(0.025)
                        continue
                    last_frame = now
                    utterance.add(data)
                return utterance.wav()
    except (ImportError, OSError, LookupError, ValueError) as exc:
        raise ProviderError(
            "无法录音，请检查 Windows 默认音源和麦克风权限，或改用文字提问。"
        ) from exc
