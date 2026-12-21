"""
main.py - Site Saver (PySide6 GUI that saves fully rendered pages + assets, like Ctrl+S "Webpage, Complete").

Install:  pip install -r requirements.txt
          playwright install chromium

Run:      python main.py

Logging in: click "Log in…", sign in yourself in the browser that opens, then close it.
The session is kept in ~/.save_site_profile. That folder holds your cookies: treat it like a password.
"""
import datetime, functools, hashlib, json, mimetypes, os, re, shutil, sys, tempfile, threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from html import escape as html_escape, unescape as html_unescape
from urllib.parse import urlparse, urljoin, unquote, quote

from PySide6.QtCore import QObject, QPointF, QRectF, QSettings, QSize, QThread, QUrl, Qt, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontDatabase, QIcon, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QMessageBox, QListWidget, QListWidgetItem, QMenu, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSplitter,
    QStackedWidget, QTabWidget, QTextEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

try:  # the built-in preview needs QtWebEngine; without it we fall back to the system browser
    from PySide6.QtWebEngineWidgets import QWebEngineView
except ImportError:
    QWebEngineView = None

SCROLL_STEP = 500
SCROLL_PAUSE = 250
MAX_STEPS = 400
FILE_TYPES = [("html", "HTML"), ("css", "CSS"), ("js", "JS"), ("image", "Images"),
              ("font", "Fonts"), ("media", "Video / Audio"), ("other", "Other")]
# file_kind() returns the key above; this is the folder name inside assets/ for each
KIND_DIRS = {"css": "css", "js": "js", "image": "images", "font": "fonts", "media": "media", "other": "other"}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
SOCIAL_RE = re.compile(r"^https?://([\w-]+\.)*(facebook|instagram|linkedin|twitter|x|tiktok|youtube)\.com/", re.I)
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
    if (resource_type == "media" or ctype.startswith(("video/", "audio/"))
            or ext in (".mp4", ".webm", ".mov", ".m4v", ".mp3", ".m4a", ".ogg", ".wav", ".aac", ".flac")):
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


def site_folder(url):
    """Folder name for a website: its host, e.g. 'example.com'."""
    host = re.sub(r"^www\.", "", urlparse(url).netloc.lower())
    return re.sub(r"[^a-z0-9.-]", "_", host).strip(".") or "site"


def save_sites(urls, out, project, types, mobile, strip_js, show, do_zip, log, is_cancelled):
    from playwright.sync_api import sync_playwright

    def check():
        if is_cancelled():
            raise Cancelled()

    os.makedirs(out, exist_ok=True)
    hosts = []
    for u in urls:
        h = site_folder(u)
        if h not in hosts:
            hosts.append(h)
    projects_dir = os.path.join(out, "projects")  # all project folders live here, zips live in out/zips
    group = os.path.join(projects_dir, project) if project and len(hosts) > 1 else projects_dir

    def folder_for(host):
        # one website: the project folder IS the site (named after the project, or the domain if no name)
        # several websites in one run: one folder per domain, inside the project folder
        if len(hosts) == 1:
            return os.path.join(projects_dir, project or host)
        return os.path.join(group, host)

    sites = {}  # host -> state

    def site_for(url):
        key = site_folder(url)
        if key not in sites:
            sdir = folder_for(key)
            sites[key] = {"dir": sdir, "assets": os.path.join(sdir, "assets"),
                          "mapping": {}, "css": {}, "pages": []}
        return sites[key]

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
                site = site_for(url)
                mapping, assets_dir = site["mapping"], site["assets"]
                pg = ctx.new_page()
                captured = {}

                def on_response(r):
                    try:
                        if r.request.resource_type not in ("stylesheet", "script", "image", "font", "media", "other"):
                            return
                        if r.status != 200 or r.url.startswith("data:"):
                            return
                        ctype = r.headers.get("content-type", "")
                        kind = file_kind(r.request.resource_type, ctype, r.url)
                        if kind in types:
                            captured[r.url] = (r.body(), ctype, kind)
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
                    links = pg.eval_on_selector_all("a[href]", "els => els.map(a => a.href)")
                    emails = set(EMAIL_RE.findall(html_unescape(html)))
                    emails |= {unquote(l[7:].split("?")[0]) for l in links if l.lower().startswith("mailto:")}
                    emails = {e for e in emails if e and not e.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"))}
                    socials = {l for l in links if SOCIAL_RE.match(l)}
                    log(f"   emails: {', '.join(sorted(emails)) or 'none'}")
                    log(f"   socials: {', '.join(sorted(socials)) or 'none'}")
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

                for aurl, (body, ctype, kind) in captured.items():
                    if aurl == page_url or aurl in mapping:
                        continue
                    rel = KIND_DIRS[kind] + "/" + asset_filename(aurl, ctype)  # e.g. images/logo-a1b2c3.png
                    os.makedirs(os.path.join(assets_dir, KIND_DIRS[kind]), exist_ok=True)
                    with open(os.path.join(assets_dir, rel), "wb") as f:
                        f.write(body)
                    mapping[aurl] = rel
                    if kind == "css":
                        site["css"][rel] = (aurl, body.decode("utf-8", "ignore"))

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

                html = rewrite(html, mapping, "../assets/")  # pages live in pages/, assets are one level up
                os.makedirs(os.path.join(site["dir"], "pages"), exist_ok=True)
                name = page_filename(url)
                out_path = os.path.join(site["dir"], "pages", name)
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(html)
                site["pages"].append((url, "pages/" + name))
                log(f"   saved {out_path} (+ {len(captured)} files)")
        finally:
            ctx.close()

    total = 0
    for site in sites.values():
        mapping = site["mapping"]
        total += len(mapping)
        for rel, (aurl, text) in site["css"].items():
            def absurl(m):
                val = m.group(2).strip()
                if val.startswith(("data:", "#")):
                    return m.group(0)
                return f"url({m.group(1)}{urljoin(aurl, val)}{m.group(1)})"
            text = re.sub(r"url\((['\"]?)([^)'\"]+)\1\)", absurl, text)
            text = rewrite(text, mapping, "../")  # css lives in assets/css/, so step up to reach the other folders
            with open(os.path.join(site["assets"], rel), "w", encoding="utf-8") as f:
                f.write(text)
        if site["pages"]:  # list of this site's pages
            items = "\n".join(f'<li><a href="{html_escape(p)}">{html_escape(u)}</a></li>' for u, p in site["pages"])
            with open(os.path.join(site["dir"], "index.html"), "w", encoding="utf-8") as f:
                f.write(f"<!doctype html><meta charset=utf-8><title>Saved pages</title>\n<h1>Saved pages</h1>\n<ul>\n{items}\n</ul>\n")

    done = [s for s in sites.values() if s["pages"]]
    if len(hosts) > 1 and done:  # start page listing the websites in this project
        items = "\n".join(
            f'<li><a href="{html_escape(os.path.basename(s["dir"]))}/index.html">{html_escape(os.path.basename(s["dir"]))}</a>'
            f' ({len(s["pages"])} pages)</li>' for s in done)
        os.makedirs(group, exist_ok=True)
        with open(os.path.join(group, "index.html"), "w", encoding="utf-8") as f:
            f.write(f"<!doctype html><meta charset=utf-8><title>Saved sites</title>\n<h1>Saved sites</h1>\n<ul>\n{items}\n</ul>\n")

    log(f"\nDone. {total} assets from {len(sites)} site{'s' if len(sites) != 1 else ''}")

    if do_zip:  # one zip per website, all collected in <location>/zips/
        os.makedirs(os.path.join(out, "zips"), exist_ok=True)
        for s in done:
            label = os.path.basename(s["dir"])
            if len(hosts) > 1 and project:
                label = f"{project}_{label}"  # keeps two projects with the same domain apart
            zip_path = shutil.make_archive(os.path.join(out, "zips", label), "zip",
                                           root_dir=os.path.dirname(s["dir"]), base_dir=os.path.basename(s["dir"]))
            log(f"Zipped -> {zip_path}")
    opened = group if len(hosts) > 1 else (done[0]["dir"] if done else projects_dir)
    return {"root": out, "open": opened, "sites": [s["dir"] for s in done]}


# ----------------------------------------------------------------------------- theme
def human_size(path):
    n = os.path.getsize(path)
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def find_sites(location):
    """Every saved website under <location>/projects (a project folder, or the domain folders inside one)."""
    base = os.path.join(location, "projects")

    def has_pages(d):
        p = os.path.join(d, "pages")
        return os.path.isdir(p) and any(f.endswith(".html") for f in os.listdir(p))

    found = []
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        d = os.path.join(base, name)
        if not os.path.isdir(d):
            continue
        if has_pages(d):
            found.append(d)
        else:
            found += [os.path.join(d, sub) for sub in sorted(os.listdir(d)) if has_pages(os.path.join(d, sub))]
    return found


def disk_projects(location):
    """Projects already in <location>/projects, rebuilt from the index.html each one has (it lists the original URLs)."""
    base = os.path.join(location, "projects")
    out = []
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        d = os.path.join(base, name)
        if not os.path.isdir(d):
            continue
        dirs = [d] if os.path.isdir(os.path.join(d, "pages")) else \
            [os.path.join(d, x) for x in sorted(os.listdir(d)) if os.path.isdir(os.path.join(d, x, "pages"))]
        urls = []
        for sd in dirs:
            try:
                with open(os.path.join(sd, "index.html"), encoding="utf-8") as f:
                    urls += [html_unescape(u) for u in re.findall(r'<li><a href="[^"]*">([^<]*)</a>', f.read())]
            except OSError:
                pass
        if urls:
            when = datetime.datetime.fromtimestamp(os.path.getmtime(d)).strftime("%b %d %H:%M")
            out.append({"name": name, "label": name, "urls": urls, "location": location, "when": when,
                        "mtime": os.path.getmtime(d)})
    return sorted(out, key=lambda e: e["mtime"], reverse=True)


def make_check_icons():
    """Draw the checkbox images ourselves. A styled indicator has no tick unless we give it one."""
    d = os.path.join(tempfile.gettempdir(), "site_saver_icons")
    os.makedirs(d, exist_ok=True)
    looks = {  # name: (border, fill, tick or None)
        "off": ("#7b7f87", "#1e1f22", None),
        "on": ("#3574f0", "#3574f0", "#ffffff"),
        "off_dis": ("#4a4d52", "#26272a", None),
        "on_dis": ("#4a4d52", "#3a3d41", "#7b7f87"),
    }
    paths = {}
    for name, (border, fill, tick) in looks.items():
        pm = QPixmap(16, 16)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(border), 1))
        p.setBrush(QColor(fill))
        p.drawRoundedRect(QRectF(0.5, 0.5, 15, 15), 3, 3)
        if tick:
            pen = QPen(QColor(tick), 2)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawPolyline([QPointF(4, 8.5), QPointF(7, 11.5), QPointF(12, 5)])
        p.end()
        path = os.path.join(d, name + ".png")
        pm.save(path)
        paths[name] = path.replace("\\", "/")
    return paths


def apply_theme(app):
    app.setStyle("Fusion")
    pal = QPalette()
    for role, color in (
        (QPalette.Window, "#2b2d30"), (QPalette.WindowText, "#dfe1e5"),
        (QPalette.Base, "#1e1f22"), (QPalette.AlternateBase, "#2b2d30"),
        (QPalette.Text, "#dfe1e5"), (QPalette.Button, "#3c3f43"),
        (QPalette.ButtonText, "#dfe1e5"), (QPalette.Highlight, "#3574f0"),
        (QPalette.HighlightedText, "#ffffff"), (QPalette.PlaceholderText, "#6f737a"),
        (QPalette.ToolTipBase, "#3c3f43"), (QPalette.ToolTipText, "#dfe1e5"),
    ):
        pal.setColor(role, QColor(color))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor("#6f737a"))
    app.setPalette(pal)

    icons = make_check_icons()
    app.setStyleSheet(f"""
        QCheckBox::indicator {{ width: 16px; height: 16px; }}
        QCheckBox::indicator:unchecked {{ image: url({icons['off']}); }}
        QCheckBox::indicator:checked {{ image: url({icons['on']}); }}
        QCheckBox::indicator:unchecked:disabled {{ image: url({icons['off_dis']}); }}
        QCheckBox::indicator:checked:disabled {{ image: url({icons['on_dis']}); }}
        QGroupBox {{ border: 1px solid #3b414b; border-radius: 8px; margin-top: 12px; padding: 12px 10px 10px 10px; }}
        QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 6px; color: #c9d1dc; font-weight: 600; }}
        QLineEdit, QPlainTextEdit, QTextEdit, QListWidget, QTreeWidget {{ border: 1px solid #3b414b; border-radius: 6px; padding: 6px; selection-background-color: #315fae; }}
        QPushButton {{ border: 1px solid #454c58; border-radius: 6px; padding: 7px 12px; background: #343a44; }}
        QPushButton:hover {{ background: #414957; border-color: #596579; }}
        QPushButton:disabled {{ color: #747b86; background: #292e36; }}
        QPushButton#secondary {{ background: #303844; font-weight: 600; padding: 8px 14px; }}
        QPushButton#secondary:hover {{ background: #3c4859; }}
        QPushButton#save {{ background: #3574f0; color: white; font-weight: bold; padding: 8px 20px; }}
        QPushButton#save:hover {{ background: #4a85f5; }}
        QPushButton#save:disabled {{ background: #3a3d41; color: #6f737a; }}
        QTextEdit#log, QPlainTextEdit#code {{ font-family: "DejaVu Sans Mono", "Consolas", monospace; }}
        QProgressBar {{ max-height: 6px; border: none; background: #1e1f22; }}
        QProgressBar::chunk {{ background: #3574f0; }}
    """)


# ----------------------------------------------------------------------------- GUI
class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class PreviewWindow(QWidget):
    """Small built-in browser that shows a saved page from the local preview server."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Preview")
        self.resize(1100, 800)
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.view = QWebEngineView()
        self.address = QLineEdit()
        self.address.setReadOnly(True)
        for text, slot in (("◀", self.view.back), ("▶", self.view.forward), ("Reload", self.view.reload)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            bar.addWidget(b)
        bar.addWidget(self.address, 1)
        ext = QPushButton("Open in browser")
        ext.clicked.connect(lambda: QDesktopServices.openUrl(self.view.url()))
        bar.addWidget(ext)
        v.addLayout(bar)
        v.addWidget(self.view, 1)
        self.view.urlChanged.connect(lambda u: self.address.setText(u.toString()))

    def show_url(self, url):
        self.view.setUrl(QUrl(url))
        self.show()
        self.raise_()
        self.activateWindow()


class Worker(QObject):
    log = Signal(str)
    done = Signal(object)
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
            self.done.emit(result)
        except Cancelled:
            self.failed.emit("Cancelled.")
        except Exception as e:
            self.failed.emit(f"Error: {e}")


class Window(QWidget):
    TAB_PROJECT, TAB_SETTINGS, TAB_ACTIVITY, TAB_RESULTS = 0, 1, 2, 3

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Site Saver")
        self.resize(980, 760)
        self.setMinimumSize(760, 600)
        self.settings = QSettings("save_site_gui", "save_site_gui")
        self.thread = None
        self.worker = None
        self.result_path = None
        self.last_out = None
        self.active_dirs = None  # None = work it out from project name / URLs
        self.server = None
        self.server_root = None
        self.preview_win = None
        self.item_by_path = {}
        self.font_cache = {}
        self.pending = None

        root = QVBoxLayout(self)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # ---------------- tab 1: Project
        page = QWidget()
        pv = QVBoxLayout(page)

        box = QGroupBox("Project")
        g = QGridLayout(box)
        self.project = QLineEdit(self.settings.value("project", ""))
        self.project.setPlaceholderText("Project name, e.g. TopehCreates  (empty = named after the website)")
        self.create_btn = QPushButton("＋  Create")
        self.create_btn.setObjectName("secondary")
        self.create_btn.setToolTip("Start a new, empty project")
        self.create_btn.clicked.connect(self.new_project)
        self.open_project_btn = QPushButton("Open")
        self.open_project_btn.setObjectName("secondary")
        self.open_project_btn.setToolTip("Choose an existing saved project folder")
        self.open_project_btn.clicked.connect(self.open_project_dialog)
        saved_loc = self.settings.value("location", self.settings.value("out", DEFAULT_OUT))
        self.location = QLineEdit(saved_loc)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self.pick_out)
        self.target = QLabel()
        self.target.setEnabled(False)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(10)
        g.addWidget(QLabel("Project name"), 0, 0)
        g.addWidget(self.project, 0, 1)
        g.addWidget(self.create_btn, 0, 2)
        g.addWidget(self.open_project_btn, 0, 3)
        g.addWidget(QLabel("Save location"), 1, 0)
        g.addWidget(self.location, 1, 1, 1, 2)
        g.addWidget(browse, 1, 3)
        g.addWidget(self.target, 2, 1, 1, 3)
        self.project.textChanged.connect(self.update_target)
        self.location.textChanged.connect(self.update_target)
        pv.addWidget(box)

        box = QGroupBox("Pages to save (one URL per line)")
        v = QVBoxLayout(box)
        self.urls = QPlainTextEdit()
        self.urls.setPlaceholderText("https://example.com/\nhttps://example.com/about")
        self.urls.setPlainText(self.settings.value("urls", ""))
        self.urls.textChanged.connect(self.update_count)
        v.addWidget(self.urls)
        row = QHBoxLayout()
        load_btn = QPushButton("Load from .txt…")
        load_btn.clicked.connect(self.load_file)
        self.url_count = QLabel("0 URLs")
        self.login_btn = QPushButton("Log in…")
        self.login_btn.clicked.connect(self.login)
        self.logout_btn = QPushButton("Forget logins")
        self.logout_btn.clicked.connect(self.forget_logins)
        row.addWidget(load_btn)
        row.addWidget(self.url_count)
        row.addStretch()
        row.addWidget(self.login_btn)
        row.addWidget(self.logout_btn)
        v.addLayout(row)
        pv.addWidget(box, 1)
        self.tabs.addTab(page, "Project")

        # ---------------- tab 2: Settings (file types + options)
        page = QWidget()
        sv = QVBoxLayout(page)

        box = QGroupBox("File types")
        row = QHBoxLayout(box)
        saved = self.settings.value("types", ",".join(k for k, _ in FILE_TYPES)).split(",")
        self.types = {}
        for key, label in FILE_TYPES:
            cb = QCheckBox(label)
            cb.setChecked(key in saved)
            self.types[key] = cb
            row.addWidget(cb)
        row.addStretch()
        all_btn = QPushButton("All")
        none_btn = QPushButton("None")
        all_btn.clicked.connect(lambda: self.set_all_types(True))
        none_btn.clicked.connect(lambda: self.set_all_types(False))
        row.addWidget(all_btn)
        row.addWidget(none_btn)
        sv.addWidget(box)

        box = QGroupBox("Options")
        grid = QGridLayout(box)
        self.mobile = QCheckBox("Mobile viewport (390×844)")
        self.strip_js = QCheckBox("Strip JavaScript (frozen snapshot)")
        self.show_browser = QCheckBox("Show browser while working")
        self.zip = QCheckBox("Also make a .zip for each site")
        opts = [(self.mobile, "mobile"), (self.strip_js, "strip_js"), (self.show_browser, "show"),
                (self.zip, "zip")]
        for n, (cb, key) in enumerate(opts):
            cb.setChecked(self.settings.value(key, False, type=bool))
            grid.addWidget(cb, n // 2, n % 2)
        self.strip_js.setToolTip("Removes <script> tags so the saved page opens fine from file://")
        self.zip.setToolTip("Puts one .zip per website in a separate zips folder")
        sv.addWidget(box)
        sv.addStretch(1)
        self.tabs.addTab(page, "Settings")

        # ---------------- tab 3: Activity
        self.logbox = QTextEdit()
        self.logbox.setObjectName("log")
        self.logbox.setReadOnly(True)
        self.tabs.addTab(self.logbox, "Activity")

        # ---------------- tab 4: Results (active project only)
        results = QWidget()
        rv = QVBoxLayout(results)
        split = QSplitter()
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.currentItemChanged.connect(self.on_select)
        self.tree.itemDoubleClicked.connect(self.on_double)
        split.addWidget(self.tree)

        # right side: shows whatever is selected on the left
        self.stack = QStackedWidget()
        self.info = QLabel("Select something on the left.")
        self.info.setAlignment(Qt.AlignCenter)
        self.info.setWordWrap(True)
        self.gallery = QListWidget()  # all images of a site, as thumbnails
        self.gallery.setViewMode(QListWidget.IconMode)
        self.gallery.setIconSize(QSize(120, 120))
        self.gallery.setGridSize(QSize(150, 160))
        self.gallery.setResizeMode(QListWidget.Adjust)
        self.gallery.setMovement(QListWidget.Static)
        self.gallery.setWordWrap(True)
        self.gallery.itemDoubleClicked.connect(
            lambda it: QDesktopServices.openUrl(QUrl.fromLocalFile(it.data(Qt.UserRole))))
        self.fontlist = QListWidget()  # font specimens, each drawn in its own font
        self.fontlist.setSpacing(4)
        self.filelist = QListWidget()  # js / css / media / other
        self.filelist.itemDoubleClicked.connect(self.open_from_list)
        self.imgview = QLabel()
        self.imgview.setAlignment(Qt.AlignCenter)
        self.imgscroll = QScrollArea()
        self.imgscroll.setWidgetResizable(True)
        self.imgscroll.setWidget(self.imgview)
        self.textview = QPlainTextEdit()
        self.textview.setReadOnly(True)
        self.textview.setObjectName("code")
        self.textview.setLineWrapMode(QPlainTextEdit.NoWrap)
        for w_ in (self.info, self.gallery, self.fontlist, self.filelist, self.imgscroll, self.textview):
            self.stack.addWidget(w_)
        split.addWidget(self.stack)
        split.setSizes([260, 480])
        rv.addWidget(split, 1)
        row = QHBoxLayout()
        preview_btn = QPushButton("Preview page")
        preview_btn.clicked.connect(self.preview_selected)
        browser_btn = QPushButton("Open page in browser")
        browser_btn.clicked.connect(self.open_in_browser)
        folder_btn = QPushButton("Show in folder")
        folder_btn.clicked.connect(self.show_in_folder)
        row.addWidget(preview_btn)
        row.addWidget(browser_btn)
        row.addWidget(folder_btn)
        row.addStretch()
        rv.addLayout(row)
        self.tabs.addTab(results, "Results")

        # ---------------- always visible: action buttons + progress
        row = QHBoxLayout()
        self.start_btn = QPushButton("Save site")
        self.start_btn.setObjectName("save")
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

        self.update_count()
        self.update_target()
        self.location.editingFinished.connect(self.reset_active)
        self.refresh_results()

    # --- helpers
    def update_count(self):
        n = len(self.url_list())
        self.url_count.setText(f"{n} URL{'s' if n != 1 else ''}")
        self.update_target()

    def url_list(self):
        urls = [l.strip() for l in self.urls.toPlainText().splitlines() if l.strip() and not l.startswith("#")]
        return [u if re.match(r"^https?://", u) else "https://" + u for u in urls]

    def set_all_types(self, state):
        for c in self.types.values():
            c.setChecked(state)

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
                color = "#e06c75"
            elif low.startswith(("saved", "done", "✔", "zipped", "created", "login session saved")):
                color = "#8fbf7f"
            else:
                color = "#b4b8bf"
            self.logbox.append(f'<span style="color:{color}; white-space:pre;">{html_escape(line)}</span>')

    def load_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pick a URL list", "", "Text files (*.txt);;All files (*)")
        if path:
            with open(path, encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]
            existing = self.urls.toPlainText().strip()
            self.urls.setPlainText((existing + "\n" if existing else "") + "\n".join(lines))

    def project_name(self):
        return re.sub(r'[\\/:*?"<>|]', "_", self.project.text().strip()).strip(". ")

    def update_target(self):
        loc = self.location.text().strip() or DEFAULT_OUT
        name = self.project_name()
        hosts = []
        for u in self.url_list():
            h = site_folder(u)
            if h not in hosts:
                hosts.append(h)
        if len(hosts) > 1:
            text = os.path.join(loc, "projects", name, "<one folder per site>") if name else os.path.join(loc, "projects", "<one folder per site>")
        else:
            text = os.path.join(loc, "projects", name or (hosts[0] if hosts else "<site name>"))
        self.target.setText("Saves to:  " + text)

    def new_project(self):
        """Blank slate: empty name, empty URL list and log."""
        self.project.clear()
        self.urls.clear()
        self.logbox.clear()
        self.result_path = None
        self.active_dirs = []  # nothing active until something is saved or opened
        self.open_btn.setEnabled(False)
        self.refresh_results()
        self.tabs.setCurrentIndex(self.TAB_PROJECT)
        self.project.setFocus()

    def reset_active(self):
        self.active_dirs = None
        self.refresh_results()

    def active_sites(self):
        """Only the site folders of the project you're working on."""
        loc = self.location.text().strip() or DEFAULT_OUT
        if self.active_dirs is not None:
            return [d for d in self.active_dirs if os.path.isdir(os.path.join(d, "pages"))]
        base = os.path.join(loc, "projects")
        name = self.project_name()
        cands = [os.path.join(base, name)] if name else [os.path.join(base, site_folder(u)) for u in self.url_list()]
        return [d for d in find_sites(loc) if d in cands or os.path.dirname(d) in cands]

    def refresh_results(self):
        """List only the active project, not everything in the saved folder."""
        self.last_out = self.location.text().strip() or DEFAULT_OUT
        if not self.result_path:
            self.result_path = self.last_out
        self.open_btn.setEnabled(os.path.isdir(self.result_path))
        return self.populate_results(self.active_sites())

    # --- history of recent saves
    def load_history(self):
        try:
            return json.loads(self.settings.value("history", "[]"))
        except (ValueError, TypeError):
            return []

    def add_history(self, entry):
        items = [e for e in self.load_history() if e.get("label") != entry["label"]]
        items.insert(0, entry)  # newest first
        self.settings.setValue("history", json.dumps(items[:30]))

    def fill_recent_menu(self):
        self.recent_menu.clear()
        items = self.load_history()
        seen = {e["label"] for e in items}
        loc = self.location.text().strip() or DEFAULT_OUT
        items += [e for e in disk_projects(loc) if e["label"] not in seen]  # saves from before history existed
        if not items:
            self.recent_menu.addAction("Nothing saved yet").setEnabled(False)
            return
        for e in items:
            n = len(e["urls"])
            act = self.recent_menu.addAction(f'{e["label"]}   ·   {n} URL{"s" if n != 1 else ""}   ·   {e["when"]}')
            act.triggered.connect(lambda _=False, e=e: self.load_entry(e))
        self.recent_menu.addSeparator()
        self.recent_menu.addAction("Clear history").triggered.connect(
            lambda: self.settings.setValue("history", "[]"))

    def load_entry(self, e):
        self.project.setText(e["name"])
        self.urls.setPlainText("\n".join(e["urls"]))
        if e.get("location"):
            self.location.setText(e["location"])
        self.reset_active()

    def open_project_dialog(self):
        """Choose an existing saved project folder and load its original page URLs."""
        start = os.path.join(self.location.text().strip() or DEFAULT_OUT, "projects")
        if not os.path.isdir(start):
            start = self.location.text().strip() or DEFAULT_OUT
        folder = QFileDialog.getExistingDirectory(self, "Open saved project", start)
        if not folder:
            return
        self.load_project_folder(folder)

    def load_project_folder(self, folder):
        folder = os.path.abspath(folder)
        page_dirs = []
        if os.path.isdir(os.path.join(folder, "pages")):
            page_dirs.append(folder)
        else:
            for current, dirs, files in os.walk(folder):
                dirs[:] = [d for d in dirs if d not in ("assets", "__pycache__")]
                if "pages" in dirs:
                    page_dirs.append(current)
                    dirs[:] = []

        urls = []
        for site_dir in page_dirs:
            index_path = os.path.join(site_dir, "index.html")
            try:
                with open(index_path, encoding="utf-8") as f:
                    content = f.read()
                urls.extend(html_unescape(u) for u in
                            re.findall(r'<li><a href="[^"]*">(https?://[^<]*)</a>', content))
            except OSError:
                continue

        # Remove duplicates while preserving the order found in the saved index files.
        urls = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
        if not urls:
            QMessageBox.warning(
                self, "Cannot open project",
                "No saved page URLs were found in this folder.\n\n"
                "Choose a project folder inside the 'projects' directory, "
                "not the general output folder or the 'pages' folder."
            )
            return

        # Recover the output location from the nearest ancestor named 'projects'.
        parts = folder.split(os.sep)
        projects_index = next((i for i in range(len(parts) - 1, -1, -1)
                               if parts[i].lower() == "projects"), None)
        if projects_index is not None:
            projects_dir = os.sep.join(parts[:projects_index + 1]) or os.sep
            self.location.setText(os.path.dirname(projects_dir))
        self.project.setText(os.path.basename(folder))
        self.urls.setPlainText("\n".join(urls))
        self.result_path = folder
        self.last_out = self.location.text().strip() or DEFAULT_OUT
        self.active_dirs = page_dirs
        self.refresh_results()
        self.tabs.setCurrentIndex(self.TAB_RESULTS)
        self.logbox.append(
            f'<span style="color:#8fbf7f;">Opened project: '
            f'{html_escape(os.path.basename(folder))} · {len(urls)} URLs</span>'
        )
        self.project.setFocus()

    def pick_out(self):
        d = QFileDialog.getExistingDirectory(self, "Location", self.location.text())
        if d:
            self.location.setText(d)
            self.reset_active()

    def selected_types(self):
        return [k for k, cb in self.types.items() if cb.isChecked()]

    def save_settings(self):
        s = self.settings
        s.setValue("urls", self.urls.toPlainText())
        s.setValue("location", self.location.text())
        s.setValue("project", self.project.text())
        s.setValue("types", ",".join(self.selected_types()))
        s.setValue("mobile", self.mobile.isChecked())
        s.setValue("strip_js", self.strip_js.isChecked())
        s.setValue("show", self.show_browser.isChecked())
        s.setValue("zip", self.zip.isChecked())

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
        self.tabs.setCurrentIndex(self.TAB_ACTIVITY)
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
        out = self.location.text().strip() or DEFAULT_OUT
        self.save_settings()
        self.logbox.clear()
        self.tabs.setCurrentIndex(self.TAB_ACTIVITY)
        self.last_out = out
        self.pending = {"name": self.project_name(), "urls": urls, "location": out}
        self.run_job(save_sites, urls=urls, out=out, project=self.project_name(), types=types, mobile=self.mobile.isChecked(),
                     strip_js=self.strip_js.isChecked(), show=self.show_browser.isChecked(),
                     do_zip=self.zip.isChecked())

    def cancel(self):
        if self.worker:
            self.worker.cancel()
            self.log("Stopping…")

    def on_done(self, result):
        self.log("✔ Finished.")
        if isinstance(result, dict):  # a save (not a login session)
            self.result_path = result["open"]
            self.open_btn.setEnabled(True)
            self.last_out = result["root"]
            self.active_dirs = result["sites"]
            if self.pending and result["sites"]:
                self.add_history({**self.pending,
                                  "label": self.pending["name"] or os.path.basename(result["open"]),
                                  "when": datetime.datetime.now().strftime("%b %d %H:%M")})
            if self.refresh_results():
                self.tabs.setCurrentIndex(self.TAB_RESULTS)

    def on_failed(self, msg):
        self.log(msg)
        if "playwright install" in msg or "Executable doesn't exist" in msg:
            self.log("Looks like Chromium isn't installed. Run:  playwright install chromium")

    # --- results / preview
    CATS = [("images", "Images"), ("fonts", "Fonts"), ("js", "JS"), ("css", "CSS"),
            ("media", "Video / Audio"), ("other", "Other")]

    def populate_results(self, site_dirs):
        self.tree.clear()
        self.item_by_path = {}
        self.stack.setCurrentIndex(0)
        found = False
        root = self.last_out

        def rel(p):
            return os.path.relpath(p, root).replace(os.sep, "/")

        for sdir in site_dirs:
            pdir = os.path.join(sdir, "pages")
            pages = sorted(f for f in os.listdir(pdir) if f.endswith(".html")) if os.path.isdir(pdir) else []
            if not pages:
                continue
            found = True
            top = QTreeWidgetItem([os.path.relpath(sdir, os.path.join(root, "projects")).replace(os.sep, " / ")])
            top.setData(0, Qt.UserRole, ["site", rel(os.path.join(sdir, "index.html"))])
            self.tree.addTopLevelItem(top)
            grp = QTreeWidgetItem([f"Pages ({len(pages)})"])
            grp.setData(0, Qt.UserRole, ["pages", pdir])
            top.addChild(grp)
            for name in pages:
                child = QTreeWidgetItem([name])
                child.setData(0, Qt.UserRole, ["page", rel(os.path.join(pdir, name))])
                grp.addChild(child)
            for key, label in self.CATS:
                d = os.path.join(sdir, "assets", key)
                paths = [os.path.join(d, f) for f in sorted(os.listdir(d))] if os.path.isdir(d) else []
                if not paths:
                    continue
                grp = QTreeWidgetItem([f"{label} ({len(paths)})"])
                grp.setData(0, Qt.UserRole, ["cat", key, paths])
                top.addChild(grp)
                for p in paths:
                    child = QTreeWidgetItem([os.path.basename(p)])
                    child.setData(0, Qt.UserRole, ["file", key, p])
                    grp.addChild(child)
                    self.item_by_path[p] = child
            top.setExpanded(True)

        # zips: only the ones that belong to the active project
        zdir = os.path.join(root, "zips")
        stems = set()
        for sdir in site_dirs:
            b = os.path.basename(sdir)
            stems.update({b, f"{self.project_name()}_{b}"})
        zfiles = sorted(f for f in os.listdir(zdir) if f.endswith(".zip") and f[:-4] in stems) if os.path.isdir(zdir) else []
        if zfiles:
            zt = QTreeWidgetItem([f"zips ({len(zfiles)})"])
            zt.setData(0, Qt.UserRole, ["pages", zdir])  # "Show in folder" opens the zips folder
            self.tree.addTopLevelItem(zt)
            for f in zfiles:
                child = QTreeWidgetItem([f])
                child.setData(0, Qt.UserRole, ["file", "zip", os.path.join(zdir, f)])
                zt.addChild(child)
            zt.setExpanded(True)
        if not found and not zfiles:
            note = QTreeWidgetItem(["Nothing saved here yet."])
            note.setFlags(Qt.NoItemFlags)
            self.tree.addTopLevelItem(note)
        return found

    def on_select(self, cur, _prev):
        data = cur.data(0, Qt.UserRole) if cur else None
        if not data:
            self.stack.setCurrentIndex(0)
            return
        kind = data[0]
        if kind == "cat":
            key, paths = data[1], data[2]
            if key == "images":
                self.show_gallery(paths)
            elif key == "fonts":
                self.show_fonts(paths)
            else:
                self.show_filelist(paths)
        elif kind == "file":
            key, path = data[1], data[2]
            if key == "images":
                self.show_image(path)
            elif key == "fonts":
                self.show_fonts([path])
            elif key == "zip":
                self.show_info(f"{os.path.basename(path)}  ({human_size(path)})\n\nDouble-click to open it.")
            elif key == "media":
                self.show_info(f"{os.path.basename(path)}  ({human_size(path)})\n\nDouble-click to open it in your player.")
            else:
                self.show_text(path)
        else:
            self.show_info("Double-click to preview this page in the built-in browser.")

    def show_info(self, text):
        self.info.setText(text)
        self.stack.setCurrentIndex(0)

    def show_gallery(self, paths, limit=300):
        self.gallery.clear()
        for p in paths[:limit]:
            pm = QPixmap(p)
            item = QListWidgetItem(QIcon(pm.scaled(120, 120, Qt.KeepAspectRatio, Qt.SmoothTransformation)) if not pm.isNull() else QIcon(),
                                   os.path.basename(p))
            item.setData(Qt.UserRole, p)
            item.setToolTip(f"{p}\n{pm.width()}×{pm.height()}  {human_size(p)}" if not pm.isNull() else p)
            self.gallery.addItem(item)
        if len(paths) > limit:
            more = QListWidgetItem(f"... and {len(paths) - limit} more")
            more.setFlags(Qt.NoItemFlags)
            self.gallery.addItem(more)
        self.stack.setCurrentIndex(1)

    def load_font(self, path):
        if path not in self.font_cache:
            fid = QFontDatabase.addApplicationFont(path)
            fams = QFontDatabase.applicationFontFamilies(fid) if fid != -1 else []
            self.font_cache[path] = fams[0] if fams else None
        return self.font_cache[path]

    def show_fonts(self, paths):
        self.fontlist.clear()
        for p in paths:
            fam = self.load_font(p)
            head = QListWidgetItem(f"{os.path.basename(p)}   ·   {fam or 'could not load this font'}   ·   {human_size(p)}")
            head.setFlags(Qt.NoItemFlags)
            head.setForeground(QColor("#8d929a"))
            self.fontlist.addItem(head)
            if fam:
                sample = QListWidgetItem("The quick brown fox jumps over the lazy dog\nABCDEFGHIJKLM abcdefghijklm 0123456789")
                sample.setFont(QFont(fam, 16))
                self.fontlist.addItem(sample)
        self.stack.setCurrentIndex(2)

    def show_filelist(self, paths):
        self.filelist.clear()
        for p in paths:
            item = QListWidgetItem(f"{os.path.basename(p)}    ({human_size(p)})")
            item.setData(Qt.UserRole, p)
            self.filelist.addItem(item)
        self.stack.setCurrentIndex(3)

    def open_from_list(self, item):
        tree_item = self.item_by_path.get(item.data(Qt.UserRole))
        if tree_item:
            self.tree.setCurrentItem(tree_item)  # shows it in the viewer

    def show_image(self, path):
        pm = QPixmap(path)
        if pm.isNull():
            self.imgview.setText("Can't display this image here.\nDouble-click to open it.")
        else:
            self.imgview.setPixmap(pm)
        self.stack.setCurrentIndex(4)

    def show_text(self, path, limit=400000):
        with open(path, "rb") as f:
            raw = f.read(limit)
        if b"\0" in raw[:2000]:
            self.show_info(f"{os.path.basename(path)}  ({human_size(path)})\n\nBinary file. Double-click to open it.")
            return
        text = raw.decode("utf-8", "replace")
        if os.path.getsize(path) > limit:
            text += "\n\n... (cut off, file is bigger than 400 KB)"
        self.textview.setPlainText(text)
        self.stack.setCurrentIndex(5)

    def on_double(self, item, _col):
        data = item.data(0, Qt.UserRole)
        if not data:
            return
        if data[0] in ("site", "page"):
            self.preview_selected()
        elif data[0] == "file":
            QDesktopServices.openUrl(QUrl.fromLocalFile(data[2]))

    def selected_data(self):
        item = self.tree.currentItem()
        return item.data(0, Qt.UserRole) if item else None

    def preview_url(self, rel):
        if not rel or not self.last_out or not os.path.isdir(self.last_out):
            return None
        if self.server is None or self.server_root != self.last_out:
            self.stop_server()
            handler = functools.partial(QuietHandler, directory=self.last_out)
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            self.server_root = self.last_out
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
        path = "/".join(quote(part) for part in rel.split("/"))
        return f"http://127.0.0.1:{self.server.server_address[1]}/{path}"

    def page_url(self):
        data = self.selected_data()
        if data and data[0] in ("site", "page"):
            return self.preview_url(data[1])
        return None

    def stop_server(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def preview_selected(self, *_):
        url = self.page_url()
        if not url:
            QMessageBox.information(self, "Preview", "Pick a page (or a site) in the list first.")
            return
        if QWebEngineView is None:
            QDesktopServices.openUrl(QUrl(url))  # no built-in viewer installed, use the system browser
            return
        if self.preview_win is None:
            self.preview_win = PreviewWindow()
        self.preview_win.show_url(url)

    def open_in_browser(self):
        url = self.page_url()
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def show_in_folder(self):
        data = self.selected_data()
        if not data or not self.last_out:
            return
        if data[0] == "file":
            folder = os.path.dirname(data[2])
        elif data[0] == "cat":
            folder = os.path.dirname(data[2][0])
        elif data[0] == "pages":
            folder = data[1]
        else:  # site / page
            folder = os.path.dirname(os.path.join(self.last_out, *data[1].split("/")))
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def open_result(self):
        if self.result_path:
            folder = self.result_path if os.path.isdir(self.result_path) else os.path.dirname(self.result_path)
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(folder)))

    def closeEvent(self, e):
        self.save_settings()
        self.stop_server()
        if self.preview_win:
            self.preview_win.close()
        if self.thread and self.thread.isRunning():
            self.worker.cancel()
            self.thread.quit()
            self.thread.wait(5000)
        super().closeEvent(e)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    apply_theme(app)
    w = Window()
    w.show()
    sys.exit(app.exec())