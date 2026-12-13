# -*- coding: utf-8 -*-
"""BiliMusic 桌面外壳：PyQt6 + QtWebEngine（内置 Chromium），不需要外部浏览器。

启动流程：
1. 先弹出启动屏（自绘卡片：Logo / 版本 / 进度条 / 状态文案）
2. 后台线程起本地 HTTP 服务（app.create_server，只监听 127.0.0.1，自动选可用端口）
3. 服务就绪后建主窗口、加载地址；页面渲染完成后启动屏淡出
4. 网页里的「下载 / 打包下载」走 Chromium 原生下载，文件落到输出目录
"""
import os
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from core import paths  # noqa: E402

if not paths.FROZEN:
    sys.path.insert(0, os.path.join(BASE, "vendor"))

paths.ensure_dirs()

# 窗口模式没有控制台，print/异常统一写日志，避免 stdout=None 时报错
_LOG = open(os.path.join(paths.BUILD_DIR, "run.log"), "a", encoding="utf-8", buffering=1)


class _Tee(object):
    def __init__(self, f):
        self.f = f

    def write(self, s):
        try:
            self.f.write(s)
        except Exception:
            pass
        return len(s)

    def flush(self):
        try:
            self.f.flush()
        except Exception:
            pass

    def isatty(self):
        return False


sys.stdout = _Tee(_LOG)
sys.stderr = _Tee(_LOG)

import app as bili_app  # noqa: E402

from PyQt6.QtCore import (QLineF, QRectF, Qt, QTimer, QUrl,  # noqa: E402
                          QEasingCurve, QPropertyAnimation)
from PyQt6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QLinearGradient,  # noqa: E402
                         QPainter, QPen, QRadialGradient)
from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile  # noqa: E402
from PyQt6.QtWebEngineWidgets import QWebEngineView  # noqa: E402
from PyQt6.QtWidgets import (QApplication, QMainWindow, QMessageBox,  # noqa: E402
                             QWidget)


class WebPage(QWebEnginePage):
    """把网页里的 JS 报错写进 run.log，出问题时方便定位。"""

    def javaScriptConsoleMessage(self, level, msg, line, src):
        try:
            sys.stderr.write("[js] %s:%s %s\n" % (os.path.basename(src or ""), line, msg))
        except Exception:
            pass


class Splash(QWidget):
    """自绘启动屏：圆角深色卡片 + 渐变进度条，不依赖外部图片素材。"""

    W, H = 640, 352

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.SplashScreen
                         | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setWindowTitle("BiliMusic 启动中")
        self.resize(self.W, self.H)
        self._progress = 6.0
        self._status = "正在启动…"
        self._target = 6.0
        self._anim = None
        self.center_on_screen()

    # ------------------------------------------------------------------ 控制
    def center_on_screen(self):
        scr = QApplication.primaryScreen()
        if not scr:
            return
        g = scr.availableGeometry()
        self.move(g.center().x() - self.W // 2, g.center().y() - self.H // 2)

    def set_status(self, text, progress=None):
        self._status = text or ""
        if progress is not None:
            self._target = max(0.0, min(100.0, float(progress)))
        if self._progress > self._target:
            self._progress = self._target
        self.update()

    def tick(self, step=1.2):
        """没真实进度时让进度条缓慢前爬，别看着像卡死。"""
        if self._progress < self._target - 3:
            self._progress = min(self._target, self._progress + step)
        self.update()

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        w, h = self.width(), self.height()
        card = QRectF(2, 2, w - 4, h - 4)

        bg = QLinearGradient(0, 0, w, h)
        bg.setColorAt(0.0, QColor("#121225"))
        bg.setColorAt(0.55, QColor("#191634"))
        bg.setColorAt(1.0, QColor("#241a38"))
        p.setPen(QPen(QColor(255, 255, 255, 26), 1))
        p.setBrush(bg)
        p.drawRoundedRect(card, 20, 20)

        glow = QRadialGradient(80, 40, 320)
        glow.setColorAt(0.0, QColor(45, 212, 191, 95))
        glow.setColorAt(1.0, QColor(45, 212, 191, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glow)
        p.drawRoundedRect(card, 20, 20)

        glow2 = QRadialGradient(w - 60, h - 20, 260)
        glow2.setColorAt(0.0, QColor(20, 184, 166, 80))
        glow2.setColorAt(1.0, QColor(20, 184, 166, 0))
        p.setBrush(glow2)
        p.drawRoundedRect(card, 20, 20)

        # Logo：渐变圆角方块 + 音符
        logo = QRectF(48, 52, 68, 68)
        lg = QLinearGradient(logo.topLeft(), logo.bottomRight())
        lg.setColorAt(0.0, QColor("#2dd4bf"))
        lg.setColorAt(1.0, QColor("#0f766e"))
        p.setBrush(lg)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(logo, 18, 18)
        p.setBrush(QColor(255, 255, 255, 235))
        p.drawEllipse(QRectF(logo.x() + 16, logo.y() + 41, 14, 12))
        p.drawEllipse(QRectF(logo.x() + 36, logo.y() + 35, 14, 12))
        p.setPen(QPen(QColor(255, 255, 255, 235), 3))
        p.drawLine(QLineF(logo.x() + 29, logo.y() + 45, logo.x() + 29, logo.y() + 19))
        p.drawLine(QLineF(logo.x() + 49, logo.y() + 39, logo.x() + 49, logo.y() + 13))
        p.setPen(QPen(QColor(255, 255, 255, 235), 4))
        p.drawLine(QLineF(logo.x() + 29, logo.y() + 19, logo.x() + 49, logo.y() + 13))

        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(25)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#f4f2ff"))
        p.drawText(QRectF(128, 52, w - 170, 34),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   "BiliMusic Downloader Pro")

        f2 = QFont("Microsoft YaHei UI")
        f2.setPixelSize(12)
        p.setFont(f2)
        ver = bili_app.APP_VERSION_LABEL
        tw = QFontMetrics(f2).horizontalAdvance(ver) + 22
        chip = QRectF(128, 93, tw, 23)
        p.setBrush(QColor(45, 212, 191, 52))
        p.setPen(QPen(QColor(45, 212, 191, 140), 1))
        p.drawRoundedRect(chip, 11, 11)
        p.setPen(QColor("#b6f7ee"))
        p.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), ver)

        f3 = QFont("Microsoft YaHei UI")
        f3.setPixelSize(13)
        p.setFont(f3)
        p.setPen(QColor("#a9a4c6"))
        p.drawText(QRectF(128 + tw + 12, 93, w - tw - 190, 23),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   "B 站视频 / 合集 → 音频 · 自动刮削元数据")

        p.setPen(QPen(QColor(255, 255, 255, 18), 1))
        p.drawLine(48, 158, w - 48, 158)

        f4 = QFont("Microsoft YaHei UI")
        f4.setPixelSize(12)
        p.setFont(f4)
        p.setPen(QColor("#8b86a8"))
        p.drawText(QRectF(48, 176, w - 96, 20),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   "下载 · 转码 · 刮削 三阶段并行，单条任务也能流水线加速")

        # 三阶段流水线示意：三个胶囊 + 箭头
        f5 = QFont("Microsoft YaHei UI")
        f5.setPixelSize(12)
        p.setFont(f5)
        fm5 = QFontMetrics(f5)
        pipe = ["① 下载音频", "② FFmpeg 转码", "③ 刮削 + 写标签"]
        x = 48.0
        for i, lab in enumerate(pipe):
            pw = fm5.horizontalAdvance(lab) + 26
            box = QRectF(x, 210, pw, 27)
            p.setPen(QPen(QColor(255, 255, 255, 30), 1))
            p.setBrush(QColor(255, 255, 255, 14))
            p.drawRoundedRect(box, 13.5, 13.5)
            p.setPen(QColor("#cfc9e8"))
            p.drawText(box, int(Qt.AlignmentFlag.AlignCenter), lab)
            x += pw + 4
            if i < len(pipe) - 1:
                p.setPen(QColor(139, 134, 168))
                p.drawText(QRectF(x, 210, 18, 27),
                           int(Qt.AlignmentFlag.AlignCenter), "→")
                x += 18

        p.setPen(QColor("#cfc9e8"))
        p.drawText(QRectF(48, h - 86, w - 160, 22),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   self._status)
        p.setPen(QColor("#8b86a8"))
        p.drawText(QRectF(w - 132, h - 86, 84, 22),
                   int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                   "%d%%" % int(self._progress))

        track = QRectF(48, h - 56, w - 96, 7)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 26))
        p.drawRoundedRect(track, 3.5, 3.5)
        if self._progress > 0.5:
            fillw = max(6.0, track.width() * self._progress / 100.0)
            bar = QLinearGradient(track.left(), 0, track.right(), 0)
            bar.setColorAt(0.0, QColor("#2dd4bf"))
            bar.setColorAt(1.0, QColor("#0f766e"))
            p.setBrush(bar)
            p.drawRoundedRect(QRectF(track.x(), track.y(), fillw, track.height()),
                              3.5, 3.5)

        p.setPen(QColor(139, 134, 168, 150))
        p.drawText(QRectF(48, h - 34, w - 96, 18),
                   int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   "本地运行 · 数据不出本机")


def _dedupe(path):
    if not os.path.exists(path):
        return path
    root, ext = os.path.splitext(path)
    n = 1
    while os.path.exists("%s (%d)%s" % (root, n, ext)):
        n += 1
    return "%s (%d)%s" % (root, n, ext)


def main():
    qt_app = QApplication(sys.argv)
    qt_app.setApplicationName("BiliMusic Downloader Pro")
    for cand in ("static/icon.ico", "static/logo.png"):
        p = os.path.join(BASE, *cand.split("/"))
        if os.path.isfile(p):
            qt_app.setWindowIcon(QIcon(p))
            break

    splash = Splash()
    splash.show()
    qt_app.processEvents()
    shown_at = time.time()

    # ---------- 后台起服务，启动屏同步显示进度 ----------
    boot = {"done": False, "error": None, "httpd": None, "url": "", "cfg": {}}

    def boot_server():
        try:
            httpd, url, cfg = bili_app.create_server("127.0.0.1", None)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            boot["httpd"] = httpd
            boot["url"] = url
            boot["cfg"] = cfg
        except Exception as e:  # 端口占用等
            boot["error"] = e
        boot["done"] = True

    threading.Thread(target=boot_server, daemon=True).start()

    state = {"win": None, "finished": False}

    def finish_splash():
        if state["finished"]:
            return
        state["finished"] = True
        splash.set_status("准备就绪", 100)
        # 启动屏至少露脸 1.1 秒，避免一闪而过
        delay = max(0, int(1100 - (time.time() - shown_at) * 1000))
        QTimer.singleShot(delay, fade_out)

    def fade_out():
        anim = QPropertyAnimation(splash, b"windowOpacity", splash)
        anim.setDuration(420)
        anim.setStartValue(1.0)
        anim.setEndValue(0.0)
        anim.setEasingCurve(QEasingCurve.Type.InOutQuad)
        anim.finished.connect(done_close)
        splash._anim = anim
        anim.start()

    def done_close():
        splash.close()
        win = state["win"]
        if win is not None:
            win.show()
            win.raise_()
            win.activateWindow()

    def on_loaded(ok=True):
        splash.set_status("界面已加载，正在准备引擎…", 96)
        finish_splash()

    def poll():
        if not boot["done"]:
            splash.set_status("正在启动本地服务…", 42)
            splash.tick()
            return
        if boot["error"] is not None:
            timer.stop()
            splash.close()
            QMessageBox.critical(None, "启动失败", str(boot["error"]))
            qt_app.quit()
            return
        timer.stop()
        splash.set_status("正在加载界面…", 78)
        build_window(boot["httpd"], boot["url"], boot["cfg"])

    def build_window(httpd, url, cfg):
        # 持久化浏览器配置：主题、列表草稿（localStorage）关掉再开还在
        profile = QWebEngineProfile("bilimusic", qt_app)
        profile.setPersistentStoragePath(os.path.join(paths.BUILD_DIR, "webprofile"))
        profile.setCachePath(os.path.join(paths.BUILD_DIR, "webcache"))
        profile.setPersistentCookiesPolicy(
            QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies
        )

        win = QMainWindow()
        win.setWindowTitle("BiliMusic Downloader Pro · %s" % bili_app.APP_VERSION_LABEL)
        # 按屏幕大小自适应，避免小屏/缩放比例大时窗口右侧被切掉
        scr = qt_app.primaryScreen().availableGeometry()
        w = max(900, min(1360, scr.width() - 40))
        h = max(620, min(900, scr.height() - 60))
        win.resize(w, h)
        win.setMinimumSize(min(1020, w), min(700, h))

        view = QWebEngineView(win)
        view.setPage(WebPage(profile, view))

        out_dir = cfg.get("out_dir") or paths.DOWNLOAD_DIR

        def on_download(item):
            try:
                name = item.suggestedFileName() or "download"
                target = _dedupe(os.path.join(out_dir, os.path.basename(name)))
                item.setDownloadDirectory(os.path.dirname(target))
                item.setDownloadFileName(os.path.basename(target))

                def done():
                    if item.isFinished() and not item.isPaused():
                        win.statusBar().showMessage(
                            "已保存：" + item.downloadFileName(), 8000)

                item.isFinishedChanged.connect(done)
                item.accept()
            except Exception as e:
                win.statusBar().showMessage("下载失败：%s" % e, 8000)

        profile.downloadRequested.connect(on_download)

        win.setCentralWidget(view)
        win.statusBar().showMessage("就绪 · 输出目录：" + out_dir, 6000)
        state["win"] = win
        view.loadFinished.connect(on_loaded)
        view.setUrl(QUrl(url))
        win.show()
        qt_app.aboutToQuit.connect(lambda: httpd.shutdown())
        # 页面万一加载超时，也别让启动屏一直挂着
        QTimer.singleShot(12000, finish_splash)

    timer = QTimer()
    timer.timeout.connect(poll)
    timer.setInterval(220)
    timer.start()

    return qt_app.exec()


if __name__ == "__main__":
    sys.exit(main())
