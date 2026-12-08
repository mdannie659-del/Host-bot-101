import asyncio
import html
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer

# ---------- Settings (environment variables override these defaults) ----------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9169732416:AAHnXwjEzug6zOyWIa48kZU8Qf9ojFAmuBU")
ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_ID", "8781652376,8892611251").split(",")]
UPDATES_CHANNEL = os.environ.get("UPDATES_CHANNEL", "@cpmplug")
CONTACT_USERNAME = os.environ.get("CONTACT_USERNAME", "")     # e.g. yourusername (optional)
BASE = os.environ.get("HOST_DIR", "/tmp/hosted")
MAX_BYTES = 15 * 1024 * 1024
MAX_UNZIPPED = 100 * 1024 * 1024
ENTRY_NAMES = ("main.py", "bot.py", "app.py", "run.py", "start.py", "index.py")


# ---------- Storage: in memory (lost on restart) ----------
class Store:
    def __init__(self):
        self.mem = {}

    def list_meta(self):
        return [{k: v for k, v in d.items() if k != "data"} for _, d in sorted(self.mem.items())]

    def get(self, name, data=False):
        d = self.mem.get(name)
        if d is None:
            return None
        return dict(d) if data else {k: v for k, v in d.items() if k != "data"}

    def put(self, doc):
        self.mem[doc["_id"]] = doc

    def update(self, name, **fields):
        if name in self.mem:
            self.mem[name].update(fields)

    def delete(self, name):
        self.mem.pop(name, None)


store = Store()


# ---------- Process manager: runs each uploaded bot as its own process ----------
def _kill(p):
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except Exception:
        p.terminate()
    try:
        p.wait(8)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            p.kill()
        p.wait()


class Runner:
    def __init__(self):
        self.procs = {}
        self.started = {}
        self.crashes = {}

    def dir(self, name):
        return os.path.join(BASE, name)

    def running(self, name):
        p = self.procs.get(name)
        return p is not None and p.poll() is None

    @staticmethod
    def find_entry(root):
        for n in ENTRY_NAMES:
            if os.path.exists(os.path.join(root, n)):
                return n
        pys = [f for f in os.listdir(root) if f.endswith(".py")]
        if len(pys) == 1:
            return pys[0]
        raise ValueError("Couldn't find the main file. Name it main.py or bot.py.")

    def prepare(self, doc):
        """Unpack the upload and install its requirements (blocking: run in a thread)."""
        name = doc["_id"]
        d = self.dir(name)
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        root = d
        if doc["kind"] == "py":
            entry = "main.py"
            with open(os.path.join(d, entry), "wb") as f:
                f.write(doc["data"])
        else:
            with zipfile.ZipFile(io.BytesIO(doc["data"])) as z:
                if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
                    raise ValueError("The zip is too big when unpacked (max 100 MB).")
                z.extractall(d)
            items = [i for i in os.listdir(d) if i != "__MACOSX"]
            if len(items) == 1 and os.path.isdir(os.path.join(d, items[0])):
                root = os.path.join(d, items[0])
            entry = self.find_entry(root)
        if os.path.exists(os.path.join(root, "requirements.txt")):
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", "requirements.txt",
                 "--target", ".deps", "-q", "--disable-pip-version-check"],
                cwd=root, capture_output=True, text=True, timeout=600,
            )
            if r.returncode != 0:
                raise RuntimeError("Installing requirements.txt failed:\n" + (r.stderr or r.stdout)[-800:])
        with open(os.path.join(d, ".launch"), "w") as f:
            json.dump({"root": root, "entry": entry}, f)

    async def start(self, name):
        doc = store.get(name)
        if doc is None:
            raise ValueError("Deployment not found.")
        await self.stop(name)
        d = self.dir(name)
        launch = os.path.join(d, ".launch")
        if not os.path.exists(launch):
            await asyncio.to_thread(self.prepare, store.get(name, data=True))
        with open(launch) as f:
            L = json.load(f)
        # Clean environment: hosted bots do NOT inherit this bot's token.
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": d,
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": os.path.join(L["root"], ".deps"),
            "PORT": str(20000 + zlib.crc32(name.encode()) % 10000),
        }
        env.update(doc.get("env") or {})
        logp = os.path.join(d, "bot.log")
        if os.path.exists(logp) and os.path.getsize(logp) > 500_000:
            open(logp, "w").close()
        log = open(logp, "ab")
        p = subprocess.Popen(
            [sys.executable, L["entry"]], cwd=L["root"], env=env,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        log.close()
        self.procs[name] = p
        self.started[name] = time.time()
        store.update(name, autostart=True)

    async def stop(self, name):
        p = self.procs.pop(name, None)
        if p is not None and p.poll() is None:
            await asyncio.to_thread(_kill, p)

    def tail(self, name, n=3000):
        try:
            with open(os.path.join(self.dir(name), "bot.log"), "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - n))
                return f.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return ""

    def wipe(self, name):
        shutil.rmtree(self.dir(name), ignore_errors=True)


runner = Runner()


# ---------- Keep-alive web page (UptimeRobot visits this so Render never sleeps) ----------
class Ping(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Hosting bot is running")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def run_web():
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), Ping).serve_forever()


# ================= Telegram side =================
from telegram import BotCommand, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup, Update  # noqa: E402
from telegram.error import BadRequest  # noqa: E402
from telegram.ext import (  # noqa: E402
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters,
)

admin_f = filters.User(user_id=ADMIN_IDS)
NAME_OK = re.compile(r"[^A-Za-z0-9_-]")


def fmt(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h {sec % 3600 // 60}m"
    return f"{sec // 86400}d {sec % 86400 // 3600}h"


def main_view(first_name):
    metas = store.list_meta()
    run = sum(runner.running(m["_id"]) for m in metas)
    text = (
        f"⚡ <b>CPM HOSTING</b>\n\nWelcome, {html.escape(first_name)}!\n\n"
        f"🤖 Hosted bots: {len(metas)} ({run} running)\n\n👇 Choose an option below"
    )
    rows = [
        [Btn("📤 Upload File", callback_data="up")],
        [Btn("🤖 My Deployments", callback_data="list")],
    ]
    last = [Btn("📢 Updates Channel", url=f"https://t.me/{UPDATES_CHANNEL.lstrip('@')}")]
    if CONTACT_USERNAME:
        last.append(Btn("👤 Contact Admin", url=f"https://t.me/{CONTACT_USERNAME.lstrip('@')}"))
    rows.append(last)
    return text, Markup(rows)


def list_view():
    metas = store.list_meta()
    if not metas:
        return "🤖 <b>My Deployments</b>\n\nNothing hosted yet. Tap Upload File first.", Markup(
            [[Btn("⬅️ Back", callback_data="menu")]])
    rows = [[Btn(("🟢 " if runner.running(m["_id"]) else "🔴 ") + m["_id"], callback_data=f"d:{m['_id']}")] for m in metas]
    rows.append([Btn("⬅️ Back", callback_data="menu")])
    return "🤖 <b>My Deployments</b>\n\nTap a bot to manage it.", Markup(rows)


def dep_view(name):
    m = store.get(name)
    if m is None:
        return list_view()
    run = runner.running(name)
    status = f"🟢 Running ({fmt(time.time() - runner.started[name])})" if run else "🔴 Stopped"
    text = (
        f"🤖 <b>{html.escape(name)}</b>\n\nStatus: {status}\nFile: {html.escape(m['filename'])}\n"
        f"Variables: {len(m.get('env') or {})}\nAuto-start: {'ON' if m.get('autostart') else 'OFF'}"
    )
    toggle = Btn("⏹ Stop", callback_data=f"x:{name}") if run else Btn("▶️ Start", callback_data=f"s:{name}")
    rows = [
        [toggle, Btn("🔄 Restart", callback_data=f"r:{name}")],
        [Btn("🆕 Update code", callback_data=f"u:{name}")],
        [Btn("📜 Logs", callback_data=f"l:{name}"), Btn("⚙️ Variables", callback_data=f"e:{name}")],
        [Btn("🗑 Delete", callback_data=f"k:{name}")],
        [Btn("⬅️ Back", callback_data="list")],
    ]
    return text, Markup(rows)


async def show(q, view):
    text, kb = view
    try:
        await q.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
    except BadRequest:
        pass  # "message is not modified"


def reset_flow(ud):
    for k in ("env_for", "mode", "buf", "update_for"):
        ud.pop(k, None)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_flow(context.user_data)
    text, kb = main_view(update.effective_user.first_name or "Admin")
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def denied(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⛔ This bot is private.")


async def mybot_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_flow(context.user_data)
    text, kb = list_view()
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_flow(context.user_data)
    await update.message.reply_text("Cancelled. Send /start to open the menu.")


async def deploy_and_report(msg, name, fname, kind, data):
    """Save the code, start it, and tell the admin if the bot is online."""
    old = store.get(name)
    await runner.stop(name)
    runner.wipe(name)
    store.put({
        "_id": name, "filename": fname, "kind": kind, "data": data,
        "env": (old or {}).get("env", {}), "autostart": True, "created": time.time(),
    })
    await msg.edit_text("⚙️ Setting up and starting…")
    try:
        await runner.start(name)
    except Exception as e:
        await msg.edit_text(f"❌ Couldn't start <b>{html.escape(name)}</b>:\n<code>{html.escape(str(e)[-700:])}</code>", parse_mode="HTML")
        return
    await asyncio.sleep(5)
    kb = Markup([[Btn("📂 Open", callback_data=f"d:{name}")]])
    if runner.running(name):
        await msg.edit_text(f"✅ <b>{html.escape(name)}</b> is online 🟢", reply_markup=kb, parse_mode="HTML")
    else:
        tail = html.escape(runner.tail(name, 1500))
        await msg.edit_text(f"⚠️ <b>{html.escape(name)}</b> stopped right after starting. Last log:\n<pre>{tail}</pre>", reply_markup=kb, parse_mode="HTML")


# ----- pasted-code flow: paste -> Done -> Edit / Clear / Deploy -----
def pasted(ud):
    return "\n".join(ud.get("buf", []))


def syntax_problem(code):
    try:
        compile(code, "pasted.py", "exec")
        return None
    except SyntaxError as e:
        return f"line {e.lineno}: {e.msg}"


def pick_name(code):
    m = re.search(r"^#\s*name:\s*([A-Za-z0-9_-]+)", "\n".join(code.splitlines()[:5]), re.M)
    if m:
        return m.group(1)[:30]
    taken = {x["_id"] for x in store.list_meta()}
    n = 1
    while f"bot{n}" in taken:
        n += 1
    return f"bot{n}"


def review_view(ud):
    code = pasted(ud)
    problem = syntax_problem(code)
    syntax = "✅ OK" if not problem else "❌ " + html.escape(problem)
    text = (
        f"📄 <b>Code received</b>\n\nParts: {len(ud['buf'])} • Lines: {len(code.splitlines())} • "
        f"Size: {len(code.encode()) / 1024:.1f} KB\nName: <b>{html.escape(ud.get('update_for') or pick_name(code))}</b>\n"
        f"Syntax: {syntax}\n\nChoose an option 👇"
    )
    kb = Markup([[Btn("✏️ Edit", callback_data="pedit"), Btn("🗑 Clear", callback_data="pclear"),
                  Btn("🚀 Deploy", callback_data="pdeploy")]])
    return text, kb


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = update.message.document
    fname = d.file_name or "bot.py"
    low = fname.lower()
    if not (low.endswith(".py") or low.endswith(".zip")):
        await update.message.reply_text("❌ Please send a .py or .zip file.")
        return
    if d.file_size and d.file_size > MAX_BYTES:
        await update.message.reply_text("❌ File is too big (max 15 MB).")
        return
    msg = await update.message.reply_text("⏳ Downloading…")
    data = bytes(await (await d.get_file()).download_as_bytearray())
    kind = "py" if low.endswith(".py") else "zip"
    if kind == "py":
        try:
            compile(data, fname, "exec")
        except SyntaxError as e:
            await msg.edit_text(f"❌ Syntax error in {html.escape(fname)}, line {e.lineno}:\n<code>{html.escape(str(e.msg))}</code>\n\nFix it and send it again.", parse_mode="HTML")
            return
    else:
        try:
            zipfile.ZipFile(io.BytesIO(data)).testzip()
        except zipfile.BadZipFile:
            await msg.edit_text("❌ That zip file is broken.")
            return
    name = context.user_data.get("update_for") or NAME_OK.sub("_", os.path.splitext(fname)[0])[:30] or "bot"
    reset_flow(context.user_data)
    await deploy_and_report(msg, name, fname, kind, data)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    env_name = ud.get("env_for")
    if env_name:
        m = store.get(env_name)
        if m is None:
            ud.pop("env_for", None)
            return
        raw = update.message.text.strip()
        env = dict(m.get("env") or {})
        if raw.lower() == "clear":
            env = {}
        else:
            for line in raw.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                        env[k] = v.strip()
        store.update(env_name, env=env)
        ud.pop("env_for", None)
        try:
            await update.message.delete()  # remove secrets from the chat
        except Exception:
            pass
        await update.effective_chat.send_message(
            f"✅ Saved. {env_name} now has {len(env)} variable(s). Restart it to apply.",
            reply_markup=Markup([[Btn("🔄 Restart now", callback_data=f"r:{env_name}")], [Btn("📂 Open", callback_data=f"d:{env_name}")]]),
        )
        return

    mode = ud.get("mode")
    if mode == "paste":
        ud.setdefault("buf", []).append(update.message.text)
        lines = len(pasted(ud).splitlines())
        await update.message.reply_text(
            f"📥 Part {len(ud['buf'])} received ({lines} lines so far).\nPaste more, or press Done when everything is pasted.",
            reply_markup=Markup([[Btn("✅ Done", callback_data="done"), Btn("🗑 Clear", callback_data="pclear")]]),
        )
        return
    if mode == "edit":
        raw = update.message.text
        if "=>" not in raw:
            await update.message.reply_text("Send it like this:\nold text => new text")
            return
        old, new = [x.strip() for x in raw.split("=>", 1)]
        code = pasted(ud)
        n = code.count(old) if old else 0
        if n == 0:
            await update.message.reply_text("❌ Couldn't find that text in your code. It must match exactly.")
            return
        ud["buf"] = [code.replace(old, new)]
        ud["mode"] = "review"
        text, kb = review_view(ud)
        await update.message.reply_text(f"✏️ Changed {n} place(s).\n\n" + text, reply_markup=kb, parse_mode="HTML")
        return
    await update.message.reply_text("Send /start to open the menu.")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        await q.answer("⛔ Not authorized.", show_alert=True)
        return
    await q.answer()
    action, _, arg = q.data.partition(":")
    back = Markup([[Btn("⬅️ Back", callback_data="menu")]])

    if action in ("menu", "list", "d"):
        reset_flow(context.user_data)
    if action == "menu":
        await show(q, main_view(q.from_user.first_name or "Admin"))
    elif action == "up":
        reset_flow(context.user_data)
        context.user_data["mode"] = "paste"
        context.user_data["buf"] = []
        await show(q, ("📤 <b>Upload File</b>\n\nSend your bot's <b>.py</b> or <b>.zip</b> as a document,\n"
                       "or <b>paste the code here</b> (several messages are fine) and press Done.\n\n"
                       "• A zip needs main.py or bot.py, and may include requirements.txt.\n"
                       "• Start pasted code with <code># name: mybot</code> to choose its name.", back))
    elif action == "u":
        await show(q, (f"🆕 <b>Update {html.escape(arg)}</b>\n\nTap <b>Clear</b> to drop the old code, "
                       "then send the new one.\n\nThe current bot keeps running until you deploy the new code.",
                       Markup([[Btn("🗑 Clear", callback_data=f"uc:{arg}")], [Btn("⬅️ Back", callback_data=f"d:{arg}")]])))
    elif action == "uc":
        reset_flow(context.user_data)
        context.user_data.update({"update_for": arg, "mode": "paste", "buf": []})
        await show(q, (f"🗑 <b>Cleared.</b> Now send the update for <b>{html.escape(arg)}</b>:\n\n"
                       "• Paste the new bot code here (several messages are fine) and press Done, or\n"
                       "• Send the new bot.py as a file.",
                       Markup([[Btn("⬅️ Cancel", callback_data=f"d:{arg}")]])))
    elif action == "done":
        ud = context.user_data
        if not ud.get("buf"):
            await q.message.reply_text("Paste your code first, then press Done.")
        else:
            ud["mode"] = "review"
            await show(q, review_view(ud))
    elif action == "pedit":
        context.user_data["mode"] = "edit"
        await show(q, ("✏️ <b>Edit</b>\n\nSend a change like this:\n<code>old text => new text</code>\n\n"
                       "It replaces that text everywhere in your code. To start over, tap Clear.",
                       Markup([[Btn("⬅️ Back", callback_data="done")]])))
    elif action == "pclear":
        context.user_data["buf"] = []
        context.user_data["mode"] = "paste"
        await show(q, ("🗑 <b>Cleared.</b>\n\nPaste your bot code again (several messages are fine), then press Done.", back))
    elif action == "pdeploy":
        ud = context.user_data
        code = pasted(ud)
        if not code:
            await q.message.reply_text("Nothing to deploy. Paste your code first.")
        elif syntax_problem(code):
            await q.message.reply_text(f"❌ Fix the syntax error first ({syntax_problem(code)}). Tap Edit.")
        else:
            name = ud.get("update_for") or pick_name(code)
            reset_flow(ud)
            await deploy_and_report(q.message, name, f"{name}.py", "py", code.encode())
    elif action == "list":
        await show(q, list_view())
    elif action == "d":
        await show(q, dep_view(arg))
    elif action in ("s", "r"):
        try:
            await runner.start(arg)
        except Exception as e:
            await q.message.reply_text(f"❌ {html.escape(str(e)[-700:])}", parse_mode="HTML")
        await asyncio.sleep(3)
        await show(q, dep_view(arg))
    elif action == "x":
        store.update(arg, autostart=False)
        await runner.stop(arg)
        await show(q, dep_view(arg))
    elif action == "l":
        tail = html.escape(runner.tail(arg)) or "(no output yet)"
        await show(q, (f"📜 <b>{html.escape(arg)}</b> logs\n<pre>{tail}</pre>",
                       Markup([[Btn("🔃 Refresh", callback_data=f"l:{arg}")], [Btn("⬅️ Back", callback_data=f"d:{arg}")]])))
    elif action == "e":
        m = store.get(arg) or {}
        keys = ", ".join(sorted((m.get("env") or {}).keys())) or "none"
        context.user_data["env_for"] = arg
        await show(q, (f"⚙️ <b>{html.escape(arg)}</b> variables\nCurrent: {html.escape(keys)}\n\n"
                       "Send new ones as lines like:\n<code>BOT_TOKEN=123:abc\nOWNER_ID=12345</code>\n\n"
                       "Send <code>clear</code> to remove all, or /cancel.",
                       Markup([[Btn("⬅️ Back", callback_data=f"d:{arg}")]])))
    elif action == "k":
        await show(q, (f"🗑 Delete <b>{html.escape(arg)}</b>? This removes its files.",
                       Markup([[Btn("✅ Yes, delete", callback_data=f"K:{arg}"), Btn("❌ No", callback_data=f"d:{arg}")]])))
    elif action == "K":
        await runner.stop(arg)
        runner.wipe(arg)
        store.delete(arg)
        await show(q, list_view())


# ---------- Background: restart bots after a reboot, and revive crashed ones ----------
async def background(app):
    for m in store.list_meta():
        if m.get("autostart"):
            try:
                await runner.start(m["_id"])
            except Exception as e:
                print("boot start failed:", m["_id"], e, flush=True)
    while True:
        await asyncio.sleep(30)
        try:
            for m in store.list_meta():
                n = m["_id"]
                if not m.get("autostart") or runner.running(n):
                    continue
                now = time.time()
                hist = [t for t in runner.crashes.get(n, []) if now - t < 600] + [now]
                runner.crashes[n] = hist
                if len(hist) >= 5:
                    store.update(n, autostart=False)
                    for a in ADMIN_IDS:
                        try:
                            await app.bot.send_message(a, f"🛑 {n} kept crashing and was stopped. Check its logs.")
                        except Exception:
                            pass
                else:
                    try:
                        await runner.start(n)
                    except Exception as e:
                        print("restart failed:", n, e, flush=True)
        except Exception as e:
            print("watchdog error:", e, flush=True)


async def post_init(app):
    try:
        await app.bot.set_my_commands([BotCommand("start", "Open the hosting menu"), BotCommand("mybot", "My hosted bots")])
    except Exception:
        pass
    app.create_task(background(app))


def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler(["start", "menu"], start_cmd, filters=admin_f & private))
    app.add_handler(CommandHandler("mybot", mybot_cmd, filters=admin_f & private))
    app.add_handler(CommandHandler("cancel", cancel_cmd, filters=admin_f & private))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(admin_f & private & filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(admin_f & private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(~admin_f & private, denied))
    app.run_polling()


if __name__ == "__main__":
    main()
