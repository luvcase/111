"""Windows practice window. Only the UI thread touches Tk."""

import asyncio
import queue
import threading
import tkinter as tk
from tkinter import ttk

from .interview import run_turn
from .interview_audio import record_question
from .provider import ProviderError


class InterviewPanel:
    def __init__(self, root, load_models):
        self.load_models = load_models
        self.events = queue.SimpleQueue()
        self.cancel = threading.Event()
        self.finish = threading.Event()
        self.busy = False
        win = self.window = tk.Toplevel(root, background="#f3f7f5")
        win.title("ScreenBridge · 语音模拟面试")
        win.attributes("-topmost", True)
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.columnconfigure(0, weight=1)
        win.rowconfigure(6, weight=1)
        win.minsize(490, 440)
        self.pinned = tk.BooleanVar(win, True)
        self.status = tk.StringVar(win)
        font = "Microsoft YaHei"

        def row(index):
            frame = tk.Frame(win, bg="#f3f7f5")
            frame.grid(row=index, column=0, sticky="ew", padx=16, pady=4)
            return frame

        def label(parent, text):
            tk.Label(parent, text=text, bg="#f3f7f5", fg="#246d51", font=(font, 11, "bold")).pack(
                side="left"
            )

        heading = row(0)
        label(heading, "语音模拟面试")
        ttk.Checkbutton(
            heading,
            text="窗口置顶",
            variable=self.pinned,
            command=lambda: win.attributes("-topmost", self.pinned.get()),
        ).pack(side="right")
        models = row(1)
        self.refresh_button = ttk.Button(models, text="刷新配置", command=self.refresh)
        self.refresh_button.pack(side="right", padx=(8, 0))
        self.model = ttk.Combobox(models, state="readonly", width=45)
        self.model.pack(fill="x", expand=True, side="left")
        controls = row(2)
        self.source = ttk.Combobox(
            controls, state="readonly", values=("默认麦克风", "电脑播放声音"), width=14
        )
        self.source.current(0)
        self.source.pack(side="left")
        self.record = ttk.Button(controls, text="开始听题", command=self.listen)
        self.record.pack(side="left", padx=8)
        self.stop = ttk.Button(controls, text="取消", command=self.abort)
        self.stop.pack(side="right")
        tk.Label(
            win,
            textvariable=self.status,
            bg="#f3f7f5",
            fg="#52665c",
            font=(font, 10),
            wraplength=460,
            anchor="w",
            justify="left",
        ).grid(row=3, column=0, sticky="ew", padx=16, pady=4)
        self.question = tk.Text(
            win,
            height=3,
            width=42,
            font=(font, 11),
            wrap="char",
            relief="flat",
            padx=10,
            pady=8,
            foreground="#203e32",
        )
        self.question.grid(row=4, column=0, sticky="ew", padx=16)
        actions = row(5)
        label(actions, "口语参考回答")
        self.submit = ttk.Button(actions, text="生成回答", command=self.ask)
        self.submit.pack(side="right")
        self.clear = ttk.Button(actions, text="清空", command=self.reset)
        self.clear.pack(side="right", padx=6)
        self.answer = tk.Text(
            win,
            height=7,
            width=40,
            font=(font, 14),
            spacing2=4,
            wrap="char",
            state="disabled",
            relief="flat",
            padx=12,
            pady=10,
            fg="#164832",
        )
        self.answer.grid(row=6, column=0, sticky="nsew", padx=16)
        tk.Label(
            win,
            text="仅在获准的模拟练习中使用。听题会将音频发送至所选接口的 qwen3-asr-flash，"
            "问题交给上方模型，可能分别计费。每次录一题，最长 45 秒。",
            font=(font, 9),
            bg="#f3f7f5",
            fg="#52665c",
            wraplength=460,
            justify="left",
        ).grid(row=7, column=0, padx=16, pady=10, sticky="w")
        self.refresh()
        self.timer = win.after(40, self.pump)

    def refresh(self):
        self.choices = self.load_models()
        self.model.configure(values=list(self.choices))
        self.model.set(next(iter(self.choices), ""))
        if not self.choices:
            self.status.set(
                "请在工作台保存带 Key 的千问（qwen）配置。"
                "账号用户请先绑定本机截图客户端，再刷新配置。"
            )
        else:
            self.status.set("点击听题，或在下方输入问题。转写文字可编辑。")
        self.set_busy(False)

    def set_busy(self, busy):
        self.busy = busy
        enabled = "disabled" if busy or not self.choices else "normal"
        self.model.configure(state="disabled" if busy else "readonly")
        self.source.configure(state="disabled" if busy else "readonly")
        self.question.configure(state="disabled" if busy else "normal")
        self.refresh_button.configure(state="disabled" if busy else "normal")
        self.clear.configure(state="disabled" if busy else "normal")
        demo = self.choices and next(iter(self.choices.values())).demo
        self.record.configure(text="演示听题" if demo else "开始听题", state=enabled)
        self.submit.configure(state=enabled)
        self.stop.configure(state="normal" if busy else "disabled")

    def reset(self):
        self.question.delete("1.0", "end")
        self.answer.configure(state="normal")
        self.answer.delete("1.0", "end")
        self.answer.configure(state="disabled")
        if self.choices:
            self.status.set("等待下一题")

    def listen(self):
        if self.busy:
            self.finish.set()
            self.record.configure(state="disabled")
        else:
            self.start(None)

    def ask(self):
        question = self.question.get("1.0", "end").strip()
        if not 1 <= len(question) <= 3000:
            self.status.set("请输入 1 至 3000 字的问题。")
            return
        self.start(question)

    def start(self, question):
        selected = self.model.get()
        settings = self.choices[selected]
        if self.load_models().get(selected) != settings:
            self.refresh()
            self.status.set("模型配置已变化，请重新确认后再开始。")
            return
        loopback = self.source.current() == 1
        self.reset()
        if question:
            self.question.insert("end", question)
        self.set_busy(True)
        self.status.set("正在准备…")
        self.cancel.clear()
        self.finish.clear()

        threading.Thread(
            target=_worker,
            args=(settings, question, loopback, self.events, self.cancel, self.finish),
            daemon=True,
        ).start()

    def pump(self):
        while not self.events.empty():
            kind, value = self.events.get_nowait()
            if kind == "done":
                self.set_busy(False)
                if self.cancel.is_set():
                    self.status.set("已取消 · 已发出的请求仍可能计费")
            elif not self.cancel.is_set():
                if kind == "record":
                    self.record.configure(text="结束并转写", state="normal")
                    self.status.set(value)
                elif kind == "status":
                    self.record.configure(state="disabled")
                    self.status.set(value)
                elif kind == "question":
                    self.question.configure(state="normal")
                    self.question.insert("end", value)
                    self.question.configure(state="disabled")
                elif kind == "answer":
                    self.answer.configure(state="normal")
                    self.answer.insert("end", value)
                    self.answer.see("end")
                    self.answer.configure(state="disabled")
        self.timer = self.window.after(40, self.pump)

    def abort(self):
        self.cancel.set()
        self.record.configure(state="disabled")
        self.status.set("正在取消…")

    def close(self):
        self.cancel.set()
        self.window.after_cancel(self.timer)
        self.window.destroy()


def _worker(settings, question, loopback, events, cancel, finish):
    """No Tk objects in this thread, even if the window closes during capture."""

    def emit(kind, value):
        events.put((kind, value))

    async def execute():
        audio = None
        if question is None and not settings.demo:
            audio = await record_question(loopback, finish, emit)
        if not cancel.is_set():
            await run_turn(settings, emit, question, audio)

    async def supervise():
        task = asyncio.create_task(execute())
        while not task.done():
            if cancel.is_set():
                task.cancel()
                break
            await asyncio.wait([task], timeout=0.05)
        await task

    try:
        asyncio.run(supervise())
    except asyncio.CancelledError:
        pass
    except ProviderError as exc:
        emit("status", str(exc))
    except Exception:
        emit("status", "无法完成本次练习，请检查音源和千问配置。")
    finally:
        emit("done", "")
