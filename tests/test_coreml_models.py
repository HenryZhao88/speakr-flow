import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from src import coreml_models as models


class ModelInstallTests(unittest.TestCase):
    def test_only_verified_complete_bundle_becomes_available_offline(self):
        payload = b"model bytes"
        digest = hashlib.sha256(payload).hexdigest()
        name = models.MODEL_FILES["english"]
        manifest = {
            "model_revision": "one", "tokenizer_revision": "two",
            "models": {name: {"weights/weight.bin": (len(payload), digest)}},
            "tokenizer": {"tokenizer.json": (len(payload), digest)},
        }
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(models, "MODELS_DIR", Path(root)), \
                mock.patch.object(models, "_manifest", return_value=manifest), \
                mock.patch.object(models.requests, "Session") as session:
            get = session.return_value.__enter__.return_value.get
            reply = get.return_value.__enter__.return_value
            reply.iter_content.side_effect = [[payload], [b"broken"]]
            with self.assertRaisesRegex(ValueError, "corrupt download"):
                models.download_model("english")
            self.assertEqual(list(Path(root).iterdir()), [])
            reply.iter_content.side_effect = [[payload], [payload]]
            progress = mock.Mock()
            bundle = models.download_model("english", progress)
            self.assertEqual((bundle / "weights/weight.bin").read_bytes(), payload)
            self.assertEqual((bundle / "tokenizer.json").read_bytes(), payload)
            progress.assert_called_with(2 * len(payload), 2 * len(payload))
            get.reset_mock()
            self.assertEqual(models.download_model("english"), bundle)
            get.assert_not_called()
