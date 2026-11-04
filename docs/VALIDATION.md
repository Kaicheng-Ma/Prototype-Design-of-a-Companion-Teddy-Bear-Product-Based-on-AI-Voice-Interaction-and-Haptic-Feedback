# Curation validation — 2026-11-04

Five wake-session and motor-noise guard tests passed. Python files passed syntax parsing. Broader tests require pyserial, which was not available in the validation runtime; dependency installation was blocked by the package-network configuration. ESP-IDF compilation, board flashing and cloud end-to-end behavior were not tested in this curation pass.

Credential-pattern checks covered the newly prepared text files; they are not a full audit of all historical Git objects. Existing commit history is retained.
