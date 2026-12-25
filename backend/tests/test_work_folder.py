"""
Concurrent jobs for the same company + role must not share files on disk.

    cd backend && python -m unittest discover tests
"""
import asyncio
import shutil
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

from test_event_loop import FakeBucket, fake_store, main, record  # noqa: E402

JOB = {"company": "Acme", "role": "Dev"}


def auth(user):
    return {"Authorization": f"Bearer {user}"}


def compile_copy(tex, path):
    """Stand-in for pdflatex: the "PDF" is whatever .tex is on disk."""
    path.write_text(tex)
    pdf = path.with_suffix(".pdf")
    pdf.write_text(path.read_text())
    return pdf


class WorkFolder(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t")
        self.addAsyncCleanup(self.client.aclose)
        for leftover in main.OUTPUT_DIR.iterdir():
            if leftover.is_dir():
                shutil.rmtree(leftover)

    def folders(self):
        return [p.name for p in main.OUTPUT_DIR.iterdir() if p.is_dir()]

    def patch(self, name, value):
        patcher = mock.patch.object(main, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def supabase_mode(self):
        """Each user's token is their id; returns {user: (folder, tex, pdf)} as saved."""
        saved = {}
        store = fake_store(FakeBucket())
        store.verify_user = lambda token: token

        def save(user_id, company, role, folder, tex, pdf, resume_id=None):
            saved[user_id] = (folder, tex.read_text(), pdf.read_text())
            return record(1)

        store.save = save
        self.patch("store", store)
        return saved

    def compile_in_lockstep(self):
        """Both jobs have written their .tex before either produces its PDF."""
        barrier = threading.Barrier(2, timeout=5)

        def compile_tex(tex, path):
            path.write_text(tex)
            barrier.wait()
            pdf = path.with_suffix(".pdf")
            pdf.write_text(path.read_text())
            return pdf

        self.patch("_compile_tex_sync", compile_tex)

    def assert_each_got_their_own(self, responses, saved):
        self.assertEqual([r.status_code for r in responses], [200, 200], [r.text for r in responses])
        self.assertEqual(saved, {u: ("Acme_Dev", f"{u} resume", f"{u} resume") for u in ("ann", "bob")})
        self.assertEqual(self.folders(), [])

    async def test_concurrent_tailor(self):
        saved = self.supabase_mode()
        self.compile_in_lockstep()
        self.patch("tailor_resume_with_gemini", lambda jd, *a: jd)
        responses = await asyncio.gather(*(
            self.client.post("/tailor", data={**JOB, "jd_text": f"{u} resume"}, headers=auth(u))
            for u in ("ann", "bob")))
        self.assert_each_got_their_own(responses, saved)

    async def test_concurrent_recompile(self):
        saved = self.supabase_mode()
        self.compile_in_lockstep()
        self.patch("prepare_tex", lambda tex, *a: tex)
        responses = await asyncio.gather(*(
            self.client.post("/recompile", data=JOB, files={"tex_file": ("a.tex", f"{u} resume")}, headers=auth(u))
            for u in ("ann", "bob")))
        self.assert_each_got_their_own(responses, saved)

    async def test_scratch_is_removed_when_compilation_fails(self):
        self.supabase_mode()
        self.patch("MAX_LATEX_REPAIR_ATTEMPTS", 0)
        self.patch("tailor_resume_with_gemini", lambda *a: "x")

        def broken(tex, path):
            path.write_text(tex)
            raise main.LatexCompileError("! Undefined control sequence.")

        self.patch("_compile_tex_sync", broken)
        response = await self.client.post("/tailor", data={**JOB, "jd_text": "x"}, headers=auth("ann"))
        self.assertEqual(response.status_code, 500)
        self.assertIn("Undefined control sequence", response.json()["detail"])
        self.assertEqual(self.folders(), [])

    async def test_local_mode_keeps_the_named_folder(self):
        self.patch("tailor_resume_with_gemini", lambda jd, *a: jd)
        self.patch("_compile_tex_sync", compile_copy)
        for jd in ("first", "second"):
            response = await self.client.post("/tailor", data={**JOB, "jd_text": jd})
            self.assertEqual(response.status_code, 200, response.text)
            resume = response.json()["resume"]
            self.assertEqual(resume["id"], "Acme_Dev")
            self.assertEqual((await self.client.get(resume["pdf_download_url"])).text, jd)
        self.assertEqual(self.folders(), ["Acme_Dev"])


if __name__ == "__main__":
    unittest.main()
