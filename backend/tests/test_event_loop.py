"""
Regression tests for the Render "HTTP health check failed (timed out after 5
seconds)" restarts: blocking work must not stall the event loop, and slow Gemini
calls must not hold up unrelated requests.

    cd backend && python -m unittest discover tests
"""
import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_tmp = tempfile.TemporaryDirectory()
os.environ.update({
    "GEMINI_API_KEYS": "dummy", "TEST_MODE": "false", "ACCESS_CODE": "",
    "SUPABASE_URL": "", "SUPABASE_SERVICE_ROLE_KEY": "",
    "RESUMES_DIR": _tmp.name, "GEMINI_USAGE_FILE": f"{_tmp.name}/usage.json",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

import main  # noqa: E402
from resume_store import ResumeRecord, ResumeStore  # noqa: E402

LATENCY = 0.1
AUTH = {"Authorization": "Bearer token"}


def record(i) -> ResumeRecord:
    return ResumeRecord(
        id=str(i), user_id="u1", company=f"C{i}", role="R", folder=f"C{i}_R",
        tex_path=f"u1/{i}/my cv.tex", pdf_path=f"u1/{i}/cv.pdf",
        created_at="2026-01-01", updated_at="2026-01-01", expires_at="2099-01-01",
    )


class FakeBucket:
    """Signs like Supabase: every call is a blocking round trip; missing objects get a null URL."""

    def __init__(self, missing=()):
        self.calls = 0
        self.missing = missing

    def _sign(self, path):
        return None if path in self.missing else f"https://sb/sign/{path}?token=t"

    def create_signed_url(self, path, expires_in, options=None):
        self.calls += 1
        time.sleep(LATENCY)
        return {"signedURL": self._sign(path)}

    def create_signed_urls(self, paths, expires_in, options=None):
        self.calls += 1
        time.sleep(LATENCY)
        return [{"path": p, "error": None, "signedURL": self._sign(p)} for p in paths]


def fake_store(bucket, records=()) -> ResumeStore:
    store = ResumeStore(None, None, "resumes", 24)
    store.enabled = True
    store._storage = lambda: bucket
    store.verify_user = lambda token: "u1"
    store.list = lambda user_id: list(records)
    store.get_template = lambda user_id: None
    store.save = lambda *args: record(1)
    return store


class SignedUrls(unittest.TestCase):
    def test_one_round_trip_regardless_of_count(self):
        bucket = FakeBucket()
        urls = fake_store(bucket).urls_for([record(i) for i in range(20)])
        self.assertEqual(bucket.calls, 1)
        self.assertEqual(len(urls), 20)
        self.assertEqual(urls[3], {
            "pdf_url": "https://sb/sign/u1/3/cv.pdf?token=t",
            "pdf_download_url": "https://sb/sign/u1/3/cv.pdf?token=t&download=cv.pdf",
            "tex_url": "https://sb/sign/u1/3/my cv.tex?token=t&download=my%20cv.tex",
        })

    def test_missing_object_only_affects_its_own_url(self):
        first, second = fake_store(FakeBucket(missing={"u1/0/cv.pdf"})).urls_for([record(0), record(1)])
        self.assertIsNone(first["pdf_url"])
        self.assertIsNone(first["pdf_download_url"])
        self.assertIsNotNone(first["tex_url"])
        self.assertIsNotNone(second["pdf_url"])

    def test_no_pdf_and_no_records(self):
        bucket = FakeBucket()
        store = fake_store(bucket)
        self.assertEqual(store.urls_for([]), [])
        self.assertEqual(bucket.calls, 0)
        rec = record(0)
        rec.pdf_path = None
        self.assertIsNone(store.urls_for([rec])[0]["pdf_download_url"])


class Responsiveness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t")
        self.addAsyncCleanup(self.client.aclose)

    async def longest_stall(self, request) -> float:
        """Run `request`, returning the longest time the event loop was unresponsive."""
        worst, done = 0.0, False

        async def heartbeat():
            nonlocal worst
            while not done:
                start = time.perf_counter()
                await asyncio.sleep(0.005)
                worst = max(worst, time.perf_counter() - start)

        beat = asyncio.create_task(heartbeat())
        await asyncio.sleep(0.02)
        response = await request
        done = True
        await beat
        self.assertEqual(response.status_code, 200, response.text)
        return worst

    async def test_listing_resumes_does_not_stall_the_loop(self):
        with mock.patch.object(main, "store", fake_store(FakeBucket(), [record(i) for i in range(5)])):
            stall = await self.longest_stall(self.client.get("/resumes", headers=AUTH))
        self.assertLess(stall, LATENCY * 0.8)

    async def test_tailoring_does_not_stall_the_loop(self):
        def compile_ok(tex, path):
            path.write_text(tex)
            path.with_suffix(".pdf").write_bytes(b"%PDF")
            return path.with_suffix(".pdf")

        with mock.patch.object(main, "store", fake_store(FakeBucket())), \
                mock.patch.object(main, "tailor_resume_with_gemini", lambda *a: "tex"), \
                mock.patch.object(main, "_compile_tex_sync", compile_ok):
            stall = await self.longest_stall(self.client.post(
                "/tailor", data={"company": "A", "role": "B", "jd_text": "x"}, headers=AUTH))
        self.assertLess(stall, LATENCY * 0.8)

    async def test_recompile_sanitising_does_not_stall_the_loop(self):
        def slow_prepare(*args, **kwargs):
            time.sleep(LATENCY)
            return "tex"

        def compile_ok(tex, path):
            path.write_text(tex)
            path.with_suffix(".pdf").write_bytes(b"%PDF")
            return path.with_suffix(".pdf")

        with mock.patch.object(main, "prepare_tex", slow_prepare), \
                mock.patch.object(main, "_compile_tex_sync", compile_ok):
            stall = await self.longest_stall(self.client.post(
                "/recompile", data={"company": "A", "role": "B"}, files={"tex_file": ("a.tex", b"x")}))
        self.assertLess(stall, LATENCY * 0.8)

    async def test_history_loads_while_gemini_is_saturated(self):
        release = threading.Event()

        def stuck_gemini(*args):
            release.wait(10)
            raise main.HTTPException(status_code=503, detail="busy")

        with mock.patch.object(main, "store", fake_store(FakeBucket(), [record(1)])), \
                mock.patch.object(main, "tailor_resume_with_gemini", stuck_gemini):
            jobs = [asyncio.create_task(self.client.post(
                "/tailor", data={"company": f"A{i}", "role": "B", "jd_text": "x"}, headers=AUTH)) for i in range(6)]
            try:
                await asyncio.sleep(0.1)
                response = await asyncio.wait_for(self.client.get("/resumes", headers=AUTH), timeout=2)
                self.assertEqual(len(response.json()["resumes"]), 1)
            finally:
                release.set()
                results = await asyncio.gather(*jobs)
            self.assertEqual({r.status_code for r in results}, {503})


if __name__ == "__main__":
    unittest.main()
