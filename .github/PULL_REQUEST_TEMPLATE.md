## Summary

<!-- Briefly explain what changed and why. -->

## Changes
-

## Verification
- [ ] `/usr/bin/python3 -I -B -W error::ResourceWarning -m unittest discover -s tests -v` passes
- [ ] `/usr/bin/python3 -I -B -m py_compile aexfan/*.py bin/aexfan bin/aexfan-tray bin/aexfan-ui tests/*.py` passes
- [ ] `bash -n scripts/install-system-service.sh scripts/uninstall-system-service.sh scripts/package.sh` passes
- [ ] `desktop-file-validate desktop/dev.aexdeck.AexFan.desktop` passes
- [ ] `./bin/aexfan --config ./config.json validate` passes
- [ ] `./scripts/package.sh` builds a valid `.deb` (if packaging/paths touched)
- [ ] Updated `docs/IPC_PROTOCOL.md` & `tests/test_aexfan.py` (if IPC schema changed)
