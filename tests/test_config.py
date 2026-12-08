import tempfile
import unittest
from pathlib import Path

from signal_voice_transcriber.config import ConfigurationError, load_settings


ROOT = Path(__file__).resolve().parent.parent


class ConfigTests(unittest.TestCase):
    def write(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.ini"
        path.write_text(text, encoding="utf-8")
        return path

    def test_default_template_with_password_file(self):
        password = self.write("app-password\n")
        text = (ROOT / "config_default.ini").read_text(encoding="utf-8")
        text = text.replace("passwordfile =", "passwordfile = {}".format(password))
        settings = load_settings(self.write(text), signal_account="+999")
        self.assertEqual(settings.signal_number, "+999")
        self.assertEqual(settings.nextcloud_password, "app-password")
        self.assertEqual(settings.effective_transcript_folder, "Signal Voice Messages")
        self.assertEqual(settings.transcript_names, ("{stem}.txt",))
        self.assertTrue(settings.reply_template.endswith(":\n{transcript}"))
        self.assertEqual(settings.exclude, ("+1234567",))

    def test_invalid_settings_are_rejected(self):
        base = "[SIGNAL]\nsignalnumber=+1\n[NEXTCLOUD]\nurl=https://c\nuser=u\npassword=p\n"
        load_settings(self.write(base))
        for broken in (
            base.replace("password=p\n", ""),
            base + "transcriptnames = {unknown}.txt\n",
            base + "[REPLY]\ntemplate = {nope}\n",
            base.replace("signalnumber=+1", "signalnumber=+1\ntranscribe=video"),
            base + "pollinterval = 0\n",
        ):
            with self.assertRaises(ConfigurationError):
                load_settings(self.write(broken))


if __name__ == "__main__":
    unittest.main()
