"""Portable tests of failure evidence capture; no X11 or KiCad required."""

from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.startup_diagnostics import capture_startup_failure, dump_accessibility


class StartupDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        self.work = self.output / "temporary-project"
        self.work.mkdir()
        self.log = self.work / "eeschema.log"
        self.log.write_text("editor trace\n", encoding="utf-8")

    def test_artifacts_survive_project_cleanup(self):
        def probe(command, **kwargs):
            self.assertEqual(kwargs["timeout"], 15)
            if "--screenshot" in command:
                Path(command[-1]).write_bytes(b"screenshot fixture")
                return subprocess.CompletedProcess(command, 0, "capture ok", "")
            self.assertEqual(command[-2:], ["--accessible-pid", "42"])
            return subprocess.CompletedProcess(command, 0, "dialog: Information", "")

        with patch("scripts.startup_diagnostics.subprocess.run", side_effect=probe):
            destination = capture_startup_failure(
                self.output, self.log, 42, TimeoutError("window timed out")
            )
        shutil.rmtree(self.work)
        self.assertEqual(destination, self.output / "startup-diagnostics" / "eeschema")
        self.assertIn("window timed out", (destination / "failure.txt").read_text())
        self.assertEqual((destination / "eeschema.log").read_text(), "editor trace\n")
        self.assertEqual(
            (destination / "desktop.png").read_bytes(), b"screenshot fixture"
        )
        self.assertIn(
            "dialog: Information", (destination / "accessibility.txt").read_text()
        )

    def test_probe_timeout_preserves_partial_output_and_other_probe(self):
        def probe(command, **kwargs):
            if "--screenshot" in command:
                raise subprocess.TimeoutExpired(
                    command, kwargs["timeout"], output=b"partial"
                )
            return subprocess.CompletedProcess(command, 1, "", "AT-SPI unavailable")

        with patch("scripts.startup_diagnostics.subprocess.run", side_effect=probe):
            destination = capture_startup_failure(
                self.output, self.log, 42, TimeoutError("original timeout")
            )
        self.assertIn("original timeout", (destination / "failure.txt").read_text())
        self.assertIn("partial", (destination / "screenshot.txt").read_text())
        self.assertIn("exit status: 1", (destination / "accessibility.txt").read_text())
        self.assertIn(
            "AT-SPI unavailable", (destination / "accessibility.txt").read_text()
        )

    def test_first_run_and_second_run_have_distinct_directories(self):
        first_log = self.work / "eeschema-first-run.log"
        first_log.write_text("first run\n", encoding="utf-8")
        with patch("scripts.startup_diagnostics.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            first = capture_startup_failure(self.output, first_log, 41, TimeoutError())
            second = capture_startup_failure(self.output, self.log, 42, TimeoutError())
        self.assertNotEqual(first, second)
        self.assertEqual((first / "eeschema.log").read_text(), "first run\n")
        self.assertEqual((second / "eeschema.log").read_text(), "editor trace\n")


class AccessibilityTreeTests(unittest.TestCase):
    def test_reads_only_matching_editor_and_includes_dialog_body(self):
        class Node:
            def __init__(self, role, name="", text="", pid=0, children=()):
                self.role = role
                self.name = name
                self.text = text
                self.pid = pid
                self.children = children

            def get_process_id(self):
                return self.pid

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, index):
                return self.children[index]

            def get_role_name(self):
                return self.role

            def get_name(self):
                return self.name

            def get_description(self):
                return ""

            def get_text_iface(self):
                return self

            def get_character_count(self):
                return len(self.text)

            def get_text(self, start, end):
                return self.text[start:end]

        body = Node("label", text="A library requires attention.")
        dialog = Node("dialog", "Information", children=[body])
        editor = Node("application", "eeschema", pid=42, children=[dialog])
        unrelated = Node("application", "other process", pid=99)
        desktop = Node("desktop", children=[editor, unrelated])

        class Atspi:
            @staticmethod
            def get_desktop(index):
                return desktop

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            dump_accessibility(Atspi, 42)
        self.assertIn("Information", output.getvalue())
        self.assertIn("A library requires attention.", output.getvalue())
        self.assertNotIn("other process", output.getvalue())


if __name__ == "__main__":
    unittest.main()
