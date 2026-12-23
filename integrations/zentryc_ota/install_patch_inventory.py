"""Install the extended bounded patch report serializer on the OTA portal."""
import argparse
import hashlib
import os
from pathlib import Path
import stat
import tempfile

BEFORE = "    packages = OSPatchPackageSerializer(many=True, max_length=100)\n"
AFTER = '''    packages = OSPatchPackageSerializer(many=True, max_length=1024)
    pending_total = serializers.IntegerField(required=False, min_value=0, max_value=100000)
    truncated = serializers.BooleanField(required=False)

    def validate(self, attrs):
        total = attrs.get("pending_total")
        if total is None and "truncated" not in attrs:
            return attrs  # Legacy clients sent a maximum of 100 records.
        size = len(attrs["packages"])
        if (total is None or "truncated" not in attrs or size != min(total, 1024)
                or attrs["truncated"] != (total > size)):
            raise serializers.ValidationError("Inconsistent package report count")
        return attrs
'''


def patched(raw):
    text = raw.decode("utf8")
    if text.count(BEFORE) != 1 or "class OSPatchCheckSerializer(" not in text:
        raise ValueError("Unrecognized OS check serializer")
    result = text.replace(BEFORE, AFTER)
    compile(result, "serializers.py", "exec")
    return result.encode()


def install(target, expected):
    if target.is_symlink() or target.name != "serializers.py":
        raise ValueError("Unexpected serializer target")
    raw = target.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Portal source changed")
    result = patched(raw)
    backup = target.with_name("serializers.py.before-12579")
    with backup.open("xb") as f:
        f.write(raw)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        f.write(result)
        os.fchmod(f.fileno(), stat.S_IMODE(target.stat().st_mode))
    os.replace(f.name, target)
    print(hashlib.sha256(result).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", type=Path)
    parser.add_argument("--expected", required=True)
    args = parser.parse_args()
    install(args.target, args.expected)
