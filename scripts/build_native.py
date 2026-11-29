"""Build the native audio bridge and local Whisper server."""
from pathlib import Path
import shutil
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
output = root / "build" / "native" / "libvoice_capture.dylib"
output.parent.mkdir(parents=True, exist_ok=True)
subprocess.run([
    "/usr/bin/clang", "-dynamiclib", "-fobjc-arc", "-fblocks", "-O2",
    "-Wall", "-Wextra", "-framework", "AVFAudio", "-framework", "Foundation",
    "-framework", "AVFoundation", "-framework", "AudioToolbox",
    str(root / "src" / "voice_capture.m"), "-o", str(output),
], check=True)

# Bundle the local server so the installed app needs no Homebrew runtime.
swift = ["xcrun", "swift", "build", "--package-path", str(root / "native" / "WhisperServer"),
         "--scratch-path", str(root / "build" / "whisper-swift"), "-c", "release"]
subprocess.run(swift + ["--product", "SpeakrWhisper"], check=True)
binary_dir = Path(subprocess.check_output(swift + ["--show-bin-path"], text=True).strip())
# aned uses the helper's bundle identifier when caching specialized models.
helper = output.parent / "SpeakrWhisper.app" / "Contents"
(helper / "MacOS").mkdir(parents=True, exist_ok=True)
shutil.copy2(root / "native" / "WhisperServer" / "Info.plist", helper / "Info.plist")
with tempfile.TemporaryDirectory(dir=helper / "MacOS") as staging:
    executable = Path(staging) / "SpeakrWhisper"
    shutil.copy2(binary_dir / "SpeakrWhisper", executable)
    executable.replace(helper / "MacOS" / "SpeakrWhisper")
subprocess.run(["codesign", "--force", "--sign", "-", str(helper.parent)], check=True)
