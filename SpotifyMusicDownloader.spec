# Build with: python -m PyInstaller --distpath dist/College SpotifyMusicDownloader.spec
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, copy_metadata

root = Path(SPECPATH)
datas = [(str(root / "static"), "static"), (str(root / "LICENSE"), "licenses/app")]
datas += copy_metadata("yt-dlp-ejs") + collect_data_files("ytmusicapi")
binaries = []

# Runtime bundles are optional. Never include a user's cookies or application cache.
runtime = root / "build" / "runtime"
ffmpeg = sorted(runtime.glob("ffmpeg-*-essentials_build"))
if ffmpeg:
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        binaries.append((str(ffmpeg[-1] / "bin" / name), "."))
    datas.append((str(ffmpeg[-1] / "LICENSE"), "licenses/ffmpeg"))

deno = root / "build" / "deno"
if (deno / "deno.exe").is_file():
    binaries.append((str(deno / "deno.exe"), "."))
    datas.append((str(deno / "LICENSE"), "licenses/deno"))

a = Analysis([str(root / "main.py")], pathex=[str(root)], binaries=binaries, datas=datas)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [("X utf8", None, "OPTION")],
    name="SpotifyMusicDownloader",
    console=True,
    upx=False,
)
