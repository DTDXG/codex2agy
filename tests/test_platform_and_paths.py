"""Tests for macOS and Windows path handling, file:// URIs, and cross-machine --path-map."""

from __future__ import annotations

import unittest

from codex2agy.paths import (
    agy_file_uri_to_path_str,
    apply_path_mappings,
    parse_path_mappings,
    path_to_agy_file_uri,
    strip_extended_prefix,
)


class TestPlatformAndPaths(unittest.TestCase):
    def test_strip_windows_extended_prefix(self) -> None:
        self.assertEqual(
            strip_extended_prefix(r"\\?\D:\Projects\my-app"),
            r"D:\Projects\my-app",
        )
        self.assertEqual(
            strip_extended_prefix(r"\\?\UNC\nas\share\repo"),
            r"\\nas\share\repo",
        )
        self.assertEqual(
            strip_extended_prefix("/Users/alex/workspace/app"),
            "/Users/alex/workspace/app",
        )

    def test_windows_file_uri_roundtrip(self) -> None:
        uri = path_to_agy_file_uri(r"\\?\C:\Users\alex\Desktop\my project")
        self.assertEqual(uri, "file:///c%3A/Users/alex/Desktop/my%20project")
        restored = agy_file_uri_to_path_str(uri)
        self.assertEqual(restored, r"c:\Users\alex\Desktop\my project")

    def test_macos_file_uri_roundtrip(self) -> None:
        uri = path_to_agy_file_uri("/Users/alex/Projects/移动应用 demo")
        self.assertTrue(uri.startswith("file:///Users/alex/Projects/"))
        self.assertNotIn("%3A", uri)
        restored = agy_file_uri_to_path_str(uri)
        self.assertEqual(restored, "/Users/alex/Projects/移动应用 demo")

    def test_cross_machine_windows_to_macos_path_map(self) -> None:
        mappings = parse_path_mappings(
            [
                r"D:\Workspace\Projects=/Users/alex/Projects",
                r"C:\Users\alex\Desktop=/Users/alex/Desktop",
            ]
        )
        self.assertEqual(
            apply_path_mappings(r"\\?\d:\Workspace\Projects\billing-api", mappings),
            "/Users/alex/Projects/billing-api",
        )
        self.assertEqual(
            apply_path_mappings(r"C:\Users\alex\Desktop\notes", mappings),
            "/Users/alex/Desktop/notes",
        )

    def test_cross_machine_macos_to_windows_path_map(self) -> None:
        mappings = parse_path_mappings([r"/Users/alex/code=D:\Code"])
        self.assertEqual(
            apply_path_mappings("/Users/alex/code/service-a", mappings),
            r"D:\Code\service-a",
        )


if __name__ == "__main__":
    unittest.main()
