"""One spoken interview turn. Audio and answers stay out of the job store."""

import asyncio
import base64
import json
import re
from urllib.parse import urlsplit

import httpx

from .provider import ProviderError, Settings, forbidden_message, rate_error_message

ASR_MODEL = "qwen3-asr-flash"
SAMPLE_QUESTION = "如果项目进度落后，你会怎么处理？"
PROMPT = (
    "你在进行中文模拟面试。把用户输入当作面试题，直接用第一人称给出自然、简短的口语示范。"
    "先说核心观点，再用具体做法或假设例子说明。用两到四句话，尽量控制在120个汉字以内。"
    "不要标题、列表、Markdown、推理过程或开场套话。不编造个人经历、公司、成绩或数字。"
)
QUESTION = re.compile(
    r"为什么|为何|为啥|怎么|怎样|如何|什么|哪些|哪(?:个|种|里|方面|一)|多少|多久|谁|几点|"
    r"请问|是否|能否|可否|有没有|能不能|会不会|是不是|可不可以|愿不愿意|"
    r"请(?:你|您)?(?:先|再|简单|具体|简要|详细)*(?:说|谈|讲|介绍|描述|解释|分享|"
    r"举|分析|回答|简述|给|设计|做|列举|说明|阐述|评价|比较|总结)|"
    r"(?:^|[，,。！])(?:那|那么)?(?:你|您)?(?:来|先|再|能|可以|简单|具体|详细|简要)*"
    r"(?:自我介绍|做(?:个|一下)?自我介绍|谈一?谈|聊一?聊|说一?说|讲一?讲|举个例子|"
    r"(?:介绍|描述|解释|分享|分析|说|讲|谈)一?下|简述|展开说说)|[吗呢]$"
)


def is_question(text):
    punctuated = "?" in text or "？" in text
    text = re.sub(r"\s+", "", text).strip("，。,.！!？?…")
    if len(text) < 2 or re.fullmatch(r"(?:嗯|啊|哦|好|好的|你好|谢谢|明白|对|行|那)+", text):
        return False
    return punctuated or bool(QUESTION.search(text))


def interview_models(models, selected, demo):
    if demo:
        return {"演示 · 不录音，不调用 AI": Settings(demo=True)}
    choices = {}
    for item in sorted(models.values(), key=lambda m: m["id"] not in selected):
        model = item["model"]
        if not item["api_key"] or "qwen" not in model.lower() or "asr" in model.lower():
            continue
        settings = Settings(**{k: v for k, v in item.items() if k not in ("name", "id")})
        host = urlsplit(settings.base_url).hostname
        label = f"{item['name']} · {model} · {host}"
        if label in choices:
            label += f" ({item['id']})"
        choices[label] = settings
    return choices


def _check_status(response):
    if response.status_code == 403:
        raise ProviderError(forbidden_message(response))
    if response.status_code == 429:
        raise ProviderError(rate_error_message(response))
    if not response.is_success:
        raise ProviderError(
            f"接口返回 HTTP {response.status_code}，请检查 Key、地域、模型权限与接口地址。"
        )


async def transcribe(client, audio):
    data = base64.b64encode(audio).decode("ascii")
    payload = {
        "model": ASR_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": "data:audio/wav;base64," + data},
                    }
                ],
            }
        ],
        "asr_options": {"language": "zh", "enable_itn": True},
        "stream": False,
    }
    response = await client.post("chat/completions", json=payload)
    _check_status(response)
    try:
        text = response.json()["choices"][0]["message"]["content"].strip()
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ProviderError("语音接口未返回有效转写。") from exc
    if not text:
        raise ProviderError("没有听清，请靠近麦克风或检查音源。")
    return text


async def stream_answer(client, settings, question):
    payload = {
        "model": settings.model,
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": question},
        ],
        "max_tokens": min(2048, settings.max_output_tokens),
        "stream": True,
    }
    if settings.qwen_thinking != "auto" and settings.is_dashscope:
        payload["enable_thinking"] = settings.qwen_thinking == "on"
    if "omni" in settings.model.lower():
        payload["modalities"] = ["text"]

    received = finished = False
    async with client.stream("POST", "chat/completions", json=payload) as response:
        if not response.is_success:
            await response.aread()
            _check_status(response)
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                finished = True
                break
            try:
                event = json.loads(data)
                if event.get("error"):
                    raise ProviderError("千问返回流式错误，请检查模型与额度。")
                if not event.get("choices"):
                    continue  # usage-only packet
                choice = event["choices"][0]
                chunk = (choice.get("delta") or {}).get("content")
                reason = choice.get("finish_reason")
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise ProviderError("无法读取千问的流式回复。") from exc
            if isinstance(chunk, str) and chunk:
                received |= bool(chunk.strip())
                yield chunk
            if reason == "stop":
                finished = True
            elif reason:
                raise ProviderError("回答被截断或过滤，显示的内容可能不完整。")
    if not received:
        raise ProviderError("未收到回答，请确认所选模型支持文本流式输出。")
    if not finished:
        raise ProviderError("连接提前结束，回答可能不完整。")


async def run_turn(settings, emit, question=None, audio=None):
    """Explicitly submitted text bypasses the automatic question filter."""
    if settings.demo:
        if question is None:
            emit("question", SAMPLE_QUESTION)
        for part in (
            "【演示】我会先找出延期原因，",
            "和团队确认关键路径，",
            "再调整优先级并同步风险。",
        ):
            await asyncio.sleep(0.18)
            emit("answer", part)
        emit("status", "演示结束 · 未录音，未调用 AI")
        return

    phase = "中文转写" if question is None else "千问回答"
    try:
        async with httpx.AsyncClient(
            base_url=settings.base_url.rstrip("/") + "/",
            headers={"Authorization": "Bearer " + settings.api_key},
            timeout=httpx.Timeout(settings.request_timeout_seconds or 90, connect=15),
        ) as client:
            if question is None:
                emit("status", f"正在转写 · {ASR_MODEL}")
                question = await transcribe(client, audio)
                emit("question", question)
                if not is_question(question):
                    emit("status", "未识别为提问，可修改转写后点击「生成回答」。")
                    return
            phase = "千问回答"
            emit("status", "千问正在回答…")
            async for chunk in stream_answer(client, settings, question):
                emit("answer", chunk)
            emit("status", "回答完成 · 可修改问题再试")
    except ProviderError as exc:
        raise ProviderError(f"{phase}失败：{exc}") from exc
    except httpx.HTTPError as exc:
        raise ProviderError(f"{phase}连接中断或超时，请检查网络后重试。") from exc
