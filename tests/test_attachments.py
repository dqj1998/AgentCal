import tempfile
import unittest
from pathlib import Path

import httpx

from agentcal.attachments import AttachmentFetcher
from agentcal.runner.protocol import AgentError


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def pdf_with_text(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


class AttachmentFetcherTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.attachments = [
            {"file_id": "f1", "title": "AgentSafety.md", "mime_type": "text/markdown"},
            {"file_id": "f2", "title": "cover.jpeg", "mime_type": "image/jpeg"},
        ]

    def _fetch(self, handler, attachments=None):
        fetcher = AttachmentFetcher(lambda: "tok", client(handler), self.dir)
        return fetcher.materialize(attachments if attachments is not None else self.attachments, "run_1")

    @staticmethod
    def _ok(request):
        file_id = request.url.path.rsplit("/", 1)[-1]
        body = b"# AgentSafety\n\nbody" if file_id == "f1" else b"\xff\xd8\xff\xe0image"
        return httpx.Response(200, content=body)

    def test_text_and_image_are_materialized(self):
        seen = []

        def handler(request):
            seen.append((request.url.path, request.headers.get("authorization")))
            return self._ok(request)

        out = self._fetch(handler)
        self.assertIn("# AgentSafety", out["source_text"])
        self.assertIn("## AgentSafety.md", out["source_text"])
        self.assertEqual(out["source_text_verbatim"], "# AgentSafety\n\nbody")
        self.assertEqual(len(out["images"]), 1)
        image = Path(out["images"][0]["path"])
        self.assertTrue(image.exists())
        self.assertEqual(image.read_bytes(), b"\xff\xd8\xff\xe0image")
        self.assertEqual(image.parent, self.dir / "run_1" / "attachments")
        self.assertTrue(all(auth == "Bearer tok" for _, auth in seen))

    def test_insufficient_scope_is_human_required(self):
        with self.assertRaises(AgentError) as ctx:
            self._fetch(lambda request: httpx.Response(403, json={}))
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("drive_scope_missing", str(ctx.exception))

    def test_disabled_drive_api_is_reported(self):
        body = {"error": {"code": 403, "errors": [{"reason": "accessNotConfigured"}]}}
        with self.assertRaises(AgentError) as ctx:
            self._fetch(lambda request: httpx.Response(403, json=body))
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("drive_api_disabled", str(ctx.exception))

    def test_missing_file_is_policy(self):
        with self.assertRaises(AgentError) as ctx:
            self._fetch(lambda request: httpx.Response(404, json={}))
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("attachment_missing", str(ctx.exception))

    def test_server_error_is_transient(self):
        with self.assertRaises(AgentError) as ctx:
            self._fetch(lambda request: httpx.Response(503, json={}))
        self.assertEqual(ctx.exception.error_class, "transient")

    def test_video_is_materialized_as_media_only(self):
        attachments = [{"file_id": "f5", "title": "clip.mp4", "mime_type": "video/mp4"}]
        out = self._fetch(lambda request: httpx.Response(200, content=b"video-bytes"), attachments)
        self.assertEqual(out["images"], [])
        self.assertEqual(len(out["media"]), 1)
        self.assertTrue(Path(out["media"][0]["path"]).exists())
        self.assertEqual(out["media"][0]["mime"], "video/mp4")

    def test_pdf_text_becomes_source_text(self):
        attachments = [{"file_id": "f3", "title": "draft.pdf", "mime_type": "application/pdf"}]
        pdf = pdf_with_text("Surgical Prompting local model")
        out = self._fetch(lambda request: httpx.Response(200, content=pdf), attachments)
        self.assertEqual(out["skipped"], [])
        self.assertIn("## draft.pdf", out["source_text"])
        self.assertIn("Surgical Prompting local model", out["source_text"])
        self.assertEqual(out["source_text_verbatim"], "Surgical Prompting local model")
        self.assertEqual(out["images"], [])

    def test_unknown_type_is_skipped(self):
        attachments = [
            {
                "file_id": "f3",
                "title": "deck.docx",
                "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            }
        ]
        out = self._fetch(lambda request: httpx.Response(200, content=b"x"), attachments)
        self.assertEqual(out["skipped"], ["deck.docx"])
        self.assertEqual(out["source_text"], "")
        self.assertEqual(out["images"], [])

    def test_oversized_attachment_is_policy(self):
        attachments = [{"file_id": "f4", "title": "big.jpeg", "mime_type": "image/jpeg"}]
        with self.assertRaises(AgentError) as ctx:
            self._fetch(lambda request: httpx.Response(200, content=b"x" * 21_000_000), attachments)
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("too_large", str(ctx.exception))
