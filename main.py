"""
main.py - Site Saver (PySide6 GUI that saves fully rendered pages + assets, like Ctrl+S "Webpage, Complete").

Install:  pip install -r requirements.txt
          playwright install chromium

Run:      python main.py

Logging in: click "Log in…", sign in yourself in the browser that opens, then close it.
The session is kept in ~/.save_site_profile. That folder holds your cookies: treat it like a password.
"""
import hashlib, mimetypes, os, re, shutil, sys
from html import escape as html_escape
from urllib.parse import urlparse, urljoin, unquote

from PySide6.QtCore import QObject, QSettings, QThread, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QTextEdit, QVBoxLayout, QWidget,
)

SCROLL_STEP = 500
SCROLL_PAUSE = 250
MAX_STEPS = 400
TEXT_TYPES = ("text/css",)
FILE_TYPES = [("html", "HTML"), ("css", "CSS"), ("js", "JS"), ("image", "Images"),
              ("font", "Fonts"), ("media", "Video / Audio"), ("other", "Other")]
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".save_site_profile")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(SCRIPT_DIR, "saved")


class Cancelled(Exception):
    pass


# ----------------------------------------------------------------------------- core logic
def page_filename(url):
    u = urlparse(url)
    p = u.path.strip("/")
    name = p.replace("/", "_") if p else "index"
    if name.endswith(".html"):
        name = name[:-5]
    if u.query:  # e.g. profile.php?id=1 and ?id=2 must not overwrite each other
        name += "-" + hashlib.md5(u.query.encode()).hexdigest()[:6]
    return name[:120] + ".html"


def asset_filename(url, content_type):
    u = urlparse(url)
    base = os.path.basename(unquote(u.path)) or "file"
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    root, ext = os.path.splitext(base)
    if not ext:
        ext = mimetypes.guess_extension((content_type or "").split(";")[0].strip()) or ""
    h = hashlib.md5(url.split("#")[0].encode()).hexdigest()[:6]
    return f"{root[:60]}-{h}{ext}"


def file_kind(resource_type, content_type, url):
    """Sort a downloaded file into one of the FILE_TYPES keys."""
    ctype = (content_type or "").split(";")[0].strip().lower()
    ext = os.path.splitext(urlparse(url).path)[1].lower()
    if resource_type == "stylesheet" or ctype == "text/css" or ext == ".css":
        return "css"
    if resource_type == "script" or "javascript" in ctype or ext in (".js", ".mjs"):
        return "js"
    if resource_type == "image" or ctype.startswith("image/"):
        return "image"
    if resource_type == "font" or ctype.startswith("font/") or ext in (".woff", ".woff2", ".ttf", ".otf"):
        return "font"
    if resource_type == "media" or ctype.startswith(("video/", "audio/")):
        return "media"
    return "other"


def auto_scroll(pg, log, check):
    for _ in range(MAX_STEPS):
        check()
        done = pg.evaluate("""(step) => {
            window.scrollBy(0, step);
            const h = Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
            return window.scrollY + window.innerHeight >= h - 2;
        }""", SCROLL_STEP)
        pg.wait_for_timeout(SCROLL_PAUSE)
        if done:
            pg.wait_for_timeout(500)
            grew = pg.evaluate("window.scrollY + window.innerHeight < Math.max(document.body.scrollHeight, document.documentElement.scrollHeight) - 2")
            if not grew:
                break
    pg.evaluate("document.querySelectorAll('img[loading=lazy]').forEach(i => { i.loading = 'eager'; })")
    try:
        pg.wait_for_function("[...document.images].every(i => i.complete)", timeout=15000)
    except Exception:
        log("   (some images did not finish loading)")
    pg.wait_for_timeout(600)
    pg.evaluate("window.scrollTo(0, 0)")
    pg.wait_for_timeout(500)


def settle(pg):
    """Wait for the network to go quiet, but don't fail on sites that never stop (Facebook etc.)."""
    try:
        pg.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass


def rewrite(text, mapping, prefix):
    for url in sorted(mapping, key=len, reverse=True):
        local = prefix + mapping[url]
        u = urlparse(url)
        q = ("?" + u.query) if u.query else ""
        for v in {url, url.replace("&", "&amp;")}:
            text = text.replace(v, local)
        for v in ("//" + u.netloc + u.path + q, u.path + q):
            if len(v) > 1:
                text = re.sub(r"(?<=[\"'(\s,])" + re.escape(v), lambda m: local, text)
    return text


def login_session(url, log, is_cancelled):
    """Open a visible browser on the saved profile and wait until the user is done."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(PROFILE_DIR, headless=False, no_viewport=True)
        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            pg.goto(url, timeout=60000)
        except Exception as e:
            log(f"   (page load: {e})")
        log("Log in in the browser window, then close it (or click 'Stop').")
        try:
            while ctx.pages and not is_cancelled():
                ctx.pages[0].wait_for_timeout(300)
        except Exception:
            pass  # window was closed
        try:
            ctx.close()
        except Exception:
            pass
    log("Login session saved.")


def save_sites(urls, out, types, mobile, strip_js, show, do_zip, keep, log, is_cancelled):
    from playwright.sync_api import sync_playwright

    def check():
        if is_cancelled():
            raise Cancelled()

    assets_dir = os.path.join(out, "assets")
    os.makedirs(out, exist_ok=True)
    mapping = {}
    css_files = {}

    with sync_playwright() as p:
        vp = {"width": 390, "height": 844} if mobile else {"width": 1440, "height": 900}
        ctx = p.chromium.launch_persistent_context(
            PROFILE_DIR, headless=not show, viewport=vp,
            device_scale_factor=2 if mobile else 1, is_mobile=mobile, has_touch=mobile,
            service_workers="block")  # otherwise some assets never show up as responses
        try:
            for i, url in enumerate(urls, 1):
                check()
                log(f"[{i}/{len(urls)}] -> {url}")
                pg = ctx.new_page()
                captured = {}

                def on_response(r):
                    try:
                        if r.request.resource_type not in ("stylesheet", "script", "image", "font", "media", "other"):
                            return
                        if r.status != 200 or r.url.startswith("data:"):
                            return
                        ctype = r.headers.get("content-type", "")
                        if file_kind(r.request.resource_type, ctype, r.url) in types:
                            captured[r.url] = (r.body(), ctype)
                    except Exception:
                        pass
                pg.on("response", on_response)

                try:
                    pg.goto(url, wait_until="load", timeout=60000)
                    settle(pg)
                    pg.wait_for_timeout(1500)
                    auto_scroll(pg, log, check)
                    settle(pg)
                    html = pg.content()
                    page_url = pg.url
                    if re.search(r"/(login|checkpoint)\b", urlparse(page_url).path):
                        log("   !! landed on a login/checkpoint page. Use 'Log in…' first.")
                except Cancelled:
                    raise
                except Exception as e:
                    log(f"   !! failed: {e}")
                    pg.close()
                    continue
                pg.close()

                for aurl, (body, ctype) in captured.items():
                    if aurl == page_url or aurl in mapping:
                        continue
                    fn = asset_filename(aurl, ctype)
                    os.makedirs(assets_dir, exist_ok=True)
                    with open(os.path.join(assets_dir, fn), "wb") as f:
                        f.write(body)
                    mapping[aurl] = fn
                    if ctype.startswith(TEXT_TYPES) or fn.endswith(".css"):
                        css_files[fn] = (aurl, body.decode("utf-8", "ignore"))

                if "html" not in types:
                    log(f"   got {len(captured)} matching files")
                    continue

                def absolutize(m):
                    attr, q, val = m.group(1), m.group(2), m.group(3)
                    if val.startswith(("data:", "#", "mailto:", "tel:", "javascript:", "http", "blob:")):
                        return m.group(0)
                    return f"{attr}={q}{urljoin(page_url, val)}{q}"
                html = re.sub(r'\b(src|href|poster)=(["\'])([^"\']*)\2', absolutize, html)

                if strip_js:
                    html = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
                    html = re.sub(r"<link[^>]+rel=[\"']modulepreload[\"'][^>]*>", "", html, flags=re.I)
                html = re.sub(r'\s(integrity|crossorigin)=(["\'])[^"\']*\2', "", html)

                html = rewrite(html, mapping, "assets/")
                out_path = os.path.join(out, page_filename(url))
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(html)
                log(f"   saved {out_path} (+ {len(captured)} files)")
        finally:
            ctx.close()

    for fn, (aurl, text) in css_files.items():
        def absurl(m):
            val = m.group(2).strip()
            if val.startswith(("data:", "#")):
                return m.group(0)
            return f"url({m.group(1)}{urljoin(aurl, val)}{m.group(1)})"
        text = re.sub(r"url\((['\"]?)([^)'\"]+)\1\)", absurl, text)
        text = rewrite(text, mapping, "")
        with open(os.path.join(assets_dir, fn), "w", encoding="utf-8") as f:
            f.write(text)

    log(f"\nDone. {len(mapping)} assets in {assets_dir}")

    result = out
    if do_zip:
        zip_path = shutil.make_archive(out.rstrip("/\\"), "zip", root_dir=out)
        log(f"Zipped -> {zip_path}")
        result = zip_path
        if not keep:
            shutil.rmtree(out)
            log(f"Removed folder {out}")
    return result


# ----------------------------------------------------------------------------- theme
STYLE = """
* { font-family: "Inter", "Segoe UI", "Ubuntu", "Noto Sans", sans-serif; font-size: 13px; }
QWidget { background: #0f1115; color: #e6e8ee; }
QLabel { background: transparent; }
QLabel#title { font-size: 26px; font-weight: 700; color: #ffffff; }
QLabel#subtitle { color: #8b93a7; font-size: 13px; }
QLabel#section { font-size: 11px; font-weight: 700; color: #8b93a7; letter-spacing: 1px; }
QLabel#muted { color: #6b7389; font-size: 12px; }
QLabel#count { color: #a5b4fc; font-size: 12px; font-weight: 600; }

QFrame#card { background: #171a21; border: 1px solid #242936; border-radius: 12px; }

QPlainTextEdit, QLineEdit {
    background: #0f1115; border: 1px solid #2a3040; border-radius: 8px;
    padding: 8px 10px; selection-background-color: #4f46e5;
}
QPlainTextEdit:focus, QLineEdit:focus { border: 1px solid #6366f1; }
QTextEdit#log {
    background: #0b0d11; border: 1px solid #242936; border-radius: 8px; padding: 8px 10px;
    font-family: "JetBrains Mono", "Fira Code", "DejaVu Sans Mono", monospace; font-size: 12px;
}

QPushButton {
    background: #222735; border: 1px solid #2f3547; border-radius: 8px; padding: 8px 14px; color: #e6e8ee;
}
QPushButton:hover { background: #2a3042; border-color: #3a4157; }
QPushButton:pressed { background: #1c2030; }
QPushButton:disabled { color: #5b6278; background: #1a1e29; border-color: #222735; }
QPushButton#primary {
    background: #6366f1; border: none; color: #ffffff; font-weight: 600; padding: 11px 22px;
}
QPushButton#primary:hover { background: #7578f5; }
QPushButton#primary:pressed { background: #5558e6; }
QPushButton#primary:disabled { background: #2b2e55; color: #7b7fb0; }
QPushButton#danger { color: #f87171; }
QPushButton#danger:hover { background: #2d1f26; border-color: #5b2a33; }
QPushButton#link { background: transparent; border: none; color: #8b93a7; padding: 4px 8px; }
QPushButton#link:hover { color: #e6e8ee; }

QCheckBox { background: transparent; spacing: 10px; color: #d5d9e5; }
QCheckBox::indicator {
    width: 16px; height: 16px; border-radius: 4px; border: 1px solid #3a4157; background: #0f1115;
}
QCheckBox::indicator:hover { border-color: #6366f1; }
QCheckBox::indicator:checked { background: #6366f1; border-color: #6366f1; }
QCheckBox:disabled { color: #5b6278; }

QCheckBox#chip {
    background: #1a1e29; border: 1px solid #2f3547; border-radius: 15px;
    padding: 6px 14px; color: #aab1c5; spacing: 0px;
}
QCheckBox#chip::indicator { width: 0px; height: 0px; border: none; }
QCheckBox#chip:hover { border-color: #4a5170; }
QCheckBox#chip:checked { background: #23265a; border: 1px solid #6366f1; color: #e0e2ff; }

QProgressBar { background: #1a1e29; border: none; border-radius: 3px; max-height: 6px; min-height: 6px; color: transparent; }
QProgressBar::chunk { background: #6366f1; border-radius: 3px; }

QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #2f3547; border-radius: 4px; min-height: 24px; }
QScrollBar::handle:vertical:hover { background: #3d445c; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }

QToolTip { background: #222735; color: #e6e8ee; border: 1px solid #2f3547; padding: 4px 8px; }
"""


def make_card(title, extras=()):
    frame = QFrame()
    frame.setObjectName("card")
    v = QVBoxLayout(frame)
    v.setContentsMargins(16, 14, 16, 16)
    v.setSpacing(10)
    head = QHBoxLayout()
    label = QLabel(title.upper())
    label.setObjectName("section")
    head.addWidget(label)
    head.addStretch()
    for w in extras:
        head.addWidget(w)
    v.addLayout(head)
    return frame, v


# ----------------------------------------------------------------------------- GUI
class Worker(QObject):
    log = Signal(str)
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, job, **opts):
        super().__init__()
        self.job = job
        self.opts = opts
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            result = self.job(log=self.log.emit, is_cancelled=lambda: self._cancel, **self.opts)
            self.done.emit(result or "")
        except Cancelled:
            self.failed.emit("Cancelled.")
        except Exception as e:
            self.failed.emit(f"Error: {e}")


class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Site Saver")
        self.resize(860, 820)
        self.setMinimumSize(720, 700)
        self.settings = QSettings("save_site_gui", "save_site_gui")
        self.thread = None
        self.worker = None
        self.result_path = None

        root = QVBoxLayout(self)
        root.setContentsMargins(26, 22, 26, 20)
        root.setSpacing(14)

        # --- header
        title = QLabel("Site Saver")
        title.setObjectName("title")
        subtitle = QLabel("Save fully rendered pages with every asset, ready to open offline.")
        subtitle.setObjectName("subtitle")
        root.addWidget(title)
        root.addWidget(subtitle)
        root.addSpacing(4)

        # --- URLs card
        self.url_count = QLabel("0 URLs")
        self.url_count.setObjectName("count")
        card, v = make_card("Pages to save", [self.url_count])
        self.urls = QPlainTextEdit()
        self.urls.setPlaceholderText("https://example.com/\nhttps://example.com/about")
        self.urls.setPlainText(self.settings.value("urls", ""))
        self.urls.textChanged.connect(self.update_count)
        v.addWidget(self.urls, 1)
        row = QHBoxLayout()
        load_btn = QPushButton("Load from .txt…")
        load_btn.clicked.connect(self.load_file)
        row.addWidget(load_btn)
        row.addStretch()
        self.login_btn = QPushButton("Log in…")
        self.login_btn.clicked.connect(self.login)
        self.logout_btn = QPushButton("Forget logins")
        self.logout_btn.setObjectName("danger")
        self.logout_btn.clicked.connect(self.forget_logins)
        row.addWidget(self.login_btn)
        row.addWidget(self.logout_btn)
        v.addLayout(row)
        root.addWidget(card, 2)

        # --- output card
        card, v = make_card("Output folder")
        row = QHBoxLayout()
        saved_out = self.settings.value("out", DEFAULT_OUT)
        if os.path.basename(os.path.normpath(saved_out)) == "saved_site":  # old default, migrate
            saved_out = DEFAULT_OUT
        self.out = QLineEdit(saved_out)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self.pick_out)
        row.addWidget(self.out, 1)
        row.addWidget(browse)
        v.addLayout(row)
        root.addWidget(card)

        # --- file types card
        all_btn = QPushButton("All")
        none_btn = QPushButton("None")
        for btn, state in ((all_btn, True), (none_btn, False)):
            btn.setObjectName("link")
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _=False, s=state: [c.setChecked(s) for c in self.types.values()])
        card, v = make_card("File types", [all_btn, none_btn])
        row = QHBoxLayout()
        row.setSpacing(8)
        saved = self.settings.value("types", ",".join(k for k, _ in FILE_TYPES)).split(",")
        self.types = {}
        for key, label in FILE_TYPES:
            cb = QCheckBox(label)
            cb.setObjectName("chip")
            cb.setCursor(Qt.PointingHandCursor)
            cb.setChecked(key in saved)
            self.types[key] = cb
            row.addWidget(cb)
        row.addStretch()
        v.addLayout(row)
        root.addWidget(card)

        # --- options card
        card, v = make_card("Options")
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(10)
        self.mobile = QCheckBox("Mobile viewport (390×844)")
        self.strip_js = QCheckBox("Strip JavaScript (frozen snapshot)")
        self.show_browser = QCheckBox("Show browser while working")
        self.zip = QCheckBox("Pack into a .zip")
        self.keep = QCheckBox("Keep the folder after zipping")
        opts = [(self.mobile, "mobile", False), (self.strip_js, "strip_js", False),
                (self.show_browser, "show", False), (self.zip, "zip", False),
                (self.keep, "keep", False)]
        for n, (cb, key, default) in enumerate(opts):
            cb.setChecked(self.settings.value(key, default, type=bool))
            cb.setCursor(Qt.PointingHandCursor)
            grid.addWidget(cb, n // 2, n % 2)
        self.strip_js.setToolTip("Removes <script> tags so the saved page opens fine from file://")
        self.zip.setToolTip("Zipping deletes the folder unless you keep it")
        self.zip.toggled.connect(self.keep.setEnabled)
        self.keep.setEnabled(self.zip.isChecked())
        v.addLayout(grid)
        root.addWidget(card)

        # --- actions
        row = QHBoxLayout()
        row.setSpacing(10)
        self.start_btn = QPushButton("Save site")
        self.start_btn.setObjectName("primary")
        self.start_btn.setCursor(Qt.PointingHandCursor)
        self.start_btn.clicked.connect(self.start)
        self.cancel_btn = QPushButton("Stop")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel)
        self.open_btn = QPushButton("Open result folder")
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self.open_result)
        row.addWidget(self.start_btn)
        row.addWidget(self.cancel_btn)
        row.addStretch()
        row.addWidget(self.open_btn)
        root.addLayout(row)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        root.addWidget(self.progress)

        # --- activity log
        card, v = make_card("Activity")
        self.logbox = QTextEdit()
        self.logbox.setObjectName("log")
        self.logbox.setReadOnly(True)
        v.addWidget(self.logbox, 1)
        tip = QLabel("Preview a result:  cd <folder> && python3 -m http.server 8000")
        tip.setObjectName("muted")
        v.addWidget(tip)
        root.addWidget(card, 3)

        self.update_count()

    # --- helpers
    def update_count(self):
        n = len(self.url_list())
        self.url_count.setText(f"{n} URL{'s' if n != 1 else ''}")

    def url_list(self):
        urls = [l.strip() for l in self.urls.toPlainText().splitlines() if l.strip() and not l.startswith("#")]
        return [u if re.match(r"^https?://", u) else "https://" + u for u in urls]

    def log(self, msg):
        m = re.match(r"\[(\d+)/(\d+)\]", msg)
        if m:
            i, n = int(m.group(1)), int(m.group(2))
            self.progress.setRange(0, n)
            self.progress.setValue(i - 1)
        for line in str(msg).split("\n"):
            if not line.strip():
                continue
            low = line.strip().lower()
            if "!!" in line or low.startswith("error") or "chromium isn't installed" in low or low == "cancelled.":
                color, weight = "#f87171", "400"
            elif re.match(r"\[\d+/\d+\]", line):
                color, weight = "#a5b4fc", "600"
            elif low.startswith(("saved", "done", "✔", "zipped", "login session saved")):
                color, weight = "#4ade80", "400"
            else:
                color, weight = "#aab1c5", "400"
            self.logbox.append(
                f'<span style="color:{color}; font-weight:{weight}; white-space:pre;">{html_escape(line)}</span>')

    def load_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pick a URL list", "", "Text files (*.txt);;All files (*)")
        if path:
            with open(path, encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]
            existing = self.urls.toPlainText().strip()
            self.urls.setPlainText((existing + "\n" if existing else "") + "\n".join(lines))

    def pick_out(self):
        d = QFileDialog.getExistingDirectory(self, "Output folder", self.out.text())
        if d:
            self.out.setText(d)

    def selected_types(self):
        return [k for k, cb in self.types.items() if cb.isChecked()]

    def save_settings(self):
        s = self.settings
        s.setValue("urls", self.urls.toPlainText())
        s.setValue("out", self.out.text())
        s.setValue("types", ",".join(self.selected_types()))
        s.setValue("mobile", self.mobile.isChecked())
        s.setValue("strip_js", self.strip_js.isChecked())
        s.setValue("show", self.show_browser.isChecked())
        s.setValue("zip", self.zip.isChecked())
        s.setValue("keep", self.keep.isChecked())

    def set_running(self, running):
        self.start_btn.setEnabled(not running)
        self.start_btn.setText("Working…" if running else "Save site")
        self.login_btn.setEnabled(not running)
        self.logout_btn.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        if running:
            self.open_btn.setEnabled(False)
            self.progress.setRange(0, 0)  # busy until the first [i/n] line arrives
        else:
            self.progress.setRange(0, 1)
            self.progress.setValue(0)

    def run_job(self, job, **opts):
        self.set_running(True)
        self.thread = QThread()
        self.worker = Worker(job, **opts)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.log.connect(self.log)
        self.worker.done.connect(self.on_done)
        self.worker.failed.connect(self.on_failed)
        for sig in (self.worker.done, self.worker.failed):
            sig.connect(self.thread.quit)
        self.thread.finished.connect(lambda: self.set_running(False))
        self.thread.start()

    # --- actions
    def login(self):
        url, ok = QInputDialog.getText(self, "Log in", "Site to log in to:",
                                       QLineEdit.Normal, "https://www.facebook.com/")
        url = url.strip()
        if not ok or not url:
            return
        if not re.match(r"^https?://", url):
            url = "https://" + url
        self.logbox.clear()
        self.run_job(login_session, url=url)

    def forget_logins(self):
        answer = QMessageBox.question(self, "Forget logins",
                                      "Delete all saved cookies and sign-ins for this app?")
        if answer == QMessageBox.Yes:
            try:
                if os.path.isdir(PROFILE_DIR):
                    shutil.rmtree(PROFILE_DIR)
                self.log("Saved logins deleted.")
            except OSError as e:
                self.log(f"Could not delete the profile: {e}")

    def start(self):
        urls = self.url_list()
        if not urls:
            QMessageBox.warning(self, "No URLs", "Add at least one URL.")
            return
        types = self.selected_types()
        if not types:
            QMessageBox.warning(self, "No file types", "Pick at least one file type.")
            return
        out = self.out.text().strip() or DEFAULT_OUT
        self.save_settings()
        self.logbox.clear()
        self.run_job(save_sites, urls=urls, out=out, types=types, mobile=self.mobile.isChecked(),
                     strip_js=self.strip_js.isChecked(), show=self.show_browser.isChecked(),
                     do_zip=self.zip.isChecked(), keep=self.keep.isChecked())

    def cancel(self):
        if self.worker:
            self.worker.cancel()
            self.log("Stopping…")

    def on_done(self, result):
        if result:
            self.result_path = result
            self.open_btn.setEnabled(True)
        self.log("✔ Finished.")

    def on_failed(self, msg):
        self.log(msg)
        if "playwright install" in msg or "Executable doesn't exist" in msg:
            self.log("Looks like Chromium isn't installed. Run:  playwright install chromium")

    def open_result(self):
        if self.result_path:
            folder = self.result_path if os.path.isdir(self.result_path) else os.path.dirname(self.result_path)
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(folder)))

    def closeEvent(self, e):
        self.save_settings()
        if self.thread and self.thread.isRunning():
            self.worker.cancel()
            self.thread.quit()
            self.thread.wait(5000)
        super().closeEvent(e)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    w = Window()
    w.show()
    sys.exit(app.exec())




git init
git add .
git commit -m "Initial commit"
git branch -M main
git remote add origin https://github.com/JDLFDRGN/Site-Saver.git
git push -u origin main