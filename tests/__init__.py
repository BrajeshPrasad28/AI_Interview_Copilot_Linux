import os
import tempfile
import hashlib

# Ensure all tests run with isolated temporary data dir inside workspace/temp
if "INTERVIEW_TOOL_DATA_DIR" not in os.environ:
    _test_dir = tempfile.mkdtemp(prefix="test_interview_data_")
    os.environ["INTERVIEW_TOOL_DATA_DIR"] = _test_dir

from core import secure_storage

secure_storage._get_encryption_key = lambda: hashlib.sha256(b"interview-tool-test-key").digest()
