"""Export the reviewed working-tree snapshot to a new, private directory."""

import hashlib
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "deploy/candidate.sha256"


def export() -> Path:
    output = Path(tempfile.mkdtemp(prefix="courseware-"))
    try:
        lines = MANIFEST.read_text(encoding="utf-8").splitlines()
        if not lines:
            raise ValueError("Empty candidate manifest")
        for line in lines:
            digest, name = line.split("  ", 1)
            source = ROOT / name
            if (Path(name).is_absolute() or ".." in Path(name).parts
                    or source.resolve(strict=True) != source or not source.is_file()):
                raise ValueError(f"Unsafe candidate path: {name}")
            data = source.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest and b"\r\n" in data:
                # Git may check out tracked text with CRLF on Windows.
                canonical = data.replace(b"\r\n", b"\n")
                if hashlib.sha256(canonical).hexdigest() == digest:
                    data = canonical
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"Candidate changed: {name}")
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
            target.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)
        return output
    except BaseException:
        shutil.rmtree(output)
        raise


if __name__ == "__main__":
    print(export())
