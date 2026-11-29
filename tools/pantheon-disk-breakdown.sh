#!/bin/sh
# Recovery disk triage (the operator TG 8085/11302): fixed, argument-free root du. Ref T-4678.
exec /usr/bin/du -xh --max-depth=3 / 2>/dev/null
