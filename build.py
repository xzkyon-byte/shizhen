# -*- coding: utf-8 -*-
"""跨平台打包拾帧：python build.py

- Windows：输出 Shizhen.exe + ShizhenMCP.exe 到输出目录（默认 ~/Downloads/Shizhen）
- macOS：输出 Shizhen.app + ShizhenMCP 到输出目录（默认 ~/Downloads/Shizhen），并把 ffmpeg 打进 app 包内
- 发布时 Windows 需把 ffmpeg.exe 与 Shizhen.exe 放同一目录；macOS 会自动注入 ffmpeg

依赖：pip install -r requirements.txt pyinstaller
"""
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SYSTEM = platform.system()  # Windows / Darwin / Linux
IS_WIN = SYSTEM == "Windows"
IS_MAC = SYSTEM == "Darwin"
OUT = Path(os.environ.get("SHIZHEN_OUT", str(Path.home() / "Downloads" / "Shizhen"))).expanduser()

# CI 的 Windows 控制台默认 cp1252，打印中文会 UnicodeEncodeError，这里统一成 UTF-8
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _ffmpeg_path():
    names = ["ffmpeg.exe" if IS_WIN else "ffmpeg"]
    for n in names:
        for base in (OUT, ROOT, Path(sys.executable).resolve().parent):
            p = base / n
            try:
                if p.is_file() and p.stat().st_size > 1_000_000:
                    return p
            except OSError:
                pass
    # macOS 优先用 imageio-ffmpeg 自带的静态 ffmpeg：Homebrew 的 ffmpeg 是动态链接（只有 ~0.5MB，
    # 依赖 /opt/homebrew 下的 dylib），拷进 App 后换到没装 Homebrew 的机器上跑不起来
    if IS_MAC:
        try:
            import imageio_ffmpeg
            p = Path(imageio_ffmpeg.get_ffmpeg_exe())
            if p.is_file() and p.stat().st_size > 1_000_000:
                return p
        except Exception:
            pass
    w = shutil.which("ffmpeg")
    return Path(w) if w else None


def _icon_args():
    if IS_WIN and (ROOT / "assets" / "app.ico").is_file():
        return ["--icon", str(ROOT / "assets" / "app.ico")]
    if IS_MAC and (ROOT / "assets" / "app.icns").is_file():
        return ["--icon", str(ROOT / "assets" / "app.icns")]
    return []


def build_gui():
    subprocess.check_call([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "Shizhen", *_icon_args(),
        "--add-data", f"{ROOT / 'static'}{os.pathsep}static",
        "--collect-all", "yt_dlp", "--collect-all", "flask", "--collect-all", "werkzeug",
        "--collect-all", "jinja2", "--collect-all", "websocket", "--hidden-import", "douyin_web",
        "--exclude-module", "imageio_ffmpeg", "--exclude-module", "tkinter",
        "--exclude-module", "PIL", "--exclude-module", "numpy",
        str(ROOT / "app.py"),
    ], cwd=str(ROOT))


def build_mcp():
    subprocess.check_call([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console",
        "--name", "ShizhenMCP",
        "--exclude-module", "tkinter", "--exclude-module", "PIL", "--exclude-module", "numpy",
        str(ROOT / "mcp_server.py"),
    ], cwd=str(ROOT))


def clean_out():
    """只清理我们自己生成的旧产物（不动 ffmpeg / 使用说明 / 用户文件）。"""
    for name in ("Shizhen.exe", "ShizhenMCP.exe", "ShizhenMCP", "Shizhen.app", "Shizhen"):
        p = OUT / name
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists() or p.is_symlink():
                p.unlink()
        except OSError:
            pass


def main():
    build_gui()
    build_mcp()
    OUT.mkdir(parents=True, exist_ok=True)
    dist = ROOT / "dist"
    ff = _ffmpeg_path()

    if IS_WIN:
        clean_out()
        shutil.copy2(dist / "Shizhen.exe", OUT / "Shizhen.exe")
        shutil.copy2(dist / "ShizhenMCP.exe", OUT / "ShizhenMCP.exe")
        print("已输出到", OUT / "Shizhen.exe", "和", OUT / "ShizhenMCP.exe")
        if ff:
            print("提示：发布时请把", ff.name, "与 Shizhen.exe 放在同一目录")
        return

    if IS_MAC:
        app_src = dist / "Shizhen.app"
        if not app_src.is_dir():
            raise SystemExit("未找到 dist/Shizhen.app：请确认当前系统为 macOS 且 PyInstaller 版本支持 .app 打包")
        app_dst = OUT / "Shizhen.app"
        if app_dst.exists():
            shutil.rmtree(app_dst, ignore_errors=True)
        shutil.copytree(app_src, app_dst, symlinks=True)
        macos_dir = app_dst / "Contents" / "MacOS"
        if ff and ff.stat().st_size > 5_000_000:
            target = macos_dir / "ffmpeg"
            shutil.copy2(ff, target)
            target.chmod(0o755)
            print("已把静态 ffmpeg（%.1f MB）打进 app 包：%s" % (target.stat().st_size / 1048576, target))
        else:
            # 动态链接的 ffmpeg（如 Homebrew 的 ~0.5MB 可执行文件）换机器会跑不起来，直接拒绝
            raise SystemExit(
                "没有找到可随包分发的静态 ffmpeg（需要 >5MB 的独立可执行文件）。"
                "macOS 打包请先 pip install imageio-ffmpeg，或把静态 ffmpeg 放到程序目录后再打包。"
            )
        mcp_src = dist / "ShizhenMCP"
        if mcp_src.is_file():
            shutil.copy2(mcp_src, OUT / "ShizhenMCP")
            (OUT / "ShizhenMCP").chmod(0o755)
        # 注入 ffmpeg 后重新做 ad-hoc 签名（Apple Silicon 要求可执行文件至少有 ad-hoc 签名）
        if shutil.which("codesign"):
            subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app_dst)],
                           capture_output=True)
        print("已输出到", app_dst, "和", OUT / "ShizhenMCP")
        return

    # Linux 非主要目标：输出单文件可执行
    clean_out()
    if (dist / "Shizhen").is_file():
        shutil.copy2(dist / "Shizhen", OUT / "Shizhen")
        (OUT / "Shizhen").chmod(0o755)
    if (dist / "ShizhenMCP").is_file():
        shutil.copy2(dist / "ShizhenMCP", OUT / "ShizhenMCP")
        (OUT / "ShizhenMCP").chmod(0o755)
    print("已输出到", OUT)


if __name__ == "__main__":
    main()
