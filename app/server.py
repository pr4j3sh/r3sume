#!/usr/bin/env python3
import difflib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HOST = os.environ.get("R3SUME_HOST", "127.0.0.1")
PORT = int(os.environ.get("R3SUME_PORT", "3142"))
ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_PATH = ROOT / "main.tex"
STATIC_DIR = Path(__file__).resolve().parent / "static"
DIST_DIR = ROOT / "dist"
DIST_DIR.mkdir(exist_ok=True)

MAX_JD_CHARS = 20000
OPENCODE_BIN = os.environ.get("OPENCODE_BIN", "opencode")
DOCKER_BIN = os.environ.get("DOCKER_BIN", "docker")
# Default to a full TeX Live image for maximum package compatibility (fontawesome5, biblatex, etc.).
# Override with TEX_IMAGE env var if you prefer a smaller image that includes the needed packages.
TEX_IMAGE = os.environ.get("TEX_IMAGE", "texlive/texlive:latest")


def log(msg: str) -> None:
    print(f"[r3sume] {msg}", flush=True)


def read_template() -> str:
    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError("Base template not set. Paste your LaTeX resume in the editor and click 'Save as base template'.")
    return TEMPLATE_PATH.read_text(encoding="utf-8")


def split_skills_section(tex: str) -> tuple[str, str, str]:
    """Return (prefix, skills_section, suffix) where only skills_section may change.

    Skills section is from \\section{Skills} up to the comment block that precedes
    \\section{Projects} (or directly up to \\section{Projects}).
    """
    start = tex.find("\\section{Skills}")
    if start == -1:
        raise ValueError("Template missing \\section{Skills}")
    proj = tex.find("\\section{Projects}", start)
    if proj == -1:
        raise ValueError("Template missing \\section{Projects}")
    sep = "%----------------------------------------------------------------------------------------\n%\tProjects"
    sep_idx = tex.find(sep, start)
    if sep_idx != -1 and sep_idx < proj:
        end = sep_idx
    else:
        comment = "%----------------------------------------------------------------------------------------"
        cidx = tex.rfind(comment, start, proj)
        end = cidx if cidx != -1 else proj
    prefix = tex[:start]
    skills = tex[start:end]
    suffix = tex[end:]
    return prefix, skills, suffix


def build_prompt(base_tex: str, jd: str, company: str, role: str) -> str:
    meta = ""
    if company or role:
        meta = f"\nTarget company: {company}\nTarget role: {role}\n"
    return f"""You are tailoring a LaTeX resume for a specific job description.

TASK
- Modify ONLY the Skills section of the resume to better match the job description.
- Add all relevant skills/technologies/tools/keywords from the job description into the Skills section for strong JD keyword coverage.
- Return the COMPLETE, final LaTeX document (the full file), nothing else.

STRICT RULES (must follow)
1. ONLY change content inside the \\section{{Skills}} section (between \\section{{Skills}} and the Projects section). Every other character/section must remain IDENTICAL to the base resume: preamble, header/contact, Experience, Projects, Education, comments, spacing, and all other lines.
2. Include ALL technical skills, languages, frameworks, libraries, databases, cloud/platform tools, infrastructure/DevOps tools, and relevant methodologies mentioned in the job description in the Skills section (add them even if they are not currently listed in the resume). Keep existing resume skills too. You may reorder, regroup, rename categories, and add new categories to fit the JD. Do not remove existing skills unless they are exact duplicates.
3. Prioritize JD keywords for ATS match, but keep the Skills section clean and believable (group logically; avoid dumping vague soft skills unless the JD explicitly requires them).
4. Do NOT add or remove any other section. Do NOT add a summary. Do NOT touch Experience, Projects, Education, dates, names, companies, metrics, or bullet points.
5. Keep valid LaTeX. Do not use markdown fences. Do not add explanations.
6. Output ONLY the complete LaTeX source, starting with \\documentclass and ending with \\end{{document}}.
{meta}
JOB DESCRIPTION:
\"\"\"
{jd}
\"\"\"

BASE RESUME (LaTeX) - return this same document with ONLY the Skills section tailored:
\"\"\"
{base_tex}
\"\"\"
"""


def _emit(on_log, msg: str) -> None:
    log(msg)
    if on_log:
        try:
            on_log(msg)
        except Exception:
            pass


def run_opencode(prompt: str, workdir: Path, on_log=None) -> str:
    cmd = [
        OPENCODE_BIN,
        "run",
        "--format",
        "json",
        "--auto",
        "--archived",
        "--title",
        "r3sume-tailor",
        prompt,
    ]
    env = os.environ.copy()
    env.setdefault("CI", "1")

    _emit(on_log, f"$ {' '.join(cmd[:7])} <prompt>")
    proc = subprocess.Popen(
        cmd,
        cwd=str(workdir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    texts: list[str] = []
    all_lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        all_lines.append(line)
        stripped = line.strip()
        if not stripped:
            continue
        try:
            ev = json.loads(stripped)
        except json.JSONDecodeError:
            # non-json noise
            _emit(on_log, f"[opencode] {stripped[:500]}")
            continue

        etype = ev.get("type")
        if etype == "text":
            part = ev.get("part") or {}
            t = part.get("text")
            if isinstance(t, str) and t:
                texts.append(t)
                # show a short preview of what the model produced
                preview = t.strip().replace("\n", " ")
                if len(preview) > 160:
                    preview = preview[:160] + "..."
                _emit(on_log, f"[opencode] model output: {preview}")
        elif etype == "step_start":
            _emit(on_log, "[opencode] step started")
        elif etype == "step_finish":
            part = ev.get("part") or {}
            reason = part.get("reason", "")
            tokens = part.get("tokens") or {}
            _emit(on_log, f"[opencode] step finished (reason={reason}, tokens={json.dumps(tokens)})")
        elif etype == "error":
            _emit(on_log, f"[opencode] error: {stripped[:500]}")
        elif etype in ("tool_use", "tool_result"):
            part = ev.get("part") or {}
            tool = part.get("tool") or part.get("name") or ""
            _emit(on_log, f"[opencode] {etype}: {tool}")
        else:
            # keep console informative but not too noisy
            _emit(on_log, f"[opencode] event: {etype}")

    try:
        proc.wait(timeout=300)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise RuntimeError("opencode run timed out")

    if proc.returncode != 0:
        tail = "\n".join(all_lines[-30:])
        raise RuntimeError(f"opencode run failed (exit {proc.returncode}):\n{tail[-2000:]}")

    out = "".join(texts).strip()
    if not out:
        # Fallback: maybe the whole thing was plain text
        out = "\n".join(all_lines).strip()
    if not out:
        raise RuntimeError("opencode returned empty output")
    return out


def extract_latex(text: str) -> str:
    m = re.search(r"```(?:latex|tex)?\s*(\\documentclass[\s\S]*?\\end\{document\})\s*```", text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m = re.search(r"(\\documentclass[\s\S]*?\\end\{document\})", text)
    if m:
        return m.group(1).strip()
    raise ValueError("Model output did not contain a complete LaTeX document")


def validate_only_skills_changed(base: str, tailored: str, on_log=None) -> str:
    base_prefix, _, base_suffix = split_skills_section(base)
    t_prefix, t_skills, t_suffix = split_skills_section(tailored)

    def norm(s: str) -> str:
        return s.replace("\r\n", "\n")

    if norm(t_prefix) != norm(base_prefix) or norm(t_suffix) != norm(base_suffix):
        _emit(on_log, "non-skills changes detected; restoring original prefix/suffix (keeping tailored Skills section only)")
        repaired = base_prefix + t_skills + base_suffix
        split_skills_section(repaired)
        return repaired
    _emit(on_log, "validation ok: only Skills section changed")
    return tailored


def validate_latex(tex: str) -> None:
    if "\\documentclass" not in tex or "\\end{document}" not in tex:
        raise ValueError("Tailored output is not a complete LaTeX document")
    for marker in ["\\section{Skills}", "\\section{Experience}", "\\section{Projects}", "\\section{Education}"]:
        if marker not in tex:
            raise ValueError(f"Tailored output missing required section: {marker}")
    split_skills_section(tex)


def compile_pdf(tex_source: str, workdir: Path, on_log=None) -> Path:
    tex_path = workdir / "resume.tex"
    tex_path.write_text(tex_source, encoding="utf-8")

    uid = os.getuid()
    gid = os.getgid()
    cmd = [
        DOCKER_BIN,
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{workdir}:/work",
        "-w",
        "/work",
        "--user",
        f"{uid}:{gid}",
        TEX_IMAGE,
        "pdflatex",
        "-interaction=nonstopmode",
        "-halt-on-error",
        "-output-directory=/work",
        "resume.tex",
    ]
    _emit(on_log, f"$ docker run ... {TEX_IMAGE} pdflatex -interaction=nonstopmode -halt-on-error resume.tex")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        lines.append(line)
        s = line.strip()
        if not s:
            continue
        # keep docker/tex output readable: emit important lines
        if s.startswith("!") or s.startswith("l.") or "Error" in s or "Fatal" in s or "Output written" in s or "Transcript written" in s or s.startswith("This is"):
            _emit(on_log, f"[docker] {s[:400]}")
    try:
        proc.wait(timeout=300)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise RuntimeError("PDF compilation timed out")

    if proc.returncode != 0:
        log_tail = ""
        log_file = workdir / "resume.log"
        if log_file.exists():
            log_tail = log_file.read_text(errors="ignore")[-4000:]
        msg = "\n".join(lines[-40:]) + "\n" + log_tail
        raise RuntimeError(f"PDF compilation failed:\n{msg[-4000:]}")

    pdf = workdir / "resume.pdf"
    if not pdf.exists():
        raise RuntimeError("PDF compilation finished but resume.pdf was not produced")
    _emit(on_log, f"PDF compiled ({pdf.stat().st_size} bytes)")
    return pdf


def compile_tex_to_pdf_bytes(tex_source: str) -> bytes:
    # Basic guardrails
    if not tex_source or not tex_source.strip():
        raise ValueError("TeX content is empty")
    if len(tex_source) > 500_000:
        raise ValueError("TeX content too large")
    if "\\documentclass" not in tex_source or "\\end{document}" not in tex_source:
        raise ValueError("TeX must be a complete LaTeX document (missing \\documentclass or \\end{document})")
    with tempfile.TemporaryDirectory(prefix="r3sume-preview-") as td:
        workdir = Path(td)
        pdf_path = compile_pdf(tex_source, workdir, on_log=None)
        return pdf_path.read_bytes()


def make_diff(base: str, tailored: str) -> str:
    base_lines = base.replace("\r\n", "\n").splitlines()
    tailored_lines = tailored.replace("\r\n", "\n").splitlines()
    diff = difflib.unified_diff(
        base_lines,
        tailored_lines,
        fromfile="main.tex (base)",
        tofile="resume.tex (tailored)",
        lineterm="",
        n=3,
    )
    return "\n".join(diff)


def slugify(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    return s[:40] if s else "resume"


def tailor(jd: str, company: str, role: str, on_log=None) -> dict:
    base = read_template()
    _emit(on_log, f"loaded template: {TEMPLATE_PATH.name} ({len(base)} chars)")
    prompt = build_prompt(base, jd, company, role)
    _emit(on_log, f"job description: {len(jd)} chars" + (f" | target: {company} / {role}" if (company or role) else ""))

    ts = time.strftime("%Y%m%d-%H%M%S")
    name_parts = [p for p in [slugify(company), slugify(role)] if p and p != "resume"]
    slug = "-".join(name_parts) if name_parts else "tailored"
    run_dir = DIST_DIR / f"{ts}_{slug}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "jd.txt").write_text(jd, encoding="utf-8")
    _emit(on_log, f"run dir: dist/{run_dir.name}/")

    with tempfile.TemporaryDirectory(prefix="r3sume-") as td:
        workdir = Path(td)
        _emit(on_log, "calling opencode to tailor Skills section...")
        raw = run_opencode(prompt, workdir, on_log=on_log)
        (run_dir / "opencode_raw.txt").write_text(raw, encoding="utf-8")
        _emit(on_log, f"opencode output received ({len(raw)} chars)")

        tailored = extract_latex(raw)
        tailored = validate_only_skills_changed(base, tailored, on_log=on_log)
        validate_latex(tailored)
        (run_dir / "resume.tex").write_text(tailored, encoding="utf-8")
        _emit(on_log, "saved tailored resume.tex")

        diff = make_diff(base, tailored)
        (run_dir / "diff.patch").write_text(diff, encoding="utf-8")
        _emit(on_log, f"diff generated ({len(diff.splitlines())} lines)")

        compile_dir = workdir / "build"
        compile_dir.mkdir()
        _emit(on_log, "compiling PDF with dockerized pdflatex...")
        pdf_path = compile_pdf(tailored, compile_dir, on_log=on_log)
        shutil.copy2(pdf_path, run_dir / "resume.pdf")
        _emit(on_log, f"saved dist/{run_dir.name}/resume.pdf")

    download_name = f"resume_{slug}.pdf" if slug != "tailored" else "resume_tailored.pdf"
    tex_name = download_name.replace(".pdf", ".tex")
    meta = {
        "run_id": run_dir.name,
        "pdf_name": download_name,
        "tex_name": tex_name,
    }
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    _emit(on_log, "done")
    return {
        "run_dir": str(run_dir),
        "run_id": run_dir.name,
        "pdf_path": str(run_dir / "resume.pdf"),
        "tex_path": str(run_dir / "resume.tex"),
        "pdf_name": download_name,
        "tex_name": tex_name,
        "diff": diff,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "r3sume/0.1"

    def _send(self, status: int, body: bytes, content_type: str = "text/plain; charset=utf-8", headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def _send_ndjson_headers(self, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        # chunked transfer
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _write_chunk(self, data: bytes) -> None:
        try:
            self.wfile.write(f"{len(data):x}\r\n".encode("ascii"))
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _write_ndjson(self, obj: dict) -> None:
        payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self._write_chunk(payload)

    def _end_chunks(self) -> None:
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/health":
            self._send_json(200, {"ok": True})
            return
        if path == "/api/template":
            if not TEMPLATE_PATH.exists():
                self._send_json(404, {"error": "Base template not set. Save a .tex template first."})
                return
            self._send(200, TEMPLATE_PATH.read_bytes(), "text/plain; charset=utf-8")
            return
        if path == "/" or path == "/index.html":
            p = STATIC_DIR / "index.html"
            if not p.exists():
                self._send(404, b"index.html not found")
                return
            self._send(200, p.read_bytes(), "text/html; charset=utf-8")
            return

        # Download endpoints: /api/download/<run_id>/(pdf|tex)
        m = re.fullmatch(r"/api/download/([A-Za-z0-9._-]+)/(pdf|tex)", path)
        if m:
            run_id, kind = m.group(1), m.group(2)
            run_dir = (DIST_DIR / run_id).resolve()
            if DIST_DIR.resolve() not in run_dir.parents and run_dir != DIST_DIR.resolve():
                self._send_json(404, {"error": "Not found"})
                return
            meta_path = run_dir / "meta.json"
            meta = {}
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
            if kind == "pdf":
                f = run_dir / "resume.pdf"
                name = meta.get("pdf_name") or f"resume_{run_id}.pdf"
                ctype = "application/pdf"
            else:
                f = run_dir / "resume.tex"
                name = meta.get("tex_name") or f"resume_{run_id}.tex"
                ctype = "application/x-tex; charset=utf-8"
            if not f.exists():
                self._send_json(404, {"error": "File not found"})
                return
            data = f.read_bytes()
            self._send(200, data, ctype, {"Content-Disposition": f'attachment; filename="{name}"'})
            return

        # serve static files (simple)
        safe = path.lstrip("/")
        p = (STATIC_DIR / safe).resolve()
        if STATIC_DIR.resolve() in p.parents and p.is_file():
            ctype = "text/plain; charset=utf-8"
            if p.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif p.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            self._send(200, p.read_bytes(), ctype)
            return
        self._send(404, b"Not found")

    def do_POST(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/template":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            tex = payload.get("tex") or ""
            if not isinstance(tex, str):
                self._send_json(400, {"error": "tex must be a string"})
                return
            tex = tex.strip()
            if not tex:
                self._send_json(400, {"error": "Template is empty"})
                return
            if len(tex) > 500_000:
                self._send_json(400, {"error": "Template too large"})
                return
            if "\\documentclass" not in tex or "\\end{document}" not in tex:
                self._send_json(400, {"error": "Template must be a complete LaTeX document (missing \\documentclass or \\end{document})"})
                return
            TEMPLATE_PATH.write_text(tex + "\n", encoding="utf-8")
            log(f"saved base template: {TEMPLATE_PATH}")
            self._send_json(200, {"ok": True, "path": str(TEMPLATE_PATH)})
            return

        if path == "/api/compile":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            tex = payload.get("tex") or ""
            if not isinstance(tex, str):
                self._send_json(400, {"error": "tex must be a string"})
                return
            try:
                pdf_bytes = compile_tex_to_pdf_bytes(tex)
            except subprocess.TimeoutExpired:
                self._send_json(504, {"error": "Compilation timed out"})
                return
            except Exception as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send(200, pdf_bytes, "application/pdf", {"Content-Disposition": 'inline; filename="preview.pdf"'})
            return

        if path != "/api/tailor":
            self._send_json(404, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            self._send_json(400, {"error": "Invalid JSON body"})
            return

        jd = (payload.get("jd") or "").strip()
        company = (payload.get("company") or "").strip()
        role = (payload.get("role") or "").strip()
        if not jd:
            self._send_json(400, {"error": "Job description (jd) is required"})
            return
        if len(jd) > MAX_JD_CHARS:
            self._send_json(400, {"error": f"Job description too long (max {MAX_JD_CHARS} chars)"})
            return

        # Stream NDJSON logs + final result
        self._send_ndjson_headers(200)

        def on_log(msg: str) -> None:
            self._write_ndjson({"type": "log", "ts": time.strftime("%H:%M:%S"), "msg": msg})

        try:
            result = tailor(jd, company, role, on_log=on_log)
            self._write_ndjson({
                "type": "done",
                "ok": True,
                "run_id": result["run_id"],
                "pdf_name": result["pdf_name"],
                "tex_name": result["tex_name"],
                "diff": result["diff"],
            })
        except subprocess.TimeoutExpired:
            self._write_ndjson({"type": "error", "error": "Tailoring timed out. Try again."})
        except Exception as e:
            log(f"error: {e}")
            self._write_ndjson({"type": "error", "error": str(e)})
        finally:
            self._end_chunks()

    def log_message(self, fmt: str, *args) -> None:
        print(f"[r3sume] {self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    log(f"listening on http://{HOST}:{PORT}")
    if TEMPLATE_PATH.exists():
        log(f"template: {TEMPLATE_PATH}")
    else:
        log(f"template not set yet: {TEMPLATE_PATH} (set it from the UI)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
