VERSION := $(shell python3 -c "import re, pathlib; print(re.search(r'__version__\s*=\s*\"([^\"]+)\"', pathlib.Path('radeon5300m_uv/__init__.py').read_text()).group(1))")
PKG_NAME := radeon5300m-uv
SRC_ARCHIVE := $(PKG_NAME)-v$(VERSION)-source.tar.gz
BIN_TAR := $(PKG_NAME)-v$(VERSION)-linux-x86_64.tar.gz
BIN_ZIP := $(PKG_NAME)-v$(VERSION)-linux-x86_64.zip
NATIVE_SRC := radeon5300m_uv/native/gpu_stress.c
NATIVE_BIN := radeon5300m_uv/native/gpu_stress

.PHONY: all build test clean release

all: build

build: $(NATIVE_BIN)

$(NATIVE_BIN): $(NATIVE_SRC)
	gcc -O2 -Wall -Wextra $(NATIVE_SRC) -o $(NATIVE_BIN) -lEGL -lGLESv2 -lm
	chmod 0755 $(NATIVE_BIN)

test:
	python3 -m unittest discover -s tests -p "test_*.py"

clean:
	rm -rf dist $(NATIVE_BIN)

release: build
	@set -euo pipefail; \
	rm -rf dist; \
	mkdir -p dist; \
	TMP_STAGE="$$(mktemp -d)"; \
	trap 'rm -rf "$$TMP_STAGE"' EXIT; \
	SRC_ROOT="$$TMP_STAGE/src/$(PKG_NAME)-v$(VERSION)"; \
	BIN_ROOT="$$TMP_STAGE/bin/$(PKG_NAME)-v$(VERSION)"; \
	mkdir -p "$$SRC_ROOT" "$$BIN_ROOT"; \
	copy_common() { \
		local dest="$$1"; \
		cp -a radeon5300m-uv Makefile install.sh uninstall.sh README.md LICENSE .gitignore "$$dest/"; \
		chmod 0755 "$$dest/radeon5300m-uv" "$$dest/install.sh" "$$dest/uninstall.sh"; \
		mkdir -p "$$dest/data"; \
		cp -a data/stock_pp_table.bin data/gentle_uv.bin data/gaming.bin data/local.radeon5300m.uv.desktop.in data/RELEASE_NOTES.md.in "$$dest/data/"; \
		mkdir -p "$$dest/radeon5300m_uv/native"; \
		find radeon5300m_uv -mindepth 1 -maxdepth 1 ! -name '__pycache__' ! -name '*.before-*' ! -name 'native' -exec cp -a {} "$$dest/radeon5300m_uv/" \; ; \
		cp -a radeon5300m_uv/native/gpu_stress.c "$$dest/radeon5300m_uv/native/"; \
		mkdir -p "$$dest/scripts"; \
		find scripts -mindepth 1 -maxdepth 1 ! -name '__pycache__' ! -name '*.before-*' -exec cp -a {} "$$dest/scripts/" \; ; \
		mkdir -p "$$dest/tests"; \
		find tests -mindepth 1 -maxdepth 1 ! -name '__pycache__' ! -name '*.before-*' -exec cp -a {} "$$dest/tests/" \; ; \
		mkdir -p "$$dest/extras"; \
		cp -a extras/. "$$dest/extras/"; \
		find "$$dest/extras" -name '__pycache__' -o -name '*.before-*' -exec rm -rf {} +; \
		if [ -d assets ]; then mkdir -p "$$dest/assets"; cp -a assets/. "$$dest/assets/"; fi; \
	}; \
	copy_common "$$SRC_ROOT"; \
	copy_common "$$BIN_ROOT"; \
	cp -a "$(NATIVE_BIN)" "$$BIN_ROOT/radeon5300m_uv/native/gpu_stress"; \
	chmod 0755 "$$BIN_ROOT/radeon5300m_uv/native/gpu_stress"; \
	tar -C "$$TMP_STAGE/src" -czf "dist/$(SRC_ARCHIVE)" "$(PKG_NAME)-v$(VERSION)"; \
	tar -C "$$TMP_STAGE/bin" -czf "dist/$(BIN_TAR)" "$(PKG_NAME)-v$(VERSION)"; \
	(cd "$$TMP_STAGE/bin" && zip -qr "$(CURDIR)/dist/$(BIN_ZIP)" "$(PKG_NAME)-v$(VERSION)"); \
	(cd dist && sha256sum "$(SRC_ARCHIVE)" "$(BIN_TAR)" "$(BIN_ZIP)" > SHA256SUMS.txt); \
	python3 -c 'import pathlib, sys; ver, tmpl, sums, out = sys.argv[1:]; txt = pathlib.Path(tmpl).read_text().replace("@VERSION@", ver).replace("@CHECKSUMS@", pathlib.Path(sums).read_text().strip()); pathlib.Path(out).write_text(txt)' "$(VERSION)" data/RELEASE_NOTES.md.in dist/SHA256SUMS.txt dist/RELEASE_NOTES.md; \
	ls -lh dist
