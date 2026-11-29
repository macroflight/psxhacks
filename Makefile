# Note: needs e.g apt-get install python3-venv

#export PATH := /home/kronberg/pkg/python/3.13.5/bin:/home/kronberg/pkg/python/3.13.4/bin:$(PATH)
export PATH := /home/kronberg/pkg/python/latest/bin:$(PATH)

LINTVENVDIR = $${HOME}/.venv-lint-psxhacks/$(osname)

# Run pylint on all *_.py files except psx.py (which is not included
# in the repo but frequenly there anyway for testing.
# Note: the psx.py exclusion is anchored (^\./psx\.py$) so it doesn't also
# swallow show_psx.py, whose name happens to contain "psx.py" too.
LINTFILES = $(shell find . -name '*.py' | egrep -v '(^\./psx\.py$$|test_latency|pyinstaller_hooks|^\./frankencargo/engine/)')

PYCODESTYLEFILES = $(shell find . -name '*.py' | egrep -v '(^\./psx\.py$$|test_latency|pyinstaller_hooks|^\./frankencargo/engine/)')

PYDOCSTYLEFILES = $(shell find . -name '*.py' | egrep -v '(^\./psx\.py$$|test_latency|frankentow|pyinstaller_hooks|^\./frankencargo/engine/)')


CONFIGFILES = config_examples/*

MARKDOWNFILES = $(shell git ls-files '*.md')

TOMLFILES = router/config_examples/*.toml

osname=$(shell uname -s)-$(shell uname -r)

lint: venv unittests tomlcheck markdownlint pylint configlint pycodestyle pydocstyle
	$(info LINT: Your code passed lint!)

venv: $(LINTVENVDIR)/bin/activate

# (re)made when this Makefile changes, so a package added to the list reaches existing venvs too
$(LINTVENVDIR)/bin/activate: Makefile
	$(info * LINT: Trying to setup a Python3 venv to install lint tools in)
	test -d $(LINTVENVDIR) || python3 -m venv $(LINTVENVDIR)
	. $(LINTVENVDIR)/bin/activate; pip install -q pylint pycodestyle pydocstyle pyproj tomlcheck aiohttp jinja2 "requests[socks]"
	touch $(LINTVENVDIR)/bin/activate

pylint: venv
	$(info * LINT: Running pylint on scripts)
	. $(LINTVENVDIR)/bin/activate; pylint --rcfile=.pylintrc.toml -j 0 -r n $(LINTFILES)

configlint: venv
	$(info * LINT: Running pylint on Python format config files)
	. $(LINTVENVDIR)/bin/activate; pylint --rcfile=.pylintrc.toml --disable=duplicate-code -j 0 -r n $(CONFIGFILES)

pycodestyle: venv
	$(info * LINT: Running pycodestyle)
	. $(LINTVENVDIR)/bin/activate; pycodestyle --max-line-length=99999 --ignore=W504,E722 $(PYCODESTYLEFILES)

pydocstyle: venv
	$(info * LINT: Running pydocstyle)
	. $(LINTVENVDIR)/bin/activate; pydocstyle --ignore=D104,D203,D213 $(PYDOCSTYLEFILES)

markdownlint:
	$(info * LINT: Running markdownlint)
	mdl --style=.mdl.rb $(MARKDOWNFILES)

tomlcheck: venv
	$(info * LINT: Running tomlcheck)
	. $(LINTVENVDIR)/bin/activate; tomlcheck $(TOMLFILES)

unittests: venv
	$(info * LINT: Running unit tests)
	. $(LINTVENVDIR)/bin/activate; python3 -m unittest -v router/frankenrouter/*.py test_fw_planner.py fp_cargo.py
	. $(LINTVENVDIR)/bin/activate; python3 -m unittest frankencargo.engine.tests.test_cargo_engine frankencargo.engine.tests.test_cargo_loading frankencargo.test_frankencargo frankencargo.test_cluster

pslint:
	$(info * LINT: Running PSScriptAnalyzer on PowerShell scripts)
	@command -v pwsh >/dev/null 2>&1 || { echo "pwsh not found - install PowerShell Core and run: pwsh -Command \"Install-Module PSScriptAnalyzer -Scope CurrentUser -Force\""; exit 1; }
	pwsh -NoProfile -Command '$$r = Invoke-ScriptAnalyzer -Path ./start_scripts/ -Recurse -Severity Error,Warning -Settings ./start_scripts/.pssa_settings.psd1; $$r | Select-Object ScriptName,Line,Severity,Message | Format-Table -AutoSize; exit $$r.Count'

clean:
	$(info * LINT: Removing venv)
	rm -rf $(LINTVENVDIR)
