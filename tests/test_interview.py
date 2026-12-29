import asyncio
import base64
import io
import json
import os
import sys
import threading
import time
import wave
from array import array
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from screenbridge.app import create_app
from screenbridge.interview import ASR_MODEL, SAMPLE_QUESTION, is_question, run_turn
from screenbridge.interview_audio import Utterance, record_question
from screenbridge.launcher import RuntimeController
from screenbridge.provider import ProviderError, Settings

CONFIG = Settings(
    model="qwen-plus",
    api_key="fixture-only",
    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    qwen_thinking="off",
)


@pytest.mark.parametrize(
    "text",
    [
        "如果让你负责这个项目，你会怎么做",
        "请简单介绍一下你自己。",
        "说说你的职业规划",
        "你对加班的看法？",
        "遇到过最大的困难是什么",
        "能否举个例子",
        "你有管理经验吗。",
        "谈谈团队协作",
    ],
)
def test_detects_prompt_without_requiring_punctuation(text):
    assert is_question(text)


@pytest.mark.parametrize(
    "text", ["", "好的，谢谢。", "嗯嗯嗯？", "下面进入下一轮。", "我做过运营。"]
)
def test_ignores_filler(text):
    assert not is_question(text)


def test_device_and_bound_account_only_see_their_own_qwen_profiles(tmp_path):
    app = create_app(CONFIG, token="t" * 24, data_dir=tmp_path)
    with TestClient(app) as client:
        device = {"Authorization": "Bearer " + app.state.pair_token}
        account = client.post(
            "/api/auth/register",
            headers=device,
            json={"username": "learner", "password": "password-for-test"},
        ).json()["token"]
        headers = {"Authorization": "Bearer " + account}
        for name, model, key in [
            ("口语", "qwen-flash", "other-fixture"),
            ("转写", ASR_MODEL, "asr-fixture"),
            ("未配置", "qwen-plus", ""),
            ("其他", "gpt-4.1", "other-key"),
        ]:
            res = client.post(
                "/api/models",
                headers=headers,
                json={"name": name, "model": model, "api_key": key, "base_url": CONFIG.base_url},
            )
            assert res.status_code == 200
            if name == "口语":
                chosen = res.json()["id"]
        assert client.put(
            "/api/workspace", headers=headers, json={"model_ids": [chosen]}
        ).is_success
        assert list(app.state.interview_models(app.state.pair_token).values()) == [CONFIG]
        choices = app.state.interview_models(account)
        assert [item.model for item in choices.values()] == ["qwen-flash", "qwen-plus"]
        assert next(iter(choices.values())).api_key == "other-fixture"
        assert "fixture" not in client.get("/api/models", headers=headers).text
        assert not app.state.interview_models("expired")


def test_launcher_loads_demo_without_a_key(tmp_path):
    runtime = RuntimeController(tmp_path, demo=True, port=0)
    try:
        runtime.start(native=False)
        assert next(iter(runtime.interview_models().values())).demo
        (tmp_path / "desktop-session.txt").write_text("expired")
        assert not runtime.interview_models()
    finally:
        runtime.stop()


def test_click_rejected_and_silence_stops_recording():
    segment = Utterance(16000, 1)
    silence = bytes(1600)
    voice = array("h", [900, -900] * 400).tobytes()
    segment.add(voice)
    for _ in range(32):
        segment.add(silence)
    assert not segment.done
    with pytest.raises(ProviderError, match="清晰语音"):
        segment.wav()
    for _ in range(8):
        segment.add(voice)
    for _ in range(23):
        segment.add(silence)
    assert not segment.done
    segment.add(silence)
    assert segment.done
    with wave.open(io.BytesIO(segment.wav())) as wav:
        assert wav.getnframes() == (6 + 8 + 24) * 800
        assert wav.getnchannels() == 1 and wav.getsampwidth() == 2


@pytest.mark.parametrize("loopback", [False, True])
async def test_capture_device_selection_and_downmix(monkeypatch, loopback):
    class Device:
        def get_default_wasapi_loopback(self):
            return {"index": 8, "defaultSampleRate": 48000, "maxInputChannels": 2}

        def get_default_input_device_info(self):
            return {"index": 1}

        def open(self, **kw):
            assert kw["input_device_index"] == (8 if loopback else 1)
            count = kw["frames_per_buffer"]
            assert kw["channels"] == (2 if loopback else 1)
            for i in range(30):
                pcm = array("h", ([400, 800] if loopback else [600]) * count).tobytes()
                kw["stream_callback"](pcm if i < 6 else bytes(len(pcm)), count, None, 0)
            return nullcontext(SimpleNamespace(is_active=lambda: True))

    pa = SimpleNamespace(PyAudio=lambda: nullcontext(Device()), paInt16=8, paContinue=0)
    monkeypatch.setitem(sys.modules, "pyaudiowpatch", pa)
    data = await record_question(loopback, threading.Event(), lambda *_: None)
    with wave.open(io.BytesIO(data)) as wav:
        assert wav.getframerate() == (48000 if loopback else 16000)
        assert wav.getnchannels() == 1
        assert wav.readframes(1) == array("h", [600]).tobytes()


def mock_client(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )


async def test_voice_to_streaming_answer(monkeypatch):
    events = []
    audio = b"wav-fixture"

    class Parts(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"reasoning_content":"private"}}]}\n\n'
            yield 'data: {"choices":[{"delta":{"content":"我会先"}}]}\n\n'.encode()
            await asyncio.sleep(0)
            assert events[-1] == ("answer", "我会先")
            yield 'data: {"choices":[{"delta":{"content":"复盘。"}}]}\n\n'.encode()
            yield b'data: {"choices":[],"usage":{}}\n\ndata: [DONE]\n\n'

    def handler(request):
        assert request.url == CONFIG.base_url + "/chat/completions"
        assert request.headers["authorization"] == "Bearer fixture-only"
        data = json.loads(request.content)
        if data["model"] == ASR_MODEL:
            raw = data["messages"][0]["content"][0]["input_audio"]["data"]
            assert base64.b64decode(raw.split(",")[1]) == audio
            assert data["asr_options"]["language"] == "zh"
            return httpx.Response(
                200, json={"choices": [{"message": {"content": SAMPLE_QUESTION}}]}
            )
        assert data["model"] == CONFIG.model and data["stream"]
        assert data["enable_thinking"] is False
        assert data["messages"][1]["content"] == SAMPLE_QUESTION
        assert "口语" in data["messages"][0]["content"]
        return httpx.Response(200, stream=Parts())

    mock_client(monkeypatch, handler)
    await run_turn(CONFIG, lambda *event: events.append(event), audio=audio)
    assert [v for k, v in events if k == "answer"] == ["我会先", "复盘。"]
    assert ("question", SAMPLE_QUESTION) in events
    assert "private" not in str(events)


async def test_statement_only_transcribed_and_manual_override(monkeypatch):
    models = []
    events = []

    def handler(request):
        data = json.loads(request.content)
        models.append(data["model"])
        if data["model"] == ASR_MODEL:
            return httpx.Response(200, json={"choices": [{"message": {"content": "我们开始吧"}}]})
        return httpx.Response(
            200, text='data: {"choices":[{"delta":{"content":"示例"}}]}\n\ndata: [DONE]\n\n'
        )

    mock_client(monkeypatch, handler)
    await run_turn(CONFIG, lambda *e: events.append(e), audio=b"audio")
    assert models == [ASR_MODEL]
    assert ("question", "我们开始吧") in events and "未识别" in events[-1][1]
    await run_turn(CONFIG, lambda *e: events.append(e), question="职业规划")
    assert models == [ASR_MODEL, "qwen-plus"]


@pytest.mark.parametrize(
    "code,body,match",
    [
        (403, '{"message":"fixture-only"}', "403"),
        (200, "data: [DONE]\n", "未收到"),
        (200, 'data: {"choices":[{"delta":{"content":"一半"}}]}\n', "提前结束"),
        (200, 'data: {"error":{"message":"fixture-only"}}\n', "流式错误"),
        (200, 'data: {"choices":[{"finish_reason":"length"}]}\n', "截断"),
        (200, "data: invalid", "无法读取"),
    ],
)
async def test_stream_failure_is_visible_and_redacted(monkeypatch, code, body, match):
    mock_client(monkeypatch, lambda request: httpx.Response(code, text=body))
    with pytest.raises(ProviderError, match=match) as exc:
        await run_turn(CONFIG, lambda *_: None, question="问题")
    assert "fixture-only" not in str(exc.value)


@pytest.mark.skipif(
    sys.platform != "win32" and not os.environ.get("DISPLAY"), reason="Needs a Tk display"
)
def test_real_panel_demo_cancel_and_close():
    import tkinter as tk

    from screenbridge.interview_panel import InterviewPanel

    root = tk.Tk()
    root.withdraw()
    try:
        panel = InterviewPanel(root, lambda: {"demo": Settings(demo=True)})
        root.update()
        assert panel.window.attributes("-topmost")
        panel.record.invoke()
        assert panel.busy
        panel.stop.invoke()
        deadline = time.monotonic() + 4
        while panel.busy and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)
        assert not panel.busy and "已取消" in panel.status.get()
        assert not panel.answer.get("1.0", "end").strip()
        panel.close()
        assert not panel.window.winfo_exists()
    finally:
        root.destroy()


def test_cancel_interrupts_pending_recording_without_upload(monkeypatch):
    from queue import SimpleQueue

    from screenbridge import interview_panel

    started, stopped, cancel = threading.Event(), threading.Event(), threading.Event()

    async def listen(*args):
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            stopped.set()

    monkeypatch.setattr(interview_panel, "record_question", listen)
    events = SimpleQueue()
    thread = threading.Thread(
        target=interview_panel._worker,
        args=(CONFIG, None, False, events, cancel, threading.Event()),
        daemon=True,
    )
    thread.start()
    assert started.wait(3)
    cancel.set()
    thread.join(3)
    assert stopped.is_set() and not thread.is_alive()
    assert events.get_nowait() == ("done", "")


def test_demo_worker_runs_without_audio_or_network():
    from queue import SimpleQueue

    from screenbridge.interview_panel import _worker

    events = SimpleQueue()
    _worker(Settings(demo=True), None, False, events, threading.Event(), threading.Event())
    assert events.get_nowait() == ("question", SAMPLE_QUESTION)
    parts = [events.get_nowait() for _ in range(3)]
    assert all(kind == "answer" for kind, value in parts)
    assert "同步风险" in parts[-1][1]
    assert "未录音" in events.get_nowait()[1]
    assert events.get_nowait() == ("done", "")


async def test_asr_denial_never_submits_answer_or_echoes_body(monkeypatch):
    def handler(request):
        assert json.loads(request.content)["model"] == ASR_MODEL
        return httpx.Response(401, text="fixture-only")

    mock_client(monkeypatch, handler)
    with pytest.raises(ProviderError, match="中文转写失败") as error:
        await run_turn(CONFIG, lambda *_: None, audio=b"audio")
    assert "fixture-only" not in str(error.value)
