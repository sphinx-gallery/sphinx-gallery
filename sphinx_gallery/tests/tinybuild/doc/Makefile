SPHINXOPTS=-v

all: clean html show

clean:
	rm -rf _build/*
	rm -rf auto_examples/
	rm -rf auto_examples_README_header/
	rm -rf auto_examples_rst_index/
	rm -rf auto_examples_with_rst/
	rm -rf gen_modules/

html:
	sphinx-build -b html -d _build/doctrees $(SPHINXOPTS) . _build/html

latexpdf:
	sphinx-build -b latex -d _build/doctrees . _build/latex
	@echo "Checking that no figure was dropped from the LaTeX output..."
	@missing=0; \
	for path in auto_examples*/images/sphx_glr_*_[0-9][0-9][0-9].*; do \
		name=$$(basename "$${path%.*}"); \
		grep -q "$$name" _build/latex/*.tex || { echo "Missing: $$path"; missing=1; }; \
	done; \
	exit $$missing
	@echo "Running LaTeX files through pdflatex..."
	$(MAKE) -C _build/latex all-pdf
	@echo "pdflatex finished; the PDF files are in $(BUILDDIR)/latex."

show:
	@python -c "import webbrowser; webbrowser.open_new_tab('file://$(abspath .)/_build/html/index.html')"
