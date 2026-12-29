# Author: Óscar Nájera
# License: 3-clause BSD
r"""Test source parser."""

import textwrap
from pathlib import Path

import pytest
from sphinx.errors import ExtensionError

import sphinx_gallery.py_source_parser as sg


def test_get_docstring_and_rest(unicode_sample, tmp_path, monkeypatch):
    """Test `_get_docstring_and_rest` correctly splits docstring and rest of example."""
    docstring, rest, lineno, _ = sg._get_docstring_and_rest(unicode_sample)
    assert "Únicode" in docstring
    assert "heiß" in rest
    # a UTF-8 byte order mark is valid Python, not a syntax error
    unicode_sample.write_bytes(b"\xef\xbb\xbf" + unicode_sample.read_bytes())
    assert sg._get_docstring_and_rest(unicode_sample)[:3] == (docstring, rest, lineno)
    # degenerate
    fname = tmp_path / "temp"
    for prefix in ("", "# %%\n"):
        fname.write_text(prefix + 'print("hello")\n')
        with pytest.raises(ExtensionError, match="Could not find docstring"):
            sg._get_docstring_and_rest(fname)
    fname.write_text("print hello\n")
    assert sg._get_docstring_and_rest(fname)[0] == sg.SYNTAX_ERROR_DOCSTRING
    monkeypatch.setattr(sg, "parse_source_file", lambda x: ("", None))
    with pytest.raises(ExtensionError, match="only supports modules"):
        sg._get_docstring_and_rest(Path(""))


@pytest.mark.parametrize(
    "content, file_conf",
    [
        ("No config\nin here.", {}),
        ("# sphinx_gallery_line_numbers = True", {"line_numbers": True}),
        ("  #   sphinx_gallery_line_numbers   =   True   ", {"line_numbers": True}),
        ("#sphinx_gallery_line_numbers=True", {"line_numbers": True}),
        ("#sphinx_gallery_thumbnail_number\n=\n5", {"thumbnail_number": 5}),
        ("#sphinx_gallery_thumbnail_number=1foo", None),
        ("# sphinx_gallery_defer_figures", {}),
    ],
)
def test_extract_file_config(content, file_conf, log_collector):
    """Test file config correctly extracted."""
    if file_conf is None:
        assert sg.extract_file_config(content) == {}
        log_collector.warning.assert_called_once()
        assert "1foo" == log_collector.warning.call_args[0][2]
    else:
        assert sg.extract_file_config(content) == file_conf
        log_collector.warning.assert_not_called()


@pytest.mark.parametrize(
    "contents, result",
    [
        ("No config\nin here.", "No config\nin here."),
        ("# sphinx_gallery_line_numbers = True", ""),
        ("  #   sphinx_gallery_line_numbers   =   True   ", ""),
        ("#sphinx_gallery_line_numbers=True", ""),
        ("#sphinx_gallery_thumbnail_number\n=\n5", ""),
        ("a = 1\n# sphinx_gallery_line_numbers = True\nb = 1", "a = 1\nb = 1"),
        ("a = 1\n\n# sphinx_gallery_line_numbers = True\n\nb = 1", "a = 1\n\n\nb = 1"),
        (
            "# comment\n# sphinx_gallery_line_numbers = True\n# comment 2",
            "# comment\n# comment 2",
        ),
        ("# sphinx_gallery_defer_figures", ""),
    ],
)
def test_remove_config_comments(contents, result):
    assert sg.remove_config_comments(contents) == result


def test_remove_ignore_comments():
    normal_code = "# Regular code\n# should\n# be untouched!"
    assert sg.remove_ignore_blocks(normal_code) == normal_code

    mismatched_code = "x=5\n# sphinx_gallery_start_ignore\ny=4"
    with pytest.raises(ExtensionError) as error:
        sg.remove_ignore_blocks(mismatched_code)
    assert "must have a matching" in str(error)

    code_with_ignores = textwrap.dedent(
        """\
    # Indented ignores should work
        # sphinx_gallery_start_ignore
        # The variable name should do nothing
        sphinx_gallery_end_ignore = 0
        # sphinx_gallery_end_ignore

    # New line above should stay intact
    # sphinx_gallery_start_ignore
    # sphinx_gallery_end_ignore
    # Empty ignore blocks are fine too
    """
    )
    assert sg.remove_ignore_blocks(code_with_ignores) == textwrap.dedent(
        """\
    # Indented ignores should work

    # New line above should stay intact
    # Empty ignore blocks are fine too
    """
    )


def _split(tmp_path, body):
    fname = tmp_path / "example.py"
    fname.write_text('"""\nTitle\n=====\n"""\n' + body)
    _, blocks = sg.split_code_and_text_blocks(fname)
    return [(b.type, b.content) for b in blocks]


def test_split_cell_markers(tmp_path):
    """Test that real cell markers still split the example."""
    blocks = _split(
        tmp_path, "a = 1\n# %%\n# Some text\nb = 2\n" + "#" * 20 + "\nc = 3\n"
    )
    assert [b[0] for b in blocks] == ["text", "code", "text", "code", "code"]
    assert blocks[2][1] == "Some text\n"


@pytest.mark.parametrize("marker", ["# %%", "#%%", "#" * 20])
def test_leading_text_cell(tmp_path, marker):
    """A text cell can introduce an example without a module docstring."""
    fname = tmp_path / "example.py"
    fname.write_text(
        f"{marker}\n# Title\n# =====\n#\n# Intro\n\nx = 1\n# %%\n# Next\nprint(x)\n"
    )
    _, blocks = sg.split_code_and_text_blocks(fname)
    assert blocks == [
        ("text", "Title\n=====\n\nIntro", 1),
        ("code", "\nx = 1\n", 6),
        ("text", "Next\n", 9),
        ("code", "print(x)\n", 10),
    ]


@pytest.mark.parametrize("marker", ["# %%", "#" * 20, "# %% [markdown]"])
@pytest.mark.parametrize("quote", ['"""', "'''"])
def test_split_cell_marker_in_string(tmp_path, marker, quote):
    """Test that a cell marker inside a multi-line string does not split."""
    body = f"x = {quote}\n{marker}\n# not text\ninside\n{quote}\nprint(x)\n"
    blocks = _split(tmp_path, body)
    assert [b[0] for b in blocks] == ["text", "code"]
    assert blocks[1][1] == body
    # a real marker after the string still splits
    blocks = _split(tmp_path, body + "# %%\n# After\ny = 2\n")
    assert [b[0] for b in blocks] == ["text", "code", "text", "code"]
    assert blocks[1][1] == body


def test_split_cell_marker_in_fstring(tmp_path):
    """Test that a cell marker inside a multi-line f-string does not split."""
    body = 'v = 1\nx = f"""\n# %%\n{v}\n"""\n'
    assert [b[0] for b in _split(tmp_path, body)] == ["text", "code"]
