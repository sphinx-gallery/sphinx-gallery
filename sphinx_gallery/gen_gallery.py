# Author: Óscar Nájera
# License: 3-clause BSD
"""Sphinx-Gallery Generator.

Attaches Sphinx-Gallery to Sphinx in order to generate the galleries
when building the documentation.
"""

import copy
import os
import pathlib
import re
from datetime import datetime, timedelta
from difflib import get_close_matches
from pathlib import Path
from textwrap import indent
from typing import Any, Literal
from xml.sax.saxutils import escape, quoteattr

import sphinx.util
from docutils import nodes
from sphinx import addnodes
from sphinx.application import Sphinx
from sphinx.environment import BuildEnvironment
from sphinx.errors import ConfigError, ExtensionError
from sphinx.util.console import blue, bold, purple, red

from . import __version__ as _sg_version
from . import glr_path_static
from ._doctree_links import setup_doctree_links
from .backreferences import (
    Backreference,
    _finalize_backreferences,
    _sanitize_backref,
)
from .directives import ImageSg, MiniGallery, imagesg_addnode
from .downloads import generate_zipfiles
from .gen_rst import (
    SPHX_GLR_SIG,
    ExampleCost,
    _get_call_memory_and_base,
    _get_callables,
    _get_gallery_header,
    _shutdown_parallel_executor,
    generate_dir_rst,
)
from .interactive_example import (
    check_binder_conf,
    check_jupyterlite_conf,
    copy_binder_files,
    create_jupyterlite_contents,
    post_configure_jupyterlite_sphinx,
    pre_configure_jupyterlite_sphinx,
)
from .notebook import _parse_link_targets
from .recommender import ExampleRecommender, _write_recommendations
from .scrapers import _import_matplotlib
from .sorting import ExplicitOrder
from .typing import GalleryConfig, PathLikeStr
from .utils import (
    _W_KW,
    WARNING_TYPE,
    _collect_gallery_files,
    _combine_backreferences,
    _format_toctree,
    _has_graphviz,
    _has_optipng,
    _has_pypandoc,
    _read_json,
    _replace_md5,
    _single_threaded,
    _write_json,
)

_KNOWN_CSS = (
    "sg_gallery",
    "sg_gallery-binder",
    "sg_gallery-dataframe",
    "sg_gallery-rendered-html",
)


class DefaultResetArgv:
    """Provides default 'reset_argv' callable that returns empty list."""

    def __repr__(self) -> str:
        return "DefaultResetArgv"

    def __call__(
        self, gallery_conf: GalleryConfig, script_vars: dict[str, Any]
    ) -> list:
        """Return empty list."""
        return []


DEFAULT_GALLERY_CONF = {
    "filename_pattern": re.escape(os.sep) + "plot",
    "ignore_pattern": r"__init__\.py",
    "allowed_tags": None,
    "examples_dirs": os.path.join("..", "examples"),
    "example_extensions": {".py"},
    "filetype_parsers": {},
    "notebook_extensions": {".py"},
    "reset_argv": DefaultResetArgv(),
    "subsection_order": None,
    "within_subsection_order": "NumberOfCodeLinesSortKey",
    "minigallery_sort_order": None,
    "gallery_dirs": "auto_examples",
    "backreferences_dir": None,
    "doc_module": (),
    "exclude_implicit_doc": set(),
    "reference_url": {},  # deprecated, ignored
    "capture_repr": ("_repr_html_", "__repr__"),
    "ignore_repr_types": r"",
    # 'plot_gallery' should accept strings that evaluate to a bool, to allow
    # setting via `sphinx-build -D` on command line
    "plot_gallery": "True",
    "download_all_examples": True,
    "download_examples": True,
    "abort_on_example_error": False,
    "only_warn_on_example_error": False,
    "recommender": {"enable": False},
    "failing_examples": {},
    "passing_examples": [],
    "stale_examples": [],  # ones that did not need to be run due to md5sum
    "run_stale_examples": False,
    "expected_failing_examples": set(),
    "thumbnail_size": (400, 280),  # Default CSS does 0.4 scaling (160, 112)
    "min_reported_time": 0,
    "write_computation_times": os.getenv("SOURCE_DATE_EPOCH") is None,
    "binder": {},
    "jupyterlite": {},
    "promote_jupyter_magic": False,
    "image_scrapers": ("matplotlib",),
    "compress_images": (),
    "reset_modules": ("matplotlib", "seaborn"),
    "reset_modules_order": "before",
    "first_notebook_cell": None,
    "last_notebook_cell": None,
    "notebook_images": False,
    "pypandoc": False,
    "remove_config_comments": False,
    "show_memory": False,
    "show_signature": True,
    "junit": "",
    "log_level": {"backreference_missing": "warning"},
    "inspect_global_variables": True,
    "css": _KNOWN_CSS,
    "matplotlib_animations": False,
    "image_srcset": [],
    "default_thumb_file": None,
    "line_numbers": False,
    "nested_sections": True,
    "gallery_index_orphan": True,
    "prefer_full_module": set(),
    "api_usage_ignore": ".*__.*__",
    "show_api_usage": False,  # if this changes, change write_api_entries, too
    "copyfile_regex": "",
    "parallel": False,
}

logger = sphinx.util.logging.getLogger("sphinx-gallery")


def _bool_eval(x: Any) -> bool:
    """Evaluate bool only configs, allows setting via `sphinx-build -D` on command line.

    Ensures that strings that evaluate to a bool, e.g. "True", "False", "1", "0",
    work as expected.
    """
    if isinstance(x, str):
        try:
            x = eval(x)
        except TypeError:
            pass
    return bool(x)


def _bool_or_str_eval(x: Any, key: str, option: str) -> bool | str:
    """Evaluate a config that is a bool or the one string `option`.

    Like `_bool_eval`, but additionally accepts `option`, and raises a
    `ConfigError` instead of a `NameError` for any other string.
    """
    if isinstance(x, str) and x.strip().strip("\"'") == option:
        return option
    try:
        return _bool_eval(x)
    except (NameError, SyntaxError):
        raise ConfigError(f"{key!r} must be a bool or {option!r}, got: {x!r}") from None


def _update_gallery_conf_exclude_implicit_doc(gallery_conf: GalleryConfig) -> None:
    """Update gallery config exclude_implicit_doc.

    This is separate function for better testability.
    """
    # prepare regex for exclusions from implicit documentation, ensuring that what
    # gets complied has a stable __repr__ (i.e., by sorting the exclude_implicit_doc
    # set before joining)
    exclude_regex = (
        re.compile("|".join(sorted(gallery_conf["exclude_implicit_doc"])))
        if gallery_conf["exclude_implicit_doc"]
        else False
    )
    gallery_conf["exclude_implicit_doc_regex"] = exclude_regex


def _update_gallery_conf_builder_inited(
    sphinx_gallery_conf: GalleryConfig,
    src_dir: PathLikeStr,
    plot_gallery: bool = True,
    abort_on_example_error: bool = False,
    builder_name: str = "html",
) -> None:
    sphinx_gallery_conf.update(plot_gallery=plot_gallery)
    sphinx_gallery_conf.update(abort_on_example_error=abort_on_example_error)
    # scrapers and other user callables are handed this, so keep it a plain str
    sphinx_gallery_conf["src_dir"] = str(src_dir)
    # Make it easy to know which builder we're in
    sphinx_gallery_conf["builder_name"] = builder_name


def _check_extra_config_keys(
    gallery_conf: GalleryConfig, sphinx_gallery_conf: GalleryConfig, check_keys: bool
) -> None:
    """Check SG config keys, optionally raising if any extra keys present."""
    options = sorted(gallery_conf)
    extra_keys = sorted(set(sphinx_gallery_conf) - set(options))
    if extra_keys and check_keys:
        msg = "Unknown key(s) in sphinx_gallery_conf:\n"
        for key in extra_keys:
            options = get_close_matches(key, options, cutoff=0.66)
            msg += repr(key)
            if len(options) == 1:
                msg += f", did you mean {options[0]!r}?"
            elif len(options) > 1:
                msg += f", did you mean one of {options!r}?"
            msg += "\n"
        raise ConfigError(msg.strip())


def _check_config_type(
    gallery_conf: GalleryConfig,
    conf_key: str,
    types: type | tuple[type, ...],
    str_to_list: bool = False,
    allow_none: bool = False,
) -> None:
    """Check config type, optionally converting str to list or allowing None."""
    conf_value = gallery_conf[conf_key]
    # Early exit if type correct
    if isinstance(conf_value, types) or (allow_none and conf_value is None):
        if str_to_list:
            if isinstance(conf_value, str):
                gallery_conf[conf_key] = [conf_value]
            return
        return
    # Otherwise raise error
    msg = "'{conf_key}' config allowed types: {types}{or_none}. Got {conf_type}."
    if isinstance(types, type):
        types = (types,)
    str_types = [t.__name__ for t in types]
    or_none = " or None" if allow_none else ""
    conf_type = type(conf_value).__name__
    msg = msg.format(
        conf_key=conf_key,
        types=str_types,
        or_none=or_none,
        conf_type=conf_type,
    )
    raise ConfigError(msg)


def _check_image_srcset(gallery_conf: GalleryConfig) -> None:
    """Check `_check_image_srcset`, convert to float and removing '1'."""
    _check_config_type(gallery_conf, "image_srcset", (list, tuple), str_to_list=True)
    srcset_mult_facs = set()
    for st in gallery_conf["image_srcset"]:
        if not (isinstance(st, str) and st[-1:] == "x"):
            raise ConfigError(
                f"Invalid value for image_srcset parameter: {st!r}. "
                "Must be a list of strings with the multiplicative "
                'factor followed by an "x".  e.g. ["2.0x", "1.5x"]'
            )
        # "2x" -> "2.0"
        srcset_mult_facs.add(float(st[:-1]))
    srcset_mult_facs -= {1}  # 1x is always saved.
    gallery_conf["image_srcset"] = [*sorted(srcset_mult_facs)]


def _check_compress_images(gallery_conf: GalleryConfig) -> None:
    """Check `compress_images`, getting any command line args."""
    _check_config_type(
        gallery_conf,
        "compress_images",
        (str, tuple, list),
        str_to_list=True,
    )
    compress_images = gallery_conf["compress_images"]
    compress_images = list(compress_images)
    allowed_values = ("images", "thumbnails")
    pops = list()
    # Get command-line switches
    for ki, kind in enumerate(compress_images):
        if kind not in allowed_values:
            if kind.startswith("-"):
                pops.append(ki)
                continue
            raise ConfigError(
                "All entries in compress_images must be one of "
                f"{allowed_values} or a command-line switch "
                f'starting with "-", got {kind!r}'
            )
    compress_images_args = [compress_images.pop(p) for p in pops[::-1]]
    if len(compress_images) and not _has_optipng():
        logger.warning(
            "optipng binaries not found, PNG %s will not be optimized",
            " and ".join(compress_images),
            type=WARNING_TYPE,
            subtype="dependency",
        )
        compress_images = ()
    gallery_conf["compress_images"] = compress_images
    gallery_conf["compress_images_args"] = compress_images_args


def _check_matplotlib_animations(
    gallery_conf: GalleryConfig, app: Sphinx | None
) -> None:
    """Check `matplotlib_animations` config."""
    animations = gallery_conf["matplotlib_animations"]
    if isinstance(animations, bool):
        # We allow single boolean for backwards compatibility reasons
        animations = (animations,)
        fmt = None
    if not (len(animations) in (1, 2) and isinstance(enabled := animations[0], bool)):
        raise ConfigError(
            "'matplotlib_animations' must be a single bool or "
            f"(enabled: bool, format: str), not {animations!r}"
        )
    # Handle file format
    if len(animations) > 1:
        fmt = animations[1]  # ty: ignore[index-out-of-bounds]
        if fmt is not None:
            if not isinstance(fmt, str):
                raise ConfigError(
                    "'matplotlib_animations' file format must be a string or None"
                )
            if fmt not in ("html5", "jshtml"):
                if app is not None:
                    # Other formats mean animations saved externally and require
                    # this `video` extension to embed them into the HTML
                    try:
                        app.setup_extension("sphinxcontrib.video")
                    except ExtensionError as e:
                        raise ConfigError(
                            f"'matplotlib_animations' specifies file format: {fmt}; "
                            f"this requires the sphinxcontrib.video package."
                        ) from e

    gallery_conf["matplotlib_animations"] = (enabled, fmt)


def _check_pypandoc_config(gallery_conf: GalleryConfig) -> None:
    """Check `pypandoc` config."""
    pypandoc = gallery_conf["pypandoc"]
    _check_config_type(gallery_conf, "pypandoc", (dict, bool))

    gallery_conf["pypandoc"] = dict() if pypandoc is True else pypandoc
    has_pypandoc, version = _has_pypandoc()
    if isinstance(gallery_conf["pypandoc"], dict) and has_pypandoc is None:
        logger.warning(
            "'pypandoc' not available. Using Sphinx-Gallery to "
            "convert rst text blocks to markdown for .ipynb files.",
            type=WARNING_TYPE,
            subtype="dependency",
        )
        gallery_conf["pypandoc"] = False
    elif isinstance(gallery_conf["pypandoc"], dict):
        logger.info(
            "Using pandoc version: %s to convert rst text blocks to "
            "markdown for .ipynb files",
            version,
        )
    else:
        logger.info(
            "Using Sphinx-Gallery to convert rst text blocks to "
            "markdown for .ipynb files."
        )
    if isinstance(pypandoc, dict):
        accepted_keys = ("extra_args", "filters")
        for key in pypandoc:
            if key not in accepted_keys:
                raise ConfigError(
                    "'pypandoc' only accepts the following key "
                    f"values: {accepted_keys}, got: {key}."
                )


def _fill_gallery_conf_defaults(
    sphinx_gallery_conf: GalleryConfig,
    app: Sphinx | None = None,
    check_keys: bool = True,
) -> GalleryConfig:
    """Handle user configs, update default gallery configs and check values."""
    gallery_conf: GalleryConfig = copy.deepcopy(DEFAULT_GALLERY_CONF)
    _check_extra_config_keys(gallery_conf, sphinx_gallery_conf, check_keys)

    gallery_conf.update(sphinx_gallery_conf)
    # Bool only (i.e. not string) configs are evaluated with
    # `_bool_eval` to allow setting via `sphinx-build -D`
    for key in (
        "download_all_examples",
        "gallery_index_orphan",
        "inspect_global_variables",
        "nested_sections",
        "only_warn_on_example_error",
        "promote_jupyter_magic",
        "remove_config_comments",
        "run_stale_examples",
        "show_signature",
    ):
        gallery_conf[key] = _bool_eval(gallery_conf[key])

    for key, option in (
        ("download_examples", "individual"),
        ("line_numbers", "per-block"),
    ):
        gallery_conf[key] = _bool_or_str_eval(gallery_conf[key], key, option)

    gallery_conf["default_role"] = ""
    gallery_conf["source_suffix"] = {".rst": "restructuredtext"}
    gallery_conf["rst_link_targets"] = {}
    if app is not None:
        if app.config["default_role"]:
            gallery_conf["default_role"] = app.config["default_role"]
        gallery_conf["source_suffix"] = app.config["source_suffix"]
        if isinstance(gallery_conf["source_suffix"], str):
            gallery_conf["source_suffix"] = {gallery_conf["source_suffix"]: None}
        # Sphinx adds these to every document, so examples can use their link targets
        gallery_conf["rst_link_targets"] = _parse_link_targets(
            "\n".join(app.config[key] or "" for key in ("rst_prolog", "rst_epilog"))
        )

    # Check capture_repr
    _check_config_type(gallery_conf, "capture_repr", (tuple, list), str_to_list=True)
    supported_reprs = ["__repr__", "__str__", "_repr_html_"]
    for rep in gallery_conf["capture_repr"]:
        if rep not in supported_reprs:
            raise ConfigError(
                "All entries in 'capture_repr' must be one "
                f"of {supported_reprs}, got: {rep}"
            )
    # Check ignore_repr_types
    _check_config_type(gallery_conf, "ignore_repr_types", str)

    # Check parallel
    _check_config_type(gallery_conf, "parallel", (bool, int))
    if gallery_conf["parallel"] is True:
        # Use Sphinx's parallel value (from -j flag);
        # if app is None (e.g., during testing), default to False (no parallelization)
        gallery_conf["parallel"] = app.parallel if app is not None else False
    if gallery_conf["parallel"] == 1:
        gallery_conf["parallel"] = False
    if gallery_conf["parallel"]:
        try:
            import joblib  # noqa
        except Exception:
            raise ValueError("joblib must be importable when parallel mode is enabled")

    # deal with show_memory
    _get_call_memory_and_base(gallery_conf, update=True)

    # check callables
    for key in (
        "image_scrapers",
        "reset_argv",
        "minigallery_sort_order",
        "reset_modules",
    ):
        if key == "minigallery_sort_order" and gallery_conf[key] is None:
            continue
        _get_callables(gallery_conf, key)

    # Here we try to set up matplotlib but don't raise an error,
    # we will raise an error later when we actually try to use it
    # (if we do so) in scrapers.py.
    # In principle we could look to see if there is a matplotlib scraper
    # in our scrapers list, but this would be backward incompatible with
    # anyone using or relying on our Agg-setting behavior (e.g., for some
    # custom matplotlib SVG scraper as in our docs).
    # Eventually we can make this a config var like matplotlib_agg or something
    # if people need us not to set it to Agg.
    try:
        _import_matplotlib()
    except (ImportError, ValueError):
        pass

    # Check for srcset hidpi images
    _check_image_srcset(gallery_conf)
    # Check `compress_images`
    _check_compress_images(gallery_conf)
    # Check `matplotlib_animations`
    _check_matplotlib_animations(gallery_conf, app)

    # Check resetters
    _get_callables(gallery_conf, "reset_modules")

    _check_config_type(gallery_conf, "reset_modules_order", str)
    if gallery_conf["reset_modules_order"] not in ["before", "after", "both"]:
        raise ConfigError(
            "reset_modules_order must be in"
            "['before', 'after', 'both'], "
            f"got {gallery_conf['reset_modules_order']!r}"
        )

    # Ensure the first/last cell text is a string if we have it
    cell_config_keys = ("first_notebook_cell", "last_notebook_cell")
    for conf_key in cell_config_keys:
        _check_config_type(gallery_conf, conf_key, str, allow_none=True)

    # Check pypandoc
    _check_pypandoc_config(gallery_conf)

    gallery_conf["titles"] = {}
    # Ensure 'backreferences_dir' is str, pathlib.Path or None
    _check_config_type(
        gallery_conf,
        "backreferences_dir",
        (str, pathlib.Path),
        allow_none=True,
    )
    # if 'backreferences_dir' is pathlib.Path, make str for Python <=3.5
    # compatibility
    backref = gallery_conf["backreferences_dir"]
    if isinstance(backref, pathlib.Path):
        gallery_conf["backreferences_dir"] = str(backref)

    if gallery_conf["reference_url"]:
        # info rather than warning: the option is now a harmless no-op, and
        # projects building with -W should not break just by upgrading
        logger.info(
            "The 'reference_url' option is deprecated and ignored: code links "
            "are now resolved from the documentation being built and from "
            "intersphinx inventories. For external packages, add entries to "
            "intersphinx_mapping instead."
        )

    # binder
    gallery_conf["binder"] = check_binder_conf(gallery_conf["binder"])

    # jupyterlite
    gallery_conf["jupyterlite"] = check_jupyterlite_conf(
        gallery_conf["jupyterlite"],
        app,
    )

    # 'download_all_examples' is the older spelling of 'individual', and is kept
    # as the derived "write the gallery-wide zips" flag. Those zips collect the
    # per-example files, and the interactive badges open the notebooks, so neither
    # can exist without the per-example downloads.
    if gallery_conf["download_examples"] is not True:
        gallery_conf["download_all_examples"] = False
    elif not gallery_conf["download_all_examples"]:
        gallery_conf["download_examples"] = "individual"
    if not gallery_conf["download_examples"]:
        if gallery_conf["binder"] or gallery_conf["jupyterlite"] is not None:
            raise ConfigError(
                "'download_examples': False does not write the example notebooks "
                "that Binder and JupyterLite need, so it cannot be combined with "
                "'binder' or 'jupyterlite'. Set 'binder': {} and 'jupyterlite': "
                "None to disable them."
            )

    _check_config_type(gallery_conf, "allowed_tags", (list, tuple), allow_none=True)
    allowed_tags = gallery_conf["allowed_tags"]
    if allowed_tags is not None and not all(
        isinstance(tag, str) for tag in allowed_tags
    ):
        raise ConfigError("'allowed_tags' must contain only strings.")

    # css
    _check_config_type(gallery_conf, "css", (list, tuple), str_to_list=True)
    for css in gallery_conf["css"]:
        if css not in _KNOWN_CSS:
            raise ConfigError(f"Unknown css {css!r}, must be one of {_KNOWN_CSS!r}")
        if app is not None:  # can be None in testing
            app.add_css_file(css + ".css")

    # check API usage
    _check_config_type(gallery_conf, "api_usage_ignore", str)
    if (
        not isinstance(gallery_conf["show_api_usage"], bool)
        and gallery_conf["show_api_usage"] != "unused"
    ):
        raise ConfigError(
            'gallery_conf["show_api_usage"] must be True, False or "unused", '
            f"got {gallery_conf['show_api_usage']}"
        )

    # check `within_subsection_order`
    _get_callables(
        gallery_conf, "within_subsection_order", src_dir=""
    )  # make sure it works

    _update_gallery_conf_exclude_implicit_doc(gallery_conf)

    return gallery_conf


def get_subsections(
    srcdir: PathLikeStr,
    examples_dir: PathLikeStr,
    gallery_conf: GalleryConfig,
    check_for_header: bool = True,
) -> list[str]:
    """Return the list of subsections of a gallery.

    Parameters
    ----------
    srcdir : str | pathlib.Path
        absolute path to directory containing conf.py
    examples_dir : str | pathlib.Path
        path to the examples directory relative to conf.py
    gallery_conf : Dict[str, Any]
        Sphinx-Gallery configuration dictionary.
    check_for_header : bool
        only return subfolders that contain a GALLERY_HEADER file, default True

    Returns
    -------
    out : list
        sorted list of gallery subsection folder names
    """
    if gallery_conf["subsection_order"] is None:
        sortkey = None
    else:
        subsec_order = gallery_conf.get("subsection_order")
        if isinstance(subsec_order, list):
            gallery_conf["subsection_order"] = ExplicitOrder(subsec_order)
        (sortkey,) = _get_callables(gallery_conf, "subsection_order")
    srcdir = Path(srcdir)
    examples_dir = Path(examples_dir)
    if check_for_header:
        subfolders = [
            subfolder.name
            for subfolder in examples_dir.iterdir()
            # Return is not `None` only when a gallery head file is found
            if _get_gallery_header(subfolder, gallery_conf, raise_error=False)
            is not None
        ]
    else:
        # just make sure its a directory, that is not `__pycache__`
        subfolders = [
            subfolder.name
            for subfolder in examples_dir.iterdir()
            if subfolder.is_dir() and subfolder.name != "__pycache__"
        ]

    base_examples_dir_path = Path(os.path.relpath(examples_dir, srcdir))
    # str: passed to the user's `subsection_order` sort key
    subfolders_with_path = [str(base_examples_dir_path / item) for item in subfolders]
    sorted_subfolders = sorted(subfolders_with_path, key=sortkey)

    return [
        subfolders[i]
        for i in [subfolders_with_path.index(item) for item in sorted_subfolders]
    ]


def _prepare_sphx_glr_dirs(
    gallery_conf: GalleryConfig, srcdir: Path
) -> list[tuple[Any, Any]]:
    """Creates necessary folders for sphinx_gallery files."""
    examples_dirs = gallery_conf["examples_dirs"]
    gallery_dirs = gallery_conf["gallery_dirs"]

    if not isinstance(examples_dirs, list):
        examples_dirs = [examples_dirs]

    if not isinstance(gallery_dirs, list):
        gallery_dirs = [gallery_dirs]

    if len(examples_dirs) != len(gallery_dirs):
        logger.warning(
            "'examples_dirs' and 'gallery_dirs' are of different lengths. "
            "Surplus entries will be ignored.",
            type=WARNING_TYPE,
            subtype="config",
        )

    if bool(gallery_conf["backreferences_dir"]):
        backreferences_dir = srcdir / gallery_conf["backreferences_dir"]
        backreferences_dir.mkdir(parents=True, exist_ok=True)

    return list(zip(examples_dirs, gallery_dirs))


def _filter_tags(subsection_index_content: str) -> str:
    """Filter out tags from `subsection_index_content`."""
    tag_regex = r"^\.\.(\s+)\_(.+)\:(\s*)$"
    subsection_index_content = "\n".join(
        [
            line
            for line in subsection_index_content.splitlines()
            if re.match(tag_regex, line) is None
        ]
        + [""]
    )
    return subsection_index_content


def _finish_index_rst(
    app: Sphinx,
    gallery_conf: GalleryConfig,
    indexst: str,
    sg_root_index: bool,
    subsection_index_files: list[str],
    gallery_dir_abs_path: Path,
) -> None:
    """Add toctree, download and signature, if req, to index and write file."""
    # Generate toctree containing subsection index files
    if (
        sg_root_index
        and gallery_conf["nested_sections"] is True
        and len(subsection_index_files) > 0
    ):
        subsections_toctree = _format_toctree(
            subsection_index_files, includehidden=True
        )
        indexst += subsections_toctree

    # Always generate download zipfiles, only add to index.rst if required
    if gallery_conf["download_all_examples"]:
        download_fhindex = generate_zipfiles(
            gallery_dir_abs_path, app.builder.srcdir, gallery_conf
        )
        if sg_root_index:
            indexst += download_fhindex

    if sg_root_index:
        # Signature
        if app.config.sphinx_gallery_conf["show_signature"]:
            indexst += SPHX_GLR_SIG
        # Write index to file
        index_rst_new = gallery_dir_abs_path / "index.rst.new"
        with open(index_rst_new, "w", encoding="utf-8") as fhindex:
            fhindex.write(indexst)
        _replace_md5(index_rst_new, mode="t")


def _build_recommender(
    gallery_conf: GalleryConfig, gallery_dir_abs_path: Path, subsecs: list[str]
) -> None:
    """Build recommender and write recommendations."""
    if gallery_conf["recommender"]["enable"]:
        try:
            import numpy as np  # noqa: F401
        except ImportError:
            raise ConfigError("gallery_conf['recommender'] requires numpy")

        recommender_params = copy.deepcopy(gallery_conf["recommender"])
        recommender_params.pop("enable")
        recommender_params.pop("rubric_header", None)
        recommender = ExampleRecommender(**recommender_params)

        gallery_py_files: list[str] = []
        # root and subsection directories containing python examples
        gallery_directories = [Path(s) for s in [gallery_dir_abs_path] + subsecs]
        for src_dir in gallery_directories:
            if not src_dir.is_absolute():
                src_dir = gallery_dir_abs_path / src_dir
            # sort python files to have a deterministic input across call
            py_files = sorted(
                # NOTE we don't take account of `ignore_pattern` and ignore
                # ext in `example_extensions`. str: passed to the user's sort key
                [str(fname) for fname in src_dir.iterdir() if fname.suffix == ".py"],
                key=_get_callables(gallery_conf, "within_subsection_order", src_dir)[0],
            )
            gallery_py_files.extend(py_files)

        # `fit` builds the similarity matrix with BLAS. Keep that single threaded so
        # that no OpenMP thread pool is left alive in the Sphinx process, which would
        # deadlock the workers Sphinx later forks for its parallel read/write phases
        # (see `_single_threaded`). The matrices here are tiny, so nothing is lost.
        # `predict` below only indexes into that matrix, so it needs no protection.
        with _single_threaded():
            recommender.fit(gallery_py_files)
        for fname in gallery_py_files:
            _write_recommendations(recommender, fname, gallery_conf)


def _log_costs(costs: list[ExampleCost], gallery_conf: GalleryConfig) -> None:
    """Log computation time."""
    logger.info("computation time summary:", color="white")
    lines = _format_for_writing(costs, src_dir=gallery_conf["src_dir"], kind="console")
    lens = [max(x) for x in zip(*[[len(item) for item in cost] for cost in lines])]

    for name, t, m in lines:
        text = (f"    - {name}:   ").ljust(lens[0] + 10)
        if t is None:
            text += "(not run)"
            logger.info(text)
        else:
            t_float = float(t.split()[0])
            if t_float >= gallery_conf["min_reported_time"]:
                text += t.rjust(lens[1]) + "   " + m.rjust(lens[2])
                logger.info(text)


def generate_gallery_rst(app: Sphinx) -> None:
    """Generate the Main examples gallery reStructuredText.

    Fill Sphinx-Gallery configuration and scan example directories
    (up to one level depth of sub-directory) to generate example reST files.

    Iterate through each example directory and any of its sub-directories
    (creates sub-sections) that has a header/index file.
    Generate gallery example ReST files and `index.rst` file(s).

    If `nested_sections=True` we generate `index.rst` files for all
    sub-directories, which includes toctree linking to all sub-dir examples.
    The root example directory `index.rst` file will contain, in sequence,:

    * root gallery header then thumbnails,
    * toctree linking all examples in root gallery,
    * sub-section header followed by sub-section thumbnails, for all subsections,
    * a second final toctree, at the end of the file, linking to all sub-section
      index files.

    If `nested_sections=False` we generate a single `index.rst` file per
    example directory. It will contain headers for the root gallery and
    each sub-section, with each header followed by a toctree linking to
    every example in the root gallery/sub-section.
    """
    gallery_conf = app.config.sphinx_gallery_conf
    extra = ""
    if gallery_conf["parallel"]:
        extra = f" (with parallel={gallery_conf['parallel']})"
    logger.info(f"generating gallery{extra}...", color="white")

    try:
        seen_backrefs: set[str] = set()

        costs: list[ExampleCost] = []
        src_root = Path(app.builder.srcdir)
        workdirs = _prepare_sphx_glr_dirs(gallery_conf, src_root)

        # Check for duplicate filenames to make sure linking works as expected.
        # `examples_dirs` is relative to `src_root`, and resolving it against the cwd
        # instead would silently collect nothing.
        examples_dirs = [src_root / ex_dir for ex_dir, _ in workdirs]
        _collect_gallery_files(examples_dirs, gallery_conf, check_filenames=True)

        backrefs_all: dict[str, list[Backreference]] = {}

        for examples_dir, gallery_dir in workdirs:
            examples_dir_abs_path = src_root / examples_dir
            gallery_dir_abs_path = src_root / gallery_dir

            # Create example rst files for root gallery directory examples
            # (excl. sub-dir examples) and fetch gallery header for root index.rst
            (
                _,
                this_content,
                this_costs,
                this_toctree_items,
                backrefs_root,
            ) = generate_dir_rst(
                examples_dir_abs_path,
                gallery_dir_abs_path,
                gallery_conf,
                seen_backrefs,
                is_subsection=False,
            )

            _combine_backreferences(backrefs_all, backrefs_root)

            # `this_content` is None when user provides own index.rst
            sg_root_index = this_content is not None
            costs += this_costs
            write_computation_times(gallery_conf, gallery_dir_abs_path, this_costs)

            # `indexst` variable must exist, as passed to `_finish_index_rst`
            indexst = ""
            # Create root gallery index.rst
            if sg_root_index:
                assert this_content is not None  # for type narrowing
                if gallery_conf["gallery_index_orphan"]:
                    indexst = ":orphan:\n\n"
                indexst += this_content
                # Write toctree with gallery items from gallery root folder
                if len(this_toctree_items) > 0:
                    this_toctree = _format_toctree(this_toctree_items)
                    indexst += this_toctree

            # list all paths to subsection index files in this array
            subsection_index_files = []
            subsecs = get_subsections(
                src_root,
                examples_dir_abs_path,
                gallery_conf,
                check_for_header=sg_root_index,
            )
            for subsection in subsecs:
                src_dir = examples_dir_abs_path / subsection
                target_dir = gallery_dir_abs_path / subsection
                subsection_index_files.append(
                    "/".join(["", gallery_dir, subsection, "index.rst"]).replace(
                        os.sep, "/"
                    )  # fwd slashes needed in rst
                )

                (
                    subsection_index_path,
                    subsection_index_content,
                    subsection_costs,
                    subsection_toctree_filenames,
                    backrefs_subsec,
                ) = generate_dir_rst(src_dir, target_dir, gallery_conf, seen_backrefs)

                _combine_backreferences(backrefs_all, backrefs_subsec)

                has_subsection_header = False
                if subsection_index_content:
                    if gallery_conf["nested_sections"]:
                        # These builders inline the subsection indexes through the
                        # toctree. Copying their headings here would duplicate them.
                        if gallery_conf["builder_name"] not in (
                            "latex",
                            "man",
                            "singlehtml",
                            "texinfo",
                        ):
                            indexst += _filter_tags(subsection_index_content)
                    else:
                        indexst += subsection_index_content
                    has_subsection_header = True

                # Write subsection toctree containing all filenames, if req.
                if (
                    sg_root_index
                    and not gallery_conf["nested_sections"]
                    and len(subsection_toctree_filenames) > 0
                ):
                    subsection_index_toctree = _format_toctree(
                        subsection_toctree_filenames
                    )
                    indexst += subsection_index_toctree
                # Otherwise, for the conditions below, a new subsection index.rst.new
                # file should have been created and it needs to be parsed
                elif gallery_conf["nested_sections"] and has_subsection_header:
                    assert subsection_index_path is not None  # for type narrowing
                    _replace_md5(subsection_index_path, mode="t")

                costs += subsection_costs
                write_computation_times(gallery_conf, target_dir, subsection_costs)

            # Per gallery - items below run once per gallery
            # Finish index.rst and write to file
            _finish_index_rst(
                app,
                gallery_conf,
                indexst,
                sg_root_index,
                subsection_index_files,
                gallery_dir_abs_path,
            )
            # Build recommendation system
            _build_recommender(gallery_conf, gallery_dir_abs_path, subsecs)

        # Per project - items below run once only (for all galleries)
        # Write a single global sg_execution_times
        write_computation_times(gallery_conf, None, costs)

        # Write backreferences_all to file
        if gallery_conf["backreferences_dir"]:
            _write_json(
                Path(
                    gallery_conf["src_dir"],
                    gallery_conf["backreferences_dir"],
                    "backreferences_all",
                ),
                backrefs_all,
            )

        if gallery_conf["show_api_usage"] is not False:
            _init_api_usage(Path(app.builder.srcdir))
        else:
            _remove_api_usage(Path(app.builder.srcdir))
        _finalize_backreferences(seen_backrefs, gallery_conf)

        if gallery_conf["plot_gallery"]:
            _log_costs(costs, gallery_conf)
            # Also create a junit.xml file, useful e.g. on CircleCI
            write_junit_xml(gallery_conf, app.builder.outdir, costs)
    finally:
        # loky keeps its idle workers, and their memory, alive otherwise; stop
        # them here too when an example aborts the build.
        _shutdown_parallel_executor(gallery_conf)


SPHX_GLR_ORPHAN = """
:orphan:

.. _{0}:

"""

SPHX_GLR_COMP_TIMES = (
    SPHX_GLR_ORPHAN
    + """
Computation times
=================
"""
)


def _sec_to_readable(t: float) -> str:
    """Convert a number of seconds to a more readable representation."""
    # This will only work for < 1 day execution time
    # And we reserve 2 digits for minutes because presumably
    # there aren't many > 99 minute scripts, but occasionally some
    # > 9 minute ones
    dt = datetime(1, 1, 1) + timedelta(seconds=t)
    return "{:02d}:{:02d}.{:03d}".format(
        dt.hour * 60 + dt.minute, dt.second, int(round(dt.microsecond / 1000.0))
    )


def _format_for_writing(
    costs: list[ExampleCost],
    *,
    src_dir: PathLikeStr,
    kind: Literal["rst", "rst-full", "console"] = "rst",
) -> list[list[str]]:
    """Provide formatted computation summary text.

    Parameters
    ----------
    costs: List[ExampleCost]
        List of example run costs.
    src_dir : pathlib.Path
        The Sphinx source directory.
    kind: 'rst', 'rst-full' or 'console', default='rst'
        Format for printing to 'console' or for writing `sg_execution_times.rst' ('rst'
        for single galleries and 'rst-full' for all galleries).

    Returns
    -------
    lines: List[List[str]]
        Formatted computation text for each example, of format:
        [example_file, time_elapsed, memory_used]
    """
    lines = list()
    src_dir = Path(src_dir)
    for cost in sorted(costs, key=lambda c: c.sort_key()):
        rel_path = Path(os.path.relpath(cost.src_file, src_dir))
        if kind in ("rst", "rst-full"):  # like in sg_execution_times
            target_dir_clean = Path(
                os.path.relpath(cost.target_dir, src_dir)
            ).as_posix()
            target_dir_clean = target_dir_clean.replace("/", "_")
            # the reST is written to disk, so keep it identical across platforms
            paren = (
                rel_path.as_posix() if kind == "rst-full" else Path(cost.src_file).name
            )
            name = ":ref:`sphx_glr_{0}_{1}` (``{2}``)".format(
                target_dir_clean, Path(cost.src_file).name, paren
            )
            t = _sec_to_readable(cost.execution_time)
        else:  # like in generate_gallery
            assert kind == "console"
            name = str(rel_path)  # native separators, this is read by a human
            t = f"{cost.execution_time:0.2f} sec"
        m = f"{cost.memory:.1f} MB"
        lines.append([name, t, m])
    return lines


def write_computation_times(
    gallery_conf: GalleryConfig,
    target_dir: PathLikeStr | None,
    costs: list[ExampleCost],
) -> None:
    """Write computation times to `sg_execution_times.rst`.

    Parameters
    ----------
    gallery_conf : Dict[str, Any]
        Sphinx-Gallery configuration dictionary.
    target_dir : str | None
        Path to directory where example python source file are.
    costs: List[ExampleCost]
        List of example run costs.
    """
    if not gallery_conf["write_computation_times"]:
        return
    total_time = sum(cost.execution_time for cost in costs)
    kind: Literal["rst", "rst-full", "console"]
    if target_dir is None:  # all galleries together
        out_dir = Path(gallery_conf["src_dir"])
        where = "all galleries"
        kind = "rst-full"
        ref_extra = ""
    else:  # a single gallery
        out_dir = Path(target_dir)
        where = Path(os.path.relpath(out_dir, gallery_conf["src_dir"])).as_posix()
        kind = "rst"
        ref_extra = f"{where.replace('/', '_')}_"
    new_ref = f"sphx_glr_{ref_extra}sg_execution_times"
    out_file = Path(out_dir) / "sg_execution_times.rst"
    if out_file.is_file() and total_time == 0:  # nothing ran and nothing was cached
        return
    out_file_new = out_file.with_suffix(".rst.new")
    with out_file_new.open("w", **_W_KW) as fid:
        fid.write(SPHX_GLR_COMP_TIMES.format(new_ref))
        fid.write(
            f"**{_sec_to_readable(total_time)}** total execution time for "
            f"{len(costs)} file{'s' if len(costs) != 1 else ''} **from {where}**:\n\n"
        )
        lines = _format_for_writing(costs, src_dir=gallery_conf["src_dir"], kind=kind)
        # Bootstrap's CSS would restyle the whole page; browsers ignore <style scoped>
        fid.write(
            """\
.. raw:: html

    <link href="https://cdn.datatables.net/1.13.6/css/jquery.dataTables.min.css" rel="stylesheet" />
    <script src="https://code.jquery.com/jquery-3.7.0.js"></script>
    <script src="https://cdn.datatables.net/1.13.6/js/jquery.dataTables.min.js"></script>
    <script type="text/javascript" class="init">
    $(document).ready( function () {
        $('table.sg-datatable').DataTable({order: [[1, 'desc']]});
    } );
    </script>

.. list-table::
   :header-rows: 1
   :class: sg-datatable display

   * - Example
     - Time
     - Mem (MB)
"""  # noqa: E501
        )
        # Need at least one entry or Sphinx complains
        for ex, t, mb in lines or [["N/A", "N/A", "N/A"]]:
            fid.write(
                f"""\
   * - {ex}
     - {t}
     - {mb.rsplit(maxsplit=1)[0]}
"""
            )  # remove the "MB" from the right
    # unchanged timings must not touch the mtime, or Sphinx re-reads the page
    _replace_md5(out_file_new, mode="t")


def write_api_entries(
    app: Sphinx, what: str, name: str, obj: Any, options: Any, lines: list[str]
) -> None:
    """Collect an API entry into the build environment.

    To connect to `autodoc-process-docstring` event.

    Parameters
    ----------
    app :
        The Sphinx application object.
    what: str
        The type of the object which the docstring belongs to. One of
        "module", "class", "exception", "function", "method", "attribute".
    name :
        The fully qualified name of the object.
    obj :
        The object itself.
    options :
        The options given to the directive: an object with attributes inherited_members,
        undoc_members, show_inheritance and no-index that are true if the flag option of
        same name was given to the auto directive.
    lines :
        The lines of the docstring, see above.
    """
    if app.config.sphinx_gallery_conf["show_api_usage"] is False:
        return
    # keyed by docname so that entries can be purged when a doc is re-read, which
    # is what keeps the set complete (and correct) across incremental builds
    env = app.env
    _env_api_entries(env).setdefault(env.docname, dict()).setdefault(what, set()).add(
        name
    )


def _env_api_entries(env: BuildEnvironment) -> dict[str, dict[str, set[str]]]:
    """Get the ``{docname: {what: {name, ...}}}`` store, creating it if needed."""
    entries = getattr(env, "sg_api_entries", None)
    if entries is None:
        entries = dict()
        setattr(env, "sg_api_entries", entries)
    return entries


def purge_api_entries(app: Sphinx, env: BuildEnvironment, docname: str) -> None:
    """Drop the API entries of a document that is about to be re-read.

    To connect to `env-purge-doc` event.
    """
    _env_api_entries(env).pop(docname, None)


def merge_api_entries(
    app: Sphinx, env: BuildEnvironment, docnames: list[str], other: BuildEnvironment
) -> None:
    """Merge the API entries collected by a parallel read worker.

    To connect to `env-merge-info` event.
    """
    _env_api_entries(env).update(getattr(other, "sg_api_entries", {}))


def _get_api_entries(env: BuildEnvironment) -> dict[str, set[str]]:
    """Flatten the per-document API entries into ``{what: {name, ...}}``."""
    entries: dict[str, set[str]] = dict()
    for doc_entries in _env_api_entries(env).values():
        for what, names in doc_entries.items():
            entries.setdefault(what, set()).update(names)
    return entries


def _init_api_usage(gallery_dir: Path) -> None:
    # Just a placeholder so that Sphinx discovers the docname; the real content is
    # written by write_api_entry_usage once autodoc has reported every entry.
    fname = gallery_dir / "sg_api_usage.rst"
    if not fname.is_file():
        fname.write_text("", **_W_KW)


def _remove_api_usage(gallery_dir: Path) -> None:
    # the generated page and graphs persist across builds, so a build with the
    # feature turned off has to remove them or the stale page keeps being built
    (gallery_dir / "sg_api_usage.rst").unlink(missing_ok=True)
    for dot_file in gallery_dir.glob("*sg_api_*.dot"):
        dot_file.unlink()


# Colors from https://personal.sron.nl/~pault/data/colourschemes.pdf
# 3 Diverging Colour Schemes, Figure 12, plus alpha=AA
API_COLORS = dict(
    edge="#00000080",  # gray (by alpha)
    okay="#98CAE180",  # blue
    bad_1="#FEDA8B80",  # yellow
    bad_2="#F67E4B80",  # orange
    bad_3="#A5002680",  # red
)


def _make_graph(
    fname: PathLikeStr,
    entries: dict[str, list[str]] | list[str],
    api_entries: dict[str, set[str]],
) -> None:
    """Make a graph of unused and used API entries.

    The used API entries themselves are documented in the list, so
    for the graph, we'll focus on the number of unused API entries
    per modules. Modules with lots of unused entries (11+) will be colored
    red, those with less (6+) will be colored orange, those with only a few
    (1-5) will be colored yellow and those with no unused entries will be
    colored blue.

    The API entries that are used are shown with one graph per module.
    That way you can see the examples that each API entry is used in
    for that module (if this was done for the whole project at once,
    the graph would get too large very large quickly).

    Parameters
    ----------
    fname : str | pathlib.Path
        Path to '*sg_api_unused.dot' file.
    entries: Dict[str, List] or List[str]
        Used (List) or unused (Dict) API entries.
    api_entries : Dict[str, Set[str]]
        All API entries collected from autodoc, keyed by object type.
    """
    import graphviz

    fname = Path(fname)
    dg = graphviz.Digraph(
        filename=fname,
        graph_attr={
            "overlap": "scale",
            "pad": "0.5",
        },
        node_attr={
            "color": API_COLORS["okay"],
            "style": "filled",
            "fontsize": "20",
            "shape": "box",
            "fontname": "Open Sans,Arial",
        },
    )

    if isinstance(entries, list):
        connections = set()
        # look up table for connections so they don't repeat
        lut: dict[str, str] = dict()
        structs = [entry.split(".") for entry in entries]
        # total order: sets iterate arbitrarily across processes, and a graph
        # that reshuffles every build churns the .dot the page depends on
        for struct in sorted(structs, key=lambda struct: (len(struct), struct)):
            for level in range(len(struct) - 2):
                if (struct[level], struct[level + 1]) in connections:
                    continue
                connections.add((struct[level], struct[level + 1]))
                node_from = (
                    lut[struct[level]] if struct[level] in lut else struct[level]
                )
                dg.node(node_from)
                node_to = struct[level + 1]
                node_kwargs = dict()
                # count, don't show leaves
                if len(struct) - 3 == level:
                    leaf_count = 0
                    for struct2 in structs:
                        # find structures of the same length as struct
                        if len(struct2) != level + 3:
                            continue
                        # find structures with two entries before
                        # the leaf that are the same as struct
                        if all(
                            [
                                struct2[level2] == struct[level2]
                                for level2 in range(level + 2)
                            ]
                        ):
                            leaf_count += 1
                    node_to += f" ({leaf_count})"
                    lut[struct[level + 1]] = node_to
                    if leaf_count > 10:
                        color_key = "bad_3"
                    elif leaf_count > 5:
                        color_key = "bad_2"
                    else:
                        color_key = "bad_1"
                    node_kwargs["color"] = API_COLORS[color_key]
                dg.node(node_to, **node_kwargs)
                dg.edge(node_from, node_to, color=API_COLORS["edge"])
        # add modules with all API entries
        for module in sorted(api_entries.get("module", [])):
            struct = module.split(".")
            for i in range(len(struct) - 1):
                if struct[i + 1] not in lut:
                    dg.edge(struct[i], struct[i + 1])
    else:
        assert isinstance(entries, dict)
        for entry, refs in sorted(entries.items()):
            dg.node(entry)
            for ref in refs:
                dg.node(ref, color=API_COLORS["bad_1"])
                dg.edge(entry, ref, color=API_COLORS["edge"])
    # graphviz records the .dot as a dependency of the page, so an unchanged graph
    # must keep its mtime or the page is re-read on every build
    fname_new = fname.with_name(fname.name + ".new")
    dg.save(fname_new)
    _replace_md5(fname_new, mode="t")


def _api_usage_rst(app: Sphinx, api_entries: dict[str, set[str]]) -> str:
    """Build the reST describing which API entries are used and unused.

    Returns 1) a list of all the API entries that are unused and a graph of the
    number of unused API entries per module and 2) a list of API entries that
    are used in examples, each with a sub-list of which examples that API entry
    is used in, and a graph that connects all of the API entries in a module to
    the examples that they are used in.
    """
    gallery_conf = app.config.sphinx_gallery_conf

    # Always write at least the title
    out = SPHX_GLR_ORPHAN.format("sphx_glr_sg_api_usage")
    title = "Unused API Entries"
    out += title + "\n" + "^" * len(title) + "\n\n"
    if not api_entries or gallery_conf["backreferences_dir"] is None:
        return out + "No API entries found, not computed.\n\n"
    backreferences_dir = (
        Path(gallery_conf["src_dir"]) / gallery_conf["backreferences_dir"]
    )

    example_files = set().union(
        *[
            api_entries[obj_type]
            for obj_type in ("class", "method", "function")
            if obj_type in api_entries
        ]
    )

    if len(example_files) == 0:
        return out + "No examples run, not computed.\n\n"

    def get_entry_type(entry: str) -> str:
        if entry in api_entries.get("class", []):
            return "class"
        elif entry in api_entries.get("method", []):
            return "meth"
        else:
            assert entry in api_entries["function"]
            return "func"

    # find used and unused API entries
    unused_api_entries: list[str] = list()
    used_api_entries: dict[str, list[str]] = dict()
    backreferences_all = _read_json(Path(backreferences_dir, "backreferences_all.json"))
    src_dir = Path(gallery_conf["src_dir"])
    for entry in sorted(example_files):
        # don't include built-in methods etc.
        if re.match(gallery_conf["api_usage_ignore"], entry) is not None:
            continue
        # check if backreferences empty
        backref_entry = backreferences_all.get(entry, None)
        if backref_entry is None:
            unused_api_entries.append(entry)
        else:
            used_api_entries[entry] = list()
            for br in backref_entry:
                # br[2] = abs path to target directory
                example_path = Path(br[2], br[0]).relative_to(src_dir)
                ref_name = example_path.as_posix().replace("/", "_")
                used_api_entries[entry].append(f"sphx_glr_{ref_name}")

    for entry in sorted(unused_api_entries):
        out += f"- :{get_entry_type(entry)}:`{entry}`\n"
    out += "\n\n"

    has_graphviz = _has_graphviz()
    if has_graphviz and unused_api_entries:
        out += (
            ".. graphviz:: ./sg_api_unused.dot\n"
            "    :alt: API unused entries graph\n"
            "    :layout: neato\n\n"
        )

    used_count = len(used_api_entries)
    total_count = used_count + len(unused_api_entries)
    used_percentage = used_count / max(total_count, 1)  # avoid div by zero
    out += (
        "\nAPI entries used: "
        f"{round(used_percentage * 100, 2)}% "
        f"({used_count}/{total_count})\n\n"
    )

    if has_graphviz and unused_api_entries:
        _make_graph(
            Path(app.builder.srcdir) / "sg_api_unused.dot",
            unused_api_entries,
            api_entries,
        )

    if gallery_conf["show_api_usage"] is True and used_api_entries:
        title = "Used API Entries"
        out += title + "\n" + "^" * len(title) + "\n\n"
        for entry in sorted(used_api_entries):
            out += f"- :{get_entry_type(entry)}:`{entry}`\n\n"
            for ref in used_api_entries[entry]:
                out += f"  - :ref:`{ref}`\n"
            out += "\n\n"

        if has_graphviz:
            used_modules = {entry.split(".")[0] for entry in used_api_entries}
            for module in sorted(used_modules):
                out += (
                    f"{module}\n" + "^" * len(module) + "\n\n"
                    f".. graphviz:: ./{module}_sg_api_used.dot\n"
                    f"    :alt: {module} usage graph\n"
                    "    :layout: neato\n\n"
                )

            for module in sorted(used_modules):
                logger.info("Making API usage graph for %s", module)
                # select and format entries for this module
                entries: dict = dict()
                for entry, _ref in used_api_entries.items():
                    if entry.split(".")[0] == module:
                        entry = entry.replace("sphx_glr_", "")
                        # remove prefix
                        for target_dir in gallery_conf["gallery_dirs"]:
                            if entry.startswith(target_dir):
                                entry = entry[len(target_dir) + 1 :]
                _make_graph(
                    Path(app.builder.srcdir) / f"{module}_sg_api_used.dot",
                    entries,
                    api_entries,
                )

    return out


def write_api_entry_usage(app: Sphinx, env: BuildEnvironment) -> list[str]:
    """Write ``sg_api_usage.rst`` and re-read it if it changed.

    To connect to the 'env-updated' event, which is the first point at which every
    ``autodoc-process-docstring`` has fired -- including those in parallel read
    workers, whose entries have been merged back by then. Generating here rather
    than at 'source-read' means a build whose API usage is unchanged leaves the
    file untouched, so Sphinx skips the document entirely on the next build.

    Returns
    -------
    docnames : list of str
        The documents that need to be written.
    """
    gallery_conf = app.config.sphinx_gallery_conf
    if gallery_conf["show_api_usage"] is False:
        return []
    docname = "sg_api_usage"
    fname = Path(app.builder.srcdir, f"{docname}.rst")
    if not fname.is_file():  # _init_api_usage did not run, e.g. a fresh env
        return []
    fname_new = Path(f"{fname}.new")
    fname_new.write_text(_api_usage_rst(app, _get_api_entries(env)), **_W_KW)
    changed = _replace_md5(fname_new, mode="t")
    if not changed and docname in env.all_docs:
        return []
    # re-read in-process so the page is current in *this* build rather than the next
    app.emit("env-purge-doc", env, docname)
    env.clear_doc(docname)
    app.builder.read_doc(docname)
    return [docname]


def write_junit_xml(
    gallery_conf: GalleryConfig, target_dir: PathLikeStr, costs: list[ExampleCost]
) -> None:
    """Write JUnit XML file of example run times, successes, and failures.

    Parameters
    ----------
    gallery_conf : Dict[str, Any]
        Sphinx-Gallery configuration dictionary.
    target_dir : str | pathlib.Path
        Build directory.
    costs: List[ExampleCost]
        List of example run costs.
    """
    if not gallery_conf["junit"] or not gallery_conf["plot_gallery"]:
        return
    failing_as_expected, failing_unexpectedly, passing_unexpectedly = _parse_failures(
        gallery_conf
    )
    n_tests = 0
    n_failures = 0
    n_skips = 0
    elapsed = 0.0
    src_dir = gallery_conf["src_dir"]
    output = ""
    src_dir = Path(src_dir)
    for cost in costs:
        fname = cost.src_file
        if not any(
            fname in x
            for x in (
                gallery_conf["passing_examples"],
                failing_unexpectedly,
                failing_as_expected,
                passing_unexpectedly,
            )
        ):
            continue  # not subselected by our regex
        title = gallery_conf["titles"][fname]
        output += (
            '<testcase classname={!s} file={!s} line="1" name={!s} time="{!r}">'.format(
                quoteattr(Path(fname).stem),
                quoteattr(Path(os.path.relpath(fname, src_dir)).as_posix()),
                quoteattr(title),
                cost.execution_time,
            )
        )
        if fname in failing_as_expected:
            output += '<skipped message="expected example failure"></skipped>'
            n_skips += 1
        elif fname in failing_unexpectedly or fname in passing_unexpectedly:
            if fname in failing_unexpectedly:
                traceback = gallery_conf["failing_examples"][fname]
            else:  # fname in passing_unexpectedly
                traceback = "Passed even though it was marked to fail"
            n_failures += 1
            output += "<failure message={!s}>{!s}</failure>".format(
                quoteattr(traceback.splitlines()[-1].strip()), escape(traceback)
            )
        output += "</testcase>"
        n_tests += 1
        elapsed += cost.execution_time
    output += "</testsuite>"
    output = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite errors="0" failures="{}" name="sphinx-gallery" '
        'skipped="{}" tests="{}" time="{}">'.format(
            n_failures, n_skips, n_tests, elapsed
        )
    ) + output
    # Actually write it
    fname = Path(target_dir) / gallery_conf["junit"]
    fname.parent.mkdir(parents=True, exist_ok=True)
    with open(fname, "w", encoding="utf-8") as fid:
        fid.write(output)


def touch_empty_backreferences(
    app: Sphinx, what: str, name: str, obj: Any, options: Any, lines: list[str]
) -> None:
    """Generate empty back-reference example files.

    This avoids inclusion errors/warnings if there are no gallery
    examples for a class / module that is being parsed by autodoc.
    """
    _touch_empty_backreference(app, name)


def _touch_attribute_backreferences(
    app: Sphinx, domain: str, objtype: str, content: addnodes.desc_content
) -> None:
    # Autodoc renders class aliases as attributes without emitting its docstring event.
    if domain != "py" or objtype != "attribute":
        return

    description = content.parent
    assert description is not None
    for signature in description.children:
        if isinstance(signature, addnodes.desc_signature) and (
            name := signature.get("fullname")
        ):
            module = signature.get("module")
            _touch_empty_backreference(app, f"{module}.{name}" if module else name)


def _touch_empty_backreference(app: Sphinx, name: str) -> None:
    if not bool(app.config.sphinx_gallery_conf["backreferences_dir"]):
        return

    # a dotted Python name needs no sanitizing, but keep the name -> filename
    # mapping in one place so this matches what `_write_backreferences` produced
    examples_path = (
        Path(app.srcdir)
        / app.config.sphinx_gallery_conf["backreferences_dir"]
        / f"{_sanitize_backref(name)}.examples"
    )

    if not examples_path.exists():
        # touch file
        examples_path.touch()


def _expected_failing_examples(gallery_conf: GalleryConfig) -> set[str]:
    return {
        str((Path(gallery_conf["src_dir"]) / path).resolve(strict=False))
        for path in gallery_conf["expected_failing_examples"]
    }


def _parse_failures(gallery_conf: GalleryConfig) -> tuple[set[str], set[str], set[str]]:
    """Split the failures."""
    failing_examples = set(gallery_conf["failing_examples"])
    expected_failing_examples = _expected_failing_examples(gallery_conf)
    failing_as_expected = failing_examples.intersection(expected_failing_examples)
    failing_unexpectedly = failing_examples.difference(expected_failing_examples)
    passing_unexpectedly = expected_failing_examples.difference(failing_examples)
    # filter from examples actually run
    passing_unexpectedly = set(
        src_file
        for src_file in passing_unexpectedly
        if re.search(gallery_conf["filename_pattern"], src_file)
    )
    return failing_as_expected, failing_unexpectedly, passing_unexpectedly


def summarize_failing_examples(app: Sphinx, exception: Exception | None) -> None:
    """Collects the list of falling examples and prints them with a traceback.

    Raises ValueError if there where failing examples.
    """
    if exception is not None:
        return

    # Under no-plot Examples are not run so nothing to summarize
    if not app.config.sphinx_gallery_conf["plot_gallery"]:
        logger.info(
            'Sphinx-Gallery gallery_conf["plot_gallery"] was '
            "False, so no examples were executed.",
            color="brown",
        )
        return

    gallery_conf = app.config.sphinx_gallery_conf
    failing_as_expected, failing_unexpectedly, passing_unexpectedly = _parse_failures(
        gallery_conf
    )

    idt = "    "
    if failing_as_expected:
        logger.info(
            bold(blue(f"Examples failing as expected ({len(failing_as_expected)}):"))
        )
        for fail_example in failing_as_expected:
            path = os.path.relpath(fail_example, gallery_conf["src_dir"])
            logger.info(
                f"{bold(blue(path))} failed leaving traceback:\n\n"
                f"{indent(gallery_conf['failing_examples'][fail_example], idt)}"
            )

    fail_msgs = []
    if failing_unexpectedly:
        fail_msgs.append(
            bold(red(f"Unexpected failing examples ({len(failing_unexpectedly)}):\n"))
        )
        for fail_example in failing_unexpectedly:
            path = os.path.relpath(fail_example, gallery_conf["src_dir"])
            fail_msgs.append(
                f"    {bold(red(path))} failed leaving traceback:\n\n"
                f"{indent(gallery_conf['failing_examples'][fail_example], idt)}"
            )

    if passing_unexpectedly:
        paths = [
            os.path.relpath(p, gallery_conf["src_dir"]) for p in passing_unexpectedly
        ]
        fail_msgs.append(
            bold(red(f"Examples expected to fail, but not failing ({len(paths)}):\n\n"))
            + red("\n".join(indent(p, idt) for p in paths))
            + "\n\nPlease remove these examples from "
            + "sphinx_gallery_conf['expected_failing_examples'] "
            + "in your conf.py file."
        )

    # standard message
    n_good = len(gallery_conf["passing_examples"])
    n_tot = len(gallery_conf["failing_examples"]) + n_good
    n_stale = len(gallery_conf["stale_examples"])
    logger.info(
        "\nSphinx-Gallery successfully executed %d out of %d "
        "file%s subselected by:\n\n"
        '    gallery_conf["filename_pattern"] = %r\n'
        '    gallery_conf["ignore_pattern"]   = %r\n'
        "\nafter excluding %d file%s that had previously been run "
        "(based on MD5).\n",
        n_good,
        n_tot,
        "s" if n_tot != 1 else "",
        gallery_conf["filename_pattern"],
        gallery_conf["ignore_pattern"],
        n_stale,
        "s" if n_stale != 1 else "",
        color="brown",
    )

    if fail_msgs:
        fail_message = bold(
            purple(
                "Here is a summary of the problems encountered "
                "when running the examples:\n\n"
                + "\n".join(fail_msgs)
                + "\n"
                + "-" * 79
            )
        )
        if gallery_conf["only_warn_on_example_error"]:
            logger.warning(fail_message, type=WARNING_TYPE, subtype="example_error")
        else:
            raise ExtensionError(fail_message)


def get_default_config_value(key: str) -> Any:
    """Get default configuration function."""

    def default_getter(conf: dict[str, Any]) -> Any:
        return conf["sphinx_gallery_conf"].get(key, DEFAULT_GALLERY_CONF[key])

    return default_getter


def fill_gallery_conf_defaults(
    app: Sphinx, config: Any, check_keys: bool = True
) -> None:
    """Check the sphinx-gallery config and set its defaults.

    This is called early at config-inited, so that all the rest of the code can
    do things like ``sphinx_gallery_conf['binder']['use_jupyter_lab']``, even
    if the keys have not been set explicitly in conf.py.
    """
    new_sphinx_gallery_conf = _fill_gallery_conf_defaults(
        config.sphinx_gallery_conf, app=app, check_keys=check_keys
    )
    config.sphinx_gallery_conf = new_sphinx_gallery_conf
    config.html_static_path.append(glr_path_static())

    # This must be done in "config-inited" for Sphinx 5 and 6 because otherwise the
    # `templates_path` will be overwritten and Sphinx will not be able to discover our
    # component templates
    config.templates_path.append(str(Path(__file__).parent / "components"))


def update_gallery_conf_builder_inited(app: Sphinx) -> None:
    """Update the the sphinx-gallery config at builder-inited."""
    plot_gallery = _bool_eval(app.builder.config.plot_gallery)
    src_dir = app.builder.srcdir
    abort_on_example_error = _bool_eval(app.builder.config.abort_on_example_error)
    _update_gallery_conf_builder_inited(
        app.config.sphinx_gallery_conf,
        src_dir,
        plot_gallery=plot_gallery,
        abort_on_example_error=abort_on_example_error,
        builder_name=app.builder.name,
    )


def setup_template_link_getters(
    app: Sphinx, pagename: str, templatename: str, context: dict[str, Any], doctree: Any
) -> None:
    """Set up the getters for download and launcher links.

    The getters are added to the sphinx context so as to be used in templates.
    """

    def _find_containers_with_class(class_name: str) -> Any:
        if doctree is None:
            return iter([])

        return doctree.findall(
            lambda x: (
                isinstance(x, nodes.container)
                and class_name in x.attributes.get("classes", [])
            )
        )

    def get_download_links() -> dict[str, dict[str, Any]]:
        """Get the download links for the example.

        This function relies on `_find_containers_with_class` which in turn relies on
        `doctree` provided in the `html-page-context` event. This function will then
        be added to the context of the page and can be accessed in the template.

        This returns a dictionary with keys in ["python", "jupyter", "zip"], depending
        on their availability. The values contain:
        - link: The relative path to the download file
        - label: The "Download {label}" text
        - title: The title to show when hovering over the link
        """
        links = {}
        for key, label in [
            ("python", "source code"),
            ("jupyter", "Jupyter notebook"),
            ("zip", "zipped"),
        ]:
            containers = _find_containers_with_class(f"sphx-glr-download-{key}")
            if container := next(containers, None):
                attrs = container.children[0].children[0].attributes
                if link := attrs.get("filename"):
                    links[key] = {
                        "link": f"_downloads/{link}",
                        "label": label,
                        "title": attrs.get("reftarget"),
                    }
        return links

    def get_launcher_links() -> dict[str, dict[str, Any]]:
        """Get the launcher links for the example.

        This function relies on `_find_containers_with_class` which in turn relies on
        `doctree` provided in the `html-page-context` event. This function will then
        be added to the context of the page and can be accessed in the template.

        This returns a dictionary with keys in ["lite", "binder"], depending on their
        availability. The values contain:
        - link: The URL to Binder or JupyterLite link of the example
        - img_alt: The alt text for the link badge
        - img_src: The source URL of the link badge
        """
        links = {}
        for key in ["lite", "binder"]:
            containers = _find_containers_with_class(f"{key}-badge")
            if container := next(containers, None):
                anchor = container.children[0]
                image = anchor.children[0]
                if link := anchor.attributes.get("refuri"):
                    links[key] = {
                        "link": link,
                        "img_alt": image.attributes.get("alt"),
                        "img_src": image.attributes.get("uri"),
                    }
        return links

    context["get_download_links"] = get_download_links
    context["get_launcher_links"] = get_launcher_links


def setup(app: Sphinx) -> dict[str, Any]:
    """Setup Sphinx-Gallery sphinx extension."""
    app.add_config_value("sphinx_gallery_conf", DEFAULT_GALLERY_CONF, "html")
    for key in ["plot_gallery", "abort_on_example_error"]:
        app.add_config_value(key, get_default_config_value(key), "html")

    # Early filling of sphinx_gallery_conf defaults at config-inited
    app.connect("config-inited", fill_gallery_conf_defaults, priority=10)
    # set small priority value, so that pre_configure_jupyterlite_sphinx is
    # called before jupyterlite_sphinx config-inited
    app.connect("config-inited", pre_configure_jupyterlite_sphinx, priority=100)
    # set high priority value, so that post_configure_jupyterlite_sphinx is
    # called after jupyterlite_sphinx config-inited
    app.connect("config-inited", post_configure_jupyterlite_sphinx, priority=900)

    if "sphinx.ext.autodoc" in app.extensions:
        app.connect("autodoc-process-docstring", touch_empty_backreferences)
        app.connect("object-description-transform", _touch_attribute_backreferences)
        app.connect("autodoc-process-docstring", write_api_entries)
        app.connect("env-purge-doc", purge_api_entries)
        app.connect("env-merge-info", merge_api_entries)
        # run early so that other env-updated handlers see the re-read page
        app.connect("env-updated", write_api_entry_usage, priority=100)

    # Add the custom directive
    app.add_directive("minigallery", MiniGallery)
    app.add_directive("image-sg", ImageSg)

    imagesg_addnode(app)

    # Early update of sphinx_gallery_conf at builder-inited
    app.connect("builder-inited", update_gallery_conf_builder_inited, priority=10)
    app.connect("builder-inited", generate_gallery_rst)
    app.connect("build-finished", copy_binder_files)
    app.connect("build-finished", create_jupyterlite_contents)

    app.connect("build-finished", summarize_failing_examples)

    app.connect("html-page-context", setup_template_link_getters)

    setup_doctree_links(app)

    app.add_js_file("sg-tags.js")

    metadata = {
        "parallel_read_safe": True,
        "parallel_write_safe": True,
        "version": _sg_version,
        # bump whenever the schema of data stored on env changes (sg_api_entries),
        # so that cached environments from other schemas are discarded
        "env_version": 1,
    }
    return metadata


def setup_module() -> None:
    """Hack to stop nosetests running setup() above."""
    pass
