import hashlib
import re
import unittest
from pathlib import Path

from photo_ingest.config import CHUNK_SIZE

DOC = Path(__file__).parent.parent / "docs" / "api.md"


class VectorTest(unittest.TestCase):
    def test_documented_vectors(self):
        for data in (b"", b"abc", bytes(CHUNK_SIZE + 1)):
            joined = b"".join(hashlib.sha256(data[i:i + CHUNK_SIZE]).digest() for i in range(0, len(data), CHUNK_SIZE))
            self.assertIn(hashlib.sha256(joined).hexdigest(), re.findall(r"[0-9a-f]{64}", DOC.read_text()))
