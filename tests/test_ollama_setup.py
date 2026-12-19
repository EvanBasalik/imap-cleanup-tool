"""Tests for the Ollama install / configure helpers."""

import unittest
from unittest import mock

from imap_cleanup_tool import ollama_setup as osu


class OllamaSetupTests(unittest.TestCase):
    def test_model_name_and_presence(self):
        self.assertEqual(osu.model_name("ollama/llama3"), "llama3")
        self.assertEqual(osu.model_name("ollama_chat/qwen2.5:7b"), "qwen2.5:7b")
        self.assertTrue(osu.has_model(["llama3:latest"], "llama3"))
        self.assertTrue(osu.has_model(["qwen2.5:7b"], "qwen2.5:7b"))
        self.assertFalse(osu.has_model(["llama3.1:latest"], "llama3"))
        self.assertFalse(osu.has_model(["llama3:latest"], ""))

    def test_status_reports_each_missing_step(self):
        with mock.patch.object(osu, "find_binary", return_value=None), \
                mock.patch.object(osu, "list_local_models", return_value=None):
            st = osu.status("ollama/llama3", "")
        self.assertEqual((st["installed"], st["running"], st["model_present"]),
                         (False, False, False))
        self.assertTrue(st["local"])
        with mock.patch.object(osu, "find_binary", return_value="C:/o/ollama.exe"), \
                mock.patch.object(osu, "list_local_models", return_value=["phi3:latest"]):
            st = osu.status("ollama/llama3", "http://127.0.0.1:11434")
        self.assertEqual((st["installed"], st["running"], st["model_present"]),
                         (True, True, False))

    def test_start_server_refuses_remote_and_missing_binary(self):
        with mock.patch.object(osu, "list_local_models", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Only a server on this computer"):
                osu.start_server("http://gpu-box:11434")
            with mock.patch.object(osu, "find_binary", return_value=None), \
                    self.assertRaisesRegex(RuntimeError, "not installed"):
                osu.start_server("")

    def test_pull_needs_running_server(self):
        with mock.patch.object(osu, "list_local_models", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "Start it first"):
            osu.start_pull("ollama/llama3")


if __name__ == "__main__":
    unittest.main()
