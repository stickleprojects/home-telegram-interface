.PHONY: setup venv test install uninstall

REPO := $(abspath .)
VENV := .venv
PY := $(VENV)/bin/python
UNIT := $(HOME)/.config/systemd/user/claude-tg.service
SKILL := $(HOME)/.claude/skills/telegram-me

# Point git at the committed hooks (gitleaks secret scan before every commit).
setup:
	git config core.hooksPath .githooks
	@command -v gitleaks >/dev/null || test -x $$HOME/.local/bin/gitleaks || \
		{ echo "install gitleaks first: https://github.com/gitleaks/gitleaks/releases"; exit 1; }

# Everything goes in the repo's .venv; nothing is installed system-wide. The service itself needs
# only the standard library; pytest is the only dev dependency.
$(PY):
	python3 -m venv $(VENV)
	$(PY) -m pip install --quiet --upgrade pip
	$(PY) -m pip install --quiet -r requirements-dev.txt

venv: $(PY)

# Quick (a few seconds); fine to run without the heavy-CPU lock.
test: $(PY)
	$(PY) -I -m pytest -q tests

# Install the user service and the skill link. Start it once config.toml and secrets.env are filled in.
install: $(PY)
	$(PY) -I bin/claude-tg-setup init
	mkdir -p $(dir $(UNIT)) $(dir $(SKILL))
	sed 's|@REPO@|$(REPO)|g' systemd/claude-tg.service > $(UNIT)
	ln -sfn $(REPO)/skill/telegram-me $(SKILL)
	systemctl --user daemon-reload
	systemctl --user enable claude-tg
	@echo "Installed. When paired: systemctl --user start claude-tg"

uninstall:
	-systemctl --user disable --now claude-tg
	rm -f $(UNIT) $(SKILL)
	systemctl --user daemon-reload
