"""Bounded local jobs. Only the final slide, preview and private log survive a run."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
from threading import BoundedSemaphore, RLock
import time

from .pdf import crop, InvalidPDF


ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger(__name__)
TIMEOUT = 600


@dataclass
class Document:
    path: Path
    owner: str
    pages: int
    name: str
    seen: float = field(default_factory=time.time)
    state: str = "ready"
    error: str = ""
    job: str = ""
    page: int = 0
    lock: RLock = field(default_factory=RLock)

    @property
    def busy(self):
        return self.state in {"queued", "cropping", "extracting", "reconstructing"}


def command(args, log, timeout):
    """Run a fixed local CLI, with no shell or client-controlled filenames."""
    env = os.environ.copy()
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        env[name] = "1"
    with subprocess.Popen(
        [sys.executable, "-B", str(ROOT / "tools" / "pdf2pptx.py"), *args],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, start_new_session=True
    ) as child:
        try:
            if child.wait(timeout=timeout):
                raise RuntimeError("Converter failed. See conversion.log.")
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise


def convert(doc, index, bbox):
    job = doc.path / doc.job
    job.mkdir(mode=0o700)
    for old in doc.path.iterdir():
        if old.is_dir() and old != job and len(old.name) == 24:
            shutil.rmtree(old, ignore_errors=True)
    run = job / "run"
    source = job / "selected.pdf"
    try:
        doc.state = "cropping"
        crop(doc.path / "input.pdf", source, index, bbox)
        with (job / "conversion.log").open("wb") as log:
            doc.state = "extracting"
            command(["init", "--input", str(source), "--run", str(run)], log, 120)
            command(["status", "--run", str(run)], log, 60)
            doc.state = "reconstructing"
            command(["reconstruct", "--run", str(run)], log, TIMEOUT)
        for name in ("final.pptx", "final.png"):
            result = run / name
            if not result.stat().st_size:
                raise RuntimeError(f"Empty output {name}")
            result.replace(job / name)
    finally:
        shutil.rmtree(run, ignore_errors=True)
        source.unlink(missing_ok=True)


class Jobs:
    """Single-process registry. Never expose a global list of submissions."""

    def __init__(self, root, workers, ttl_hours):
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="convert")
        self.slots = BoundedSemaphore(workers + 6)
        self.ttl = ttl_hours * 3600
        self.documents = {}
        self.lock = RLock()

    def submit(self, doc, index, bbox):
        # The caller holds the document lock.
        if doc.busy or not self.slots.acquire(blocking=False):
            return False
        doc.job = secrets.token_hex(12)
        doc.state, doc.error, doc.page = "queued", "", index + 1
        self.pool.submit(self._worker, doc, index, bbox)
        return True

    def _worker(self, doc, index, bbox):
        error = ""
        try:
            convert(doc, index, bbox)
        except InvalidPDF as exc:
            error = str(exc)
        except subprocess.TimeoutExpired:
            error = "timeout"
        except Exception:
            LOG.exception("Error during %s for %s", doc.state, doc.job)
            error = doc.state
        finally:
            with doc.lock:
                doc.error = error
                doc.seen = time.time()
                doc.state = "error" if error else "done"
            self.slots.release()

    def sweep(self):
        """Expire idle documents and marked leftovers from previous processes."""
        cutoff = time.time() - self.ttl
        with self.lock:
            for key, doc in list(self.documents.items()):
                with doc.lock:
                    if not doc.busy and doc.seen < cutoff:
                        self.documents.pop(key)
                        shutil.rmtree(doc.path, ignore_errors=True)
            for path in self.root.glob("doc_*"):
                if path.name[4:] in self.documents or path.is_symlink():
                    continue
                marker = path / ".figureslide"
                if marker.is_file() and marker.stat().st_mtime < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
