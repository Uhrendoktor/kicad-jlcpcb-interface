"""Best-effort, bounded diagnostics for the isolated visual-test display."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path


def dump_accessibility(atspi, pid: int) -> None:
    """Dump the launched editor's accessible tree, including dialog text."""
    desktop = atspi.get_desktop(0)
    applications = []
    for index in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(index)
        if app is None:
            continue
        try:
            if app.get_process_id() == pid:
                applications.append(app)
        except Exception:
            # An unrelated application may disappear during enumeration.
            continue
    if not applications:
        print(f"No accessible application for editor PID {pid}.")
        return

    remaining = 500

    def visit(node, depth: int) -> None:
        nonlocal remaining
        if remaining <= 0 or depth > 16:
            return
        remaining -= 1
        indent = "  " * depth
        try:
            role = node.get_role_name()
            name = node.get_name()
            description = node.get_description()
            print(f"{indent}{role}: {name!r} {description!r}", flush=True)
            # GTK dialog bodies may expose text rather than an accessible name.
            if role in {"alert", "dialog", "label", "paragraph", "static", "text"}:
                try:
                    text = node.get_text_iface()
                    if text is not None:
                        count = min(text.get_character_count(), 4096)
                        if count > 0:
                            print(
                                f"{indent}  text: {text.get_text(0, count)!r}",
                                flush=True,
                            )
                except Exception:
                    pass
            if depth >= 16:
                return
            for index in range(node.get_child_count()):
                child = node.get_child_at_index(index)
                if child is not None:
                    visit(child, depth + 1)
                if remaining <= 0:
                    break
        except Exception as exc:
            print(f"{indent}  inaccessible node: {exc!r}", flush=True)

    for app in applications:
        visit(app, 0)
    if remaining <= 0:
        print("Accessibility output truncated at 500 nodes.")


def _output_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _run_probe(destination: Path, name: str, *args: str) -> None:
    """Bound each capture and retain failures or partial output."""
    command = [sys.executable, "-u", str(Path(__file__).resolve()), *args]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace",
            timeout=15, check=False,
        )
        report = (
            f"exit status: {result.returncode}\n"
            f"{result.stdout}\n{result.stderr}"
        )
    except subprocess.TimeoutExpired as exc:
        report = (
            "diagnostic timed out\n"
            f"{_output_text(exc.stdout)}\n{_output_text(exc.stderr)}"
        )
    except Exception as exc:
        report = f"diagnostic could not run: {exc!r}\n"
    (destination / f"{name}.txt").write_text(report, encoding="utf-8")


def capture_startup_failure(
    output_dir: Path, log_path: Path, pid: int, failure: Exception
) -> Path:
    """Preserve startup evidence outside the temporary project cleanup directory."""
    destination = output_dir / "startup-diagnostics" / log_path.stem
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "failure.txt").write_text(
        f"{type(failure).__name__}: {failure}\neditor PID: {pid}\n",
        encoding="utf-8",
    )
    try:
        shutil.copyfile(log_path, destination / "eeschema.log")
    except OSError as exc:
        (destination / "log-copy-error.txt").write_text(
            str(exc), encoding="utf-8",
        )
    # The full test display is needed because dialogs can be centered below
    # the 1500-pixel crop used for published screenshots.
    _run_probe(
        destination, "screenshot", "--screenshot", str(destination / "desktop.png")
    )
    _run_probe(destination, "accessibility", "--accessible-pid", str(pid))
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--screenshot", type=Path)
    mode.add_argument("--accessible-pid", type=int)
    args = parser.parse_args()
    if args.screenshot is not None:
        from PIL import ImageGrab

        ImageGrab.grab().convert("RGB").save(args.screenshot, format="PNG")
    else:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        dump_accessibility(Atspi, args.accessible_pid)


if __name__ == "__main__":
    main()
