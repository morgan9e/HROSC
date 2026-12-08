PY   = .venv/Scripts/python.exe
DEPS = PySide6==6.12.0 bleak==3.1.0 zeroconf==0.151.5 openvr==2.12.1401 pyinstaller==6.22.3 pillow==12.3.0
ROOT = $(shell $(PY) -c "import os; print(os.getcwd().replace(chr(92), '/'))")
OPENVR_DLL = $(shell $(PY) -c "import openvr, pathlib; print(pathlib.Path(openvr.__file__).parent / 'libopenvr_api_64.dll')")

.PHONY: venv run exe clean

venv:
	python -m venv .venv
	$(PY) -m pip install $(DEPS)

run:
	$(PY) hrosc.py

exe:
	$(PY) -m PyInstaller --noconfirm --onefile --windowed --noupx --name HROSC \
		--icon "$(ROOT)/icon.png" --add-data "$(ROOT)/icon.png;." --add-data "$(OPENVR_DLL);openvr" \
		--exclude-module tkinter --distpath dist --workpath build --specpath build hrosc.py

clean:
	rm -rf build dist __pycache__
