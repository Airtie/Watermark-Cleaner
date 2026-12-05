"""Developer tests (run: python3 -m unittest discover -s tests, from _app_source).
They need no network and no window. The end-to-end tests start the bundled engine locally.
"""
import os
import queue
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC / "app"))
sys.path.insert(0, str(SRC / "vendor" / "watermarks-remover" / "service" / "scripts"))

from wmcleaner import formats, reports, saver  # noqa: E402


class FormatsMatchRepo(unittest.TestCase):
    def test_extension_tables_agree_with_vendored_repo(self):
        import format_dispatch as fd

        self.assertEqual(formats.IMAGE_EXTS, set(fd.IMAGE_EXTS))
        self.assertEqual(formats.CONTAINER_EXTS, set(fd.CONTAINER_EXTS))
        self.assertEqual(formats.AV_EXTS, set(fd.AV_EXTS))
        self.assertEqual(formats.TEXT_EXTS, set(fd.TEXT_EXTS))

    def test_every_requested_type_is_supported(self):
        for ext in "png jpg jpeg webp avif heic bmp gif tiff svg pdf docx xlsx pptx epub odt html md mp4 mov m4a m4v wav mp3 flac".split():
            self.assertTrue(formats.classify(f"x.{ext}", 10, 1 << 30).supported, ext)

    def test_routing(self):
        self.assertEqual(formats.classify("a.txt", 10, 100).route, formats.ROUTE_TEXT)
        self.assertEqual(formats.classify("a.pdf", 10, 100).route, formats.ROUTE_SERVICE)
        self.assertEqual(formats.classify("a.pdf", 1000, 100).route, formats.ROUTE_CLI)
        self.assertFalse(formats.classify("a.exe", 10, 100).supported)


class Collect(unittest.TestCase):
    def test_folder_walk_skips_hidden_and_unknown(self):
        d = Path(tempfile.mkdtemp())
        try:
            (d / "f" / "sub").mkdir(parents=True)
            for n in ("f/a.txt", "f/sub/b.png", "f/.hidden.txt", "f/c.exe"):
                (d / n).write_text("x")
            cands, ignored = formats.collect([str(d / "f")])
            self.assertEqual(sorted(c.rel for c in cands), ["f/a.txt", "f/sub/b.png"])
            self.assertEqual(ignored, 1)
        finally:
            shutil.rmtree(d)


class Reports(unittest.TestCase):
    def test_not_clean_when_warning_present(self):
        status, _ = reports.interpret_clean("container", {"changed": False, "actions": ["warning: exiftool missing"]})
        self.assertEqual(status, reports.ATTENTION)

    def test_clean_when_nothing_found(self):
        self.assertEqual(reports.interpret_clean("image", {"changed": False, "actions": []})[0], reports.CLEAN)

    def test_engine_informational_tag_does_not_hide_real_hit(self):
        # Seen with a real MP4: the engine tags a genuine "OpenAI" hit as "informational".
        rep = {"has_ai_metadata": True, "findings": ["MP4 moov/udta box: OpenAI"], "findings_confidence": ["informational"]}
        status, detail = reports.interpret_inspect("av", rep)
        self.assertEqual(status, reports.FOUND)
        self.assertTrue(detail.startswith("1 item"), detail)
        self.assertIn("OpenAI", reports.describe("inspect", "av", rep, status, "a.mp4"))

    def test_not_needed_notes_are_not_counted_as_removals(self):
        rep = {"changed": True, "actions": ["exiftool -all= (rc=0)", "deep image pass not needed for AI/C2PA markers"]}
        self.assertEqual(reports.interpret_clean("container", rep), (reports.CLEANED, "Removed 1 item"))

    def test_still_has_c2pa_is_attention(self):
        self.assertEqual(reports.interpret_clean("image", {"changed": True, "still_has_c2pa": True, "actions": ["x"]})[0], reports.ATTENTION)


class _Item:
    def __init__(self, name, rel, path, out_path, size=0, mtime_ns=0, mode="clean", status=reports.CLEANED):
        self.name, self.rel, self.path, self.out_path = name, rel, path, out_path
        self.size, self.mtime_ns, self.mode, self.status = size, mtime_ns, mode, status


class Saver(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.orig = self.d / "in" / "a.txt"
        self.orig.parent.mkdir()
        self.orig.write_text("original")
        self.out = self.d / "staged.txt"
        self.out.write_text("cleaned")
        st = self.orig.stat()
        self.item = _Item("a.txt", "in/a.txt", str(self.orig), str(self.out), st.st_size, st.st_mtime_ns)

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_save_never_touches_original_and_never_overwrites(self):
        dest = self.d / "out"
        r1 = saver.save_to_folder([self.item], str(dest))
        r2 = saver.save_to_folder([self.item], str(dest))
        self.assertEqual(self.orig.read_text(), "original")
        self.assertEqual(len(r1.saved), 1)
        self.assertNotEqual(r1.saved[0][1], r2.saved[0][1])
        self.assertTrue(Path(r1.saved[0][1]).name.endswith("-cleaned.txt"))

    def test_save_into_same_folder_without_suffix_does_not_overwrite(self):
        r = saver.save_to_folder([self.item], str(self.orig.parent), add_suffix=False, keep_structure=False)
        self.assertEqual(self.orig.read_text(), "original")
        self.assertNotEqual(r.saved[0][1], str(self.orig))

    def test_skips_files_without_output(self):
        clean = _Item("b.txt", "b.txt", "x", None, status=reports.CLEAN)
        r = saver.save_to_folder([clean], str(self.d / "o"))
        self.assertEqual((len(r.saved), len(r.skipped)), (0, 1))

    def test_replace_originals(self):
        r = saver.replace_originals([self.item])
        self.assertEqual(self.orig.read_text(), "cleaned")
        self.assertEqual(len(r.saved), 1)

    def test_replace_refuses_if_file_changed_since(self):
        time.sleep(0.01)
        self.orig.write_text("edited by someone else")
        r = saver.replace_originals([self.item])
        self.assertEqual(self.orig.read_text(), "edited by someone else")
        self.assertEqual(len(r.skipped), 1)


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        os.environ["WMC_DATA_ROOT"] = str(cls.tmp / "data")
        os.environ["WMC_RESOURCE_ROOT"] = str(SRC)
        from wmcleaner import engine, paths, settings

        cls.engine_mod = engine
        cls.settings = settings.Settings()
        cls.q = queue.Queue()
        cls.eng = engine.Engine(paths.get_layout(), lambda: cls.settings, cls.q)
        cls.eng.start()
        t0 = time.time()
        while cls.eng.service.state not in ("ready", "failed") and time.time() - t0 < 60:
            time.sleep(0.2)
        assert cls.eng.service.state == "ready"

    @classmethod
    def tearDownClass(cls):
        cls.eng.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_one(self, path, mode="clean"):
        items = self.eng.make_items([formats.Candidate(str(path), Path(path).name)])
        self.assertTrue(self.eng.start_batch(items, mode))
        while self.q.get(timeout=120)[0] != "batch_done":
            pass
        return items[0]

    def test_text_file_layer_a(self):
        p = self.tmp / "t.txt"
        p.write_text("a​b‮c", encoding="utf-8")
        it = self.run_one(p)
        self.assertEqual(it.status, reports.CLEANED)
        self.assertEqual(Path(it.out_path).read_text(encoding="utf-8"), "abc")

    def test_non_utf8_text_is_left_alone(self):
        p = self.tmp / "latin.txt"
        p.write_bytes("caf\xe9".encode("latin-1"))
        it = self.run_one(p)
        self.assertEqual(it.status, reports.ERROR)

    def test_unsupported(self):
        p = self.tmp / "x.exe"
        p.write_bytes(b"MZ")
        items = self.eng.make_items([formats.Candidate(str(p), "x.exe")])
        self.assertEqual(items[0].status, reports.UNSUPPORTED)

    def test_corrupt_file_reports_error_not_crash(self):
        p = self.tmp / "bad.png"
        p.write_bytes(b"not really a png")
        it = self.run_one(p)
        self.assertIn(it.status, (reports.ERROR, reports.UNSUPPORTED))

    def test_cancel_stops_queue(self):
        files = []
        for i in range(30):
            p = self.tmp / f"c{i}.txt"
            p.write_text("x" * 1000 + "​")
            files.append(formats.Candidate(str(p), p.name))
        items = self.eng.make_items(files)
        self.eng.start_batch(items, "clean")
        time.sleep(0.15)
        self.eng.cancel()
        while True:
            ev = self.q.get(timeout=60)
            if ev[0] == "batch_done":
                break
        self.assertTrue(any(i.status == reports.STOPPED for i in items) or all(i.status == reports.CLEANED for i in items))
        # and the app is usable again afterwards
        it = self.run_one(self.tmp / "c0.txt", "inspect")
        self.assertIn(it.status, (reports.FOUND, reports.LOOKS_CLEAN))

    def test_large_file_uses_streaming_route(self):
        p = self.tmp / "big.md"
        p.write_text("# t​\n" + "word " * 5000)
        old = self.engine_mod.LARGE_BYTES
        self.engine_mod.LARGE_BYTES = 1000
        try:
            it = self.run_one(p)
        finally:
            self.engine_mod.LARGE_BYTES = old
        self.assertEqual(it.route, formats.ROUTE_CLI)
        self.assertEqual(it.status, reports.CLEANED)

    def test_pasted_text_big(self):
        text = ("Lorem ipsum ​dolor sit. " * 200_000)  # about 5 MB
        t0 = time.time()
        self.eng.clean_pasted_text(text)
        while True:
            ev = self.q.get(timeout=120)
            if ev[0] in ("text_done", "text_error"):
                break
        self.assertEqual(ev[0], "text_done", ev[1])
        self.assertNotIn("​", ev[1]["cleaned"])
        self.assertLess(time.time() - t0, 60)


if __name__ == "__main__":
    unittest.main()
