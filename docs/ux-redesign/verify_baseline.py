"""Read-only comparison with the public source snapshot; never restores files."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
MANIFEST = Path(__file__).with_name("baseline.json")


def public_paths():
    raw = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-files", "--cached", "--others", "--exclude-standard", "-z"]
    )
    result = set()
    for path in raw.decode("utf-8").split("\0"):
        parts = Path(path).parts
        if not path or path.startswith("docs/") or any(p in (".git", "__pycache__", ".runtime-secrets", ".aws") for p in parts):
            continue
        name = Path(path).name
        if name == ".env" or name.startswith(".env.") or name.endswith((".pem", ".key", ".pyc")):
            continue
        result.add(path)
    return sorted(result)


def fingerprint(path):
    target = ROOT / path
    return sha256(target.read_bytes()).hexdigest() if target.is_file() else None


def main():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    before = manifest["files"]
    current = set(public_paths())
    changed = [p for p, expected in before.items() if fingerprint(p) != expected]
    added = [p for p in sorted(current - before.keys()) if (ROOT / p).is_file()]
    head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    print("Recorded HEAD:", manifest["head_commit"])
    print("Current HEAD: ", head)
    print("Recorded public paths:", len(before))
    print("Changed or removed:", len(changed), "New public files:", len(added))
    for p in changed:
        print("CHANGED", p)
    for p in added:
        print("NEW", p)
    if changed or added:
        print("Inspect differences and update the plan; this script never restores files.")
        return 1
    if head != manifest["head_commit"]:
        print("HEAD changed; public file contents still match. Inspect history before starting.")
    print("Public source contents match baseline.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
