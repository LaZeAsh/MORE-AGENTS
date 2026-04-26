from more_agents.worker import _normalize_bare_hunk_headers, _replacement_content_from_diff


def test_normalize_bare_hunk_header_for_new_file():
    diff = """--- /dev/null
+++ b/example.txt
@@
+hello
+world
"""

    assert "@@ -0,0 +1,2 @@" in _normalize_bare_hunk_headers(diff)


def test_normalize_bare_hunk_header_for_existing_file():
    diff = """--- a/README.md
+++ b/README.md
@@
-old
+new
"""

    assert "@@ -1,1 +1,1 @@" in _normalize_bare_hunk_headers(diff)


def test_replacement_content_from_diff_extracts_new_file_body():
    diff = """--- a/README.md
+++ b/README.md
@@
-old
+new
+content
"""

    assert _replacement_content_from_diff(diff) == "new\ncontent\n"
