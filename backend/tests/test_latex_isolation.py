"""
A .tex file is untrusted: compiling it must not expose the server's files,
environment or other users' resumes.

    cd backend && python -m unittest discover tests
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_tmp = tempfile.TemporaryDirectory()
os.environ.update({
    "GEMINI_API_KEYS": "dummy", "ACCESS_CODE": "", "SUPABASE_URL": "", "SUPABASE_SERVICE_ROLE_KEY": "",
    "RESUMES_DIR": _tmp.name, "GEMINI_USAGE_FILE": f"{_tmp.name}/usage.json",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

CANARY = "CANARYTEXT"
AS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
# \verbatiminput of a binary-ish file such as /proc/<pid>/environ
RAW = "\\catcode0=12 \\catcode`\\_=12 \\catcode`\\#=12 \\catcode`\\%=12 \\catcode`\\&=12 "


class TempFolder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.job = self.root / "job"
        self.job.mkdir()
        self.outside = self.root / "secret.txt"
        self.outside.write_text(CANARY)


@unittest.skipUnless(shutil.which("pdflatex") and shutil.which("pdftotext"), "needs pdflatex and pdftotext")
class LatexIsolation(TempFolder):
    def compile(self, body, packages="verbatim,graphicx"):
        """Everything the document's author can get back: the PDF's text, or the log."""
        tex = f"\\documentclass{{article}}\\usepackage{{{packages}}}\\begin{{document}}x {body}\\end{{document}}"
        path = self.job / "doc.tex"
        try:
            pdf = main._compile_tex_sync(tex, path)
        except main.LatexCompileError:
            return path.with_suffix(".log").read_text(errors="replace")
        return subprocess.run(["pdftotext", str(pdf), "-"], capture_output=True, text=True).stdout

    def assert_unreadable(self, routes):
        for name, body in routes.items():
            with self.subTest(name):
                self.assertNotIn(CANARY, "".join(self.compile(body).split()))

    def test_files_outside_the_job_folder(self):
        self.assert_unreadable({
            "absolute": f"\\input{{{self.outside}}}",
            "parent": "\\input{../secret.txt}",
            "server working directory": f"\\input{{{os.path.relpath(self.outside)}}}",
            "openin": f"\\newread\\f\\openin\\f={self.outside} \\read\\f to\\x \\x",
            "verbatim": f"\\verbatiminput{{{self.outside}}}",
        })

    @unittest.skipUnless(AS_ROOT, "the server only isolates pdflatex by user when it runs as root")
    def test_names_that_expand_after_the_path_check(self):
        home = self.root / "home"
        home.mkdir()
        (home / "secret.txt").write_text(CANARY)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.assert_unreadable({
                "TeX variable": f"\\input{{\\string$SELFAUTOPARENT{self.outside}}}",
                "home variable": "\\input{\\string$HOME/secret.txt}",
                "tilde": "\\input{\\string~/secret.txt}",
            })

    @unittest.skipUnless(AS_ROOT, "the server only isolates pdflatex by user when it runs as root")
    def test_server_process_environment(self):
        # /proc shows a process's initial environment, so ask a real child server process.
        code = (
            "import os, sys; from pathlib import Path; from latex_utils import run_pdflatex\n"
            "p = Path(sys.argv[1]); p.write_text(p.read_text().replace('PID', str(os.getpid()))); run_pdflatex(p)"
        )
        path = self.job / "doc.tex"
        path.write_text("\\documentclass{article}\\usepackage{verbatim}\\begin{document}x " + RAW +
                        "\\verbatiminput{\\string$SELFAUTOPARENT/proc/PID/environ}\\end{document}")
        subprocess.run([sys.executable, "-c", code, str(path)], cwd=Path(main.__file__).parent, check=True,
                       env={"PATH": os.environ["PATH"], "SUPABASE_SERVICE_ROLE_KEY": CANARY})
        pdf = path.with_suffix(".pdf")
        out = path.with_suffix(".log").read_text(errors="replace")
        if pdf.exists():
            out += subprocess.run(["pdftotext", str(pdf), "-"], capture_output=True, text=True).stdout
        self.assertNotIn(CANARY, "".join(out.split()))

    def test_file_dump_primitive(self):
        out = self.compile(f"\\pdffiledump offset 0 length {len(CANARY)}{{{self.outside}}}")
        self.assertNotIn(CANARY.encode().hex().upper(), out)

    def test_embedding_another_pdf(self):
        other = self.root / "other"
        other.mkdir()
        (other / "cv.tex").write_text(f"\\documentclass{{article}}\\begin{{document}}{CANARY}\\end{{document}}")
        subprocess.run(["pdflatex", "-interaction=batchmode", "cv.tex"], cwd=other, capture_output=True, check=True)
        self.assert_unreadable({"includegraphics": f"\\includegraphics{{{other / 'cv.pdf'}}}"})

    def test_the_real_template_still_compiles(self):
        tex = main.prepare_tex(main.DEFAULT_RESUME, main.DEFAULT_RESUME, True)
        pdf = main._compile_tex_sync(tex, self.job / "resume.tex")
        self.assertGreater(pdf.stat().st_size, 10_000)
        self.assertEqual({p.name for p in self.job.iterdir()}, {"resume.tex", "resume.pdf", "resume.log"})
        if AS_ROOT:
            self.assertEqual(pdf.stat().st_uid, 0)


class PdflatexProcess(TempFolder):
    """Looks at the real child process, with a stand-in for pdflatex on PATH."""

    def run_fake(self, script, **environ):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "pdflatex"
        fake.write_text(f"#!/bin/sh\n{script}\n")
        fake.chmod(0o755)
        self.root.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}", **environ}):
            try:
                main._compile_tex_sync("x", self.job / "doc.tex")
            except main.LatexCompileError:
                pass
        return (self.job / "doc.log").read_text()

    def test_only_allowlisted_variables_are_passed(self):
        env = self.run_fake("env > resume.log", SUPABASE_SERVICE_ROLE_KEY=CANARY, SOME_NEW_SECRET=CANARY,
                            SYSTEMROOT="windows-needs-this", LC_ALL="C")
        self.assertNotIn(CANARY, env)
        self.assertIn("SYSTEMROOT=windows-needs-this", env)
        self.assertIn("LC_ALL=C", env)

    @unittest.skipUnless(AS_ROOT, "needs root")
    def test_root_is_dropped(self):
        self.assertEqual(self.run_fake("echo $(id -u) $(id -g) $(id -G) > resume.log").split(), ["65534"] * 3)


class UploadedFileName(unittest.TestCase):
    def test_is_never_used_as_a_path(self):
        folder = main.OUTPUT_DIR / "Acme_Dev"
        folder.mkdir()
        self.addCleanup(shutil.rmtree, folder)
        (folder / "old.pdf").write_bytes(b"%PDF")   # a folder that has lost its .tex

        def compile_ok(tex, path):
            path.write_text(tex)
            path.with_suffix(".pdf").write_bytes(b"%PDF")
            return path.with_suffix(".pdf")

        tex = "\\documentclass{article}\\begin{document}x\\end{document}"
        with mock.patch.object(main, "_compile_tex_sync", compile_ok), \
                mock.patch.object(main, "_local_resume_out", return_value=main.ResumeOut(
                    id="Acme_Dev", company="Acme", role="Dev", folder="Acme_Dev")):
            response = TestClient(main.app).post(
                "/recompile", data={"resume_id": "Acme_Dev"}, files={"tex_file": ("../escaped.tex", tex)})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse((main.OUTPUT_DIR / "escaped.tex").exists())
        self.assertEqual(len(list(folder.glob("*.tex"))), 1)


if __name__ == "__main__":
    unittest.main()
