import os

# Which Claude account the code acts for follows CLAUDE_CONFIG_DIR (cache and capture file names, the Keychain
# item). Tests that need it set it themselves; one leaking in from the shell must not change their results.
os.environ.pop("CLAUDE_CONFIG_DIR", None)
