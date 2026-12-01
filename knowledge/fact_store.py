"""按原生归档去重保存事实，冻结版只引用事实对象。Windows 与 Linux 的写入均持有独占锁。"""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

from knowledge.experience_edition import canonical, DIGEST


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(value):
    return sha256(canonical(value)).hexdigest()


def file_sha(path):
    with Path(path).open("rb") as stream:
        h = sha256()
        for part in iter(lambda: stream.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def read(path):
    return json.loads(Path(path).read_bytes())


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def publication_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "publish.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            if not stream.seek(0, 2):
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def object_file(root, key):
    require(isinstance(key, str) and DIGEST.fullmatch(key), "事实对象摘要不合法")
    return root / "facts" / (key + ".json")


def commit_facts(root, bundle):
    """事实包先落盘，按归档摘要去重的索引最后发布；重试可复用上次已写对象。"""
    require(bundle["split"] in ("train","review"), "来源必须登记训练或独立复盘用途")
    root = Path(root) / bundle["split"]
    data = canonical(bundle)
    key = sha256(data).hexdigest()
    with publication_lock(root):
        index = root / "index.json"
        refs = read(index) if index.exists() else {}
        origin = bundle["audit"]["archiveSha256"]
        require(origin not in refs or refs[origin] == key, "同一原生归档已经登记了其他事实")
        obj = object_file(root, key)
        if obj.exists():
            require(file_sha(obj) == key, "已归档事实损坏")
        else:
            atomic(obj, data)
        if origin not in refs:
            refs[origin] = key
            atomic(index, canonical(refs))
    return key


def load_facts(root, keys=None):
    root = Path(root) / "train"
    registered = read(root / "index.json")
    selected = sorted(registered.values()) if keys is None else sorted(set(keys))
    require(set(selected).issubset(registered.values()), "经验冻结请求含训练索引以外的事实")
    for key in selected:
        p = object_file(root, key)
        data = p.read_bytes()
        require(sha256(data).hexdigest() == key, "事实文件摘要不符")
        fact = json.loads(data)
        require(fact["split"] == "train" and registered[fact["audit"]["archiveSha256"]] == key, "训练事实来源冲突")
        yield key, fact
