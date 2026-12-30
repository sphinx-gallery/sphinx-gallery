#!/bin/bash

# Build Matplotlib docs, running only their animation examples

if [[ "$COLUMNS" == "" ]]; then COLUMNS=80; fi

function __sep__ () {
    echo
    printf %"$COLUMNS"s | tr " " "-"
    echo -e "\n"
}

set -exo pipefail

(set +x; __sep__)

# Use the docs of the installed release, so there is nothing to compile
VERSION=$(python -c "import matplotlib; print(matplotlib.__version__)")
git clone git@github.com:matplotlib/matplotlib.git --depth 1 --branch "v${VERSION}"
cd matplotlib
# Their conf.py turns warnings into errors, including any SyntaxWarning emitted the
# first time a dependency is imported, hence the compilation (which pip does by default)
uv pip install --compile-bytecode --group doc "matplotlib==${VERSION}"

(set +x; __sep__)

../.circleci/sg_dev_check.sh

(set +x; __sep__)

# Same order as their release process: LaTeX reuses the reST and doctrees from HTML.
# No -W as in their Makefile: their list of known missing references assumes a source
# install, and examples that are not run lack the images that other pages scale.
cd doc
for BUILDER in html latex; do
    python -m sphinx -b $BUILDER -d build/doctrees -j auto \
        -D "sphinx_gallery_conf.filename_pattern=examples/animation/(?!.*sgskip)" \
        . build/$BUILDER
done

(set +x; __sep__)

# Animations should be videos in HTML and still images in LaTeX
grep -q "<video" build/html/gallery/animation/simple_anim.html
STILLS=$(cd gallery/animation/images && ls ./*_still.png)
for STILL in $STILLS; do
    grep -q "$(basename "$STILL" .png)" build/latex/Matplotlib.tex
done
