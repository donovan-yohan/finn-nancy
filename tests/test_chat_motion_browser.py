"""Drive the shipped Chat page, socket and bridge against a gated local gateway."""
import asyncio
from queue import Queue

from app.config import Settings, get_settings
from app.hermes_chat import bridge
from tests.test_budget_phone_browser import _browser
from tests.test_goal_preview_browser import _server


def test_chat_action_receipt_and_request_motion(app_env, tmp_path, monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("HERMES_CHAT_URL", "ws://127.0.0.1:19119/api/ws")
    get_settings.cache_clear()
    calls = Queue()
    streams = Queue()

    class Gateway:
        def __init__(self, settings):
            self.events = asyncio.Queue()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def call(self, method, params):
            if method == "session.create":
                return {"session_id": "chat", "stored_session_id": "stored", "messages": []}
            gate = asyncio.Event()
            loop = asyncio.get_running_loop()
            calls.put((method, params, lambda: loop.call_soon_threadsafe(gate.set)))
            await asyncio.wait_for(gate.wait(), 10)
            if method == "prompt.submit":
                def emit(kind, **payload):
                    loop.call_soon_threadsafe(self.events.put_nowait, {"method": "event", "params": {
                        "type": kind, "session_id": "chat", "payload": payload}})

                streams.put(emit)
                if params["text"] == "Synthetic question edited":
                    return {}
                await self.events.put({"method": "event", "params": {
                    "type": "message.delta", "session_id": "chat", "payload": {"text": "Checking"}}})
                await self.events.put({"method": "event", "params": {
                    "type": "tool.complete", "session_id": "chat", "payload": {
                        "tool_id": "lookup", "name": "Lookup", "summary": "Generated result\n" * 80}}})
                await self.events.put({"method": "clarify", "id": "q", "params": {
                    "session_id": "chat", "question": "Which month?", "choices": ["March", "May"]}})
            return {}

        async def answer(self, request_id, answer):
            await self.call(request_id, answer)

    monkeypatch.setattr(bridge, "Gateway", Gateway)
    with _server(ws="websockets-sansio") as origin, _browser(tmp_path) as tab:
        tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "no-preference"}])
        tab.call("Page.navigate", url=origin + "/chat")
        tab.until("document.querySelector('#chat-status')?.textContent === 'Connected'")
        tab.evaluate("""window.boxes = () => ['#chat-input','#chat-send','#chat-stop'].map(s => {
            const {x,y,width,height} = document.querySelector(s).getBoundingClientRect();
            return [x,y+scrollY,width,height];
        }); window.marks = []; window.flows = [];
        document.addEventListener('animationstart', e => marks.push([e.target.id, e.animationName]));
        const animate = Element.prototype.animate;
        Element.prototype.animate = function(frames, opts) {
            const effect = animate.call(this, frames, opts);
            if (window.holdOpening && this === window.progress && this.open && effect.id === 'fn-presence') {
                effect.pause();
                window.opening = effect;
            }
            if (effect.id === 'fn-presence' && this.id === 'chat-requests') {
                flows.push(effect.effect.getKeyframes().map(k => parseFloat(k.height)));
            }
            return effect;
        }; true""")
        tab.click("document.querySelector('#chat-input')")
        tab.call("Input.insertText", text="Synthetic question")
        initial = tab.evaluate("boxes()")
        tab.key("Enter", "Enter", 13)
        method, params, release = calls.get(timeout=5)
        assert method == "prompt.submit" and params["text"] == "Synthetic question"
        try:
            assert tab.evaluate("document.querySelector('#chat-send').dataset.fnMotion") == "pending"
            assert tab.evaluate("boxes()") == initial
            assert not tab.evaluate("!!document.querySelector('.chat-message')")
            tab.sample("chat-pending")
            tab.call("Input.insertText", text=" edited")
        finally:
            release()
        tab.until("document.querySelector('#chat-requests .fn-check .form-check-input') && flows.length === 1")
        tab.until("marks.some(([id, name]) => id === 'chat-send' && name === 'fn-check')")
        assert tab.evaluate("document.querySelector('#chat-input').value") == "Synthetic question edited"
        assert tab.evaluate("[...document.querySelectorAll('.chat-message .chat-text')].map(n=>n.textContent)") == [
            "Synthetic question", "Checking"]
        tab.until("!document.getAnimations().some(a => a.id === 'fn-presence')")
        tab.click("document.querySelector('#chat-requests input')")
        tab.evaluate("document.querySelector('#chat-requests .btn').scrollIntoView({block:'center', behavior:'instant'})")
        tab.sample("chat-question")
        tab.click("document.querySelector('#chat-requests .btn')")
        method, answer, release = calls.get(timeout=5)
        try:
            assert (method, answer) == ("q", {"answer": "March"})
            assert tab.evaluate("document.querySelector('#chat-requests .btn').dataset.fnMotion") == "pending"
        finally:
            release()
        tab.until("flows.length === 2 && !document.querySelector('#chat-requests button')")
        enter, exit_ = tab.evaluate("flows")
        assert enter[0] == exit_[1] == 0 and enter[1] == exit_[0] > 0
        assert tab.evaluate("marks.filter(([, name]) => name === 'fn-check')") == [["chat-send", "fn-check"]]
        assert tab.evaluate("document.documentElement.scrollWidth === innerWidth")
        tab.until("!document.getAnimations().some(a => a.id === 'fn-presence')")
        assert tab.evaluate("document.activeElement.id") == "chat-input"

        # Animation completion precedes ResizeObserver delivery in the final frame.
        after_layout = "new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"

        def close_progress():
            tab.key("Enter", "Enter", 13)
            tab.evaluate(after_layout)
            # A finished fold can still expose the tool rows until cleanup runs.
            tab.until("!progress.open && !progress.hasAttribute('data-fn-fold') && !progress.getAnimations().length")

        tab.evaluate("""window.logPane = document.querySelector('#chat-list');
            window.progress = logPane.querySelector('.chat-steps');
            logPane.scrollIntoView({block:'start', behavior:'instant'})""")
        # Opening tool output is a reading action, not a new response to follow.
        emit = streams.get(timeout=5)
        for motion, concurrent in (("reduce", False), ("no-preference", False), ("no-preference", True)):
            tab.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": motion}])
            assert tab.evaluate("logPane.scrollHeight === logPane.clientHeight")
            if concurrent:
                tab.evaluate("window.holdOpening = true")
                tab.key("Enter", "Enter", 13)
            else:
                tab.click("progress.querySelector('summary')")
            tab.evaluate(after_layout)
            if concurrent:
                # A token may arrive while the first frame still looks pinned.
                tab.until("window.opening?.playState === 'paused'")
                emit("message.delta", text=" now")
                tab.until("logPane.innerText.includes('Checking now')")
                tab.evaluate("if (opening.playState === 'paused') opening.play()")
            tab.until("progress.open && !document.getAnimations().some(a => a.id === 'fn-presence')")
            tab.evaluate(after_layout)
            tab.sample("chat-progress-streaming" if concurrent else f"chat-progress-{motion}")
            assert tab.evaluate("logPane.scrollHeight > 2 * logPane.clientHeight")
            assert tab.evaluate("logPane.scrollTop") == 0, motion
            assert tab.evaluate("""progress.querySelector('summary').getBoundingClientRect().top >=
                logPane.getBoundingClientRect().top && progress.querySelector('pre:last-child')
                .getBoundingClientRect().top < logPane.getBoundingClientRect().bottom""")
            close_progress()

        # A short open Progress in the next turn must not mask the earlier expansion.
        emit("message.complete", text="Done", status="complete")
        tab.until("!document.querySelector('#chat-send').disabled")
        tab.click("document.querySelector('#chat-send')")
        method, params, release = calls.get(timeout=5)
        release()
        assert method == "prompt.submit" and params["text"] == "Synthetic question edited"
        emit = streams.get(timeout=5)
        emit("tool.complete", tool_id="count", name="Count", summary="One")
        tab.until("logPane.querySelectorAll('.chat-step').length === 2 && !logPane.getAnimations({subtree:true}).length")
        tab.evaluate("""window.later = logPane.querySelectorAll('.chat-steps')[1];
            logPane.scrollIntoView({block:'start', behavior:'instant'})""")
        tab.click("later.querySelector('summary')")
        tab.evaluate(after_layout)
        tab.until("later.open && !later.getAnimations().length")
        tab.evaluate("window.holdOpening = true; logPane.scrollTop = logPane.scrollHeight")
        before = tab.evaluate("logPane.scrollTop")
        tab.click("progress.querySelector('summary')")
        tab.until("progress.open && opening.playState === 'paused'")
        assert tab.evaluate("""progress.lastElementChild.getBoundingClientRect().bottom >
            logPane.getBoundingClientRect().bottom && later.lastElementChild.getBoundingClientRect().bottom <=
            logPane.getBoundingClientRect().bottom""")
        emit("message.delta", text="Next answer")
        tab.until("logPane.innerText.includes('Next answer')")
        assert tab.evaluate("opening.playState === 'paused'")
        tab.evaluate("opening.play()")
        tab.until("!document.getAnimations().some(a => a.id === 'fn-presence')")
        tab.evaluate(after_layout)
        tab.sample("chat-progress-multiple")
        assert tab.evaluate("logPane.scrollTop") == before
        assert tab.evaluate("progress.open && later.open && logPane.scrollHeight > 2 * logPane.clientHeight")
        close_progress()

        # The viewport should follow the growing answer, but not pull a reader
        # back down after they scroll away from the end of the conversation.
        tab.evaluate("logPane.scrollTop = logPane.scrollHeight")
        emit("message.delta", text=" synthetic line\n" * 60)
        tab.until("logPane.scrollTop > 100 && !document.getAnimations().some(a => a.id === 'fn-presence')")
        tab.evaluate(after_layout)
        assert tab.evaluate("logPane.scrollHeight - logPane.clientHeight - logPane.scrollTop") <= 1
        tab.evaluate("logPane.scrollTop = 0")
        emit("message.delta", text="tail")
        tab.until("logPane.innerText.includes('tail') && !document.getAnimations().some(a => a.id === 'fn-presence')")
        tab.evaluate(after_layout)
        assert tab.evaluate("logPane.scrollTop") == 0