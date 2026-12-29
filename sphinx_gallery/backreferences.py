# Author: Óscar Nájera
# License: 3-clause BSD
"""Backreferences Generator.

Parses example file code in order to keep track of used functions.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import sys
from collections import defaultdict
from functools import partial
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import sphinx.util
from docutils.parsers.rst.directives.images import Image
from sphinx.errors import ExtensionError

from ._dummy import DummyClass  # noqa: F401
from .scrapers import _find_image_ext
from .typing import GalleryConfig, PathLikeStr
from .utils import _W_KW, WARNING_TYPE, _replace_md5

if TYPE_CHECKING:
    from .py_source_parser import Block

THUMBNAIL_PARENT_DIV = """
.. raw:: html

    <div class="sphx-glr-thumbnails">

.. thumbnail-parent-div-open
"""

THUMBNAIL_PARENT_DIV_CLOSE = """
.. thumbnail-parent-div-close

.. raw:: html

    </div>

"""


class NameFinder(ast.NodeVisitor):
    """Finds the longest form of variable names and their imports in code.

    Only retains names from imported modules.
    """

    def __init__(self, global_variables: dict[str, Any] | None = None):
        super().__init__()
        self.imported_names: dict[str, str] = {}
        self.global_variables: dict[str, Any] = global_variables or {}
        self.accessed_names: set[str] = set()

    def visit_Import(self, node, prefix: str = "") -> None:
        """For 'import' add node names to `imported_names`."""
        for alias in node.names:
            local_name = alias.asname or alias.name
            self.imported_names[local_name] = prefix + alias.name

    def visit_ImportFrom(self, node) -> None:
        """For 'from import' add node names to `imported_names`, incl module prefix."""
        self.visit_Import(node, node.module + ".")

    def visit_Name(self, node) -> None:
        """Add node id to `accessed_names`."""
        self.accessed_names.add(node.id)

    def visit_Attribute(self, node) -> None:
        """Add attributes, including their prefix, to `accessed_names`."""
        attrs = []
        while isinstance(node, ast.Attribute):
            attrs.append(node.attr)
            node = node.value

        if isinstance(node, ast.Name):
            # This is a.b, not e.g. a().b
            attrs.append(node.id)
            self.accessed_names.add(".".join(reversed(attrs)))
        else:
            # need to get a in a().b
            self.visit(node)

    def get_mapping(self) -> list[tuple[str, str, bool, bool, bool]]:
        """Map names used in code, using AST nodes, to their fully qualified names.

        Returns
        -------
        options : List[Tuple[str]]
            List of tuples, each tuple containing the following information about
            an `accessed_name`:

                accessed name : str,
                fully qualified name : str
                if it is a class attribute (i.e., property or method) : bool
                if it is a class : bool
                if it is an explicit backreference : bool (always false here)
        """
        options = list()
        for name in self.accessed_names:
            local_name_split = name.split(".")
            # first pass: by global variables and object inspection (preferred)
            for split_level in range(len(local_name_split)):
                local_name = ".".join(local_name_split[: split_level + 1])
                remainder = name[len(local_name) :]
                if local_name in self.global_variables:
                    obj = self.global_variables[local_name]
                    class_attr, method = False, []
                    if remainder:
                        for level in remainder[1:].split("."):
                            last_obj = obj
                            # determine if it's a property
                            prop = getattr(last_obj.__class__, level, None)
                            if isinstance(prop, property):
                                obj = last_obj
                                class_attr, method = True, [level]
                                break
                            # For most objects this will emit a AttributeError,
                            # but for some (e.g., PyQt5) you can get other
                            # errors like "RuntimeError: wrapped C/C++ object
                            # ... has been deleted" so let's be safer with
                            # plain Exception
                            try:
                                obj = getattr(obj, level)
                            except Exception:
                                break
                            if inspect.ismethod(obj):
                                obj = last_obj
                                class_attr, method = True, [level]
                                break
                    del remainder
                    is_class = inspect.isclass(obj)
                    if is_class or class_attr:
                        # Traverse all bases
                        classes = [obj if is_class else obj.__class__]
                        offset = 0
                        while offset < len(classes):
                            for base in classes[offset].__bases__:
                                # "object" as a base class is not very useful
                                if base not in classes and base is not object:
                                    classes.append(base)
                            offset += 1
                    else:
                        classes = [obj.__class__]
                    for cc in classes:
                        try:
                            module = inspect.getmodule(cc)
                        except AttributeError:
                            continue
                        if module is not None:
                            module_parts = module.__name__.split(".")
                            class_name = cc.__qualname__
                            # a.b.C.meth could be documented as a.C.meth,
                            # so go down the list
                            for depth in range(len(module_parts), 0, -1):
                                full_name = ".".join(
                                    module_parts[:depth] + [class_name] + method
                                )
                                options.append(
                                    (name, full_name, class_attr, is_class, False)
                                )
            # second pass: by import (can't resolve as well without doing
            # some actions like actually importing the modules, so use it
            # as a last resort)
            for split_level in range(len(local_name_split)):
                local_name = ".".join(local_name_split[: split_level + 1])
                remainder = name[len(local_name) :]
                if local_name in self.imported_names:
                    full_name = self.imported_names[local_name] + remainder
                    is_class = class_attr = False  # can't tell without import
                    options.append((name, full_name, class_attr, is_class, False))
        return options


def _get_short_module_name(module_name: str, obj_name: str) -> str | None:
    """Get the shortest possible module name."""
    if "." in obj_name:
        obj_name, attr = obj_name.split(".")
    else:
        attr = None

    try:
        # look only in sys.modules to avoid importing the module, which may
        # otherwise have side effects
        real_obj = getattr(sys.modules[module_name], obj_name)
        if attr is not None:
            getattr(real_obj, attr)
    except (AttributeError, KeyError):
        # AttributeError: wrong class
        # KeyError: wrong object or module not previously imported
        return None

    parts = module_name.split(".")
    short_name = module_name
    for i in range(len(parts) - 1, 0, -1):
        short_name = ".".join(parts[:i])
        try:
            assert real_obj is getattr(sys.modules[short_name], obj_name)
        except (AssertionError, AttributeError, KeyError):
            # AssertionError: shortened object is not what we expect
            # KeyError: short module name not previously imported
            # AttributeError: wrong class or object
            # get the last working module name
            short_name = ".".join(parts[: (i + 1)])
            break
    return short_name


def _make_ref_regex(default_role: str = "") -> str:
    """Make regex to find reference to python objects."""
    # keep roles variable in sync values shown in configuration.rst
    # "Add mini-galleries for API documentation"
    roles = "func|meth|attr|obj|class"
    def_role_regex = (
        "|[^:]?" if re.fullmatch(f"(?:py:)?({roles})", default_role) else ""
    )
    # reference can have a separate title `title <reference>`,
    # don't match ``literal`` or `!disabled.references`
    return (
        rf"(?::(?:{roles}):{def_role_regex})"  # role prefix
        r"(?!``)`~?[^!]*?<?([^!~\s<>`]+)>?(?!``)`"
    )  # reference


def identify_names(
    script_blocks: list[Block],
    ref_regex: str,
    global_variables: dict[str, Any] | None = None,
    node="",
) -> dict[str, list[dict[str, Any]]]:
    """Build a codeobj summary by identifying and resolving used names.

    Parameters
    ----------
    script_blocks : list
        (label, content, line_number)
        List where each element is a tuple with the label ('text' or 'code'),
        the corresponding content string of block and the leading line number.
    ref_regex : str
        Regex to find references to python objects.
    global_variables: Optional[Dict[str, Any]]
        Global variables for examples. Default=None
    node : ast.Module or str
        The parsed node. Default="".

    Returns
    -------
    example_code_obj : dict[str, list[dict[str, Any]]]
        Dict with information about all code object references found in an
        example. Keys are the names as used in the example, values are lists of
        possible resolved objects with the following keys:

            - code_obj['name'] : function or class name (str)
            - code_obj['module'] : module name (str)
            - code_obj['module_short'] : shortened module name (str)
            - code_obj['is_class'] : whether object is class (bool)
            - code_obj['is_explicit'] : whether object is an explicit
                backreference (referred to by sphinx markup) (bool)
    """
    if node == "":  # mostly convenience for testing functions
        c = "\n".join(block.content for block in script_blocks if block.type == "code")
        node = ast.parse(c)
    # Get matches from the code (AST, implicit matches)
    finder = NameFinder(global_variables)
    if node is not None:
        finder.visit(node)
    names = list(finder.get_mapping())
    # Get matches from docstring inspection (explicit matches)
    text = "\n".join(block.content for block in script_blocks if block.type == "text")
    names.extend((x, x, False, False, True) for x in re.findall(ref_regex, text))
    example_code_obj: dict[str, list[dict[str, Any]]] = (
        dict()
    )  # native dict preserves order nowadays
    # Make a list of all guesses; the _doctree_links resolver stops at the
    # first one that resolves
    for name, full_name, class_like, is_class, is_explicit in names:
        if name not in example_code_obj:
            example_code_obj[name] = list()
        # name is as written in file (e.g. np.asarray)
        # full_name includes resolved import path (e.g. numpy.asarray)
        parts = full_name.rsplit(".", 1 + class_like)
        if len(parts) == 1:
            module = "builtins"
            attribute = parts[0]
        elif len(parts) == 3:  # class-like
            assert class_like
            module = parts[0]
            attribute = ".".join(parts[1:])
        else:
            assert not class_like
            module, attribute = parts

        # get shortened module name
        module_short = _get_short_module_name(module, attribute)
        cobj = dict(
            name=attribute,
            module=module,
            module_short=module_short or module,
            is_class=is_class,
            is_explicit=is_explicit,
        )
        example_code_obj[name].append(cobj)
    return example_code_obj


THUMBNAIL_TEMPLATE = """
.. raw:: html

    <div class="sphx-glr-thumbcontainer" {tags}tooltip="{intro}">

.. only:: html

  .. image:: /{thumbnail}
    :alt:{loading}

  :doc:`{doc_name}`

.. raw:: html

      <div class="sphx-glr-thumbnail-title">{title}</div>
    </div>

"""

BACKREF_THUMBNAIL_TEMPLATE = (
    THUMBNAIL_TEMPLATE
    + """
.. only:: not html

 * :doc:`{doc_name}`
"""
)


def _thumbnail_div(
    target_dir: PathLikeStr,
    src_dir: PathLikeStr,
    fname: PathLikeStr,
    intro: str,
    title: str,
    is_backref: bool = False,
    check: bool = True,
    *,
    tags=None,
) -> str:
    """Generate reST to place a thumbnail in a gallery.

    Parameters
    ----------
    target_dir : str | pathlib.Path
        Absolute path to output directory, where thumbnails are saved.
    src_dir : str | pathlib.Path
        Absolute path to build source directory.
    fname : str | pathlib.Path
        Filename of example file.
    intro : str
        Introductory docstring of example, to show in tooltip
    title: str
        Title of example.
    is_backref : bool
        Whether the thumbnail is for a html backreference/recommendation file. If not
        a bullet list of the example is added for non-html documentation builds.
    check : bool
        Whether to check if the thumbnail image file exists.

    Returns
    -------
    thumbnail : str
        reST for a thumbnail.
    """
    target_dir = Path(target_dir)
    src_dir = Path(src_dir)
    fname = Path(fname)
    thumb, _ = _find_image_ext(
        target_dir / "images" / "thumb" / f"sphx_glr_{fname.stem}_thumb.png"
    )
    if check and not thumb.is_file():
        # This means we have done something wrong in creating our thumbnail!
        raise ExtensionError(
            f"Could not find internal Sphinx-Gallery thumbnail file:\n{thumb}"
        )
    thumb = Path(os.path.relpath(thumb, src_dir)).as_posix()
    full_dir = Path(os.path.relpath(target_dir, src_dir))

    doc_name = "/" + (full_dir / fname).with_suffix("").as_posix()

    tag_html_attr = ""
    if tags:
        tag_json = json.dumps(tags, ensure_ascii=False)
        tag_html_attr = f"data-sgtags='{tag_json}' "

    template = BACKREF_THUMBNAIL_TEMPLATE if is_backref else THUMBNAIL_TEMPLATE
    return template.format(
        intro=escape(intro),
        thumbnail=thumb,
        loading="\n    :loading: lazy"
        if "loading" in (Image.option_spec or {})
        else "",
        title=title,
        doc_name=doc_name,
        tags=tag_html_attr,
    )


class Backreference(NamedTuple):
    fname: str
    src_dir: str
    target_dir: str
    intro: str
    title: str


# Explicit backreference names come from reST roles in the example text, so they are
# not restricted to Python identifiers: an intersphinx inventory prefix such as
# ``:ref:`pkg:target``` leaves a ``:`` behind, which cannot appear in a filename on
# Windows. Cover the whole Windows-invalid set; ``/`` also keeps a name from escaping
# ``backreferences_dir``.
_INVALID_FNAME_CHARS = re.compile(r'[<>:"/\\|?*]')


def _sanitize_backref(backref: str) -> str:
    """Make a backreference name safe to use as a filename."""
    return _INVALID_FNAME_CHARS.sub("_", backref)


def _write_backreferences(
    backrefs: set[str],
    seen_backrefs: set[str],
    gallery_conf: GalleryConfig,
    src_dir: Path,
    target_dir: Path,
    fname: PathLikeStr,
    intro: str,
    title: str,
) -> dict[str, list[Backreference]] | None:
    """Write and return backreferences for one example.

    Backreferences '.examples' file written includes reST of the list of examples
    as thumbnails.

    Parameters
    ----------
    backrefs : set[str]
        Back references to write.
    seen_backrefs: set[str]
        Filename-sanitized back references already encountered when parsing this
        example, updated in place.
    gallery_conf : Dict[str, Any]
        Gallery configurations.
    src_dir : pathlib.Path
        Absolute path to directory where the source example is stored.
    target_dir : pathlib.Path
        Absolute path to directory where examples are saved.
    fname : str | pathlib.Path
        Filename of current example python file.
    intro : str
        Introductory docstring of example.
    title: str
        Title of example.

    Returns
    -------
    backrefs_example : dict[str, list[Backreference]]
        Dictionary where key is the backreference object name and value is a list of
        tuples containing: example filename, full path to example source directory,
        full path to example target directory, intro, title.
    """
    if gallery_conf["backreferences_dir"] is None:
        return None

    fname = Path(fname)

    backrefs_example = defaultdict(list)
    for backref in backrefs:
        fname_backref = _sanitize_backref(backref)
        include_path = (
            Path(gallery_conf["src_dir"])
            / gallery_conf["backreferences_dir"]
            / f"{fname_backref}.examples.new"
        )
        seen = fname_backref in seen_backrefs
        mode = "a" if seen else "w"
        with open(include_path, mode, **_W_KW) as ex_file:
            if not seen:
                # Be aware that if the number of lines of this heading changes,
                # the minigallery directive should be modified accordingly
                heading = f"Examples using ``{backref}``"
                ex_file.write("\n\n" + heading + "\n")
                ex_file.write("^" * len(heading) + "\n")
                ex_file.write("\n\n.. start-sphx-glr-thumbnails\n\n")
                # Open a div which will contain all thumbnails
                # (it will be closed in _finalize_backreferences)
                ex_file.write(THUMBNAIL_PARENT_DIV)
            ex_file.write(
                _thumbnail_div(
                    target_dir,
                    # the Sphinx srcdir, not the example src_dir: the paths land in
                    # a file under `backreferences_dir` and are srcdir-absolute
                    gallery_conf["src_dir"],
                    fname,
                    intro,
                    title,
                    is_backref=True,
                )
            )
            seen_backrefs.add(fname_backref)
            # str: written to backreferences_all.json
            backrefs_example[backref].append(
                Backreference(str(fname), str(src_dir), str(target_dir), intro, title)
            )
    return dict(backrefs_example)


def _finalize_backreferences(
    seen_backrefs: set[str], gallery_conf: GalleryConfig
) -> None:
    """Replace backref files only if necessary.

    ``seen_backrefs`` holds names already passed through ``_sanitize_backref``, so
    they are used as filenames as-is.
    """
    logger = sphinx.util.logging.getLogger("sphinx-gallery")
    if gallery_conf["backreferences_dir"] is None:
        return

    backrefs_dir = Path(gallery_conf["src_dir"]) / gallery_conf["backreferences_dir"]
    for backref in seen_backrefs:
        path = backrefs_dir / f"{backref}.examples.new"
        if path.is_file():
            # Close div containing all thumbnails
            # (it was open in _write_backreferences)
            with open(path, "a", **_W_KW) as ex_file:
                ex_file.write(THUMBNAIL_PARENT_DIV_CLOSE)
            _replace_md5(path, mode="t")
        else:
            level = gallery_conf["log_level"]["backreference_missing"]
            func = partial(
                getattr(logger, level),
                type=WARNING_TYPE,
                subtype="backreference_missing",
            )
            func(f"Could not find backreferences file: {path}")
            func(
                "The backreferences are likely to be erroneous "
                "due to file system case insensitivity."
            )
