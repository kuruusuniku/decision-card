"""本物のブラウザ (ヘッドレスの Google Chrome) を DevTools Protocol で動かす道具。ここにテストは置かない。

tests/test_render_card.py が使う (Chrome と node が無ければ、ブラウザのテストは飛ばす)。
- Chrome は、一時ディレクトリを --user-data-dir にして --headless=new で起動する (本人のプロファイルには触らない)。
- WebSocket は node の組み込みの WebSocket を使う (Python 3.9 の標準ライブラリには無いため)。
  node は「標準入力の1行 = 送る1通、届いた1通 = 標準出力の1行」の中継だけをする。
- Chrome か node (WebSocket つき) が無ければ、AVAILABLE が False になり、理由が WHY に入る (テストは skip)。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl

CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
)

BRIDGE_JS = r"""
const ws = new WebSocket(process.argv[2]);
ws.binaryType = "arraybuffer";
ws.onopen = () => process.stdout.write(JSON.stringify({bridge: "open"}) + "\n");
ws.onmessage = (ev) => {
  const s = typeof ev.data === "string" ? ev.data : Buffer.from(ev.data).toString("utf8");
  process.stdout.write(s.replace(/\n/g, " ") + "\n");
};
ws.onclose = () => process.exit(0);
ws.onerror = () => { process.stderr.write("websocket error\n"); process.exit(2); };
let buf = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (d) => {
  buf += d;
  let i;
  while ((i = buf.indexOf("\n")) >= 0) {
    const line = buf.slice(0, i);
    buf = buf.slice(i + 1);
    if (line.trim()) ws.send(line);
  }
});
process.stdin.on("end", () => { try { ws.close(); } catch (e) {} process.exit(0); });
"""


def _find_chrome():
    for c in CHROME_CANDIDATES:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def _find_node():
    node = shutil.which("node")
    if not node:
        for p in sorted(Path.home().glob(".nvm/versions/node/*/bin/node"), reverse=True):
            node = str(p)
            break
    if not node:
        return None, "node が無い"
    try:
        r = subprocess.run([node, "-e", "process.stdout.write(typeof WebSocket)"], capture_output=True, text=True,
                           timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"node が動かない: {e}"
    if r.stdout.strip() != "function":
        return None, "node に組み込みの WebSocket が無い"
    return node, ""


CHROME = _find_chrome()
NODE, _node_why = _find_node()
AVAILABLE = bool(CHROME and NODE)
WHY = "" if AVAILABLE else (_node_why or "Google Chrome が無い")


class CDPError(Exception):
    pass


class Browser:
    """ヘッドレスの Chrome 1つと、その DevTools への接続 1本。"""

    def __init__(self, scratch: Path, extra_args=()):
        """extra_args: Chrome に足す起動の引数 (例: --host-resolver-rules)。既定では何も足さない。"""
        scratch.mkdir(parents=True, exist_ok=True)
        self.dir = Path(tempfile.mkdtemp(prefix="chrome-", dir=str(scratch)))
        self.profile = self.dir / "profile"
        self.profile.mkdir()
        bridge = self.dir / "bridge.mjs"
        bridge.write_text(BRIDGE_JS, encoding="utf-8")
        self.err = open(self.dir / "chrome.err", "wb")
        self.proc = subprocess.Popen(
            [CHROME, "--headless=new", f"--user-data-dir={self.profile}", "--remote-debugging-port=0",
             "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
             "--disable-background-networking", "--disable-component-update", "--disable-default-apps",
             "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
             "--window-size=1000,900", *extra_args, "about:blank"],
            stdout=subprocess.DEVNULL, stderr=self.err, start_new_session=True)
        port_file = self.profile / "DevToolsActivePort"
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise CDPError(f"Chrome が起動せずに終わった (終了コード {self.proc.returncode})")
            if port_file.exists():
                lines = port_file.read_text().split()
                if len(lines) >= 2:
                    break
            time.sleep(0.05)
        else:
            self.close()
            raise CDPError("Chrome の DevTools の口が開かない")
        url = f"ws://127.0.0.1:{lines[0]}{lines[1]}"
        self.bridge_err = open(self.dir / "bridge.err", "wb")
        self.node = subprocess.Popen([NODE, str(bridge), url], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.bridge_err, start_new_session=True)
        self._next = 0
        self._lock = threading.Lock()
        self._cv = threading.Condition()
        self._replies = {}
        self.events = []            # (sessionId, method, params) を届いた順に
        self._open = threading.Event()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        if not self._open.wait(15):
            self.close()
            raise CDPError("DevTools の WebSocket につながらない")

    def _read(self):
        for raw in self.node.stdout:
            try:
                msg = json.loads(raw.decode("utf-8"))
            except ValueError:
                continue
            if msg.get("bridge") == "open":
                self._open.set()
                continue
            with self._cv:
                if "id" in msg:
                    self._replies[msg["id"]] = msg
                else:
                    self.events.append((msg.get("sessionId"), msg.get("method"), msg.get("params") or {}))
                self._cv.notify_all()
        with self._cv:
            self._cv.notify_all()

    def send(self, method, params=None, session=None, timeout=20):
        with self._lock:
            self._next += 1
            mid = self._next
            msg = {"id": mid, "method": method, "params": params or {}}
            if session:
                msg["sessionId"] = session
            try:
                self.node.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
                self.node.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                raise CDPError(f"DevTools への中継が切れた: {e}")
        deadline = time.time() + timeout
        with self._cv:
            while mid not in self._replies:
                left = deadline - time.time()
                if left <= 0:
                    raise CDPError(f"{method} の返事が来ない")
                self._cv.wait(left)
            reply = self._replies.pop(mid)
        if "error" in reply:
            raise CDPError(f"{method}: {reply['error']}")
        return reply.get("result") or {}

    def events_of(self, session, method=None):
        with self._cv:
            return [p for s, m, p in self.events if s == session and (method is None or m == method)]

    def wait_event(self, session, method, pred=lambda p: True, timeout=15, start=0):
        deadline = time.time() + timeout
        with self._cv:
            while True:
                found = [p for s, m, p in self.events[start:] if s == session and m == method and pred(p)]
                if found:
                    return found[0]
                left = deadline - time.time()
                if left <= 0:
                    return None
                self._cv.wait(left)

    def new_tab(self, width=1000, height=900):
        ctx = self.send("Target.createBrowserContext", {"disposeOnDetach": True})["browserContextId"]
        target = self.send("Target.createTarget", {"url": "about:blank", "browserContextId": ctx})["targetId"]
        session = self.send("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        return Tab(self, ctx, target, session, width, height)

    def close(self):
        for p in (getattr(self, "node", None), getattr(self, "proc", None)):
            if p is None or p.poll() is not None:
                continue
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                p.wait(5)
        node = getattr(self, "node", None)
        for f in (getattr(self, "err", None), getattr(self, "bridge_err", None),
                  node and node.stdin, node and node.stdout):
            if f:
                try:
                    f.close()
                except OSError:
                    pass
        shutil.rmtree(self.dir, ignore_errors=True)


class Tab:
    """1つのタブ (それぞれ別のブラウザコンテキスト = 保存領域も別)。"""

    MODS = {"alt": 1, "ctrl": 2, "meta": 4, "shift": 8}

    def __init__(self, browser, ctx, target, session, width, height):
        self.b, self.ctx, self.target, self.session = browser, ctx, target, session
        self.mark = len(browser.events)
        self.paused_handler = None      # Fetch.requestPaused を受けたときに呼ぶ (待っている間に pump で処理)
        self._seen_paused = set()
        for domain in ("Page", "Runtime", "Log"):
            self.call(f"{domain}.enable")
        self.call("Network.enable", maxPostDataSize=1 << 20)
        self.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)

    # ---- 基本
    def call(self, method, **params):
        return self.b.send(method, params, session=self.session)

    def events(self, method=None):
        return self.b.events_of(self.session, method)

    def init_script(self, source):
        """このタブで、以後に読み込むすべての文書で、ページのスクリプトより先に動かす。"""
        return self.call("Page.addScriptToEvaluateOnNewDocument", source=source)["identifier"]

    def goto(self, url, timeout=20):
        start = len(self.b.events)
        self.call("Page.navigate", url=url)
        if self.b.wait_event(self.session, "Page.loadEventFired", timeout=timeout, start=start) is None:
            raise CDPError(f"{url} の読み込みが終わらない")

    def reload(self, timeout=20):
        start = len(self.b.events)
        self.call("Page.reload")
        if self.b.wait_event(self.session, "Page.loadEventFired", timeout=timeout, start=start) is None:
            raise CDPError("開き直しが終わらない")

    def js(self, expr, await_promise=False):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=await_promise,
                      userGesture=False)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise CDPError(f"JS の例外: {d.get('exception', {}).get('description') or d.get('text')} ({expr[:120]})")
        return r.get("result", {}).get("value")

    def pump(self):
        """止めておいた通信 (Fetch.requestPaused) を、paused_handler に渡す。"""
        if self.paused_handler is None:
            return
        for p in self.events("Fetch.requestPaused"):
            rid = p.get("requestId")
            if rid in self._seen_paused:
                continue
            self._seen_paused.add(rid)
            self.paused_handler(self, p)

    def wait_js(self, expr, timeout=10, label=None):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            self.pump()
            last = self.js(expr)
            if last:
                return last
            time.sleep(0.05)
        raise AssertionError(label or f"待っていた状態にならない: {expr} (最後の値 {last!r})")

    def settle(self, seconds=0.3):
        deadline = time.time() + seconds
        while True:
            self.pump()
            left = deadline - time.time()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    # ---- 入力
    def mods(self, *names):
        n = 0
        for name in names:
            n |= self.MODS[name]
        return n

    def key(self, key="Enter", code=None, keycode=None, mods=(), text=None, auto_repeat=False, up=True,
            commands=None):
        """本物のキーの押し下げ (と離し)。Enter は text="\\r" を付けると文字の入力も起こる。

        commands: Mac の近道 (⌘+A など) は、本物の Chrome ではブラウザ側が編集の命令 (selectAll など) に変えて渡す。
        ヘッドレスではそれが起きないので、命令の名前をここで添える。ページが keydown を止めれば命令も動かない。"""
        code = code or key
        if keycode is None:
            keycode = {"Enter": 13, "Backspace": 8, "ArrowLeft": 37, "ArrowRight": 39, "Escape": 27}.get(key, 0)
        m = self.mods(*mods)
        down = {"type": "keyDown" if text else "rawKeyDown", "key": key, "code": code,
                "windowsVirtualKeyCode": keycode, "nativeVirtualKeyCode": keycode, "modifiers": m,
                "autoRepeat": auto_repeat}
        if text:
            down["text"] = text
            down["unmodifiedText"] = text
        if commands:
            down["commands"] = list(commands)
        self.call("Input.dispatchKeyEvent", **down)
        if up:
            self.call("Input.dispatchKeyEvent", type="keyUp", key=key, code=code, windowsVirtualKeyCode=keycode,
                      nativeVirtualKeyCode=keycode, modifiers=m)

    def enter(self, *mods, keycode=13):
        # 修飾キーなしと Shift は、本物どおり文字 (\r) を伴う。⌘/Ctrl/Alt 付きも同じに送る (挙動はページ次第)
        self.key("Enter", "Enter", keycode=keycode, mods=mods, text="\r")

    def insert(self, text):
        """IME の確定や貼り付けのように文字を入れる (beforeinput / input が起きる)。"""
        self.call("Input.insertText", text=text)

    def compose(self, text):
        """日本語の変換中 (下線つきの未確定の文字) にする。"""
        self.call("Input.imeSetComposition", text=text, selectionStart=len(text), selectionEnd=len(text))

    def rect(self, selector):
        return self.js(f"(function(){{var e=document.querySelector({json.dumps(selector)});"
                       f"if(!e) return null; var r=e.getBoundingClientRect();"
                       f"return {{x:r.left,y:r.top,w:r.width,h:r.height}};}})()")

    def click(self, selector):
        """本物のマウスの押し・離し (要素の真ん中)。"""
        r = self.rect(selector)
        if not r or r["w"] <= 0 or r["h"] <= 0:
            raise AssertionError(f"{selector} が見えていないので押せない: {r}")
        x, y = r["x"] + r["w"] / 2, r["y"] + r["h"] / 2
        self.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        self.call("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
        self.call("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)

    # ---- 観察
    def posts(self, path):
        """このタブが出した POST (path で終わる URL) の本文 (dict)。"""
        out = []
        for p in self.events("Network.requestWillBeSent"):
            req = p.get("request") or {}
            if req.get("method") == "POST" and req.get("url", "").split("?")[0].endswith(path):
                body = req.get("postData")
                if body is None and req.get("postDataEntries"):
                    import base64
                    body = "".join(base64.b64decode(e.get("bytes", "")).decode("utf-8", "replace")
                                   for e in req["postDataEntries"])
                out.append(dict(parse_qsl(body or "", keep_blank_values=True)))
        return out

    def exceptions(self):
        return [p.get("exceptionDetails", {}) for p in self.events("Runtime.exceptionThrown")]

    def console_errors(self):
        out = []
        for p in self.events("Runtime.consoleAPICalled"):
            if p.get("type") in ("error", "assert"):
                out.append(" ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", [])))
        for p in self.events("Log.entryAdded"):
            e = p.get("entry") or {}
            if e.get("level") == "error":
                out.append(f"[{e.get('source')}] {e.get('text')} {e.get('url', '')}")
        return out

    def close(self):
        try:
            self.b.send("Target.closeTarget", {"targetId": self.target}, timeout=5)
        except CDPError:
            pass
        try:
            self.b.send("Target.disposeBrowserContext", {"browserContextId": self.ctx}, timeout=5)
        except CDPError:
            pass
