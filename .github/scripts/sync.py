#!/usr/bin/env python3
"""Sync course materials: Overleaf -> this repo -> Canvas.

Run by .github/workflows/sync-from-overleaf.yml. See .github/SYNC.md.

1. Ask Overleaf (over git) for its latest commit. Stop if nothing changed
   since the last successful sync, unless FORCE_REBUILD is set.
2. Clone the Overleaf project and build every top-level .tex file named in
   .github/publish_list.txt with latexmk -xelatex. Answer keys are never
   built, whatever the list says.
3. Copy each built .tex/.pdf into the repo unless .gitignore excludes it.
4. If Canvas is configured, upload every built PDF whose contents changed
   since the last upload, replacing the file of the same name.
5. Write the repo paths to commit to $RUNNER_TEMP/paths_to_commit.txt.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(os.environ.get("GITHUB_WORKSPACE", ".")).resolve()
GH_DIR = REPO / ".github"
PUBLISH_LIST = GH_DIR / "publish_list.txt"
STATE_FILE = GH_DIR / "overleaf_sync_state"
MANIFEST_FILE = GH_DIR / "canvas_manifest.json"
TEMP = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
PATHS_OUT = TEMP / "paths_to_commit.txt"

# Never published, whatever publish_list.txt says.
HARD_DENY = ["*answer*", "*solution*", "*_key.tex", "*_key_*"]
BUILD_TIMEOUT_S = 600


# ---------------------------------------------------------------- utilities

def log(msg: str) -> None:
    print(msg, flush=True)


def summary(md: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(md + "\n")


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kw)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rel(path: Path) -> str:
    return path.relative_to(REPO).as_posix()


# ---------------------------------------------------------------- overleaf

def overleaf_url() -> str:
    # A full URL can be given for testing; normally it is built from the
    # project id and the token (username "git", token as password).
    if os.environ.get("OVERLEAF_GIT_URL"):
        return os.environ["OVERLEAF_GIT_URL"]
    project = os.environ.get("OVERLEAF_PROJECT_ID", "").strip()
    token = os.environ.get("OVERLEAF_TOKEN", "").strip()
    if not project or not token:
        sys.exit("OVERLEAF_PROJECT_ID and the OVERLEAF_TOKEN secret must be set. See .github/SYNC.md.")
    return f"https://git:{urllib.parse.quote(token, safe='')}@git.overleaf.com/{project}"


def remote_head(url: str) -> str:
    out = run(["git", "ls-remote", url, "HEAD"]).stdout.split()
    if not out:
        sys.exit("Overleaf returned no HEAD commit.")
    return out[0]


# ---------------------------------------------------------------- selection

def read_patterns(path: Path) -> list[str]:
    pats = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            pats.append(line if line.endswith(".tex") else line + ".tex")
    return pats


def select(tex_names: list[str], patterns: list[str]):
    publish, denied, unlisted = [], [], []
    for name in tex_names:
        listed = any(fnmatch.fnmatchcase(name, p) for p in patterns)
        if not listed:
            unlisted.append(name)
        elif any(fnmatch.fnmatchcase(name.lower(), d) for d in HARD_DENY):
            denied.append(name)
        else:
            publish.append(name)
    return publish, denied, unlisted


def is_ignored(path: Path) -> bool:
    res = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "--", rel(path)])
    return res.returncode == 0


# ---------------------------------------------------------------- build

def build(src: Path, tex: str) -> tuple[bool, str]:
    # Pin the PDF's internal dates (and \today) to when this file last changed
    # in Overleaf, so an unchanged document rebuilds to an identical PDF and
    # isn't re-committed or re-uploaded.
    epoch = run(["git", "-C", str(src), "log", "-1", "--format=%ct", "--", tex]).stdout.strip()
    env = dict(os.environ, SOURCE_DATE_EPOCH=epoch or "0", FORCE_SOURCE_DATE="1")
    cmd = ["latexmk", "-xelatex", "-interaction=nonstopmode", "-halt-on-error",
           "-file-line-error", tex]
    try:
        res = subprocess.run(cmd, cwd=src, env=env, text=True, capture_output=True,
                             timeout=BUILD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {BUILD_TIMEOUT_S}s"
    pdf = src / (tex[:-4] + ".pdf")
    if res.returncode == 0 and pdf.exists():
        return True, ""
    logf = src / (tex[:-4] + ".log")
    text = logf.read_text(errors="replace") if logf.exists() else res.stdout + res.stderr
    errors = [l for l in text.splitlines() if l.startswith("!") or ":error:" in l or ".tex:" in l]
    return False, "\n".join((errors or text.splitlines())[-15:])


def copy_if_changed(src: Path, dest: Path) -> bool:
    if dest.exists() and dest.read_bytes() == src.read_bytes():
        return False
    shutil.copyfile(src, dest)
    return True


# ---------------------------------------------------------------- canvas

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # handle redirects ourselves
        return None


class Canvas:
    def __init__(self, base: str, course: str, token: str, folder: str, justification: str):
        self.base = base.rstrip("/")
        self.host = urllib.parse.urlparse(self.base).netloc
        self.course = course
        self.token = token
        self.folder = folder
        self.justification = justification
        self.opener = urllib.request.build_opener(_NoRedirect)

    def _request(self, method: str, url: str, data: bytes | None = None,
                 ctype: str | None = None):
        headers = {"Accept": "application/json"}
        # Only ever send the token to Canvas itself, never to the upload store.
        if urllib.parse.urlparse(url).netloc == self.host:
            headers["Authorization"] = f"Bearer {self.token}"
        if ctype:
            headers["Content-Type"] = ctype
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        for attempt in range(3):
            try:
                with self.opener.open(req, timeout=120) as resp:
                    return resp.status, dict(resp.headers), resp.read()
            except urllib.error.HTTPError as e:
                if e.code in (301, 302, 303, 307, 308):
                    return e.code, dict(e.headers), e.read()
                if e.code >= 500 and attempt < 2:
                    time.sleep(5 * (attempt + 1))
                    continue
                body = e.read().decode(errors="replace")[:300]
                raise RuntimeError(f"{method} {urllib.parse.urlparse(url).path}: HTTP {e.code} {body}")
            except urllib.error.URLError:
                if attempt < 2:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise

    def upload(self, pdf: Path) -> int:
        # Step 1: tell Canvas about the file; get an upload URL.
        form = urllib.parse.urlencode({
            "name": pdf.name,
            "size": pdf.stat().st_size,
            "content_type": "application/pdf",
            "parent_folder_path": self.folder,
            "on_duplicate": "overwrite",
        }).encode()
        _, _, body = self._request("POST", f"{self.base}/api/v1/courses/{self.course}/files",
                                   form, "application/x-www-form-urlencoded")
        pre = json.loads(body)
        # Step 2: send the bytes to the upload URL, parameters first, file last.
        boundary = "----courseSync" + secrets.token_hex(12)
        parts = []
        for k, v in (pre.get("upload_params") or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        field = pre.get("file_param") or "file"
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{pdf.name}"\r\n'
            f"Content-Type: application/pdf\r\n\r\n".encode() + pdf.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        status, headers, body = self._request("POST", pre["upload_url"], b"".join(parts),
                                              f"multipart/form-data; boundary={boundary}")
        # Step 3: some Canvas setups answer with a redirect that must be confirmed.
        if 300 <= status < 400:
            loc = headers.get("Location") or headers.get("location")
            status, headers, body = self._request("GET", urllib.parse.urljoin(pre["upload_url"], loc))
        info = json.loads(body) if body else {}
        if not info.get("id") and info.get("location"):
            _, _, body = self._request("GET", info["location"])
            info = json.loads(body) if body else {}
        file_id = info.get("id")
        if not file_id:
            raise RuntimeError(f"upload of {pdf.name} returned no file id (HTTP {status})")
        if self.justification:
            form = urllib.parse.urlencode([
                ("file_ids[]", file_id), ("publish", "true"),
                ("usage_rights[use_justification]", self.justification)]).encode()
            self._request("PUT", f"{self.base}/api/v1/courses/{self.course}/usage_rights",
                          form, "application/x-www-form-urlencoded")
        return int(file_id)


def canvas_from_env() -> Canvas | None:
    token = os.environ.get("CANVAS_TOKEN", "").strip()
    course = os.environ.get("CANVAS_COURSE_ID", "").strip()
    if not token or not course:
        return None
    return Canvas(os.environ.get("CANVAS_BASE_URL", "https://uncch.instructure.com"),
                  course, token,
                  os.environ.get("CANVAS_FOLDER", "").strip() or "Synced from Overleaf",
                  os.environ.get("CANVAS_USAGE_JUSTIFICATION", "").strip())


# ---------------------------------------------------------------- main

def main() -> int:
    force_rebuild = bool(os.environ.get("FORCE_REBUILD"))
    force_canvas = bool(os.environ.get("FORCE_CANVAS_UPLOAD"))
    PATHS_OUT.write_text("")

    url = overleaf_url()
    head = remote_head(url)
    last = STATE_FILE.read_text().strip() if STATE_FILE.exists() else ""
    if head == last and not force_rebuild and not force_canvas:
        log(f"Overleaf unchanged since last sync ({head[:8]}). Nothing to do.")
        summary(f"Overleaf unchanged since last sync (`{head[:8]}`). Nothing to do.")
        return 0

    src = TEMP / "overleaf_src"
    shutil.rmtree(src, ignore_errors=True)
    run(["git", "clone", "--quiet", url, str(src)])
    head = run(["git", "-C", str(src), "rev-parse", "HEAD"]).stdout.strip()

    tex_names = sorted(p.name for p in src.glob("*.tex") if p.is_file())
    publish, denied, unlisted = select(tex_names, read_patterns(PUBLISH_LIST))
    log(f"Overleaf {head[:8]}: {len(publish)} files to build, {len(unlisted)} not on the list.")

    built, failed = [], {}
    for tex in publish:
        ok, detail = build(src, tex)
        log(("  ok    " if ok else "  FAIL  ") + tex)
        if ok:
            built.append(tex[:-4])
        else:
            failed[tex] = detail

    to_commit, kept_private = [], []
    for stem in built:
        for ext in (".tex", ".pdf"):
            dest = REPO / (stem + ext)
            if is_ignored(dest):
                kept_private.append(dest.name)
                continue
            copy_if_changed(src / (stem + ext), dest)
            to_commit.append(rel(dest))

    canvas = canvas_from_env()
    uploaded, upload_failed = [], {}
    if canvas:
        manifest = json.loads(MANIFEST_FILE.read_text()) if MANIFEST_FILE.exists() else {}
        for stem in built:
            pdf = src / (stem + ".pdf")
            digest = sha256(pdf)
            if not force_canvas and manifest.get(pdf.name) == digest:
                continue
            try:
                canvas.upload(pdf)
                manifest[pdf.name] = digest
                uploaded.append(pdf.name)
                log(f"  canvas  {pdf.name}")
            except Exception as e:  # keep going; report at the end
                upload_failed[pdf.name] = str(e)
                log(f"  canvas FAIL  {pdf.name}: {e}")
        MANIFEST_FILE.write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
        to_commit.append(rel(MANIFEST_FILE))

    ok = not failed and not upload_failed
    if ok:
        STATE_FILE.write_text(head + "\n")
        to_commit.append(rel(STATE_FILE))
    PATHS_OUT.write_text("\n".join(to_commit) + "\n")
    (TEMP / "overleaf_head_short").write_text(head[:8])

    # ----- report
    lines = [f"## Sync from Overleaf `{head[:8]}`", "",
             f"- Built: {len(built)} of {len(publish)}",
             f"- Canvas: " + (f"{len(uploaded)} uploaded" if canvas else "not set up (no CANVAS_TOKEN / CANVAS_COURSE_ID)")]
    if kept_private:
        lines.append(f"- Built but kept off GitHub by .gitignore: {', '.join(sorted(kept_private))}")
    if denied:
        lines.append(f"- On the list but blocked as answer keys: {', '.join(denied)}")
    if unlisted:
        lines.append(f"- Not on publish_list.txt (not published): {', '.join(unlisted)}")
    for name, detail in {**failed, **upload_failed}.items():
        lines += ["", f"### Failed: {name}", "```", detail, "```"]
    summary("\n".join(lines))
    log("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
